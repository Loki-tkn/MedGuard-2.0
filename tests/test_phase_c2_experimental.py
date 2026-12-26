"""Tests for Phase C.2 experimental recognition helpers."""
import sys
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from recognition.experimental import (
    merged_synonyms,
    extract_identity_experimental,
    canonicalize_salt,
    is_weak_brand_match,
    EXPERIMENTAL_INGREDIENT_SYNONYMS,
)


class PhaseC2ExperimentalTests(unittest.TestCase):
    def test_merged_synonyms_includes_experimental(self):
        syn = merged_synonyms()
        self.assertIn("acetylcysteine", syn)
        self.assertEqual(syn["acetylcysteine"], "acetylcysteine")
        self.assertEqual(syn["cetirizine hydrochloride"], "cetirizine")
        self.assertEqual(syn["cetirizine dihydrochloride"], "cetirizine")

    def test_extract_identity_experimental_finds_acetylcysteine(self):
        text = "Acemuc Acetylcysteine 100 mg sachet"
        ident = extract_identity_experimental(text)
        names = [i["name"] for i in ident.active_ingredients]
        self.assertIn("acetylcysteine", names)

    def test_extract_identity_experimental_filters_generic_brands(self):
        text = "Kids Cold Cough Vicks NyQuil 200 mg"
        ident = extract_identity_experimental(text)
        lowered = [b.lower() for b in ident.brand_candidates]
        self.assertNotIn("kids", lowered)
        self.assertNotIn("cold", lowered)

    def test_canonicalize_salt_normalizes_hydrochloride(self):
        self.assertEqual(canonicalize_salt("cetirizine dihydrochloride"), "cetirizine hydrochloride")
        self.assertEqual(canonicalize_salt("cetirizine hydrochloride"), "cetirizine hydrochloride")
        self.assertEqual(canonicalize_salt("paracetamol"), "paracetamol")

    def test_is_weak_brand_match_detects_kids_only(self):
        self.assertTrue(is_weak_brand_match("Acemuc 100 mg", "Vicks NyQuil Kids COLD and COUGH plus FEVER"))
        self.assertFalse(is_weak_brand_match("Panadol Extra 500 mg", "Panadol Extra 500mg"))

    def test_experimental_does_not_change_production_synonyms(self):
        from db.matching import INGREDIENT_SYNONYMS
        self.assertNotIn("acetylcysteine", INGREDIENT_SYNONYMS)
        self.assertIsNot(INGREDIENT_SYNONYMS, EXPERIMENTAL_INGREDIENT_SYNONYMS)


if __name__ == "__main__":
    unittest.main()
