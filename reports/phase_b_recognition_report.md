# MedGuard 2.0 - Phase B Recognition Improvement Report

## 1. Implemented features

OCR:
- Optional preprocessing variants: original, grayscale/contrast, denoise/sharpen, upscale, rotation correction, center crop.
- OCR confidence and individual regions are preserved.
- OCR outputs from variants are deduplicated to avoid repeated or contradictory text.

Barcode:
- Multiple detection attempts using scaling, rotation and cropping.
- Normalization for EAN-13, EAN-8, UPC-A and UPC-E.
- Original decoded value and symbology are preserved.
- Retail GTIN/EAN/UPC values are not converted to NDC identifiers.
- Detection failure is distinguished from a decoded but unknown barcode.

Structured extraction:
- Brand candidates, active ingredients, strengths, dosage forms, manufacturer, package quantity and registration numbers.
- Vietnamese and English terminology support.
- Multiple active ingredients are preserved.
- Missing values are not inferred from brand names.

Matching integration:
- Existing SQLite matching and barcode exact-match rules are reused.
- OCR text is not treated as proof of product identity.
- An absent database result is not treated as proof of counterfeit status.
- Dosage-form conflicts remain conflicts, not confirmed matches.
- Structured candidates include evidence and conflict information.
- Legacy DataFrame contract is preserved.

## 2. Unit test results

Tests run:
- `tests/test_phase_abcd.py`: 22 passed.
- `tests/test_phase_e.py`: 15 passed.
- `tests/test_phase_f.py`: 29 passed.
- `tests/test_phase_g.py`: 8 passed.
- `tests/test_phase_b.py`: 11 passed.

Total: 85 tests passed in separate runs.

Phase B tests cover:
- Barcode normalization
- Blurry and low-resolution images
- Rotated images
- Vietnamese and English packaging text
- Multiple active ingredients
- Strength extraction
- Empty or unreadable images
- OCR engine unavailable
- Barcode engine unavailable
- Unknown but successfully decoded barcodes
- Conflicting dosage forms

## 3. Synthetic-image results

The benchmark framework was validated with synthetic images. These results are not medicine-recognition accuracy and are not presented as such. Synthetic OCR and matching behavior was used only to check that modules run without errors.

## 4. Real-image benchmark results

Status: pending.

No real medicine images or ground-truth annotations were available. Run the benchmark when images are available:

```powershell
python scripts/run_benchmark.py --images <image_dir> --annotations <annotations.json or .csv> --output <output_dir>
```

## 5. Engines that could not run

- PaddleOCR: installed, but unavailable because `paddlepaddle` is not installed.
- pyzbar: Python package installed, but unavailable because the native ZBar library is missing.
- ZXing: not installed.

These engines are reported as SKIPPED with reasons. No support claim is made for them.

## 6. Remaining limitations

- No real-image accuracy metrics exist yet.
- PaddleOCR, pyzbar and ZXing could not be evaluated on this machine.
- OCR quality still depends on image quality and lighting.
- Brand extraction remains heuristic.
- External API fallback can return approximate matches that are not confirmed identities.
- No database records or bulk imports were changed in this phase.