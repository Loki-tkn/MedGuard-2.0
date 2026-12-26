"""Recognition pipeline that integrates with existing SQLite matching."""

from typing import Any, Dict, List

from db.matching import find_ocr_match, extract_ocr_ingredients, parse_composition
from db.normalize import normalize_text

from .barcode import detect_barcodes, normalize_barcode
from .extraction import extract_identity
from .ocr import EasyOCREngine, PaddleOCREngine


def _enrich_candidates(candidates, ocr_text, df_rows):
    ocr_ings = extract_ocr_ingredients(ocr_text)
    ocr_names = {i["canonical"] for i in ocr_ings}
    ocr_forms = set()
    # dosage forms from OCR text
    for word in ocr_text.lower().split():
        pass
    enriched = []
    for cand in candidates or []:
        row = None
        for r in df_rows:
            if str(r.get("drug_name")) == str(cand.get("drug_name")) and str(r.get("barcode")) == str(cand.get("barcode")):
                row = r
                break
        active_text = row.get("active_ingredient", "") if row else ""
        if row and not str(active_text).strip():
            match = __import__("re").search(r"\(([^)]+)\)", str(row.get("drug_name", "")))
            if match:
                active_text = match.group(1)
        composition = parse_composition(active_text) if active_text else []
        comp_names = {c["canonical"] for c in composition}
        shared = sorted(ocr_names & comp_names)
        missing = sorted(comp_names - ocr_names)
        extra = sorted(ocr_names - comp_names)
        conflicts = []
        # strength conflicts
        strength_conflict = False
        for name in shared:
            ocr_item = next((i for i in ocr_ings if i["canonical"] == name), None)
            comp_item = next((i for i in composition if i["canonical"] == name), None)
            if ocr_item and comp_item:
                from db.matching import strengths_conflict
                if strengths_conflict(comp_item, ocr_item):
                    strength_conflict = True
                    conflicts.append(f"strength differs for {name}")
        # dosage form conflict
        import re
        product_forms = set(re.findall(r"\b(tablet|capsule|syrup|suspension|cream|gel|ointment|drops|injection|solution|powder|sachet)\b", str(row.get("drug_name", "")).lower())) if row else set()
        ocr_text_forms = set(re.findall(r"\b(tablet|capsule|syrup|suspension|cream|gel|ointment|drops|injection|solution|powder|sachet)\b", str(ocr_text).lower()))
        dosage_conflict = bool(product_forms and ocr_text_forms and product_forms != ocr_text_forms)
        if dosage_conflict:
            conflicts.append("dosage form differs")
        cand = dict(cand)
        cand["evidence"] = {
            "shared_ingredients": shared,
            "missing_ingredients": missing,
            "extra_ingredients": extra,
            "strength_conflict": strength_conflict,
            "dosage_form_conflict": dosage_conflict,
            "brand_in_ocr": bool(cand.get("drug_name")),
        }
        cand["conflicts"] = conflicts
        enriched.append(cand)
    return enriched


def recognize_medicine(image, db_rows, ocr_engine="easyocr", barcode_engines=None, fuzzy_threshold=65,
                      conn=None, country_code=None, external_lookup=False):
    """Run recognition and return structured output without changing production behavior."""
    if barcode_engines is None:
        barcode_engines = ["opencv", "pyzbar", "zxing"]

    barcode_detections = detect_barcodes(image, engines=barcode_engines)
    # Normalize detections already normalized in detect_barcodes? ensure
    normalized_detections = []
    for d in barcode_detections:
        if hasattr(d, "to_dict"):
            normalized_detections.append(d.to_dict())
        else:
            normalized_detections.append(dict(d))

    if ocr_engine == "paddleocr":
        engine = PaddleOCREngine()
    else:
        engine = EasyOCREngine()
    ocr_result = engine.run(image)
    ocr_text = ocr_result.text

    identity = extract_identity(ocr_text)

    # Convert barcode detections to list of {data, type} for matching.
    match_barcodes = [
        {"data": d["original_value"], "type": d["symbology"]}
        for d in normalized_detections
        if not ("".join(ch for ch in str(d.get("original_value", "")) if ch.isdigit()) or "").strip("0") == ""
        and "".join(ch for ch in str(d.get("original_value", "")) if ch.isdigit())
    ]

    # Use existing matching.
    from db.matching import find_ocr_match
    if match_barcodes:
        # Barcode exact match first, mirror app.match_medicine.
        matched = None
        match_type = None
        confidence = 0
        reason = ""
        for b in match_barcodes:
            code = b["data"]
            for row in db_rows:
                row_code = str(row.get("barcode", "")).strip()
                digits = "".join(ch for ch in code if ch.isdigit())
                row_digits = "".join(ch for ch in row_code if ch.isdigit())
                if row_code == code or (len(digits) >= 8 and row_digits == digits):
                    matched = dict(row)
                    match_type = "BARCODE"
                    confidence = 100
                    reason = f"Exact Barcode Match ({code})"
                    break
            if matched:
                break
        if matched is None:
            fm = find_ocr_match(db_rows, ocr_text, fuzzy_threshold=fuzzy_threshold)
            matched = fm.get("match")
            match_type = fm.get("match_type")
            confidence = fm.get("confidence", 0) if matched is not None else (fm.get("confidence", 0) if match_type in ("INGREDIENT_ONLY", "UNCERTAIN") else 0)
            reason = fm.get("reason", "")
            candidates = fm.get("candidates", [])
        else:
            candidates = []
    else:
        fm = find_ocr_match(db_rows, ocr_text, fuzzy_threshold=fuzzy_threshold)
        matched = fm.get("match")
        match_type = fm.get("match_type")
        confidence = fm.get("confidence", 0) if matched is not None else (fm.get("confidence", 0) if match_type in ("INGREDIENT_ONLY", "UNCERTAIN") else 0)
        reason = fm.get("reason", "")
        candidates = fm.get("candidates", [])

    if match_barcodes and matched is not None and match_type == "BARCODE":
        candidates = []

    # If barcode unknown, candidates from OCR may still be useful; keep them.
    if match_barcodes and matched is None:
        fm = find_ocr_match(db_rows, ocr_text, fuzzy_threshold=fuzzy_threshold)
        candidates = fm.get("candidates", [])
        if not reason:
            reason = fm.get("reason", "")

    candidates = _enrich_candidates(candidates, ocr_text, db_rows)

    # Distinguish decoded unknown barcode.
    unknown_barcode = False
    if normalized_detections and matched is None and match_type != "BARCODE":
        unknown_barcode = True

    external_result = None
    if external_lookup:
        try:
            from ingestion.external_lookup import search_external_sources
            external_result = search_external_sources(
                conn=conn, ocr_text=ocr_text, country_code=country_code,
                persist=bool(conn), max_results=5, concurrent=False,
            )
        except Exception:
            external_result = {"status": "failed", "candidates": [], "sources": {}, "cached_count": 0, "query_terms": []}

    return {
        "barcode_detections": normalized_detections,
        "unknown_barcode_decoded": unknown_barcode,
        "ocr": ocr_result.to_dict(),
        "identity": identity.to_dict(),
        "local_matching": {
            "match": matched,
            "match_type": match_type,
            "confidence": confidence,
            "reason": reason if reason else ("No product identity match found in the local database." if matched is None else reason),
            "candidates": candidates,
        },
        "external": external_result,
        "notes": [
            "OCR text is not proof of product identity.",
            "An absent database result is not proof of counterfeit status.",
        ],
    }