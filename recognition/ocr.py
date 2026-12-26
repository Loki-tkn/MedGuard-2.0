"""OCR helpers with multiple preprocessing variants."""

import time
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List

import numpy as np
import psutil
from PIL import Image

from .preprocessing import preprocess_variants


@dataclass
class OCRRegion:
    text: str
    confidence: float
    bbox: Any = None
    variant: str = "original"
    engine: str = ""

    def to_dict(self):
        return asdict(self)


@dataclass
class OCRRunResult:
    engine: str
    available: bool
    text: str = ""
    confidence: float = 0.0
    regions: List[OCRRegion] = field(default_factory=list)
    variants: Dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    memory_delta_mb: float = 0.0
    error: str = ""

    def to_dict(self):
        return {
            "engine": self.engine,
            "available": self.available,
            "text": self.text,
            "confidence": self.confidence,
            "regions": [r.to_dict() for r in self.regions],
            "variants": self.variants,
            "elapsed_ms": self.elapsed_ms,
            "memory_delta_mb": self.memory_delta_mb,
            "error": self.error,
        }


def _memory_mb():
    return psutil.Process().memory_info().rss / (1024 * 1024)


def _normalize_text_key(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def _dedupe_regions(regions: List[OCRRegion]) -> List[OCRRegion]:
    """Keep unique text, preferring higher confidence. Avoid exact duplicates."""
    best: Dict[str, OCRRegion] = {}
    for region in regions:
        key = _normalize_text_key(region.text)
        if not key:
            continue
        if key not in best or region.confidence > best[key].confidence:
            best[key] = region
    # Drop a short region when it is contained in a longer selected region.
    selected = list(best.values())
    filtered = []
    for r in selected:
        key = _normalize_text_key(r.text)
        contained = False
        for other in selected:
            if other is r:
                continue
            other_key = _normalize_text_key(other.text)
            if key != other_key and key in other_key and other.confidence >= r.confidence:
                contained = True
                break
        if not contained:
            filtered.append(r)
    filtered.sort(key=lambda r: r.confidence, reverse=True)
    return filtered


class EasyOCREngine:
    name = "easyocr"

    def __init__(self, languages=("en",)):
        self.languages = list(languages)
        self._reader = None
        self._init_error = ""

    def available(self) -> bool:
        try:
            import easyocr  # noqa: F401
            return True
        except Exception as exc:
            self._init_error = str(exc)
            return False

    def _reader_instance(self):
        if self._reader is None:
            import easyocr
            self._reader = easyocr.Reader(self.languages, gpu=False)
        return self._reader

    def run(self, image, variants=None) -> OCRRunResult:
        result = OCRRunResult(engine=self.name, available=True)
        if not self.available():
            result.available = False
            result.error = self._init_error or "easyocr not available"
            return result
        if variants is None:
            variants = preprocess_variants(image)
        try:
            reader = self._reader_instance()
            all_regions: List[OCRRegion] = []
            variant_summary = {}
            t0 = time.perf_counter()
            start_mem = _memory_mb()
            for variant_name, arr in variants.items():
                np_img = arr if isinstance(arr, np.ndarray) else np.array(image.convert("RGB"))
                try:
                    raw = reader.readtext(np_img)
                except Exception as exc:
                    variant_summary[variant_name] = {"error": str(exc), "regions": 0}
                    continue
                regions = []
                for item in raw or []:
                    try:
                        bbox, text, prob = item
                    except Exception:
                        continue
                    text = str(text).strip()
                    if not text or float(prob) <= 0.2:
                        continue
                    regions.append(OCRRegion(text=text, confidence=float(prob), bbox=bbox, variant=variant_name, engine=self.name))
                all_regions.extend(regions)
                variant_summary[variant_name] = {"regions": len(regions)}
            deduped = _dedupe_regions(all_regions)
            elapsed = (time.perf_counter() - t0) * 1000.0
            end_mem = _memory_mb()
            result.regions = deduped
            result.text = " ".join(r.text for r in deduped)
            result.confidence = float(sum(r.confidence for r in deduped) / len(deduped)) if deduped else 0.0
            result.variants = variant_summary
            result.elapsed_ms = elapsed
            result.memory_delta_mb = end_mem - start_mem
        except Exception as exc:
            result.error = str(exc)
        return result


class PaddleOCREngine:
    name = "paddleocr"

    def __init__(self, lang="en"):
        self.lang = lang
        self._ocr = None
        self._init_error = ""

    def available(self) -> bool:
        try:
            import paddleocr  # noqa: F401
            import paddlepaddle  # noqa: F401
            return True
        except Exception as exc:
            self._init_error = str(exc)
            return False

    def _instance(self):
        if self._ocr is None:
            from paddleocr import PaddleOCR
            self._ocr = PaddleOCR(lang=self.lang)
        return self._ocr

    def run(self, image, variants=None) -> OCRRunResult:
        result = OCRRunResult(engine=self.name, available=True)
        if not self.available():
            result.available = False
            result.error = self._init_error or "paddleocr not available"
            return result
        if variants is None:
            variants = preprocess_variants(image)
        try:
            ocr = self._instance()
            all_regions = []
            variant_summary = {}
            t0 = time.perf_counter()
            start_mem = _memory_mb()
            for variant_name, arr in variants.items():
                np_img = arr if isinstance(arr, np.ndarray) else np.array(image.convert("RGB"))
                try:
                    raw = ocr.ocr(np_img)
                except Exception as exc:
                    variant_summary[variant_name] = {"error": str(exc), "regions": 0}
                    continue
                regions = []
                for line in (raw or []):
                    for item in (line or []):
                        try:
                            bbox, (text, score) = item
                        except Exception:
                            continue
                        text = str(text).strip()
                        if not text:
                            continue
                        regions.append(OCRRegion(text=text, confidence=float(score), bbox=bbox, variant=variant_name, engine=self.name))
                all_regions.extend(regions)
                variant_summary[variant_name] = {"regions": len(regions)}
            deduped = _dedupe_regions(all_regions)
            elapsed = (time.perf_counter() - t0) * 1000.0
            end_mem = _memory_mb()
            result.regions = deduped
            result.text = " ".join(r.text for r in deduped)
            result.confidence = float(sum(r.confidence for r in deduped) / len(deduped)) if deduped else 0.0
            result.variants = variant_summary
            result.elapsed_ms = elapsed
            result.memory_delta_mb = end_mem - start_mem
        except Exception as exc:
            result.error = str(exc)
        return result


def available_ocr_engines():
    return [e for e in (EasyOCREngine(), PaddleOCREngine()) if e.available()]