"""Command line tool to synchronize the MedGuard medicine database.

Run from the "MedGuard 2.0" folder:
    python -m scripts.sync_medicine_data --source openfda --dry-run
    python -m scripts.sync_medicine_data --source openfda --query paracetamol --limit 20
    python -m scripts.sync_medicine_data --source dailymed --query paracetamol
    python -m scripts.sync_medicine_data --source rxnorm
    python -m scripts.sync_medicine_data --source dav --query "Panadol"
    python -m scripts.sync_medicine_data --source ema --limit 20
    python -m scripts.sync_medicine_data --source aifa_it --query tachipirina --limit 10
    python -m scripts.sync_medicine_data --all

Options:
    --full             full synchronization (ignore the default per-source limit)
    --dry-run          preview only. The real database is not changed.
    --query TEXT       source-side filter term
    --limit N          maximum records for this run
    --resource NAME    OpenFDA resource: label, ndc, recalls or all
    --since VALUE      incremental starting cursor/date/id
    --file PATH        local official dataset file (EMA, AIFA, RPL)
"""
import argparse
import json
import logging
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from db.connection import DEFAULT_DB_PATH  # noqa: E402
from ingestion.runner import results_as_json, run_sync  # noqa: E402
from ingestion.sources import SOURCE_CODES  # noqa: E402


def build_parser():
    parser = argparse.ArgumentParser(
        description="Synchronize MedGuard medicine data from official sources."
    )
    parser.add_argument("--source", default=None,
                        help=f"Source code: {', '.join(SOURCE_CODES)} or all")
    parser.add_argument("--all", action="store_true",
                        help="Sync all enabled sources (same as --source all).")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH),
                        help="SQLite database path (default: MedGuard 2.0/medguard.db)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview only. Write to a temporary copy and discard it.")
    parser.add_argument("--full", action="store_true",
                        help="Full synchronization. Without it, sync is incremental.")
    parser.add_argument("--query", default=None, help="Source-side filter term.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Maximum records for this run.")
    parser.add_argument("--page-size", type=int, default=None,
                        help="Page size for paged APIs.")
    parser.add_argument("--resource", default=None,
                        help="OpenFDA resource: label, ndc, recalls or all.")
    parser.add_argument("--since", default=None,
                        help="Incremental starting cursor, date or id.")
    parser.add_argument("--file", default=None,
                        help="Local official dataset file for EMA, AIFA or RPL.")
    parser.add_argument("--timeout", type=float, default=120.0,
                        help="HTTP timeout in seconds (default 120).")
    parser.add_argument("--max-retries", type=int, default=3,
                        help="Retries for failed requests (default 3).")
    parser.add_argument("--backoff", type=float, default=1.0,
                        help="Base delay in seconds for exponential backoff.")
    parser.add_argument("--verbose", action="store_true",
                        help="Show info logs on stderr.")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.all and not args.source:
        parser.error("Provide --source or --all.")
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )
    sources = ["all"] if args.all else [args.source]
    result = run_sync(
        db_path=args.db,
        sources=sources,
        dry_run=args.dry_run,
        query=args.query,
        limit=args.limit,
        full=args.full,
        page_size=args.page_size,
        resource=args.resource,
        since=args.since,
        file=args.file,
        timeout=args.timeout,
        max_retries=args.max_retries,
        backoff_base=args.backoff,
    )
    print(results_as_json(result))
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
