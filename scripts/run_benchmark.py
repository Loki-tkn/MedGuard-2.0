"""CLI entry point for the MedGuard 2.0 recognition benchmark.

Usage:
    python scripts/run_benchmark.py --images <dir> --annotations <file> --output <dir> [--db medguard.db]
"""

import argparse
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from benchmark.runner import BenchmarkRunner


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--images", required=True, help="Directory containing medicine images")
    parser.add_argument("--annotations", help="CSV or JSON ground-truth file")
    parser.add_argument("--output", help="Output directory")
    parser.add_argument("--db", default=None, help="Path to medguard.db")
    parser.add_argument("--external", action="store_true", help="Run external API evaluation (network)")
    args = parser.parse_args()

    db_path = args.db
    if db_path is None:
        db_path = APP_DIR / "medguard.db"

    runner = BenchmarkRunner(
        images_dir=args.images,
        annotations_path=args.annotations,
        db_path=str(db_path),
        output_dir=args.output,
        run_external=args.external,
    )
    result = runner.run()
    print("Benchmark complete.")
    print(json.dumps(result["report"], indent=2, default=str) if False else result["report"])


if __name__ == "__main__":
    import json
    main()