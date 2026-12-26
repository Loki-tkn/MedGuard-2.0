"""Migrate MedGuard database.json records into the SQLite database.

Phase C. database.json is read only and is never changed.

Usage:
    python scripts/migrate_database_json.py --dry-run
    python scripts/migrate_database_json.py
    python scripts/migrate_database_json.py --db path/to/medguard.db --json path/to/database.json

Rules:
    * Original barcodes are stored exactly, including invalid check digits.
    * Nothing is marked as verified. Products and barcodes start as
      'imported_unverified'.
    * Ingredient parsing is conservative. Uncertain parts stay in the raw
      payload only; uncertain strengths stay NULL.
    * The original JSON record is kept in external_records.raw_payload.
    * Running the script again updates existing rows and adds no duplicates.
    * --dry-run runs everything on an in-memory database and writes no file.
"""
import argparse
import json
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from db.connection import connect, init_db, utc_now  # noqa: E402
from db.normalize import (  # noqa: E402
    barcode_checksum_ok,
    make_dedupe_key,
    normalize_name,
    normalize_text,
    parse_active_ingredients,
    strength_signature,
)

LOCAL_SOURCE_CODE = "LOCAL_JSON"

COUNT_TABLES = [
    "products", "brands", "ingredients", "product_ingredients", "registrations",
    "barcodes", "product_aliases", "external_records", "drug_labels", "sync_logs",
]


def _ensure_source(conn) -> int:
    now = utc_now()
    conn.execute(
        "INSERT OR IGNORE INTO data_sources "
        "(source_code, display_name, base_url, country_code, authority, license_note, "
        " is_active, created_at, updated_at) "
        "VALUES (?, ?, NULL, NULL, NULL, ?, 1, ?, ?)",
        (
            LOCAL_SOURCE_CODE,
            "Local database.json (migrated)",
            "Original local file kept as database.json.",
            now,
            now,
        ),
    )
    row = conn.execute(
        "SELECT source_id FROM data_sources WHERE source_code = ?",
        (LOCAL_SOURCE_CODE,),
    ).fetchone()
    return row["source_id"]


def _get_or_create_ingredient(conn, name: str, source_id: int):
    """Return (ingredient_id, created)."""
    normalized = normalize_name(name)
    row = conn.execute(
        "SELECT ingredient_id FROM ingredients WHERE normalized_name = ?",
        (normalized,),
    ).fetchone()
    if row:
        return row["ingredient_id"], False
    now = utc_now()
    cur = conn.execute(
        "INSERT INTO ingredients (inn_name, normalized_name, source_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (name.strip(), normalized, source_id, now, now),
    )
    return cur.lastrowid, True


def new_summary(json_path: str) -> dict:
    return {
        "json_path": json_path,
        "records_fetched": 0,
        "records_inserted": 0,
        "records_updated": 0,
        "records_skipped": 0,
        "products_inserted": 0,
        "barcodes_inserted": 0,
        "ingredients_inserted": 0,
        "product_ingredients_inserted": 0,
        "aliases_inserted": 0,
        "labels_inserted": 0,
        "external_records_inserted": 0,
        "unparsed_ingredients": [],
        "products_without_ingredient_rows": [],
        "unverified_products": [],
    }


def _count_rows(conn) -> dict:
    return {
        table: conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        for table in COUNT_TABLES
    }


def _insert_ingredients(conn, product_id: int, items: list, source_id: int, summary: dict):
    """Insert product_ingredients rows. Existing rows are left alone."""
    for position, item in enumerate(items, start=1):
        ingredient_id, created = _get_or_create_ingredient(
            conn, item["ingredient_name"], source_id
        )
        if created:
            summary["ingredients_inserted"] += 1
        cur = conn.execute(
            "INSERT OR IGNORE INTO product_ingredients "
            "(product_id, ingredient_id, strength_value, strength_unit, "
            " strength_text, salt_or_form, position) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                product_id,
                ingredient_id,
                item["strength_value"],
                item["strength_unit"],
                item["strength_text"],
                item["salt_or_form"],
                position,
            ),
        )
        if cur.rowcount:
            summary["product_ingredients_inserted"] += 1


