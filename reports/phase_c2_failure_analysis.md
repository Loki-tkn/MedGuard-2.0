# MedGuard 2.0 Phase C.2 — Recognition Failure Analysis

## 1. Scope and method

This report analyses the 32 annotated real medicine package images from Phase C.1.
No OCR was rerun. All diagnostics come from the existing Phase C.1 benchmark
output (`reports/phase_c1_benchmark_results/benchmark_results.json`), the
annotations, and the read-only SQLite legacy DataFrame.

Per-image diagnostics are stored in:
- `reports/phase_c2_diagnostics/phase_c2_diagnostics.json`
- `reports/phase_c2_diagnostics/phase_c2_diagnostics.csv`

No production code, database records, schema, or scanning behavior were changed.
Experimental helpers live in `recognition/experimental.py` and are not used by
production.

## 2. Dataset

- 32 annotated images: 11 Vietnamese (`vi`), 21 international.
- All 32 images are labelled `clear` (no degraded subset).
- 8 images are held out (fixed seed 42); 24 are development images.
- No verified barcode ground truth exists; barcode metrics stay NOT MEASURED.

## 3. Overall results (32 annotated images)

| Metric | Value |
|---|---|
| EasyOCR text produced | 32/32 |
| Brand extraction | 24/32 (0.75) |
| Active ingredient extraction | 12/32 (0.375) |
| Strength extraction | 4/32 (0.125) |
| Dosage form extraction | 13/32 (0.40625) |
| Manufacturer extraction | 0/26 (0.0) |
| Top-1 product match | 5/32 (0.15625) |
| Top-3 contains correct product | 9/32 (0.28125) |
| No match | 19/32 (0.59375) |
| False positives | 8/32 (0.25) |
| Vietnamese Top-1 | 0/11 |
| International Top-1 | 5/21 |
| Held-out Top-1 | 0/8 |
| Held-out Top-3 | 0/8 |

## 4. Per-image root-cause counts

Each image can have more than one cause.

| Root cause | Images |
|---|---|
| Strength extraction failure | 28 |
| Product absent from SQLite | 21 |
| Ingredient extraction failure | 20 |
| Dosage-form extraction failure | 19 |
| Product exists but metadata incomplete | 9 |
| False positive (incorrect candidate selected) | 8 |
| Brand extraction failure | 8 |
| Vietnamese terminology or alias gap | 7 |
| Matching algorithm failure or candidate ranking failure | 2 |
| Matching algorithm failure (no match despite product present) | 4 |
| OCR missed or misread brand text | 2 |

## 5. Product presence in SQLite

| Market | Brand present in SQLite |
|---|---|
| Vietnamese | 2/11 (Panadol, generic Paracetamol) |
| International | 9/21 (Amoxicillin, Panadol, Tylenol, Zyrtec) |
| Total | 11/32 |

21 of 32 expected products are absent from SQLite. This is the largest single
cause of no-match results. Absence is not an OCR failure and must not be
reported as one.

Products present but with incomplete metadata:
- Zyrtec: salt-form mismatch (`cetirizine hydrochloride` in OCR vs
  `cetirizine dihydrochloride` in SQLite).
- Panadol variants: several rows lack dosage form in `drug_name` and have no
  dosage text.

## 6. False-positive investigation (8 cases)

All 8 false positives selected a candidate whose brand is not the expected brand.
The matcher treated generic marketing words as brand evidence.

| Image | Expected brand | Selected candidate | Trigger |
|---|---|---|---|
| acemuc_100mg_alphabet.webp | Acemuc | Vicks NyQuil Kids COLD and COUGH plus FEVER | "Kids" in OCR |
| advil_carton_paint_dailymed.jpg | Advil | Daytime and Nighttime Severe Honey Cold and Flu | generic words |
| advil_lbl52904790_dailymed.jpg | Advil | Nurofen Express 400mg | generic words |
| aspirin_200s_label_dailymed.jpg | Aspirin | Kroger Daytime and Nighttime Cold and Flu Softgel | generic words |
| aspirin_500s_label_dailymed.jpg | Aspirin | Kroger Daytime and Nighttime Cold and Flu Softgel | generic words |
| efferalgan_500_alphabet.webp | Efferalgan | Panadol Extra 500mg | shared paracetamol |
| tylenol_extra_strength_dailymed_1.jpg | Tylenol | Daytime and Nighttime Severe Honey Cold and Flu | generic words |
| tylenol_extra_strength_dailymed_2.jpg | Tylenol | Daytime and Nighttime Severe Honey Cold and Flu | generic words |

Findings:
- No ingredient conflict was detected in any false positive (shared
  ingredients were empty or only paracetamol).
- No strength conflict was detected.
- No dosage-form conflict was detected.
- One case (Efferalgan) shared only the ingredient paracetamol and was
  promoted to PRODUCT_MATCH because of generic-word brand evidence.
- No combination product was matched to a single-ingredient product in these 8.

Recommendation: reject any PRODUCT_MATCH whose brand evidence is only generic
marketing words. Prefer no match (INGREDIENT_ONLY or no candidate) over an
unsafe brand-only match. This may reduce Top-1 count but improves safety.

## 7. Vietnamese recognition analysis (11 images)

