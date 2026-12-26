"""Benchmark runner: evaluates images without changing production behavior."""

import json
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from PIL import Image

from .ground_truth import GroundTruth, load_ground_truth
from .ocr_engines import EasyOCREngine, PaddleOCREngine
from .barcode_engines import OpenCVBarcodeEngine, PyzbarEngine, ZXingEngine
from .matching_eval import local_match, is_top1_correct, top3_contains, dosage_form_conflict_detected, extraction_accuracy, normalize_code
from recognition.extraction import extract_identity
from db.repository import MedicineRepository


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}


@dataclass
class ImageRecord:
    image_filename: str
    expected: Dict[str, Any]
    ocr_results: Dict[str, Any]
    barcode_results: Dict[str, Any]
    local_matching: Dict[str, Any]
    extraction_results: Dict[str, Any]
    external_api_results: Optional[Dict[str, Any]]
    final_candidate: Optional[Dict[str, Any]]
    correct: bool
    error: str = ""

    def to_dict(self):
        return asdict(self)


class BenchmarkRunner:
    def __init__(self, images_dir, annotations_path=None, db_path=None, output_dir=None,
                 run_external=False, ground_truth_list=None):
        self.images_dir = Path(images_dir)
        self.annotations_path = Path(annotations_path) if annotations_path else None
        self.db_path = db_path
        self.output_dir = Path(output_dir) if output_dir else (self.images_dir / "benchmark_output")
        self.run_external = run_external
        self.ground_truth_list = ground_truth_list
        self._gt_map: Dict[str, GroundTruth] = {}
        if ground_truth_list:
            for g in ground_truth_list:
                self._gt_map[Path(g.image).name] = g
        elif self.annotations_path:
            for g in load_ground_truth(self.annotations_path):
                self._gt_map[Path(g.image).name] = g

    def _load_df_rows(self) -> List[Dict[str, Any]]:
        repo = MedicineRepository(db_path=self.db_path)
        try:
            df = repo.to_legacy_dataframe()
        finally:
            repo.close()
        return df.to_dict("records") if isinstance(df, pd.DataFrame) else []

    def _ground_truth_for(self, filename: str) -> GroundTruth:
        if filename in self._gt_map:
            return self._gt_map[filename]
        return GroundTruth(image=filename)

    def run(self) -> Dict[str, Any]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        df_rows = self._load_df_rows()
        images = sorted(p for p in self.images_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS)
        records: List[ImageRecord] = []

        ocr_engines = [EasyOCREngine(), PaddleOCREngine()]
        barcode_engines = [OpenCVBarcodeEngine(), PyzbarEngine(), ZXingEngine()]

        for img_path in images:
            gt = self._ground_truth_for(img_path.name)
            record_error = ""
            ocr_results = {}
            barcode_results = {}
            local_matching = {}
            final_candidate = None
            correct = False
            try:
                image = Image.open(img_path).convert("RGB")
            except Exception as exc:
                records.append(ImageRecord(
                    image_filename=img_path.name,
                    expected=gt.to_dict(),
                    ocr_results={},
                    barcode_results={},
                    local_matching={},
                    extraction_results={},
                    external_api_results=None,
                    final_candidate=None,
                    correct=False,
                    error=f"Could not open image: {exc}",
                ))
                continue

            # OCR
            ocr_texts = {}
            for engine in ocr_engines:
                if not engine.available():
                    ocr_results[engine.name] = {"available": False, "error": "engine not available", "text": "", "confidence": 0.0}
                    continue
                res = engine.run(image)
                ocr_results[engine.name] = res.to_dict()
                ocr_texts[engine.name] = res.text

            # Barcodes
            for engine in barcode_engines:
                if not engine.available():
                    barcode_results[engine.name] = {"available": False, "error": "engine not available", "codes": []}
                    continue
                bres = engine.run(image)
                barcode_results[engine.name] = bres.to_dict()

            # Local matching uses production engine (EasyOCR) text if available.
            baseline_text = ocr_texts.get("easyocr", "")
            if not baseline_text:
                # fallback to any available OCR text
                for name, text in ocr_texts.items():
                    if text:
                        baseline_text = text
                        break
            detected_barcodes = []
            for eng_name, bres in barcode_results.items():
                if isinstance(bres, dict) and bres.get("available"):
                    detected_barcodes.extend(bres.get("codes", []))
            # de-dup by data
            seen = set()
            deduped = []
            for b in detected_barcodes:
                if b.get("data") in seen:
                    continue
                seen.add(b.get("data"))
                deduped.append(b)
            detected_barcodes = deduped

            identity = extract_identity(baseline_text or "")
            extraction = extraction_accuracy(identity.to_dict(), gt)
            expected_bc = normalize_code(getattr(gt, "expected_barcode", ""))
            decoded_codes = [normalize_code(b.get("data")) for b in detected_barcodes]
            extraction["barcode_decode"] = bool(expected_bc) and expected_bc in decoded_codes

            lm = local_match(baseline_text, detected_barcodes, df_rows)
            local_matching = lm
            final_candidate = lm.get("match")
            correct = is_top1_correct(lm, gt)

            external_results = None
            if self.run_external:
                external_results = {"note": "external API evaluation not implemented in Phase A"}

            record = ImageRecord(
                image_filename=img_path.name,
                expected=gt.to_dict(),
                ocr_results=ocr_results,
                barcode_results=barcode_results,
                extraction_results=extraction,
                local_matching={
                    "match": lm.get("match"),
                    "match_type": lm.get("match_type"),
                    "confidence": lm.get("confidence"),
                    "reason": lm.get("reason"),
                    "candidates": lm.get("candidates", []),
                    "top3_contains_correct": top3_contains(lm.get("candidates", []), gt),
                    "dosage_form_conflict_detected": dosage_form_conflict_detected(lm),
                },
                external_api_results=external_results,
                final_candidate=final_candidate,
                correct=correct,
            )
            records.append(record)

        report = self._build_report(records)
        self._write_outputs(records, report)
        return {"records": [r.to_dict() for r in records], "report": report}

    def _build_report(self, records: List[ImageRecord]) -> Dict[str, Any]:
        total = len(records)
        with_expected_barcode = [r for r in records if r.expected.get("expected_barcode")]
        barcode_decoded = [r for r in with_expected_barcode if (r.extraction_results or {}).get("barcode_decode")]
        barcode_correct = [r for r in with_expected_barcode if r.correct and r.local_matching.get("match_type") == "BARCODE"]
        top1 = [r for r in records if r.correct]
        top3 = [r for r in records if r.local_matching.get("top3_contains_correct")]
        no_match = [r for r in records if r.local_matching.get("match") is None]
        false_pos = [r for r in records if (r.local_matching.get("match") is not None and not r.correct)]
        conflicts = [r for r in records if r.local_matching.get("dosage_form_conflict_detected")]

        def field_rate(field: str):
            subset = [r for r in records if r.expected.get(field if not field.startswith("expected_") else field)]
            # expected fields are stored as expected_* in ground truth.
            subset = [r for r in records if r.expected.get(field)]
            if not subset:
                return None
            ok = [r for r in subset if (r.extraction_results or {}).get(field.replace("expected_", "")) is True]
            # extraction_accuracy stores keys without expected_ prefix.
            key = field.replace("expected_", "")
            ok = [r for r in subset if (r.extraction_results or {}).get(key) is True]
            return len(ok) / len(subset)

        expected_no_match = [r for r in records if r.expected.get("expected_no_match")]
        correct_abstention = [r for r in expected_no_match if r.local_matching.get("match") is None]

        def breakdown(key: str):
            groups = {}
            for r in records:
                group = r.expected.get(key, "unknown") or "unknown"
                groups.setdefault(group, []).append(r)
            result = {}
            for group, items in groups.items():
                result[group] = {
                    "images": len(items),
                    "top1_accuracy": (sum(1 for r in items if r.correct) / len(items)) if items else None,
                    "false_positive_rate": (sum(1 for r in items if r.local_matching.get("match") is not None and not r.correct) / len(items)) if items else None,
                }
            return result

        return {
            "total_images": total,
            "barcode_decode_rate": (len(barcode_decoded) / len(with_expected_barcode)) if with_expected_barcode else None,
            "exact_barcode_accuracy": (len(barcode_correct) / len(with_expected_barcode)) if with_expected_barcode else None,
            "brand_extraction_accuracy": field_rate("expected_brand"),
            "ingredient_extraction_accuracy": field_rate("expected_ingredients"),
            "strength_extraction_accuracy": field_rate("expected_strength"),
            "dosage_form_extraction_accuracy": field_rate("expected_dosage_form"),
            "manufacturer_extraction_accuracy": field_rate("expected_manufacturer"),
            "top1_accuracy": (len(top1) / total) if total else None,
            "top3_accuracy": (len(top3) / total) if total else None,
            "false_positive_rate": (len(false_pos) / total) if total else None,
            "correct_abstention_rate": (len(correct_abstention) / len(expected_no_match)) if expected_no_match else None,
            "no_match_rate": (len(no_match) / total) if total else None,
            "dosage_form_conflict_images": len(conflicts),
            "counts": {
                "with_expected_barcode": len(with_expected_barcode),
                "barcode_decoded": len(barcode_decoded),
                "barcode_correct": len(barcode_correct),
                "top1_correct": len(top1),
                "top3_correct": len(top3),
                "no_match": len(no_match),
                "false_positive": len(false_pos),
                "correct_abstention": len(correct_abstention),
            },
            "breakdown_by_market": breakdown("market"),
            "breakdown_by_quality": breakdown("quality"),
        }

    def _write_outputs(self, records: List[ImageRecord], report: Dict[str, Any]):
        json_path = self.output_dir / "benchmark_results.json"
        json_path.write_text(json.dumps({
            "report": report,
            "records": [r.to_dict() for r in records],
        }, indent=2, default=str), encoding="utf-8")

        # CSV summary
        csv_path = self.output_dir / "benchmark_summary.csv"
        rows = []
        for r in records:
            lm = r.local_matching or {}
            rows.append({
                "image": r.image_filename,
                "expected_brand": r.expected.get("expected_brand", ""),
                "expected_barcode": r.expected.get("expected_barcode", ""),
                "ocr_easyocr": (r.ocr_results.get("easyocr", {}) or {}).get("text", ""),
                "ocr_paddleocr": (r.ocr_results.get("paddleocr", {}) or {}).get("text", ""),
                "detected_barcodes": ";".join(b.get("data", "") for b in (r.barcode_results.get("opencv", {}) or {}).get("codes", [])),
                "match_type": lm.get("match_type"),
                "confidence": lm.get("confidence"),
                "correct": r.correct,
                "error": r.error,
            })
        pd.DataFrame(rows).to_csv(csv_path, index=False)

        # Markdown report
        md_path = self.output_dir / "benchmark_report.md"
        md = []
        md.append("# MedGuard 2.0 Recognition Benchmark Report")
        md.append("")
        md.append("## Summary")
        for key, value in report.items():
            md.append(f"- {key}: {value}")
        md.append("")
        md.append("## Notes")
        md.append("- Measurements reflect the provided image set only.")
        md.append("- Missing dependencies are reported in environment audit, not hidden.")
        md.append("- No production scanning behavior or database records were changed.")
        md.append("")
        md.append("## Engine availability")
        md.append("- EasyOCR: run if installed.")
        md.append("- PaddleOCR: run only if paddlepaddle is installed.")
        md.append("- OpenCV barcode: run if the cv2 barcode module is available.")
        md.append("- pyzbar: run only if the native ZBar library is available.")
        md.append("- ZXing: run only if the Python package is installed.")
        md.append("- Unavailable engines are recorded as SKIPPED with a reason.")
        md_path.write_text("\n".join(md), encoding="utf-8")