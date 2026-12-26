"""Unified search helpers: source selection, query construction, local search.

Used by the app and tests to choose relevant sources by country/category and
to build small queries from OCR fields instead of sending a noisy paragraph.
"""
import re

from db.matching import (
    _GENERIC_PRODUCT_WORDS,
    _present_known_ingredients,
    extract_ocr_ingredients,
    find_ocr_match,
)
from db.normalize import normalize_text
from db.repository import MedicineRepository

SOURCE_BY_COUNTRY = {
    "US": ["OPENFDA", "DAILYMED", "RXNORM"],
    "VN": ["DAV", "RXNORM"],
    "EU": ["EMA", "RXNORM"],
    "IT": ["AIFA_IT", "EMA", "RXNORM"],
    "PL": ["RPL_PL", "EMA", "RXNORM"],
}
BROAD_SOURCES = ["OPENFDA", "DAILYMED", "DAV", "EMA", "AIFA_IT", "RXNORM"]


def select_sources(country_code=None, product_category=None):
    """Choose external sources for a market and product category.

    Dietary supplements and medical devices are not mixed with registered
    medicine identity matching, so only terminology is returned for them.
    """
    country = str(country_code or "").strip().upper()
    category = str(product_category or "").strip().lower()
    if category in ("dietary_supplement", "medical_device"):
        return ["RXNORM"]
    if country in SOURCE_BY_COUNTRY:
        return list(SOURCE_BY_COUNTRY[country])
    return list(BROAD_SOURCES)


def build_search_query(ocr_text, synonym_map=None):
    """Build a small structured query from OCR text.

    Returns ingredient names with strengths and a single brand-like candidate
    token. A long noisy OCR paragraph is never sent as one query.
    """
    ingredients = extract_ocr_ingredients(ocr_text, synonym_map)
    clean = normalize_text(ocr_text)
    brand_candidate = None
    for token in re.findall(r"[a-z]+", clean):
        if len(token) < 4:
            continue
        if token in _GENERIC_PRODUCT_WORDS:
            continue
        if token in {i["canonical"] for i in ingredients}:
            continue
        if _present_known_ingredients(token, synonym_map):
            continue
        brand_candidate = token
        break
    return {
        "ingredients": [
            {
                "canonical": item["canonical"],
                "strength_value": item["strength_value"],
                "strength_unit": item["strength_unit"],
                "strength_text": item["strength_text"],
            }
            for item in ingredients
        ],
        "brand_candidate": brand_candidate,
        "ocr_char_count": len(str(ocr_text or "")),
    }


def _product_source_info(conn, barcode, drug_name):
    row = None
    if barcode:
        row = conn.execute(
            "SELECT p.product_id, ds.source_code, p.country_code, p.product_category, "
            "p.verification_status FROM barcodes b "
            "JOIN products p ON p.product_id = b.product_id "
            "JOIN data_sources ds ON ds.source_id = p.origin_source_id "
            "WHERE b.code = ? ORDER BY b.is_primary DESC, b.barcode_id LIMIT 1",
            (str(barcode),),
        ).fetchone()
    if row is None and drug_name:
        row = conn.execute(
            "SELECT p.product_id, ds.source_code, p.country_code, p.product_category, "
            "p.verification_status FROM products p "
            "JOIN data_sources ds ON ds.source_id = p.origin_source_id "
            "WHERE p.normalized_name = ? ORDER BY p.product_id LIMIT 1",
            (normalize_text(drug_name),),
        ).fetchone()
    return dict(row) if row else None


def search_local_products(conn, ocr_text=None, barcode=None, country_code=None,
                          synonym_map=None):
    """Search local SQLite products and return a structured result.

    result["status"] is:
        'barcode_match'      exact barcode hit (100%)
        'product_match'      product name + composition match
        'ingredient_match'   ingredient identified, candidates only
        'uncertain'          several plausible candidates
        'not_verified'       no reliable result (NOT counterfeit)
    """
    result = {
        "status": "not_verified",
        "match": None,
        "confidence": 0,
        "reason": "Product could not be verified in the local database.",
        "source": None,
        "candidates": [],
        "query": build_search_query(ocr_text or "", synonym_map),
        "selected_sources": select_sources(country_code),
    }
    repo = MedicineRepository(conn=conn)
    rows = repo.to_legacy_dataframe().to_dict("records")
    if barcode:
        for row in rows:
            if str(row.get("barcode", "")) == str(barcode):
                info = _product_source_info(conn, barcode, row.get("drug_name"))
                result.update(
                    status="barcode_match", match=row, confidence=100,
                    reason=f"Exact barcode match: {barcode}",
                    source=(info or {}).get("source_code"),
                )
                return result
    if not str(ocr_text or "").strip():
        return result
    match_result = find_ocr_match(
        rows, ocr_text, fuzzy_threshold=65, synonym_map=synonym_map
    )
    result["candidates"] = match_result["candidates"]
    result["query"] = build_search_query(ocr_text, synonym_map)
    if match_result["match"] is not None:
        info = _product_source_info(
            conn, match_result["match"].get("barcode"), match_result["match"].get("drug_name")
        )
        result.update(
            status="product_match",
            match=match_result["match"],
            confidence=match_result["confidence"],
            reason=match_result["reason"],
            source=(info or {}).get("source_code"),
        )
        return result
    if match_result["match_type"] == "INGREDIENT_ONLY":
        result.update(
            status="ingredient_match",
            confidence=match_result["confidence"],
            reason=match_result["reason"],
        )
    elif match_result["candidates"]:
        result.update(
            status="uncertain",
            confidence=match_result["confidence"],
            reason=match_result["reason"],
        )
    else:
        result["reason"] = (
            "Product could not be verified in local sources. "
            "This does not prove the product is counterfeit."
        )
    return result


def search_external_products(*args, **kwargs):
    """Lazy re-export of the live external lookup helper."""
    from .external_lookup import search_external_sources

    return search_external_sources(*args, **kwargs)
