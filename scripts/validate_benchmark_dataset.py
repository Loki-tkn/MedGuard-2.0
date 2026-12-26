"""Validate a real-image benchmark dataset and its annotations."""

import argparse
import json
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from benchmark.ground_truth import load_ground_truth, validate_ground_truth, write_template


def main():
    parser = argparse.ArgumentParser(description="Validate a MedGuard benchmark dataset.")
    parser.add_argument("--images", required=True, help="Directory containing images.")
    parser.add_argument("--annotations", required=True, help="CSV or JSON annotation file.")
    parser.add_argument("--output", help="Optional JSON report path.")
    parser.add_argument("--no-image-check", action="store_true", help="Do not require image files to exist.")
    args = parser.parse_args()

    images_dir = Path(args.images)
    annotations = load_ground_truth(args.annotations)
    result = validate_ground_truth(annotations, image_dir=images_dir, require_images=not args.no_image_check)
    if args.output:
        Path(args.output).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())