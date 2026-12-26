# MedGuard 2.0 Recognition Benchmark Report

## Summary
- total_images: 34
- barcode_decode_rate: None
- exact_barcode_accuracy: None
- brand_extraction_accuracy: 0.75
- ingredient_extraction_accuracy: 0.375
- strength_extraction_accuracy: 0.125
- dosage_form_extraction_accuracy: 0.40625
- manufacturer_extraction_accuracy: 0.0
- top1_accuracy: 0.14705882352941177
- top3_accuracy: 0.2647058823529412
- false_positive_rate: 0.2647058823529412
- correct_abstention_rate: None
- no_match_rate: 0.5882352941176471
- dosage_form_conflict_images: 1
- counts: {'with_expected_barcode': 0, 'barcode_decoded': 0, 'barcode_correct': 0, 'top1_correct': 5, 'top3_correct': 9, 'no_match': 20, 'false_positive': 9, 'correct_abstention': 0}
- breakdown_by_market: {'vi': {'images': 11, 'top1_accuracy': 0.0, 'false_positive_rate': 0.09090909090909091}, 'unknown': {'images': 2, 'top1_accuracy': 0.0, 'false_positive_rate': 0.5}, 'international': {'images': 21, 'top1_accuracy': 0.23809523809523808, 'false_positive_rate': 0.3333333333333333}}
- breakdown_by_quality: {'clear': {'images': 32, 'top1_accuracy': 0.15625, 'false_positive_rate': 0.25}, 'unknown': {'images': 2, 'top1_accuracy': 0.0, 'false_positive_rate': 0.5}}

## Notes
- Measurements reflect the provided image set only.
- Missing dependencies are reported in environment audit, not hidden.
- No production scanning behavior or database records were changed.

## Engine availability
- EasyOCR: run if installed.
- PaddleOCR: run only if paddlepaddle is installed.
- OpenCV barcode: run if the cv2 barcode module is available.
- pyzbar: run only if the native ZBar library is available.
- ZXing: run only if the Python package is installed.
- Unavailable engines are recorded as SKIPPED with a reason.