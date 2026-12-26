"""Ingredient identification and product identity matching for MedGuard.

Rules:
    * Barcode exact match is the only 100% identity result.
    * An ingredient match (for example Paracetamolo 500 mg) is never a
      confirmed product identity. It can only return candidates.
    * Product identity needs product-name evidence and a compatible
      ingredient composition. Strength conflicts block an identity match.
    * A missing result is "not verified", never "counterfeit".
"""
import re

from db.normalize import (
    normalize_text,
    normalize_unit,
    parse_active_ingredients,
)

try:
    from thefuzz import fuzz
except ImportError:
    try:
        from fuzzywuzzy import fuzz
    except ImportError:
        import difflib

        class _Fuzz:
            @staticmethod
            def ratio(a, b):
                return int(difflib.SequenceMatcher(None, a, b).ratio() * 100)

            @staticmethod
            def partial_ratio(a, b):
                a = str(a)
                b = str(b)
                if not a or not b:
                    return 0
                if len(a) > len(b):
                    a, b = b, a
                best = 0
                for i in range(max(1, len(b) - len(a) + 1)):
                    best = max(best, _Fuzz.ratio(a, b[i:i + len(a)]))
                return best

            @staticmethod
            def token_set_ratio(a, b):
                a_tokens = set(str(a).split())
                b_tokens = set(str(b).split())
                if not a_tokens or not b_tokens:
                    return 0
                matched = a_tokens & b_tokens
                if not matched:
                    return _Fuzz.ratio(a, b)
                return int(100 * len(matched) / max(len(a_tokens), len(b_tokens)))

        fuzz = _Fuzz()

# Ingredient synonyms seen in real packaging (English, Italian, Vietnamese,
# Polish names without accents). Canonical name is the key.
INGREDIENT_SYNONYMS = {
    "paracetamol": "paracetamol",
    "acetaminophen": "paracetamol",
    "paracetamolo": "paracetamol",
    "paracétamol": "paracetamol",
    "para": "paracetamol",
    "ibuprofen": "ibuprofen",
    "ibuprofene": "ibuprofen",
    "ibuprofeno": "ibuprofen",
    "aspirin": "aspirin",
    "acetylsalicylic acid": "aspirin",
    "acetylsalicylate": "aspirin",
    "acido acetilsalicilico": "aspirin",
    "asa": "aspirin",
    "amoxicillin": "amoxicillin",
    "amoxicilline": "amoxicillin",
    "amoxicillina": "amoxicillin",
    "ampicillin": "ampicillin",
    "penicillin": "penicillin",
    "cephalexin": "cephalexin",
    "azithromycin": "azithromycin",
    "clarithromycin": "clarithromycin",
    "erythromycin": "erythromycin",
    "ciprofloxacin": "ciprofloxacin",
    "metronidazole": "metronidazole",
    "doxycycline": "doxycycline",
    "tetracycline": "tetracycline",
    "omeprazole": "omeprazole",
    "omeprazolo": "omeprazole",
    "esomeprazole": "esomeprazole",
    "pantoprazole": "pantoprazole",
    "ranitidine": "ranitidine",
    "famotidine": "famotidine",
    "cetirizine": "cetirizine",
    "cetirizina": "cetirizine",
    "loratadine": "loratadine",
    "fexofenadine": "fexofenadine",
    "chlorpheniramine": "chlorpheniramine",
    "diphenhydramine": "diphenhydramine",
    "pseudoephedrine": "pseudoephedrine",
    "phenylephrine": "phenylephrine",
    "dextromethorphan": "dextromethorphan",
    "guaifenesin": "guaifenesin",
    "caffeine": "caffeine",
    "caffeina": "caffeine",
    "codeine": "codeine",
    "tramadol": "tramadol",
    "morphine": "morphine",
    "metformin": "metformin",
    "glibenclamide": "glibenclamide",
    "gliclazide": "gliclazide",
    "insulin": "insulin",
    "atorvastatin": "atorvastatin",
    "simvastatin": "simvastatin",
    "rosuvastatin": "rosuvastatin",
    "amlodipine": "amlodipine",
    "nifedipine": "nifedipine",
    "losartan": "losartan",
    "valsartan": "valsartan",
    "enalapril": "enalapril",
    "lisinopril": "lisinopril",
    "ramipril": "ramipril",
    "bisoprolol": "bisoprolol",
    "metoprolol": "metoprolol",
    "propranolol": "propranolol",
    "atenolol": "atenolol",
    "hydrochlorothiazide": "hydrochlorothiazide",
    "furosemide": "furosemide",
    "spironolactone": "spironolactone",
    "warfarin": "warfarin",
    "clopidogrel": "clopidogrel",
    "digoxin": "digoxin",
    "salbutamol": "salbutamol",
    "albuterol": "salbutamol",
    "budesonide": "budesonide",
    "prednisolone": "prednisolone",
    "prednisone": "prednisone",
    "dexamethasone": "dexamethasone",
    "diclofenac": "diclofenac",
    "naproxen": "naproxen",
    "naprossene": "naproxen",
    "piroxicam": "piroxicam",
    "meloxicam": "meloxicam",
    "allopurinol": "allopurinol",
    "colchicine": "colchicine",
    "levothyroxine": "levothyroxine",
    "thyroxine": "levothyroxine",
    "ascorbic acid": "ascorbic acid",
    "vitamin c": "ascorbic acid",
    "cholecalciferol": "cholecalciferol",
    "vitamin d": "cholecalciferol",
    "cyanocobalamin": "cyanocobalamin",
    "vitamin b12": "cyanocobalamin",
    "folic acid": "folic acid",
    "ferrous sulfate": "ferrous sulfate",
    "calcium carbonate": "calcium carbonate",
    "melatonin": "melatonin",
    "silymarin": "silymarin",
    "senna": "senna",
    "domperidone": "domperidone",
    "metoclopramide": "metoclopramide",
    "ondansetron": "ondansetron",
    "loperamide": "loperamide",
    "hyoscine": "hyoscine",
    "oseltamivir": "oseltamivir",
    "acyclovir": "acyclovir",
    "fluconazole": "fluconazole",
    "clotrimazole": "clotrimazole",
    "ketoconazole": "ketoconazole",
    "hydrocortisone": "hydrocortisone",
    "betamethasone": "betamethasone",
    "clobetasol": "clobetasol",
    "tretinoin": "tretinoin",
    "benzoyl peroxide": "benzoyl peroxide",
    "zinc oxide": "zinc oxide",
    "chlorhexidine": "chlorhexidine",
    "povidone iodine": "povidone iodine",
    "artemether": "artemether",
    "quinine": "quinine",
}

