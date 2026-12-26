"""Phase C.2 per-image forensic diagnostic generator.

Reads the existing Phase C.1 benchmark_results.json plus annotations and the
SQLite legacy DataFrame. Produces per-image diagnostic JSON and CSV without
changing production behavior or database records. Does not rerun OCR.
"""
import json
import re
from pathlib import Path

import pandas as pd

from db.normalize import normalize_text, normalize_unit
from db.matching import (
    extract_ocr_ingredients,
    parse_composition,
    canonical_ingredient,
)
from db.repository import MedicineRepository
from recognition.extraction import extract_identity

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "reports" / "phase_c1_benchmark_results" / "benchmark_results.json"
ANN = ROOT / "benchmark" / "datasets" / "real_medicines" / "annotations" / "annotations.json"
OUT = ROOT / "reports" / "phase_c2_diagnostics"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    bench = json.loads(BENCH.read_text(encoding="utf-8"))
    recs = bench["records"]
    ann_list = json.loads(ANN.read_text(encoding="utf-8"))
    ann_map = {a["image"]: a for a in ann_list}

    repo = MedicineRepository(db_path=str(ROOT / "medguard.db"))
    df = repo.to_legacy_dataframe()
    repo.close()
    rows = df.to_dict("records")

    parsed_rows = []
    for r in rows:
        active = r.get("active_ingredient") or ""
        if not str(active).strip():
            m = re.search(r"\(([^)]+)\)", str(r.get("drug_name", "")))
            if m:
                active = m.group(1)
        comp = parse_composition(active)
        parsed_rows.append({
            "row": r,
            "drug_name_norm": normalize_text(r.get("drug_name", "")),
            "comp": comp,
            "comp_names": {c["canonical"] for c in comp},
            "forms": set(re.findall(r"\b(tablet|capsule|syrup|suspension|cream|gel|ointment|drops|injection|solution|powder|sachet|effervescent|chewable)\b", normalize_text(r.get("drug_name", "")))),
        })

    diagnostics = []
    for r in recs:
        fname = r["image_filename"]
        if fname not in ann_map:
            continue
        a = ann_map[fname]
        expected_brand = a.get("expected_brand", "")
        expected_ings = [normalize_text(x) for x in (a.get("expected_ingredients") or [])]
        expected_ings_canonical = [canonical_ingredient(x) for x in (a.get("expected_ingredients") or [])]
        expected_strength = a.get("expected_strength", "")
        expected_form = normalize_text(a.get("expected_dosage_form", ""))
        market = a.get("market", "")

        ocr = r["ocr_results"].get("easyocr", {}) or {}
        ocr_text = ocr.get("text", "")
        regions = ocr.get("regions", []) or []
        confs = [reg.get("confidence", 0.0) for reg in regions]
        region_summary = {
            "region_count": len(regions),
            "avg_confidence": (sum(confs) / len(confs)) if confs else 0.0,
            "min_confidence": min(confs) if confs else 0.0,
            "max_confidence": max(confs) if confs else 0.0,
        }
        identity = extract_identity(ocr_text)
        id_dict = identity.to_dict()
        extraction = r["extraction_results"] or {}

        try:
            ocr_ings = extract_ocr_ingredients(ocr_text)
        except Exception:
            ocr_ings = []
        ocr_ing_names = [i.get("canonical", "") for i in ocr_ings]

        lm = r["local_matching"] or {}
        match = lm.get("match")
        candidates = lm.get("candidates", []) or []

        brand_norm = normalize_text(expected_brand)
        brand_rows = [pr for pr in parsed_rows if brand_norm and brand_norm in pr["drug_name_norm"]]
        correct_rows = []
        for pr in brand_rows:
            overlap = pr["comp_names"] & set(expected_ings_canonical)
            if overlap:
                correct_rows.append((pr, overlap))

        exists = bool(brand_rows)

        target_rows = [pr for pr, _ in correct_rows] if correct_rows else [pr for pr in brand_rows]
        if brand_rows and not correct_rows:
            # brand present but no ingredient overlap -> metadata/composition gap
            pass
        sufficient = []
        for pr in target_rows:
            rrow = pr["row"]
            ai = str(rrow.get("active_ingredient", "") or "").strip()
            has_ing = bool(ai)
            has_strength = bool(re.search(r"\d+\s*(?:mg|mcg|g|ml|iu|%|units?)", ai + " " + str(rrow.get("drug_name", "")), re.IGNORECASE))
            has_form = bool(pr["forms"]) or bool(str(rrow.get("dosage","") or "").strip())
            sufficient.append({
                "drug_name": rrow.get("drug_name"),
                "has_active_ingredient": has_ing,
                "has_strength": has_strength,
                "has_dosage_form": has_form,
                "sufficient": has_ing and has_strength and has_form,
            })

        root_causes = []
        ocr_norm = normalize_text(ocr_text)
        brand_in_ocr = bool(brand_norm) and brand_norm in ocr_norm
        if expected_brand and not brand_in_ocr:
            root_causes.append("OCR missed or misread brand text")
        if expected_brand and not extraction.get("brand"):
            root_causes.append("Brand extraction failure")
        if expected_ings and not extraction.get("ingredients"):
            root_causes.append("Ingredient extraction failure")
        if expected_strength and not extraction.get("strength"):
            root_causes.append("Strength extraction failure")
        if expected_form and not extraction.get("dosage_form"):
            root_causes.append("Dosage-form extraction failure")
        if market == "vi" and expected_ings and not extraction.get("ingredients"):
            root_causes.append("Vietnamese terminology or alias gap")
        if not exists:
            root_causes.append("Product absent from SQLite")
        if target_rows and not all(s["sufficient"] for s in sufficient):
            root_causes.append("Product exists but metadata is incomplete")
        if exists and not r.get("correct"):
            if match is not None:
                root_causes.append("Matching algorithm failure or candidate ranking failure")
            else:
                root_causes.append("Matching algorithm failure (no match despite product present)")
        fp = (match is not None and not r.get("correct"))
        if fp:
            root_causes.append("False positive (incorrect candidate selected)")

        top_cand = candidates[0] if candidates else None
        cand_summary = []
        for c in candidates[:5]:
            cand_summary.append({
                "drug_name": c.get("drug_name"),
                "confidence": c.get("confidence"),
                "match_type": c.get("match_type"),
                "reason": c.get("reason"),
            })

        fp_details = None
        if fp and match is not None:
            match_row = None
            for pr in parsed_rows:
                if pr["drug_name_norm"] == normalize_text(match.get("drug_name", "")):
                    match_row = pr
                    break
            shared_ings = []
            if match_row is not None:
                shared_ings = sorted(match_row["comp_names"] & set(ocr_ing_names))
            strength_conflict = False
            dosage_conflict = False
            if match_row is not None:
                match_forms = match_row["forms"]
                ocr_forms = set(re.findall(r"\b(tablet|capsule|syrup|suspension|cream|gel|ointment|drops|injection|solution|powder|sachet|effervescent|chewable)\b", ocr_norm))
                dosage_conflict = bool(match_forms and ocr_forms and match_forms != ocr_forms)
                for name in shared_ings:
                    ocr_item = next((i for i in ocr_ings if i.get("canonical") == name), None)
                    comp_item = next((c for c in match_row["comp"] if c["canonical"] == name), None)
                    if ocr_item and comp_item:
                        from db.matching import strengths_conflict
                        if strengths_conflict(comp_item, ocr_item):
                            strength_conflict = True
            fp_details = {
                "selected_candidate": match.get("drug_name"),
                "shares_brand_only": bool(expected_brand) and (normalize_text(expected_brand) not in normalize_text(match.get("drug_name", ""))),
                "ingredient_conflict": bool(shared_ings) and (set(shared_ings) != set(expected_ings_canonical)),
                "strength_conflict": strength_conflict,
                "dosage_form_conflict": dosage_conflict,
                "combination_to_single_risk": (len(expected_ings_canonical) > 1 and (match_row is not None and len(match_row["comp_names"]) < len(expected_ings_canonical))),
                "shared_ingredients_with_candidate": shared_ings,
            }

        diagnostics.append({
            "image": fname,
            "market": market,
            "expected_brand": expected_brand,
            "expected_ingredients": a.get("expected_ingredients", []),
            "expected_strength": expected_strength,
            "expected_dosage_form": a.get("expected_dosage_form", ""),
            "expected_product": a.get("expected_product", ""),
            "ocr_text": ocr_text,
            "ocr_region_summary": region_summary,
            "ocr_ingredients": ocr_ing_names,
            "extraction": extraction,
            "extraction_identity": id_dict,
            "local_match_type": lm.get("match_type"),
            "local_confidence": lm.get("confidence"),
            "local_reason": lm.get("reason"),
            "final_candidate": match.get("drug_name") if match else None,
            "correct_top1": bool(r.get("correct")),
            "top3_contains_correct": bool(lm.get("top3_contains_correct")),
            "candidates": cand_summary,
            "correct_product_exists_in_db": exists,
            "brand_rows_in_db": len(brand_rows),
            "correct_rows_with_ingredient_overlap": len(correct_rows),
            "db_metadata_sufficiency": sufficient,
            "root_causes": root_causes,
            "false_positive_details": fp_details,
        })

    ho = json.loads((ROOT / "benchmark" / "datasets" / "real_medicines" / "metadata" / "held_out_subset.json").read_text(encoding="utf-8"))
    ho_set = set(ho.get("held_out_images", []))
    for d in diagnostics:
        d["held_out"] = d["image"] in ho_set

    (OUT / "phase_c2_diagnostics.json").write_text(
        json.dumps(diagnostics, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
    )

    csv_rows = []
    for d in diagnostics:
        csv_rows.append({
            "image": d["image"],
            "market": d["market"],
            "held_out": d["held_out"],
            "expected_brand": d["expected_brand"],
            "expected_ingredients": ";".join(d["expected_ingredients"]),
            "expected_strength": d["expected_strength"],
            "expected_dosage_form": d["expected_dosage_form"],
            "ocr_region_count": d["ocr_region_summary"]["region_count"],
            "ocr_avg_confidence": round(d["ocr_region_summary"]["avg_confidence"], 3),
            "ocr_ingredients": ";".join(d["ocr_ingredients"]),
            "extracted_brand": d["extraction"].get("brand"),
            "extracted_ingredients": d["extraction"].get("ingredients"),
            "extracted_strength": d["extraction"].get("strength"),
            "extracted_dosage_form": d["extraction"].get("dosage_form"),
            "match_type": d["local_match_type"],
            "confidence": d["local_confidence"],
            "final_candidate": d["final_candidate"],
            "correct_top1": d["correct_top1"],
            "top3_contains_correct": d["top3_contains_correct"],
            "correct_product_exists_in_db": d["correct_product_exists_in_db"],
            "brand_rows_in_db": d["brand_rows_in_db"],
            "db_metadata_sufficient": all(s.get("sufficient") for s in d["db_metadata_sufficiency"]) if d["db_metadata_sufficiency"] else None,
            "root_causes": " | ".join(d["root_causes"]),
        })
    pd.DataFrame(csv_rows).to_csv(OUT / "phase_c2_diagnostics.csv", index=False)
    print(f"Wrote {len(diagnostics)} diagnostics to {OUT}")


if __name__ == "__main__":
    main()
