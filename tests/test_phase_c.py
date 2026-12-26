"""Phase C validation tests."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from benchmark.ground_truth import GroundTruth, validate_ground_truth, write_template


class PhaseCTests(unittest.TestCase):
    def test_validation_requires_expected_or_no_match(self):
        result = validate_ground_truth([GroundTruth(image="a.jpg")])
        self.assertFalse(result["valid"])
        self.assertTrue(any("expected field" in e for e in result["errors"]))

    def test_validation_accepts_no_match_annotation(self):
        result = validate_ground_truth([GroundTruth(image="a.jpg", expected_no_match=True)])
        self.assertTrue(result["valid"])

    def test_validation_invalid_market_and_barcode(self):
        result = validate_ground_truth([GroundTruth(image="a.jpg", expected_brand="X", market="foo", expected_barcode="123")])
        self.assertFalse(result["valid"])
        self.assertTrue(any("market" in e for e in result["errors"]))
        self.assertTrue(any("barcode" in e for e in result["errors"]))

    def test_validation_duplicate_and_missing_image(self):
        with tempfile.TemporaryDirectory() as d:
            result = validate_ground_truth(
                [GroundTruth(image="a.jpg", expected_brand="X"), GroundTruth(image="a.jpg", expected_brand="Y")],
                image_dir=d,
            )
            self.assertFalse(result["valid"])
            self.assertTrue(any("duplicate" in e for e in result["errors"]))
            self.assertTrue(any("not found" in e for e in result["errors"]))

    def test_template_roundtrip_json(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "template.json"
            write_template(path, "json")
            self.assertTrue(path.exists())
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(data, list)
            self.assertEqual(data[0]["image"], "example.jpg")


if __name__ == "__main__":
    unittest.main()