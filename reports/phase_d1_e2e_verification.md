# Phase D.1 End-to-End Production Verification

Date: 2026-12-25

## 1. Scope and method

This report covers the Phase D.1 verification work for MedGuard 2.0. No new features
were added, `database.json` was not changed, and the real image-to-result path was
executed on the provided medicine image dataset.

The production scan path in `app.py` was audited for both the upload tab and the
camera tab. Both paths call:

- `match_medicine_extended(barcodes, ocr_text, database_df)`
- `fetch_all_external_apis(brand_query, generic_query)`
- `ingestion.external_lookup.search_external_sources(..., persist=True)` when there is
  no local match

The image test harness in `scripts/run_phase_d1_images.py` reuses the existing
`recognition.pipeline.recognize_medicine` function with `external_lookup=True`,
`conn`, and `country_code`. It does not create a separate scan path.

## 2. Production scan path audit

- Upload scan path: reads barcodes and OCR text, runs `match_medicine_extended`,
  derives brand and generic queries, calls `fetch_all_external_apis`, and caches
  external results into SQLite when there is no local match.
- Camera scan path: performs the same sequence after capturing an image.
- External cache path: uses `db.connection.connect` and
  `ingestion.external_lookup.search_external_sources` with `persist=True`.

Result: both production paths use the intended local match, external API, and cache
functions.

## 3. Image-to-result test results

Dataset processed: 34 image files in
`benchmark/datasets/real_medicines/images/`. Of these, 32 have ground-truth
annotations; 2 images have no annotation and were still run with empty ground
truth.

Counts from `reports/phase_d1_image_test_results.csv`:

- Images processed: 34
- Annotated images: 32
- Processing errors: 0
- Local top-1 correct: 5 / 32 (15.6%)
- Local match types for annotated images:
  - `UNCERTAIN`: 15
  - `PRODUCT_MATCH`: 8
  - `INGREDIENT_ONLY`: 5
  - `None`: 4
- External lookup status for annotated images:
  - `success`: 29 / 32
  - `no_results`: 3 / 32
- External brand match: 14 / 32
- External records cached during the run: 268
- Average elapsed time per image: 353.9 seconds on CPU

Conclusion for image tests: the end-to-end path runs without crashes, but local
top-1 accuracy is low and external brand matching is partial.

## 4. External API connectivity

Live connectivity checks were run for all four supported providers. Results are
stored in `reports/phase_d1_api_connectivity.json`.

- OpenFDA: success, 1 record returned, 0.95 seconds
- DailyMed: success, 1 record returned, 2.06 seconds
- RxNorm: success, 1 record returned, 1.59 seconds
- DAV: success, 1 record returned, 1.68 seconds

All four providers responded successfully during this run.

## 5. Database integrity and cleanup fix

A resource-cleanup bug was found in `db/connection.py`: `connect()` did not close
the connection if initialization raised. This caused the Windows file-lock error
seen in `test_phase_e`.

Fix applied: `connect()` now closes the connection in an `except` block before
re-raising.

Test results after the fix:

- Full suite command:
  `python -m unittest tests.test_phase_abcd tests.test_phase_b tests.test_phase_c tests.test_phase_e tests.test_phase_f tests.test_phase_g tests.test_phase_c2_experimental tests.test_phase_d`
- Result: 111 tests, OK
- The previous `test_phase_e` tearDownClass file-lock error is resolved.

`database.json` was not modified in this phase.

## 6. Streamlit smoke test

Streamlit was started with `MEDGUARD_DB_BACKEND=sqlite` on `127.0.0.1:8501`.
The app returned HTTP 200. No visual browser review was performed.

## 7. Matching safety review

- No processing errors occurred during the 34-image run.
- Local matching often returns `UNCERTAIN` rather than a false high-confidence
  match, which avoids over-claiming a product identity.
- External lookups succeeded for 29 of 32 annotated images.
- External brand matching succeeded for 14 of 32 annotated images.

## 8. Final readiness conclusion

MedGuard 2.0 is not yet ready for practical medicine package scanning.

The scan pipeline, external APIs, SQLite backend, caching path, and Streamlit app
are operational, and the full automated test suite passes. However, practical use
is blocked by these issues:

- Local top-1 match accuracy is low: 5 / 32 annotated images.
- Local matching returns `UNCERTAIN` for 15 of 32 annotated images.
- External brand matching succeeds for only 14 of 32 annotated images.
- The local database is small (5 base records), so many real products cannot be
  matched locally.
- OCR and ingredient extraction are weak for several images.

Remaining blockers before practical scanning:

1. Expand and verify the local medicine database.
2. Improve OCR quality handling and ingredient extraction.
3. Improve local matching accuracy and candidate ranking.
4. Improve external query construction and brand matching.
5. Add a larger, annotated real-world image evaluation set.

## Deliverables

- `reports/phase_d1_e2e_verification.md`
- `reports/phase_d1_image_test_results.csv`
- `reports/phase_d1_api_connectivity.json`