"""Structured medicine identity extraction from OCR text."""

import re
from dataclasses import dataclass, asdict, field
from typing import Any, Dict, List

from db.matching import extract_ocr_ingredients, INGREDIENT_SYNONYMS
from db.normalize import normalize_text


_DOSAGE_FORMS = {
    "tablet": "tablet", "tablets": "tablet", "tab": "tablet",
    "capsule": "capsule", "capsules": "capsule", "cap": "capsule",
    "syrup": "syrup", "suspension": "suspension", "cream": "cream",
    "gel": "gel", "ointment": "ointment", "drops": "drops",
    "injection": "injection", "inhaler": "inhaler", "spray": "spray",
    "sachet": "sachet", "solution": "solution", "powder": "powder",
    "viên": "tablet", "vien": "tablet", "nen": "tablet",
    "hard capsule": "capsule", "soft capsule": "capsule",
}

_UNITS = r"(?:mg|mcg|g|ml|l|iu|units?|%|percent)"
_STRENGTH_RE = re.compile(rf"(\d+(?:[.,]\d+)?)\s*({_UNITS})", re.IGNORECASE)
_REG_RE = re.compile(r"\b(VD|VS|GC|VN)[-\s]?(\d{4,6})[-\s]?(\d{2})\b", re.IGNORECASE)
_QTY_RE = re.compile(r"\b(\d+)\s*(tablets?|capsules?|viên|vien|vỉ|vi|chai|tuýp|tuy|gói|goi|hop|hộp|boxes?|strips?)\b", re.IGNORECASE)
_MFG_RE = re.compile(
    r"(?:manufactured by|mfg\.?|producer|sản xuất|nha san xuat|nsx|đơn vị sản xuất)\s*[:\-]?\s*([A-Za-z0-9 ,.&\-]{3,80})",
    re.IGNORECASE,
)


@dataclass
class MedicineIdentity:
    brand_candidates: List[str] = field(default_factory=list)
    active_ingredients: List[Dict[str, Any]] = field(default_factory=list)
    strengths: List[str] = field(default_factory=list)
    dosage_forms: List[str] = field(default_factory=list)
    manufacturer: str = ""
    package_quantity: str = ""
    registration_numbers: List[str] = field(default_factory=list)
    evidence: Dict[str, List[str]] = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


def _clean_token(tok: str) -> str:
    return re.sub(r"[^A-Za-z0-9\-]", "", tok).strip()


def extract_identity(ocr_text: str) -> MedicineIdentity:
    identity = MedicineIdentity()
    text = str(ocr_text or "")
    norm = normalize_text(text)
    if not norm.strip():
        return identity

    # Active ingredients and strengths from the shared matcher logic.
    try:
        ings = extract_ocr_ingredients(text)
    except Exception:
        ings = []
    for item in ings:
        identity.active_ingredients.append({
            "name": item.get("canonical", ""),
            "found_text": item.get("found_text", ""),
            "strength_value": item.get("strength_value"),
            "strength_unit": item.get("strength_unit"),
            "strength_text": item.get("strength_text"),
        })
    identity.strengths = sorted({s for s in (i.get("strength_text") for i in identity.active_ingredients) if s})

    # Dosage forms.
    words = set(re.findall(r"[a-zà-ỹ]+", norm))
    for word in words:
        if word in _DOSAGE_FORMS:
            form = _DOSAGE_FORMS[word]
            if form not in identity.dosage_forms:
                identity.dosage_forms.append(form)

    # Registration numbers.
    for m in _REG_RE.finditer(text):
        code = f"{m.group(1).upper()}-{m.group(2)}-{m.group(3)}"
        if code not in identity.registration_numbers:
            identity.registration_numbers.append(code)

    # Package quantity.
    m = _QTY_RE.search(text)
    if m:
        identity.package_quantity = m.group(0).strip()

    # Manufacturer.
    m = _MFG_RE.search(text)
    if m:
        identity.manufacturer = m.group(1).strip(" ,.-")

    # Brand candidates: capitalized words not in ingredient/form sets.
    known_ings = {normalize_text(i.get("name", "")) for i in identity.active_ingredients}
    form_words = set(_DOSAGE_FORMS.keys())
    for tok in re.findall(r"\b[A-Z][A-Za-z0-9\-]{2,}\b", text):
        low = tok.lower()
        if low in known_ings or low in form_words or low in INGREDIENT_SYNONYMS:
            continue
        if tok not in identity.brand_candidates:
            identity.brand_candidates.append(tok)

    # Fallback brand candidates from normalized text tokens if no capitals survived OCR.
    if not identity.brand_candidates:
        for tok in norm.split():
            if len(tok) >= 4 and tok not in known_ings and tok not in form_words and tok not in INGREDIENT_SYNONYMS:
                if tok not in identity.brand_candidates:
                    identity.brand_candidates.append(tok)

    identity.evidence = {
        "ingredients": [i.get("found_text", "") for i in identity.active_ingredients],
        "strengths": identity.strengths,
        "dosage_forms": identity.dosage_forms,
        "registration_numbers": identity.registration_numbers,
    }
    return identity