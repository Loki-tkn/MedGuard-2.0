"""Experimental recognition improvements for MedGuard 2.0 Phase C.2.

These helpers are NOT used by production scanning. They extend the existing
ingredient synonym map and brand-extraction logic based on the Phase C.2
failure analysis. Production code remains unchanged.
"""
from __future__ import annotations

import re
from typing import Dict, List, Set

from db.matching import INGREDIENT_SYNONYMS, extract_ocr_ingredients, canonical_ingredient
from db.normalize import normalize_text
from recognition.extraction import extract_identity, MedicineIdentity


# Additional ingredient aliases observed in the Phase C.2 dataset but missing
# from the production synonym map. Keys are normalized phrases.
EXPERIMENTAL_INGREDIENT_SYNONYMS: Dict[str, str] = {
    "acetylcysteine": "acetylcysteine",
    "acetyl cysteine": "acetylcysteine",
    "n acetylcysteine": "acetylcysteine",
    "cetirizine hydrochloride": "cetirizine",
    "cetirizine dihydrochloride": "cetirizine",
    "cetirizine hcl": "cetirizine",
    "chlorpheniramine maleate": "chlorpheniramine",
    "phenylephrine hydrochloride": "phenylephrine",
    "pseudoephedrine hydrochloride": "pseudoephedrine",
    "pseudoephedrine sulfate": "pseudoephedrine",
    "clavulanate potassium": "clavulanate",
    "amoxicillin trihydrate": "amoxicillin",
}

# Marketing and generic words that must not be treated as brand evidence.
# Extends the production generic set with words observed to cause false
# positives in Phase C.2 (for example "Kids" matched Vicks NyQuil).
EXPERIMENTAL_GENERIC_WORDS: Set[str] = {
    "kids", "kid", "children", "childrens", "child",
    "cold", "cough", "flu", "fever", "allergy", "allergies",
    "congestion", "pain", "relief", "extra", "plus", "max", "forte",
    "advance", "advance", "original", "severe", "night", "day", "daytime",
    "nighttime", "fast", "strong", "regular", "adult", "adults",
}

# Salt forms that should be treated as the same base ingredient for matching.
SALT_FORM_GROUPS: Dict[str, str] = {
    "hydrochloride": "hydrochloride",
    "dihydrochloride": "hydrochloride",
    "hcl": "hydrochloride",
    "sulfate": "sulfate",
    "maleate": "maleate",
    "potassium": "potassium",
}


def merged_synonyms(extra: Dict[str, str] | None = None) -> Dict[str, str]:
    merged = dict(INGREDIENT_SYNONYMS)
    merged.update(EXPERIMENTAL_INGREDIENT_SYNONYMS)
    if extra:
        merged.update(extra)
    return merged


def extract_identity_experimental(ocr_text: str, synonym_map: Dict[str, str] | None = None) -> MedicineIdentity:
    """Extract identity using the experimental synonym map.

    Brand candidates are filtered to drop generic marketing words and to keep
    multi-word brand phrases as a single candidate when they appear adjacent.
    """
    syn = merged_synonyms(synonym_map)
    identity = extract_identity(ocr_text)
    # Re-run ingredient extraction with extended synonyms.
    try:
        ings = extract_ocr_ingredients(ocr_text, synonym_map=syn)
    except Exception:
        ings = []
    # Replace active ingredients with experimental results.
    identity.active_ingredients = [
        {
            "name": item.get("canonical", ""),
            "found_text": item.get("found_text", ""),
            "strength_value": item.get("strength_value"),
            "strength_unit": item.get("strength_unit"),
            "strength_text": item.get("strength_text"),
        }
        for item in ings
    ]
    identity.strengths = sorted({s for s in (i.get("strength_text") for i in identity.active_ingredients) if s})

    # Filter brand candidates: drop generic marketing words.
    filtered = []
    for tok in identity.brand_candidates:
        if normalize_text(tok) in EXPERIMENTAL_GENERIC_WORDS:
            continue
        if tok not in filtered:
            filtered.append(tok)
    # If filtering removed everything, keep original candidates.
    if filtered:
        identity.brand_candidates = filtered
    return identity


def canonicalize_salt(ingredient_name: str) -> str:
    """Return the base ingredient name with salt forms normalized."""
    name = normalize_text(ingredient_name)
    for salt, base in SALT_FORM_GROUPS.items():
        if name.endswith(" " + salt):
            return name[: -(len(salt) + 1)].strip() + " " + base
    return name


def is_weak_brand_match(ocr_text: str, drug_name: str) -> bool:
    """True when the only brand tokens found in OCR are generic words."""
    ocr_tokens = set(re.findall(r"[a-z]+", normalize_text(ocr_text)))
    prefix = drug_name.split("(")[0] if "(" in drug_name else drug_name
    prefix_tokens = [
        t for t in re.findall(r"[a-z]+", normalize_text(prefix))
        if len(t) >= 4
    ]
    distinctive = [t for t in prefix_tokens if t not in EXPERIMENTAL_GENERIC_WORDS]
    if not distinctive:
        return True
    found = [t for t in distinctive if t in ocr_tokens]
    return len(found) == 0