# Words that describe a form, strength or marketing suffix, not a brand.
_GENERIC_PRODUCT_WORDS = {
    "tablet", "tablets", "tab", "tabs", "capsule", "capsules", "cap", "caps",
    "extra", "plus", "max", "forte", "express", "relief", "allergy", "allergies",
    "cold", "flu", "cough", "night", "day", "fast", "strong", "regular", "adult",
    "adults", "child", "children", "childrens", "oral", "film", "coated",
    "solution", "syrup", "suspension", "cream", "gel", "ointment", "drops",
    "daily", "medicine", "medicines", "drug", "drugs", "pharma", "pharmaceutical",
    "mg", "mcg", "ml", "g", "iu", "percent", "viên", "vien", "nén", "nen",
    "hard", "soft", "effervescent", "sachet", "injection", "inhaler", "spray",
    "antibiotic", "antihistamine", "antacid", "ppi", "nsaid", "pain", "fever",
    "500", "250", "650", "400", "200", "100", "50", "20", "10", "5", "1000",
}

_UNIT_MASS = {"mcg": ("mass", 0.001), "mg": ("mass", 1.0), "g": ("mass", 1000.0)}
_UNIT_VOL = {"ml": ("vol", 1.0), "l": ("vol", 1000.0)}
_UNIT_OTHER = {"%": ("pct", 1.0), "iu": ("iu", 1.0), "unit": ("iu", 1.0)}

_OCR_STRENGTH_RE = re.compile(
    r"([a-z][a-z\- ]{1,60}?)\s+(\d+(?:[.,]\d+)?)\s*"
    r"(milligrams?|mg|mcg|micrograms?|g|grams?|ml|millilit(?:er|re)s?|l|lit(?:er|re)s?|iu|units?|%|percent)\b",
    re.IGNORECASE,
)


