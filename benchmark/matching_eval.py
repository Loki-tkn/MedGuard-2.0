"""Evaluation helpers for the local matching engine."""

import re
from typing import Any, Dict, List, Optional

from db.normalize import normalize_text
from db.repository import MedicineRepository
from db.matching import find_ocr_match


def normalize_code(value) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def local_match(ocr_text: str, barcodes: List[Dict[str, Any]], df_rows: List[Dict[str, Any]],
               fuzzy_threshold: int = 65) -> Dict[str, Any]:
    """Mirror app.match_medicine without importing Streamlit app."""
    result = {
        "match": None,
        "match_type": None,
        "confidence": 0,
        "reason": "",
        "candidates": [],
    }
    if not df_rows:
        result["reason"] = "Database is empty."
        return result

    # Barcode exact match first.
    for b in barcodes or []:
        code_str = str(b.get("data", b.get("code", ""))).strip()
        if not code_str:
            continue
        code_digits = normalize_code(code_str)
        matched = None
        for row in df_rows:
            row_code = str(row.get("barcode", "")).strip()
            row_digits = normalize_code(row_code)
            if row_code == code_str or (len(code_digits) >= 8 and row_digits == code_digits):
                matched = dict(row)
                break
        if matched is not None:
            result["match"] = matched
            result["match_type"] = "BARCODE"
            result["confidence"] = 100
            result["reason"] = f"Exact Barcode Match ({code_str})"
            return result

    if not str(ocr_text or "").strip():
        result["reason"] = "No barcode match and OCR text empty."
        return result

    fm = find_ocr_match(df_rows, ocr_text, fuzzy_threshold=fuzzy_threshold)
    result["match"] = fm.get("match")
    result["match_type"] = fm.get("match_type")
    result["candidates"] = fm.get("candidates", [])
    result["reason"] = fm.get("reason", "")
    if result["match"] is not None:
        result["confidence"] = fm.get("confidence", 0)
    else:
        mt = result["match_type"]
        result["confidence"] = fm.get("confidence", 0) if mt in ("INGREDIENT_ONLY", "UNCERTAIN") else 0
    return result


def is_top1_correct(match_result: Dict[str, Any], ground_truth) -> bool:
    match = match_result.get("match")
    if not match:
        return False
    expected_product = normalize_text(getattr(ground_truth, "expected_product", ""))
    drug_name = normalize_text(match.get("drug_name", ""))
    if expected_product and expected_product in drug_name:
        return True
    expected_barcode = normalize_code(getattr(ground_truth, "expected_barcode", ""))
    if expected_barcode:
        if normalize_code(match.get("barcode")) == expected_barcode:
            return True
    expected_brand = normalize_text(getattr(ground_truth, "expected_brand", ""))
    if expected_brand and expected_brand in drug_name:
        return True
    expected_ings = [normalize_text(x) for x in getattr(ground_truth, "expected_ingredients", [])]
    active = normalize_text(match.get("active_ingredient", ""))
    if expected_ings and any(ing in active for ing in expected_ings):
        if not expected_brand or expected_brand in drug_name:
            return True
    return False


def top3_contains(candidates: List[Dict[str, Any]], ground_truth) -> bool:
    for cand in (candidates or [])[:3]:
        if is_candidate_correct(cand, ground_truth):
            return True
    return False


def is_candidate_correct(cand: Dict[str, Any], ground_truth) -> bool:
    expected_barcode = normalize_code(getattr(ground_truth, "expected_barcode", ""))
    if expected_barcode and normalize_code(cand.get("barcode")) == expected_barcode:
        return True
    expected_brand = normalize_text(getattr(ground_truth, "expected_brand", ""))
    drug_name = normalize_text(cand.get("drug_name", ""))
    if expected_brand and expected_brand in drug_name:
        return True
    expected_ings = [normalize_text(x) for x in getattr(ground_truth, "expected_ingredients", [])]
    # candidate has no active_ingredient necessarily; check drug_name only
    if expected_ings and expected_brand and expected_brand in drug_name:
        return True
    return False


def extraction_accuracy(identity: Dict[str, Any], ground_truth) -> Dict[str, bool]:
    """Compare structured extraction output to ground truth."""
    brand_candidates = [normalize_text(x) for x in identity.get("brand_candidates", [])]
    expected_brand = normalize_text(getattr(ground_truth, "expected_brand", ""))
    extracted_ingredients = [normalize_text(x.get("name", "")) for x in identity.get("active_ingredients", [])]
    expected_ingredients = [normalize_text(x) for x in getattr(ground_truth, "expected_ingredients", [])]
    extracted_strengths = [normalize_text(x) for x in identity.get("strengths", [])]
    expected_strength = normalize_text(getattr(ground_truth, "expected_strength", ""))
    extracted_forms = [normalize_text(x) for x in identity.get("dosage_forms", [])]
    expected_form = normalize_text(getattr(ground_truth, "expected_dosage_form", ""))
    extracted_manufacturer = normalize_text(identity.get("manufacturer", ""))
    expected_manufacturer = normalize_text(getattr(ground_truth, "expected_manufacturer", ""))
    return {
        "brand": bool(expected_brand) and expected_brand in brand_candidates,
        "ingredients": bool(expected_ingredients) and set(expected_ingredients).issubset(set(extracted_ingredients)),
        "strength": bool(expected_strength) and expected_strength in extracted_strengths,
        "dosage_form": bool(expected_form) and expected_form in extracted_forms,
        "manufacturer": bool(expected_manufacturer) and expected_manufacturer in extracted_manufacturer,
    }


def dosage_form_conflict_detected(match_result: Dict[str, Any]) -> bool:
    reason = str(match_result.get("reason", "")).lower()
    candidates = match_result.get("candidates", []) or []
    if "dosage form differs" in reason:
        return True
    for c in candidates:
        if str(c.get("match_type")) == "CONFLICT":
            r = str(c.get("reason", "")).lower()
            if "dosage form" in r:
                return True
    return False