def migrate(conn, records: list, json_path: str = "database.json") -> dict:
    """Insert or update records in one transaction. Returns a summary dict."""
    summary = new_summary(json_path)
    started_at = utc_now()
    source_id = _ensure_source(conn)

    cur = conn.execute(
        "INSERT INTO sync_logs (source_id, action, query_term, status, started_at) "
        "VALUES (?, 'migrate_json', ?, 'running', ?)",
        (source_id, json_path, started_at),
    )
    sync_id = cur.lastrowid

    try:
        for index, raw in enumerate(records):
            summary["records_fetched"] += 1
            if not isinstance(raw, dict):
                summary["records_skipped"] += 1
                continue

            drug_name = str(raw.get("drug_name") or "").strip()
            raw_active = str(raw.get("active_ingredient") or "").strip()
            barcode = str(raw.get("barcode") or "").strip()
            dosage_text = str(raw.get("dosage") or "").strip()
            uses_text = str(raw.get("uses") or "").strip()
            contra_text = str(raw.get("contraindications") or "").strip()
            keywords = raw.get("keywords")
            if not isinstance(keywords, list):
                keywords = []

            if barcode:
                entity_key = f"local_json:{barcode}"
            else:
                entity_key = f"local_json:name:{normalize_text(drug_name)}:{index}"

            now = utc_now()

            # Parse ingredients conservatively. Unparsed parts stay in raw_payload.
            items, unparsed = parse_active_ingredients(raw_active)
            for part in unparsed:
                summary["unparsed_ingredients"].append(
                    {"entity_key": entity_key, "part": part, "full_text": raw_active}
                )
            if raw_active and not items:
                summary["products_without_ingredient_rows"].append(entity_key)

            signature = strength_signature(items)
            # Dosage form is not a separate field in database.json. Keep it NULL
            # rather than guess. dedupe_key therefore stays NULL, so products are
            # never merged by a similar name.
            dedupe_key = make_dedupe_key(drug_name, None, signature)
            raw_payload = json.dumps(raw, ensure_ascii=False)

            existing_ext = conn.execute(
                "SELECT external_id, product_id FROM external_records "
                "WHERE source_id = ? AND entity_type = 'product' AND entity_key = ?",
                (source_id, entity_key),
            ).fetchone()

            if existing_ext and existing_ext["product_id"] is not None:
                product_id = existing_ext["product_id"]
                summary["records_updated"] += 1
                conn.execute(
                    "UPDATE products SET product_name = ?, normalized_name = ?, "
                    "strength_signature = ?, dedupe_key = ?, updated_at = ? "
                    "WHERE product_id = ?",
                    (drug_name, normalize_name(drug_name), signature, dedupe_key, now, product_id),
                )
            else:
                ins = conn.execute(
                    "INSERT INTO products (brand_id, product_name, normalized_name, "
                    " dosage_form, route, strength_signature, pack_description, dedupe_key, "
                    " verification_status, origin_source_id, created_at, updated_at) "
                    "VALUES (NULL, ?, ?, NULL, NULL, ?, NULL, ?, 'imported_unverified', ?, ?, ?)",
                    (drug_name, normalize_name(drug_name), signature, dedupe_key,
                     source_id, now, now),
                )
                product_id = ins.lastrowid
                summary["products_inserted"] += 1
                summary["records_inserted"] += 1

            if existing_ext:
                conn.execute(
                    "UPDATE external_records SET product_id = ?, raw_payload = ?, "
                    "match_method = 'local_json_migration' WHERE external_id = ?",
                    (product_id, raw_payload, existing_ext["external_id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO external_records (source_id, entity_type, entity_key, "
                    " product_id, ingredient_id, source_url, match_method, match_confidence, "
                    " raw_payload, fetched_at, is_current) "
                    "VALUES (?, 'product', ?, ?, NULL, NULL, 'local_json_migration', NULL, ?, ?, 1)",
                    (source_id, entity_key, product_id, raw_payload, now),
                )
                summary["external_records_inserted"] += 1

            _insert_ingredients(conn, product_id, items, source_id, summary)

            # Barcode: stored exactly as received. The checksum is only recorded.
            if barcode:
                checksum = barcode_checksum_ok(barcode)
                checksum_value = None if checksum is None else (1 if checksum else 0)
                cur_b = conn.execute(
                    "INSERT OR IGNORE INTO barcodes (product_id, code, symbology, code_role, "
                    " is_primary, checksum_ok, verification_status, source_id, retrieved_at) "
                    "VALUES (?, ?, NULL, 'package_gtin', 1, ?, 'imported_unverified', ?, ?)",
                    (product_id, barcode, checksum_value, source_id, now),
                )
                if cur_b.rowcount:
                    summary["barcodes_inserted"] += 1

            # Keywords become local aliases.
            for kw in keywords:
                alias = str(kw).strip()
                normalized_alias = normalize_name(alias)
                if not alias or not normalized_alias:
                    continue
                cur_a = conn.execute(
                    "INSERT OR IGNORE INTO product_aliases "
                    "(product_id, alias, normalized_alias, alias_type, source_id) "
                    "VALUES (?, ?, ?, 'local', ?)",
                    (product_id, alias, normalized_alias, source_id),
                )
                if cur_a.rowcount:
                    summary["aliases_inserted"] += 1

            # Local label row keeps the legacy free-text fields unchanged.
            label_exists = conn.execute(
                "SELECT label_id FROM drug_labels WHERE source_id = ? AND record_key = ?",
                (source_id, entity_key),
            ).fetchone()
            if not label_exists:
                conn.execute(
                    "INSERT INTO drug_labels (source_id, external_id, product_id, record_key, "
                    " set_id, source_label_id, title, brand_name, generic_name, "
                    " active_ingredient_text, usage_text, dosage_text, warnings_text, "
                    " interactions_text, effectiveness_text, label_version_date, source_url, "
                    " retrieved_at) "
                    "VALUES (?, (SELECT external_id FROM external_records WHERE source_id = ? "
                    " AND entity_type = 'product' AND entity_key = ?), ?, ?, "
                    " NULL, NULL, ?, NULL, NULL, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?)",
                    (
                        source_id, source_id, entity_key, product_id, entity_key,
                        drug_name, raw_active, uses_text, dosage_text, contra_text, now,
                    ),
                )
                summary["labels_inserted"] += 1
            else:
                # Keep the local label text in sync when database.json changes.
                conn.execute(
                    "UPDATE drug_labels SET product_id = ?, title = ?, "
                    " active_ingredient_text = ?, usage_text = ?, dosage_text = ?, "
                    " warnings_text = ?, retrieved_at = ? WHERE label_id = ?",
                    (
                        product_id, drug_name, raw_active, uses_text, dosage_text,
                        contra_text, now, label_exists["label_id"],
                    ),
                )

        summary["unverified_products"] = [
            row["product_name"]
            for row in conn.execute(
                "SELECT product_name FROM products "
                "WHERE verification_status = 'imported_unverified' ORDER BY product_id"
            ).fetchall()
        ]

        conn.execute(
            "UPDATE sync_logs SET status = 'success', finished_at = ?, records_fetched = ?, "
            "records_inserted = ?, records_updated = ?, records_skipped = ?, error_text = NULL "
            "WHERE sync_id = ?",
            (
                utc_now(),
                summary["records_fetched"],
                summary["records_inserted"],
                summary["records_updated"],
                summary["records_skipped"],
                sync_id,
            ),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        # The failed run gets its own log row, without the rolled-back data.
        failed_source = _ensure_source(conn)
        conn.execute(
            "INSERT INTO sync_logs (source_id, action, query_term, status, started_at, "
            " finished_at, records_fetched, records_inserted, records_updated, "
            " records_skipped, error_text) "
            "VALUES (?, 'migrate_json', ?, 'failed', ?, ?, ?, 0, 0, 0, ?)",
            (failed_source, json_path, started_at, utc_now(),
             summary["records_fetched"], str(exc)),
        )
        conn.commit()
        raise

    summary["counts"] = _count_rows(conn)
    summary["sync_id"] = sync_id
    return summary


def load_records(json_path: Path) -> list:
    with open(json_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    records = data.get("medicines", []) if isinstance(data, dict) else data
    if not isinstance(records, list):
        raise ValueError("database.json must contain a 'medicines' list.")
    return records


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Migrate database.json to MedGuard SQLite.")
    parser.add_argument("--db", default=str(APP_DIR / "medguard.db"),
                        help="SQLite database path (default: MedGuard 2.0/medguard.db)")
    parser.add_argument("--json", default=str(APP_DIR / "database.json"),
                        help="Source JSON file (default: MedGuard 2.0/database.json)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Run on an in-memory database and write no files.")
    args = parser.parse_args(argv)

    json_path = Path(args.json)
    if not json_path.exists():
        print(json.dumps({"error": f"JSON file not found: {json_path}"}))
        return 2

    records = load_records(json_path)
    if args.dry_run:
        conn = connect(":memory:")
        try:
            init_db(conn)
            summary = migrate(conn, records, json_path=str(json_path))
            summary["dry_run"] = True
        finally:
            conn.close()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    db_path = Path(args.db)
    existed = db_path.exists()
    conn = connect(db_path)
    try:
        init_db(conn)
        summary = migrate(conn, records, json_path=str(json_path))
        summary["dry_run"] = False
        summary["db_path"] = str(db_path)
        summary["db_created"] = not existed
    finally:
        conn.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