def canonical_ingredient(name, synonym_map=None):
    key = normalize_text(name)
    if not key:
        return ""
    if synonym_map and key in synonym_map:
        return synonym_map[key]
    if key in INGREDIENT_SYNONYMS:
        return INGREDIENT_SYNONYMS[key]
    return key


def _strength_pair(value, unit):
    """Return (family, base_value) for comparison, or None."""
    if value is None or not unit:
        return None
    normalized = normalize_unit(unit) or str(unit).lower()
    for table in (_UNIT_MASS, _UNIT_VOL, _UNIT_OTHER):
        if normalized in table:
            family, factor = table[normalized]
            return family, float(value) * factor
    return None


def strengths_conflict(a, b, tolerance=0.01):
    """True only when both strengths are known, comparable and different."""
    if not a or not b:
        return False
    pair_a = _strength_pair(a.get("strength_value"), a.get("strength_unit"))
    pair_b = _strength_pair(b.get("strength_value"), b.get("strength_unit"))
    if not pair_a or not pair_b:
        return False
    if pair_a[0] != pair_b[0]:
        return False
    return abs(pair_a[1] - pair_b[1]) > max(tolerance, abs(pair_a[1]) * 1e-6)


def parse_composition(active_ingredient_text, synonym_map=None):
    """Parse product active-ingredient text into canonical ingredients."""
    text = str(active_ingredient_text or "")
    items = []
    parsed, _unparsed = parse_active_ingredients(text)
    for item in parsed:
        canonical = canonical_ingredient(item["ingredient_name"], synonym_map)
        if not canonical:
            continue
        items.append({
            "canonical": canonical,
            "ingredient_name": item["ingredient_name"],
            "strength_value": item["strength_value"],
            "strength_unit": item["strength_unit"],
            "strength_text": item["strength_text"],
        })
    # Fallback: known ingredient names present in free text without strengths.
    # Example: DAV text 'Mỗi 5ml hỗn dịch chứa Paracetamol'.
    known = _present_known_ingredients(text, synonym_map)
    present = {i["canonical"] for i in items}
    for canonical in known:
        if canonical in present:
            continue
        present.add(canonical)
        items.append({
            "canonical": canonical,
            "ingredient_name": canonical,
            "strength_value": None,
            "strength_unit": None,
            "strength_text": None,
        })
    return items


def _present_known_ingredients(text, synonym_map=None):
    clean = normalize_text(text)
    if not clean:
        return []
    found = []
    combined = dict(INGREDIENT_SYNONYMS)
    if synonym_map:
        combined.update(synonym_map)
    for key in sorted(set(combined.values()) | set(combined.keys()), key=len, reverse=True):
        if re.search(rf"(?<![a-z]){re.escape(key)}(?![a-z])", clean):
            canonical = combined.get(key, key)
            if canonical not in found:
                found.append(canonical)
    return found


def extract_ocr_ingredients(ocr_text, synonym_map=None):
    """Find ingredient names and strengths in OCR text.

    Returns a list of dicts: canonical, found_text, strength_value,
    strength_unit, strength_text.
    """
    clean = normalize_text(ocr_text)
    if not clean:
        return []
    results = []
    by_name = {}

    def add(canonical, found_text, value=None, unit=None, strength_text=None):
        if not canonical:
            return
        existing = by_name.get(canonical)
        if existing:
            if existing["strength_value"] is None and value is not None and unit:
                existing.update(
                    strength_value=value, strength_unit=unit, strength_text=strength_text
                )
            return
        entry = {
            "canonical": canonical,
            "found_text": found_text,
            "strength_value": value,
            "strength_unit": unit,
            "strength_text": strength_text,
        }
        by_name[canonical] = entry
        results.append(entry)

    combined = dict(INGREDIENT_SYNONYMS)
    if synonym_map:
        combined.update(synonym_map)

    for match in _OCR_STRENGTH_RE.finditer(clean):
        words = re.findall(r"[a-z\-]+", match.group(1))
        if not words:
            continue
        canonical = None
        found_name = None
        # Check the last two words then the last word.
        for size in (2, 1):
            if len(words) < size:
                continue
            phrase = " ".join(words[-size:])
            if phrase in combined:
                canonical = combined[phrase]
                found_name = phrase
                break
        if not canonical:
            continue
        value = float(match.group(2).replace(",", "."))
        unit = normalize_unit(match.group(3))
        if not unit:
            continue
        rest = clean[match.end():].lstrip()
        ratio = rest.startswith("/") or bool(re.match(r"^(per|moi)\b", rest))
        if ratio:
            add(canonical, found_name)
        else:
            add(
                canonical, found_name, value, unit,
                f"{value:g} {unit}",
            )

    # Ingredient names without a strength, for example 'Paracetamolo'.
    for canonical in _present_known_ingredients(clean, synonym_map):
        if canonical not in by_name:
            add(canonical, canonical)
    return results


