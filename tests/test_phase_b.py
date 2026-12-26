"""Phase B recognition tests."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from PIL import Image, ImageDraw, ImageFont

from recognition.barcode import detect_barcodes, engine_available, normalize_barcode
from recognition.extraction import extract_identity
from recognition.ocr import EasyOCREngine, PaddleOCREngine, OCRRunResult
from recognition.pipeline import recognize_medicine
from db.connection import connect
from db.repository import MedicineRepository


class PhaseBTests(unittest.TestCase):
    def _tmp_image(self, text="Paracetamol 500 mg", size=(320, 120), rotate=0):
        img = Image.new("RGB", size, "white")
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("arial.ttf", 24)
        except Exception:
            font = None
        draw.text((20, 40), text, fill="black", font=font)
        if rotate:
            img = img.rotate(rotate, expand=True, fillcolor="white")
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        img.save(path)
        return path

    def test_barcode_normalization_formats(self):
        ean13 = normalize_barcode("7501385490217", "EAN13")
        self.assertEqual(ean13["format"], "EAN-13")
        self.assertEqual(len(ean13["normalized_value"]), 13)

        upc_a = normalize_barcode("012345678905", "UPC-A")
        self.assertEqual(upc_a["format"], "UPC-A")
        self.assertEqual(upc_a["normalized_value"], "0012345678905")

        upc_e = normalize_barcode("04210005", "UPC-E")
        self.assertEqual(upc_e["format"], "UPC-E")
        self.assertEqual(len(upc_e["normalized_value"]), 12)

        ean8 = normalize_barcode("12345670", "EAN-8")
        self.assertEqual(ean8["format"], "EAN-8")
        self.assertEqual(ean8["normalized_value"], "12345670")

    def test_unknown_barcode_engine_unavailable(self):
        self.assertFalse(engine_available("zxing"))
        self.assertEqual(detect_barcodes(Image.new("RGB", (10, 10), "white"), engines=["zxing"]), [])

    def test_multiple_active_ingredients(self):
        identity = extract_identity("Paracetamol 500 mg and Caffeine 65 mg tablet")
        names = [i["name"] for i in identity.active_ingredients]
        self.assertIn("paracetamol", names)
        self.assertIn("caffeine", names)
        self.assertGreaterEqual(len(identity.active_ingredients), 2)

    def test_strength_extraction(self):
        identity = extract_identity("Paracetamol 500 mg and Caffeine 65 mg")
        self.assertIn("500 mg", identity.strengths)
        self.assertIn("65 mg", identity.strengths)

    def test_vietnamese_and_english_registration(self):
        text = "Thuoc ABC\nSĐK: VD-12345-23\nNha san xuat: Cong ty XYZ"
        identity = extract_identity(text)
        self.assertTrue(any("VD-12345-23" in r for r in identity.registration_numbers))
        self.assertTrue(identity.manufacturer != "")

    def test_ocr_engine_unavailable(self):
        engine = PaddleOCREngine()
        if engine.available():
            self.skipTest("paddlepaddle is available in this environment")
        result = engine.run(Image.new("RGB", (20, 20), "white"))
        self.assertFalse(result.available)
        self.assertTrue(result.error)

    def test_blurry_low_resolution_no_crash(self):
        path = self._tmp_image(size=(64, 32))
        try:
            img = Image.open(path).convert("RGB")
            result = EasyOCREngine().run(img)
            self.assertTrue(result.available)
            self.assertIsInstance(result.regions, list)
        finally:
            os.remove(path)

    def test_rotated_image_no_crash(self):
        path = self._tmp_image(rotate=90)
        try:
            img = Image.open(path).convert("RGB")
            result = EasyOCREngine().run(img)
            self.assertTrue(result.available)
            self.assertIsInstance(result.text, str)
        finally:
            os.remove(path)

    def test_empty_image_no_crash(self):
        img = Image.new("RGB", (40, 40), "white")
        result = EasyOCREngine().run(img)
        self.assertTrue(result.available)
        # recognize_medicine should not crash
        repo = MedicineRepository(db_path=str(APP_DIR / "medguard.db"))
        try:
            df = repo.to_legacy_dataframe()
            out = recognize_medicine(img, df.to_dict("records"), ocr_engine="easyocr")
            self.assertIn("local_matching", out)
            self.assertIsNone(out["local_matching"]["match"])
        finally:
            repo.close()

    def test_unknown_decoded_barcode_distinguished(self):
        img = Image.new("RGB", (40, 40), "white")
        repo = MedicineRepository(db_path=str(APP_DIR / "medguard.db"))
        try:
            df = repo.to_legacy_dataframe()
            with mock.patch("recognition.pipeline.detect_barcodes", return_value=[{
                "engine": "opencv",
                "original_value": "0000000000000",
                "normalized_value": "0000000000000",
                "symbology": "EAN-13",
                "format": "EAN-13",
                "valid_checksum": False,
                "attempt": "original",
                "bbox": None,
            }]):
                out = recognize_medicine(img, df.to_dict("records"), ocr_engine="easyocr")
            self.assertTrue(out["unknown_barcode_decoded"])
            self.assertIsNone(out["local_matching"]["match"])
        finally:
            repo.close()

    def test_conflicting_dosage_form_not_product_match(self):
        img = Image.new("RGB", (40, 40), "white")
        repo = MedicineRepository(db_path=str(APP_DIR / "medguard.db"))
        try:
            df = repo.to_legacy_dataframe()
            fake_ocr = OCRRunResult(engine="easyocr", available=True, text="AC FAST Paracetamol 500 mg tablet", regions=[], variants={}, elapsed_ms=0.0, memory_delta_mb=0.0, error="")
            with mock.patch("recognition.ocr.EasyOCREngine.run", return_value=fake_ocr):
                out = recognize_medicine(img, df.to_dict("records"), ocr_engine="easyocr")
            lm = out["local_matching"]
            self.assertNotEqual(lm.get("match_type"), "PRODUCT_MATCH")
            # candidate should carry conflict info if any candidate exists
            if lm.get("candidates"):
                self.assertTrue(any(c.get("evidence", {}).get("dosage_form_conflict") for c in lm["candidates"]))
        finally:
            repo.close()


if __name__ == "__main__":
    unittest.main()