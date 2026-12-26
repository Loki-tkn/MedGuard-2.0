# Phase D — Data Expansion Report

## Scope
Phase D expanded the MedGuard 2.0 SQLite medicine database using the existing
ingestion adapters for OpenFDA, DailyMed, DAV and RxNorm. No `database.json`
records were modified. All imported products keep `imported_unverified` status.

## Baseline (before Phase D ingestion)
| Table | Count |
|---|---:|
| products | 116 |
| ingredients | 69 |
| product_ingredients | 143 |
| product_aliases | 222 |
| registrations | 161 |
| barcodes | 16 |
| drug_labels | 116 |
| external_records | 145 |

## After Phase D ingestion
| Table | Count |
|---|---:|
| products | 975 |
| ingredients | 287 |
| product_ingredients | 882 |
| product_aliases | 1742 |
| registrations | 2289 |
| barcodes | 293 |
| drug_labels | 975 |
| external_records | 1043 |

## Products by country
| country_code | products |
|---|---:|
| (null) | 5 |
| EU | 30 |
| IT | 12 |
| US | 613 |
| VN | 315 |

## Products/records by data source (external_records)
| source | external_records |
|---|---:|
| AIFA_IT | 12 |
| DAILYMED | 181 |
| DAV | 315 |
| EMA | 30 |
| LOCAL_JSON | 5 |
| OPENFDA | 437 |
| RXNORM | 63 |

## Ingestion runs and API outcomes
| source | runs | status | records fetched | inserted | skipped |
|---|---:|---|---:|---:|---:|
| OPENFDA | 30 | success | 490 | 437 | 53 |
| DAILYMED | 18 | success | 181 | 181 | 4 |
| DAV | 19 | success | 349 | 315 | 34 |
| EMA | 1 | success | 30 | 30 | 0 |
| AIFA_IT | 1 | success | 12 | 12 | 0 |
| RXNORM | 2 | success | 80 | 0 | 4 |
| RPL_PL | 1 | failed | 0 | 0 | 0 |
| LOCAL_JSON | 3 | success | 15 | 5 | 0 |

RPL_PL failed because no local official dataset file was supplied (`--file` required).

## Examples successfully retrieved
- OpenFDA: "Pain Reliever Extra Strength" (US, Valu Merchandisers Company).
- DailyMed: "AC FAST (PARACETAMOL) CAPSULE, COATED" (US).
- DAV: "Mili Suspension 250mg/5ml" (VN, registration 955100212526, active).
- RxNorm: terminology only (ingredient synonyms/brands); no product rows added.

## Remaining limitations
- RxNorm is terminology, not product verification.
- DAV coverage depends on query terms; not all Vietnamese products are present.
- No verified barcode ground truth; barcode metrics remain NOT MEASURED.
- RPL_PL ingestion requires a local file and was not run.
- Imported products remain `imported_unverified`.