| Image | Brand in DB | Main issues |
|---|---|---|
| acemuc_100mg_alphabet.webp | No | acetylcysteine not in synonym map; strength not linked; sachet not recognised |
| acemuc_200mg_alphabet.webp | No | same as above |
| decolgen_nd_alphabet.webp | No | OCR captured only brand; no ingredient text; product absent |
| hapacol_500_caplet_dhg.png | No | "acetaminopken" OCR typo; "caplet" not mapped; product absent |
| hapacol_650_alphabet.webp | No | ingredient and strength extracted; dosage form missed; product absent |
| hapacol_650_dhg_box.png | No | all fields extracted; product absent |
| panadol_500_alphabet.jpg | Yes | OCR captured only brand; no ingredient or strength; metadata incomplete |
| panalgan_effer_500_dcl.jpg | No | strength extracted; effervescent form missed; product absent |
| paracetamol_500_dcl_bottle.jpg | Yes (generic) | brand extraction fails (brand equals ingredient); strength missed |
| tiffy_dey_alphabet.webp | No | OCR captured only brand; no ingredients |
| tydol_500_opv.jpg | No | OCR captured brand and 500; no ingredient |

Vietnamese-specific gaps:
- Missing aliases: acetylcysteine, cetirizine hydrochloride, chlorpheniramine
  maleate, phenylephrine hydrochloride, pseudoephedrine sulfate, clavulanate
  potassium, amoxicillin trihydrate.
- Brand names that equal ingredient names (Paracetamol, Amoxicillin) are
  removed from brand candidates.
- Multi-word brands (Decolgen ND) are not matched as a phrase.
- OCR concatenates words (TYDOLsoo, ZYRTECD, HAPACOL).
- Dosage forms: "sachet" is missing from `_DOSAGE_FORMS`; "viên nén",
  "viên sủi", "caplet" are not mapped.
- Strength association fails when OCR order is jumbled.
- Vietnamese products are mostly absent from SQLite (9/11).

## 8. Barcode annotation audit

No barcode ground truth exists in the annotations (`expected_barcode` is empty
for all 32 images). OpenCV detected no barcode on any image.

Visual inspection of the packaging images found barcodes on at least three
images:
- `advil_lbl52904790_dailymed.jpg`: a UPC-A barcode printed as
  `3 55708 01790 6`.
- `augmentin_0387_dailymed.jpg`: a vertical barcode with the digits
  `03870200000`.
- `aspirin_enteric_label_dailymed.jpg`: a GTIN-14 barcode printed as
  `(01) 0 03 77333 035 20 8`.

These values were read from the image only. They were not verified against an
independent authoritative source in this repository, and the OpenCV detector
did not decode any of them. Therefore they were NOT added to
`expected_barcode`, and barcode decode rate and exact barcode accuracy remain
NOT MEASURED. No barcode value was invented.

If independent verification becomes available (for example a DailyMed or
manufacturer source), the verified values can be added to the annotations and
barcode evaluation can be rerun only on those images.

## 9. Targeted improvement proposal

Minimal, isolated changes (experimental first):

1. Ingredient aliases: add the missing aliases listed in Section 7 to the
   synonym map. Implement in `recognition/experimental.py` first
   (`EXPERIMENTAL_INGREDIENT_SYNONYMS`).
2. Salt-form normalization: treat `hydrochloride` and `dihydrochloride` as
   the same base ingredient for matching (`canonicalize_salt`).
3. Brand extraction:
   - Do not discard brand candidates that equal an ingredient name; keep them
     when they appear as a capitalized brand on the package.
   - Match multi-word brand phrases as a phrase.
   - Add OCR concatenation handling (split camelCase and OCR-joined tokens).
4. Generic-word filter: add `kids`, `children`, `child`, `cold`, `cough`,
   `flu`, `fever`, `allergy`, `congestion`, and similar marketing words to
   the generic product word set so they cannot act as brand evidence.
5. Dosage forms: add `sachet`, `caplet`, `viên nén`, `viên sủi`,
   `effervescent tablet`.
6. Strength association: when the ingredient name and strength are not adjacent
   in OCR order, fall back to the nearest strength token in the same region.
7. Matching safety: reject PRODUCT_MATCH when brand evidence is only generic
   words; return INGREDIENT_ONLY or no match instead.
8. Database coverage: add verified Vietnamese products and international
   products before changing matching behaviour. Do not modify the SQLite
   database in this phase.

## 10. Experimental changes and tests

Implemented in `recognition/experimental.py`:
- `EXPERIMENTAL_INGREDIENT_SYNONYMS`
- `EXPERIMENTAL_GENERIC_WORDS`
- `merged_synonyms()`
- `extract_identity_experimental()`
- `canonicalize_salt()`
- `is_weak_brand_match()`

Tests: `tests/test_phase_c2_experimental.py` (6 tests, all passing).

Production modules and tests were not changed.

## 11. Evaluation discipline

The 32-image set was already used for initial evaluation. The held-out subset
(8 images) was selected before this analysis and was not used for tuning.
Held-out results are reported separately and remain at 0/8 Top-1. All other
results are development-set results. No threshold or model tuning was performed
on these images, so no leakage is incurred by this analysis.

## 12. Prioritized list of the three most important problems to solve

1. **Product coverage gap (21/32 products absent from SQLite).** Matching
   cannot succeed for products that are not in the database. Expand verified
   product coverage, especially Vietnamese products, before tuning matching.
2. **Ingredient and strength extraction failures (20/32 and 28/32).** Missing
   aliases, salt-form mismatches, and OCR ordering prevent structured
   extraction. Add aliases and improve strength association.
3. **Unsafe false positives from generic brand evidence (8/32).** Marketing
   words such as "Kids" trigger product matches for the wrong product.
   Tighten brand evidence so a match requires a distinctive brand token.