def _row_brand_tokens(med, ingredient_names):
    """Distinctive product-name tokens that are not ingredient/form words."""
    tokens = []
    for field in ("drug_name",):
        for tok in re.findall(r"[a-z]+", normalize_text(med.get(field, ""))):
            if len(tok) < 4:
                continue
            if tok in _GENERIC_PRODUCT_WORDS or tok in ingredient_names:
                continue
            if tok not in tokens:
                tokens.append(tok)
    return tokens


def _token_present(token, ocr_tokens, clean_ocr):
    if token in ocr_tokens:
        return True
    return any(
        abs(len(other) - len(token)) <= 2 and fuzz.ratio(token, other) >= 86
        for other in ocr_tokens
    )


def _format_candidates(candidates, max_items=5):
    parts = []
    for cand in candidates[:max_items]:
        parts.append(f"{cand['drug_name']} ({cand['confidence']}%)")
    return ", ".join(parts)


_DOSAGE_FORM_WORDS = {
    "tablet", "tablets", "tab", "capsule", "capsules", "cap", "syrup",
    "suspension", "cream", "gel", "ointment", "drops", "injection",
    "inhaler", "spray", "sachet", "solution", "powder", "effervescent",
}


def _dosage_forms_in_text(text):
    return {w for w in re.findall(r"[a-z]+", normalize_text(text)) if w in _DOSAGE_FORM_WORDS}


