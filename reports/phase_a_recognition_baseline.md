# MedGuard 2.0 - Phase A Recognition Benchmark and Technical Audit

## 1. Scope and method

This report covers the Phase A audit and benchmark framework. No production scanning behavior was changed. No database records were changed. No OCR or barcode engine was replaced. The benchmark is independent of the Streamlit app and reads the SQLite database in read-only mode.

Benchmark framework location:
- `benchmark/` package
- `scripts/run_benchmark.py`
- `scripts/benchmark_env_audit.py`

Ground truth can be provided as CSV or JSON. The runner records, for each image: filename, expected brand, expected active ingredients, expected strength, expected dosage form, expected barcode, OCR text, OCR confidence, detected barcodes, local matching result, external API results (optional), final candidate, and correctness.

## 2. Environment audit

Python: 3.14.6 (MSC v.1944 64 bit)
Platform: Windows 11 (10.0.26300)
CPU cores: 16
Memory: 15.7 GB

Dependency status:
- EasyOCR 1.7.2: available.
- PaddleOCR 3.7.0: installed, but unavailable at runtime because `paddlepaddle` is not installed.
- OpenCV 4.10.0: available; built-in barcode module available.
- pyzbar 0.1.9: Python package installed, but unavailable at runtime because the native `libzbar-64.dll` (and `libiconv.dll`) is missing.
- ZXing: not installed.
- pytesseract 0.3.13: installed; Tesseract binary availability was not verified in this audit.
- psutil 7.2.2, pandas 3.0.5, Pillow 12.3.0: available.

Full audit: `reports/env_audit.json`.

## 3. Baseline recognition metrics

Status: pending.

No real medicine images and no ground-truth annotations were present in the workspace. The framework was validated with one synthetic image, but synthetic results are not medicine-recognition metrics and are not reported as such. When a real image set and annotations are provided, run:

```powershell
python scripts/run_benchmark.py --images <image_dir> --annotations <annotations.json or .csv> --output <output_dir>
```

Metrics to be produced by the runner:
- Exact barcode accuracy
- Brand matching accuracy
- Ingredient matching accuracy
- Top-1 accuracy
- Top-3 accuracy
- False positive rate
- No-match rate
- Dosage-form conflict detection

## 4. OCR engine comparison

Status: partially available.

Available:
- EasyOCR 1.7.2, CPU only (`gpu=False`), English language model.
- Comparable preprocessing exists in `benchmark/preprocessing.py` (CLAHE, denoising, sharpening), matching production.

Not available:
- PaddleOCR cannot run because `paddlepaddle` is missing. Text detection quality, recognition quality, brand/ingredient/strength extraction accuracy, processing time, and memory consumption for PaddleOCR are pending.

Measured on synthetic smoke input only (not a medicine image): EasyOCR ran successfully and returned text with per-token confidence. These numbers are not baseline medicine metrics.

## 5. Barcode engine comparison

Status: partially available.

Available:
- OpenCV `cv2.barcode.BarcodeDetector` plus `cv2.QRCodeDetector` (multi-scale scan, as in production).

Not available:
- pyzbar cannot run because the native ZBar library is missing.
- ZXing is not installed.

Supported formats are claimed only for engines that were verified with actual images. No format support claim is made here beyond the existing production OpenCV path. Format, decode success, timing, and behavior on blurry, rotated, small, and low-contrast barcodes remain pending real test images.

## 6. Matching failure analysis

Qualitative audit of the current matching engine (`db/matching.py`, `app.match_medicine`):

- Barcode exact match is the only 100% identity result. Retail EAN/UPC codes are not sent to the FDA NDC lookup (guarded by digit length).
- Ingredient-only matches are labeled `INGREDIENT_ONLY` and never treated as product identity. This avoids cases such as Paracetamol 500 mg being reported as Panadol Extra.
- Strength conflicts reject or mark `CONFLICT`.
- Dosage-form conflicts are detected and reported.
- Ambiguity handling compares top candidates by confidence and compact name match.
- Known limitations:
  - OCR errors (for example `500` read as `5o0`) can prevent strength matching.
  - Brand extraction depends on OCR quality and token presence.
  - Product names with generic words need the compact-match path.
  - External API fallback can return approximate RxNorm matches that are not confirmed identities.
  - No real-image evaluation exists yet, so false positive and no-match rates are unknown.

## 7. Recommended engine choices (based on availability, not measured accuracy)

- OCR: keep EasyOCR in production for now. Do not replace it. PaddleOCR is a candidate, but it cannot be evaluated until `paddlepaddle` is installed in a compatible environment.
- Barcode: keep OpenCV in production for now. pyzbar/ZBar and ZXing cannot be evaluated on this machine until their native libraries or packages are installed.
- Matching: keep the current conservative matching rules. Improve OCR preprocessing and confidence handling in Phase B before changing match thresholds.

## 8. Prioritized Phase B implementation plan

1. Install and verify `paddlepaddle` in a separate environment, then run the OCR comparison on the same image set.
2. Install the native ZBar library or a working ZXing binding, then run the barcode comparison on real and degraded barcode images.
3. Collect a real medicine image set with ground-truth annotations and run the full benchmark.
4. Add image-quality checks (blur, rotation, contrast) and preprocessing variants to the benchmark.
5. Measure and tune OCR confidence thresholds using real data, not assumptions.
6. Improve brand and strength extraction robustness.
7. Add regression tests using real images once available.
8. Keep all imported records `imported_unverified`.

## 9. Limitations

- No real medicine images were available, so all recognition metrics are pending.
- PaddleOCR and ZBar/ZXing could not run on this machine; missing dependencies are reported, not hidden.
- No database records or production behavior were changed.