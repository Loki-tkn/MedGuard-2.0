"""Value normalization helpers shared by source adapters.

Original source text is kept in raw_payload. These helpers only build the
normalized fields stored next to it.
"""
import re

from db.normalize import normalize_text

PRODUCT_CATEGORIES = {
    "prescription_medicine",
    "otc_medicine",
    "dietary_supplement",
    "medical_device",
    "unknown",
}

_CATEGORY_RULES = [
    ("dietary_supplement", ("dietary supplement", "dietary_supplements", "supplement", "thuc pham chuc nang")),
    ("medical_device", ("medical device", "device")),
    ("otc_medicine", (
        "human otc drug", "otc", "over-the-counter", "over the counter",
        "non soggetti a prescrizione", "da banco", "khong ke don",
    )),
    ("prescription_medicine", (
        "human prescription drug", "prescription drug", "prescription",
        "soggetti a prescrizione", "thuoc ke don",
    )),
]


def as_text(value) -> str:
    """Join lists/tuples with a separator and collapse whitespace."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        parts = [str(v).strip() for v in value if v is not None and str(v).strip()]
        return "; ".join(parts)
    return re.sub(r"\s+", " ", str(value)).strip()


def classify_product_type(*values) -> str:
    """Map source product type text to one of the allowed product categories.

    Unknown values stay 'unknown'. Missing data is never treated as proof of
    counterfeiting or of a lower category.
    """
    text = normalize_text(" ".join(str(v) for v in values if v))
    if not text:
        return "unknown"
    if "dietary supplement" in text or "supplement" in text or "thuc pham chuc nang" in text:
        return "dietary_supplement"
    if "medical device" in text:
        return "medical_device"
    if "otc" in text or "over-the-counter" in text or "over the counter" in text:
        return "otc_medicine"
    if "non soggetti a prescrizione" in text or "da banco" in text:
        return "otc_medicine"
    if "prescription" in text or "soggetti a prescrizione" in text or "ke don" in text:
        return "prescription_medicine"
    return "unknown"


def clean_date(value):
    """Return YYYY-MM-DD from common official date formats, or None."""
    text = str(value or "").strip()
    if not text:
        return None
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        return match.group(0)
    match = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", text)
    if match:
        day, month, year = match.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}"
    match = re.match(r"^(\d{4})(\d{2})(\d{2})$", text)
    if match:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return None


def clean_iso_utc(value):
    """Return the date part for ISO datetimes with a timezone."""
    text = str(value or "").strip()
    if not text:
        return None
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    return match.group(1) if match else clean_date(text)


def strength_from_pure_text(value):
    """Parse '500 mg' into (500.0, 'mg', '500 mg'). Ratios return None.

    This only accepts a single value + unit. It never guesses a strength.
    """
    from db.normalize import normalize_unit

    text = re.sub(r"\s+", " ", str(value or "")).strip().strip(".")
    match = re.match(r"^(\d+(?:[.,]\d+)?)\s*([A-Za-zµ%]+)$", text)
    if not match:
        return None
    unit = normalize_unit(match.group(2))
    if not unit:
        return None
    try:
        number = float(match.group(1).replace(",", "."))
    except ValueError:
        return None
    return number, unit, text


def leading_strength(description):
    """Parse a leading strength from text like '500 MG COMPRESSE-10'.

    Ratios such as '120 mg/5 ml' return None so no wrong strength is stored.
    """
    from db.normalize import normalize_unit

    text = re.sub(r"\s+", " ", str(description or "")).strip()
    match = re.match(
        r"^(\d+(?:[.,]\d+)?)\s*(mg|mcg|µg|ug|g|ml|l|iu|units?|milligrams?|micrograms?|grams?)\b",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    rest = text[match.end():].lstrip()
    if rest.startswith("/") or rest.startswith("per "):
        return None
    unit = normalize_unit(match.group(2))
    if not unit:
        return None
    try:
        number = float(match.group(1).replace(",", "."))
    except ValueError:
        return None
    return number, unit, match.group(0).strip()