def find_ocr_match(rows, ocr_text, fuzzy_threshold=65, synonym_map=None):
    """Match OCR text against medicine rows without treating ingredient hits as identity.

    Returns a result dict with match, match_type, confidence, reason,
    candidates and ingredients.
    """
    ocr_ingredients = extract_ocr_ingredients(ocr_text, synonym_map)
    clean_ocr = normalize_text(ocr_text)
    ocr_tokens = set(re.findall(r"[a-z]+", clean_ocr))
    ocr_by_name = {i["canonical"]: i for i in ocr_ingredients}
    ocr_names = set(ocr_by_name)

    result = {
        "match": None,
        "match_type": None,
        "confidence": 0,
        "reason": "No product identity match found in the local database.",
        "candidates": [],
        "ingredients": ocr_ingredients,
    }
    if not clean_ocr.strip():
        return result

    candidates = []
    for row in rows:
        med = dict(row)
        # Derive an ingredient from the product name when the stored active
        # ingredient text is empty (for example DailyMed titles such as
        # "AC FAST (PARACETAMOL) CAPSULE").
        active_text = med.get("active_ingredient", "") or ""
        if not str(active_text).strip():
            match = re.search(r"\(([^)]+)\)", str(med.get("drug_name", "")))
            if match:
                active_text = match.group(1)
        composition = parse_composition(active_text, synonym_map)
        comp_by_name = {item["canonical"]: item for item in composition}
        comp_names = set(comp_by_name)

        brand_tokens = _row_brand_tokens(
            med,
            comp_names | set(_present_known_ingredients(
                med.get("drug_name", ""), synonym_map
            )),
        )
        name_tokens = set(re.findall(r"[a-z]+", normalize_text(med.get("drug_name", ""))))
        brand_in_name = [t for t in brand_tokens if t in name_tokens]
        name_present = bool(brand_in_name) and any(
            _token_present(tok, ocr_tokens, clean_ocr)
            or fuzz.token_set_ratio(tok, clean_ocr) >= 90
            for tok in brand_in_name
        )
        # A keyword that is not an ingredient name can also show the brand.
        keywords = med.get("keywords") or []
        known_ingredients = set(
            _present_known_ingredients(med.get("drug_name", ""), synonym_map)
        )
        if not name_present and isinstance(keywords, list):
            for kw in keywords:
                kw_tokens = [
                    t for t in re.findall(r"[a-z]+", normalize_text(kw))
                    if len(t) >= 4 and t not in _GENERIC_PRODUCT_WORDS
                    and t not in comp_names
                    and t not in known_ingredients
                ]
                if kw_tokens and all(t in ocr_tokens for t in kw_tokens):
                    name_present = True
                    break
        # Brand phrase present: handles brands whose words are otherwise
        # generic or too short (for example "AC FAST").
        if not name_present:
            prefix = str(med.get("drug_name", ""))
            if "(" in prefix:
                prefix = prefix.split("(", 1)[0]
            prefix_tokens = [
                t for t in re.findall(r"[a-z]+", normalize_text(prefix))
                if t not in {"mg", "mcg", "g", "ml", "l", "iu", "unit", "units",
                             "percent", "tablets", "tablet", "capsule", "capsules"}
            ]
            known_ingredients = set(
                _present_known_ingredients(med.get("drug_name", ""), synonym_map)
            )
            all_ingredients = bool(prefix_tokens) and all(
                (t in comp_names) or (t in known_ingredients) for t in prefix_tokens
            )
            if prefix_tokens and not all_ingredients:
                if len(prefix_tokens) >= 2 and all(t in ocr_tokens for t in prefix_tokens):
                    name_present = True
                elif (len(prefix_tokens) == 1 and len(prefix_tokens[0]) >= 4
                      and prefix_tokens[0] in ocr_tokens
                      and prefix_tokens[0] not in comp_names
                      and prefix_tokens[0] not in known_ingredients):
                    name_present = True

        # Dosage-form conflict between packaging OCR and the stored product.
        product_forms = _dosage_forms_in_text(med.get("drug_name", ""))
        ocr_forms = _dosage_forms_in_text(clean_ocr)
        dosage_conflict = bool(product_forms and ocr_forms and product_forms != ocr_forms)

        if not ocr_names and not name_present:
            continue

        shared = ocr_names & comp_names
        extra_in_ocr = ocr_names - comp_names if comp_names else set()
        missing = comp_names - ocr_names if comp_names else set()
        strength_conflict = False
        conflict_detail = ""
        for name in shared:
            product_item = comp_by_name[name]
            ocr_item = ocr_by_name[name]
            if strengths_conflict(product_item, ocr_item):
                strength_conflict = True
                conflict_detail = (
                    f"strength differs for {name}: OCR {ocr_item.get('strength_text') or '?'} "
                    f"vs product {product_item.get('strength_text') or '?'}"
                )
                break

        name_ratio = fuzz.token_set_ratio(normalize_text(med.get("drug_name", "")), clean_ocr)
        name_compact = normalize_text(med.get("drug_name", "")).replace(" ", "")
        ocr_compact = clean_ocr.replace(" ", "")
        cand = {
            "drug_name": med.get("drug_name", ""),
            "barcode": med.get("barcode", ""),
            "confidence": 0,
            "match_type": None,
            "reason": "",
            "verification_status": med.get("verification_status", "imported_unverified"),
            "name_ratio": name_ratio,
            "compact_match": bool(name_compact) and name_compact == ocr_compact,
        }

        if name_present and not extra_in_ocr and not strength_conflict and not dosage_conflict:
            if ocr_names and comp_names:
                if not missing:
                    confidence = 95
                    detail = "product name and full composition agree"
                elif shared:
                    confidence = 85
                    detail = "product name agrees; not seen in OCR: " + ", ".join(sorted(missing))
                else:
                    confidence = 75
                    detail = "product name agrees; composition could not be checked"
            elif ocr_names and not comp_names:
                confidence = 85
                detail = "product name agrees; product composition is missing in the database"
            else:
                confidence = min(90, max(80, 80 + int(name_ratio / 10)))
                detail = "product name match without ingredient text"
            cand.update(
                confidence=confidence,
                match_type="PRODUCT_MATCH",
                reason=detail,
            )
            if confidence >= max(60, fuzzy_threshold):
                candidates.append(cand)
        elif name_present and dosage_conflict and not extra_in_ocr and not strength_conflict:
            confidence = 70
            detail = (
                "product name agrees but dosage form differs: OCR "
                + ", ".join(sorted(ocr_forms))
                + " vs product " + ", ".join(sorted(product_forms))
            )
            cand.update(
                confidence=confidence,
                match_type="CONFLICT",
                reason=detail,
            )
            candidates.append(cand)
        elif shared and not strength_conflict:
            # Ingredient evidence only. Never a confirmed product identity.
            if missing:
                confidence = 50
                detail = (
                    "ingredient match only; product also contains: "
                    + ", ".join(sorted(missing))
                )
            else:
                confidence = 55
                detail = "ingredient match only; product identity is not confirmed"
            cand.update(
                confidence=confidence,
                match_type="INGREDIENT_ONLY",
                reason=detail,
            )
            candidates.append(cand)
        elif name_present and (extra_in_ocr or strength_conflict or dosage_conflict):
            detail = conflict_detail or (
                "OCR shows ingredients not in this product: "
                + ", ".join(sorted(extra_in_ocr))
            )
            cand.update(
                confidence=35,
                match_type="CONFLICT",
                reason="product name seen but composition differs: " + detail,
            )
            candidates.append(cand)
        elif shared and strength_conflict:
            cand.update(
                confidence=25,
                match_type="CONFLICT",
                reason="ingredient strength differs: " + conflict_detail,
            )
            candidates.append(cand)

    # Deduplicate candidates by normalized drug name, keeping the first
    # occurrence (row order). This prevents the same product appearing twice
    # under different casing and keeps the ambiguity check meaningful.
    seen_names = set()
    deduped = []
    for c in candidates:
        key = normalize_text(c.get("drug_name", ""))
        if key in seen_names:
            continue
        seen_names.add(key)
        deduped.append(c)
    candidates = deduped
    candidates.sort(
        key=lambda c: (
            1 if c.get("compact_match") else 0,
            c.get("confidence", 0),
            c.get("name_ratio", 0),
        ),
        reverse=True,
    )
    result["candidates"] = candidates

    confirmed = [
        c for c in candidates
        if c["match_type"] == "PRODUCT_MATCH" and c["confidence"] >= max(60, fuzzy_threshold)
    ]
    if confirmed:
        if len(confirmed) == 1:
            best = confirmed[0]
            result["match_type"] = "PRODUCT_MATCH"
            result["confidence"] = best["confidence"]
            reason = f"Product identity match: {best['reason']}."
            result["reason"] = reason
        else:
            top, second = confirmed[0], confirmed[1]
            clear_by_confidence = (
                top["confidence"] - second["confidence"] >= 8
                and top["confidence"] >= 85
            )
            clear_by_name = (
                top["confidence"] >= 85
                and bool(top.get("compact_match"))
                and not bool(second.get("compact_match"))
                and len(clean_ocr.split()) >= 2
            )
            if clear_by_confidence or clear_by_name:
                best = top
                result["match_type"] = "PRODUCT_MATCH"
                result["confidence"] = best["confidence"]
                result["reason"] = (
                    f"Best product identity match: {best['reason']}. Other candidates: "
                    + _format_candidates(confirmed[1:])
                )
            else:
                result["match_type"] = "UNCERTAIN"
                result["confidence"] = top["confidence"]
                result["reason"] = (
                    "Uncertain match. Several products are plausible: "
                    + _format_candidates(confirmed)
                    + ". Check the package details."
                )
                return result
        for row in rows:
            if row.get("drug_name") == best["drug_name"] and str(row.get("barcode", "")) == str(best["barcode"]):
                result["match"] = dict(row)
                break
        return result

    if candidates and candidates[0]["confidence"] > 0:
        best = candidates[0]
        result["confidence"] = min(best["confidence"], 55)
        if best["match_type"] == "INGREDIENT_ONLY":
            ing_text = ", ".join(
                f"{i['canonical']} {i.get('strength_text') or ''}".strip()
                for i in ocr_ingredients
            )
            result["match_type"] = "INGREDIENT_ONLY"
            result["reason"] = (
                f"Ingredient identified: {ing_text}. Ingredient match only, not product identity. "
                f"Candidate products: {_format_candidates(candidates)}. Check the brand name."
            )
        elif best["match_type"] == "CONFLICT":
            result["match_type"] = "UNCERTAIN"
            result["reason"] = (
                "Product cannot be confirmed: "
                + best["reason"]
                + f". Candidates: {_format_candidates(candidates)}."
            )
        else:
            result["match_type"] = "UNCERTAIN"
            result["reason"] = (
                "Uncertain match. Candidates: " + _format_candidates(candidates) + "."
            )
    return result
