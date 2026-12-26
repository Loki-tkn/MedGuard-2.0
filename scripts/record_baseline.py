"""Record the baseline state of database.json and app.py before Phase B changes.

Read-only. Writes a JSON report into the backup folder.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from db.normalize import barcode_checksum_ok  # noqa: E402


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(APP_DIR / "backups" / "2026-12-23" / "baseline.json"))
    args = parser.parse_args()

    app_path = APP_DIR / "app.py"
    db_json_path = APP_DIR / "database.json"
    records = json.loads(db_json_path.read_text(encoding="utf-8")).get("medicines", [])

    report = {
        "app_py_sha256": sha256(app_path),
        "database_json_sha256": sha256(db_json_path),
        "record_count": len(records),
        "records": [
            {
                "index": idx,
                "barcode": rec.get("barcode"),
                "barcode_length": len(str(rec.get("barcode") or "")),
                "barcode_ean_checksum_ok": barcode_checksum_ok(rec.get("barcode")),
                "drug_name": rec.get("drug_name"),
                "active_ingredient": rec.get("active_ingredient"),
                "keywords": rec.get("keywords"),
                "dosage": rec.get("dosage"),
                "uses": rec.get("uses"),
                "contraindications": rec.get("contraindications"),
            }
            for idx, rec in enumerate(records)
        ],
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Baseline written to {out_path}")
    for rec in report["records"]:
        print(f"- {rec['barcode']} | {rec['drug_name']} | checksum_ok={rec['barcode_ean_checksum_ok']}")


if __name__ == "__main__":
    main()
