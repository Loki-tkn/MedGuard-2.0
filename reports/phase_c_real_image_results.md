# MedGuard 2.0 - Phase C Real-Image Results

## Status

Real-world recognition accuracy: NOT MEASURED.

No real medicine image dataset or ground-truth annotations were available in this workspace.

## What was completed

- Pipeline audit completed: `reports/phase_c_pipeline_audit.md`.
- Annotation schema expanded with manufacturer, product, market, quality and no-match fields.
- Dataset validation tool added: `scripts/validate_benchmark_dataset.py`.
- Benchmark runner now records structured extraction results and reports extraction metrics.
- Breakdowns by market and image quality are available when annotations include those fields.

## Metrics

All real-image metrics are pending:

- Barcode decode rate: NOT MEASURED
- Exact brand-name extraction accuracy: NOT MEASURED
- Active ingredient extraction accuracy: NOT MEASURED
- Strength extraction accuracy: NOT MEASURED
- Dosage-form extraction accuracy: NOT MEASURED
- Manufacturer extraction accuracy: NOT MEASURED
- Exact product Top-1 accuracy: NOT MEASURED
- Product Top-3 accuracy: NOT MEASURED
- False-positive match rate: NOT MEASURED
- Correct abstention rate: NOT MEASURED

Synthetic-image smoke results are not medicine-recognition accuracy and are not reported as such.

## Engines that could not run

- PaddleOCR: unavailable because `paddlepaddle` is not installed.
- pyzbar: unavailable because the native ZBar library is missing.
- ZXing: not installed.

## How to measure later

1. Collect real Vietnamese and international medicine images.
2. Create annotations using `scripts/validate_benchmark_dataset.py` or `write_template`.
3. Run `python scripts/run_benchmark.py --images <dir> --annotations <file> --output <dir>`.
4. Report results separately by market and image quality.