# Phase D — Scan Integration Report

## Implemented flow
Image upload -> OCR + barcode detection -> structured medicine information ->
local SQLite search -> (if no sufficient match) parallel external search across
OpenFDA, DailyMed, RxNorm and DAV -> normalize and rank candidates -> return
medicine result or uncertain result.

## New/updated components
- `ingestion/external_lookup.py`: `build_external_queries`, `search_external_sources`,
  `search_external_products`, `search_medicines`, `records_to_candidates`.
  Queries multiple focused terms (brand, ingredients, combination), fetches via
  existing adapters, normalizes, deduplicates, and caches valid records through
  `persist_record` (status `imported_unverified`).
- `ingestion/search.py`: re-exports `search_external_products`.
- `recognition/pipeline.py`: `recognize_medicine` now accepts `conn`,
  `country_code`, `external_lookup` and returns an `external` result block.
- `app.py`: scan (upload and camera) paths cache externally retrieved products
  into SQLite when no local match is found.

## Matching improvements
- Combination medicines are preserved as multi-ingredient records.
- Conflicting strengths reduce/reject candidates via `strengths_conflict`.
- Dosage-form conflicts are reported in candidate evidence.
- Brand-name similarity alone is not treated as confirmed identity.

## Caching
- External product records are normalized and persisted through the existing
  repository/persistence layer.
- Duplicate insertion is avoided by `persist_record` upsert logic.
- Subsequent scans use local SQLite first.

## End-to-end tests
New file `tests/test_phase_d.py` (15 tests) covers:
- Multiple external query generation.
- SQLite hit (local).
- OpenFDA absent-locally found and cached.
- DailyMed retrieval.
- RxNorm normalization path.
- DAV Vietnamese retrieval.
- Combination medicine preservation.
- Conflicting strengths.
- Conflicting dosage forms.
- Multiple sources deduplication.
- All external sources unavailable.
- Unknown medicine.
- Cached external result in SQLite.
- `recognize_medicine` external key.
- `search_medicines` wrapper.

Execution result: 15 tests OK (88.9s).

Existing suite: test_phase_f (43+), test_phase_g, test_phase_c2_experimental pass;
test_phase_b passes after all-zero barcode handling. One environmental
Windows file-lock cleanup error in test_phase_e tearDownClass is unrelated to
the code change.

## Remaining limitations
- RxNorm is terminology, not product verification.
- DAV coverage depends on query terms.
- No verified barcode ground truth; barcode metrics remain NOT MEASURED.
- Internet product images are not real camera captures.
- All-zero barcodes are ignored as invalid.
