"""Text, strength and barcode helpers for the MedGuard hybrid database.

All functions are pure and never change the original source text they return
alongside normalized values.
"""
import re
import unicodedata

# ---------------------------------------------------------------------------
# Text normalization
# ---------------------------------------------------------------------------

def normalize_text(value) -> str:
    """Lowercase, remove Vietnamese accents, collapse whitespace and trim.

    'Đ' is folded to 'd' before Unicode decomposition, because NFD does not
    split that letter. Example: "  Thần  Dược " -> "than duoc".
    """
    text = str(value or "")
    text = text.replace("\u0111", "d").replace("\u0110", "D")
    text = unicodedata.normalize("NFD", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = text.replace("\u00a0", " ").replace("\u2019", "'")
    return re.sub(r"\s+", " ", text).strip().lower()


def normalize_name(value) -> str:
    """Normalize a medicine, brand or ingredient name for comparison."""
    return normalize_text(value)


# ---------------------------------------------------------------------------
# Strength units
# ---------------------------------------------------------------------------

_UNIT_MAP = {
    "mg": "mg",
    "milligram": "mg",
    "milligrams": "mg",
    "mcg": "mcg",
    "ug": "mcg",
    "microgram": "mcg",
    "micrograms": "mcg",
    "g": "g",
    "gram": "g",
    "grams": "g",
    "ml": "ml",
    "milliliter": "ml",
    "milliliters": "ml",
    "millilitre": "ml",
    "millilitres": "ml",
    "l": "l",
    "liter": "l",
    "litre": "l",
    "iu": "iu",
    "unit": "unit",
    "units": "unit",
    "%": "%",
    "percent": "%",
    "mg/ml": "mg/ml",
    "mcg/ml": "mcg/ml",
}


def normalize_unit(unit):
    """Return a canonical unit (mg, mcg, g, ml, l, iu, unit, %, mg/ml ...).

    Returns None for an unknown or empty unit. The original text is kept in
    strength_text by the parser, so normalization never loses information.
    """
    if not unit:
        return None
    key = normalize_text(unit).replace("µ", "u").replace(" ", "").replace(".", "")
    return _UNIT_MAP.get(key)


# ---------------------------------------------------------------------------
# Active ingredient parsing (conservative)
# ---------------------------------------------------------------------------

# A trailing strength at the end of one ingredient part, for example
# "Paracetamol 500mg" or "Amoxicillin Trihydrate 500 mg". Text after the unit
# (such as "/5ml") makes the match fail on purpose, so ratios stay unparsed.
_STRENGTH_RE = re.compile(
    r"^(?P<name>.+?)\s+(?P<value>\d+(?:[.,]\d+)?)\s*"
    r"(?P<unit>mg|mcg|µg|ug|g|ml|l|iu|units?|milligrams?|micrograms?|grams?|milliliters?|millilitres?|%|percent)"
    r"\s*\.?\s*$",
    re.IGNORECASE,
)

_PART_SPLIT_RE = re.compile(r"\s*[;,\n]\s*|\s+\+\s+")

# Salt or hydrate words that can follow an ingredient name. Only a trailing
# word from this list is separated, so uncommon names are not split by guess.
_SALT_WORDS = {
    "trihydrate", "dihydrate", "monohydrate", "hydrate",
    "hydrochloride", "dihydrochloride", "hydrobromide",
    "sodium", "potassium", "calcium",
    "sulfate", "sulphate", "tartrate", "maleate", "fumarate", "citrate",
    "succinate", "besylate", "mesylate", "phosphate", "acetate",
}

# A name-only part is accepted only when it looks like a plain drug name.
_NAME_ONLY_RE = re.compile(r"^[A-Za-z][A-Za-z '\-]+$")

# Words that show a name-only part is label text, not an ingredient name.
_NOISE_NAME_WORDS = {
    "see", "package", "leaflet", "label", "refer", "not", "available",
    "none", "unknown", "other", "ingredient", "ingredients", "active",
    "information", "details", "ask", "pharmacist", "doctor", "each",
    "contains", "with", "and", "the", "for", "per", "tablet", "tablets",
    "capsule", "capsules", "sachet", "bottle", "box",
}


def parse_strength(text):
    """Parse one ingredient part with a trailing strength.

    Returns (base_name, strength_value, normalized_unit, strength_text, salt)
    or None when no reliable strength is found. strength_text keeps the exact
    strength substring from the source, for example "500mg".
    """
    part = re.sub(r"\s+", " ", str(text or "")).strip().strip(".")
    if not part:
        return None
    match = _STRENGTH_RE.match(part)
    if not match:
        return None
    raw_name = match.group("name").strip(" -:")
    unit = normalize_unit(match.group("unit"))
    if not raw_name or not unit or not re.search(r"[A-Za-z]", raw_name):
        return None
    try:
        value = float(match.group("value").replace(",", "."))
    except ValueError:
        return None
    strength_text = part[match.end("name"):].strip()

    salt = None
    base_name = raw_name
    words = raw_name.split()
    if len(words) >= 2 and words[-1].lower().strip(".") in _SALT_WORDS:
        salt = words[-1]
        base_name = " ".join(words[:-1])
    if not base_name:
        return None
    return base_name, value, unit, strength_text, salt


def parse_active_ingredients(text):
    """Parse an active-ingredient string into conservative ingredient rows.

    Returns (items, unparsed_parts). Each item is a dict with keys:
    ingredient_name, strength_value, strength_unit (normalized),
    strength_text (as written, or None), salt_or_form.
    Any part that cannot be read reliably is returned in unparsed_parts and
    is NOT converted into an ingredient row. Missing strengths stay None.
    """
    raw = str(text or "").strip()
    if not raw:
        return [], []
    items = []
    unparsed = []
    for raw_part in _PART_SPLIT_RE.split(raw):
        part = re.sub(r"\s+", " ", raw_part).strip()
        if not part:
            continue
        parsed = parse_strength(part)
        if parsed:
            base_name, value, unit, strength_text, salt = parsed
            items.append({
                "ingredient_name": base_name,
                "strength_value": value,
                "strength_unit": unit,
                "strength_text": strength_text,
                "salt_or_form": salt,
            })
            continue
        # No strength found. Accept a plain name only, with NULL strength.
        words = {w.lower() for w in re.findall(r"[A-Za-z]+", part)}
        if (
            len(part) <= 60
            and _NAME_ONLY_RE.match(part)
            and words
            and not (words & _NOISE_NAME_WORDS)
        ):
            items.append({
                "ingredient_name": part,
                "strength_value": None,
                "strength_unit": None,
                "strength_text": None,
                "salt_or_form": None,
            })
        else:
            unparsed.append(part)
    return items, unparsed


def strength_signature(items) -> str:
    """Build a canonical strength signature. Returns None if any strength is unknown."""
    if not items:
        return None
    parts = []
    for item in items:
        if item.get("strength_value") is None or not item.get("strength_unit"):
            return None
        parts.append(
            f"{normalize_name(item.get('ingredient_name'))}:"
            f"{item['strength_value']:g} {item['strength_unit']}"
        )
    return "|".join(sorted(parts))


def make_dedupe_key(product_name, dosage_form, signature):
    """Build a strict product identity key. Returns None when any part is missing.

    Two products with the same name but no dosage form or no known strength
    never share a key, so they are never merged by a similar name.
    """
    name_norm = normalize_name(product_name)
    form_norm = normalize_name(dosage_form)
    if not name_norm or not form_norm or not signature:
        return None
    return f"{name_norm}|{form_norm}|{signature}"


# ---------------------------------------------------------------------------
# Barcode checksum (read-only check, never changes the code)
# ---------------------------------------------------------------------------

def barcode_checksum_ok(code):
    """Return True/False for a GS1 EAN/UPC check digit, or None if not a digit code."""
    digits = str(code or "").strip()
    if not re.fullmatch(r"\d{8}|\d{12}|\d{13}|\d{14}", digits):
        return None
    body = [int(d) for d in digits[:-1]]
    check = int(digits[-1])
    total = 0
    # Weights from the rightmost body digit: 3, 1, 3, 1 ...
    for index, digit in enumerate(reversed(body)):
        total += digit * (3 if index % 2 == 0 else 1)
    expected = (10 - (total % 10)) % 10
    return expected == check
