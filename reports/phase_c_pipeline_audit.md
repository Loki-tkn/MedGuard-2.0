# MedGuard 2.0 - Phase C Pipeline Audit

## 1. Production flow from uploaded image to result

1. Streamlit receives an uploaded image or camera image.
2. `scan_barcode(image)` runs OpenCV barcode detection and QR detection.
   - It tries several image scales.
   - It does not use pyzbar or ZXing.
   - It does not use the Phase B `recognition.barcode` module.
3. `scan_ocr_text(image)` runs EasyOCR.
   - It runs OCR on the original image.
   - It runs one enhanced variant only when fewer than two good OCR results are found.
   - It does not use the Phase B multi-variant OCR runner.
4. `match_medicine_extended(barcodes, ocr_text, database_df)` is called.
   - Barcode exact match is tried first.
   - If no barcode match is found, `db.matching.find_ocr_match` is used.
   - Ingredient-only matches are returned as candidates, not confirmed product identity.
   - Retail EAN/UPC codes are not sent to FDA NDC lookup.
   - Only 10 or 11 digit codes are treated as possible NDC codes.
5. If no local match is found, external APIs may be queried using a short term from OCR text.
6. Results are shown through `render_verification_results`.
7. Candidates are shown separately when no confirmed match exists.

## 2. Which modules are active in production

Active:
- OpenCV barcode detector and QR detector.
- EasyOCR.
- One CLAHE/denoise/sharpen enhancement variant.
- SQLite matching through `db.matching`.
- External API helpers after local matching.

Not active in production:
- `recognition.ocr` multi-variant OCR.
- `recognition.barcode` multi-attempt detection and normalization.
- `recognition.extraction` structured field extraction.
- `recognition.pipeline.recognize_medicine`.
- PaddleOCR.
- pyzbar.
- ZXing.

## 3. Structured fields and matching

- OCR text reaches `find_ocr_match` as a string.
- `find_ocr_match` extracts ingredients, strengths and dosage-form information internally.
- Structured extraction from Phase B is not connected to production matching.
- External APIs are queried after local matching, using a short brand or ingredient term.

## 4. Conflict handling

- Barcode exact match has priority.
- OCR-only matches require product-name evidence and compatible composition.
- Ingredient-only matches are not treated as product identity.
- Dosage-form conflicts are reported as conflicts.
- A missing local result is reported as unverified, not counterfeit.

## 5. Minimum safe integration changes

1. Keep EasyOCR as the only production OCR engine until PaddleOCR is evaluated on real images.
2. Replace the single OCR enhancement step with the Phase B preprocessing variants, while preserving the existing return contract.
3. Keep OpenCV barcode detection, but add normalized-value reporting without changing matching rules.
4. Use Phase B structured extraction only for candidate evidence and UI context, not for product identity.
5. Do not enable PaddleOCR, pyzbar or ZXing in production until dependencies and real-image metrics are available.
6. Keep barcode exact match before OCR matching.

## 6. Recommendation

Production integration is not yet safe for the experimental modules. The safe recommendation is to keep the current production behavior and add only optional, non-identity improvements after real-image validation. No automatic switch to experimental engines should be made.