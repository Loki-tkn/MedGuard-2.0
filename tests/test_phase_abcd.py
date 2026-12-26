"""Phase B-D tests for the MedGuard hybrid SQLite database.

Run from the "MedGuard 2.0" folder:
    python -m unittest tests/test_phase_abcd.py -v
"""
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from db.connection import (  # noqa: E402
    DEFAULT_DB_PATH,
    connect,
    get_schema_version,
    init_db,
    utc_now,
)
from db.normalize import (  # noqa: E402
    barcode_checksum_ok,
    make_dedupe_key,
    normalize_text,
    normalize_unit,
    parse_active_ingredients,
    strength_signature,
)
from db.repository import LEGACY_COLUMN_ORDER, REQUIRED_COLUMNS, MedicineRepository  # noqa: E402
from scripts.migrate_database_json import load_records, migrate  # noqa: E402

BACKUP_DIR = APP_DIR / "backups" / "2026-12-23"
MIGRATE_SCRIPT = APP_DIR / "scripts" / "migrate_database_json.py"
JSON_PATH = APP_DIR / "database.json"
EXPECTED_TABLES = {
    "schema_migrations", "data_sources", "brands", "ingredients", "ingredient_synonyms",
    "products", "product_ingredients", "product_aliases", "registrations", "barcodes",
    "external_records", "drug_labels", "sync_logs",
}
# Column order expected by app.py after standardize_dataframe().
APP_COLUMN_ORDER = [
    "barcode", "keywords", "drug_name", "active_ingredient", "dosage", "uses",
    "contraindications",
]
EXPECTED_BARCODES = {
    "8934567890123", "8935001234567", "8936009876543", "8937004567890", "8938001122334",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def table_names(conn):
    return {
        row["name"] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]


class PhaseBTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.conn = connect(self.db_path)
        init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_01_database_creation_and_tables(self):
        self.assertTrue(self.db_path.exists())
        self.assertEqual(table_names(self.conn), EXPECTED_TABLES)
        self.assertEqual(get_schema_version(self.conn), 2)
        # init_db can run again on an existing database.
        init_db(self.conn)
        self.assertEqual(count(self.conn, "schema_migrations"), 2)

    def test_02_wal_mode_enabled(self):
        mode = self.conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        timeout = self.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertEqual(timeout, 5000)

    def test_03_foreign_keys_enforced(self):
        now = utc_now()
        self.conn.execute(
            "INSERT INTO data_sources (source_code, display_name, created_at, updated_at) "
            "VALUES ('TEST', 'Test source', ?, ?)", (now, now),
        )
        source_id = self.conn.execute(
            "SELECT source_id FROM data_sources WHERE source_code = 'TEST'"
        ).fetchone()["source_id"]

        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO products (product_name, normalized_name, origin_source_id, "
                " created_at, updated_at) VALUES ('X', 'x', 999999, ?, ?)", (now, now),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO barcodes (product_id, code, source_id, retrieved_at) "
                "VALUES (999999, '123', ?, ?)", (source_id, now),
            )
        # Valid parent rows work.
        cur = self.conn.execute(
            "INSERT INTO products (product_name, normalized_name, origin_source_id, "
            " created_at, updated_at) VALUES ('Test Drug', 'test drug', ?, ?, ?)",
            (source_id, now, now),
        )
        product_id = cur.lastrowid
        self.conn.execute(
            "INSERT INTO ingredients (inn_name, normalized_name, created_at, updated_at) "
            "VALUES ('Testine', 'testine', ?, ?)", (now, now),
        )
        ingredient_id = self.conn.execute(
            "SELECT ingredient_id FROM ingredients WHERE normalized_name = 'testine'"
        ).fetchone()["ingredient_id"]
        self.conn.execute(
            "INSERT INTO product_ingredients (product_id, ingredient_id, position) "
            "VALUES (?, ?, 1)", (product_id, ingredient_id),
        )
        self.conn.execute(
            "INSERT INTO barcodes (product_id, code, source_id, retrieved_at) "
            "VALUES (?, '4006381333931', ?, ?)", (product_id, source_id, now),
        )
        self.conn.execute(
            "INSERT INTO product_aliases (product_id, alias, normalized_alias) "
            "VALUES (?, 'Test', 'test')", (product_id,),
        )
        self.conn.commit()

        # Deleting the product cascades to ingredients/aliases and nulls barcodes.
        self.conn.execute("DELETE FROM products WHERE product_id = ?", (product_id,))
        self.conn.commit()
        self.assertEqual(count(self.conn, "product_ingredients"), 0)
        self.assertEqual(count(self.conn, "product_aliases"), 0)
        barcode = self.conn.execute("SELECT product_id FROM barcodes").fetchone()
        self.assertIsNone(barcode["product_id"])

    def test_04_product_ingredients_uses_surrogate_key_and_null_safe_unique(self):
        now = utc_now()
        self.conn.execute(
            "INSERT INTO data_sources (source_code, display_name, created_at, updated_at) "
            "VALUES ('TEST', 'Test', ?, ?)", (now, now),
        )
        source_id = self.conn.execute("SELECT source_id FROM data_sources").fetchone()[0]
        product_id = self.conn.execute(
            "INSERT INTO products (product_name, normalized_name, origin_source_id, "
            " created_at, updated_at) VALUES ('P', 'p', ?, ?, ?)", (source_id, now, now),
        ).lastrowid
        ingredient_id = self.conn.execute(
            "INSERT INTO ingredients (inn_name, normalized_name, created_at, updated_at) "
            "VALUES ('I', 'i', ?, ?)", (now, now),
        ).lastrowid
        columns = [row["name"] for row in self.conn.execute("PRAGMA table_info(product_ingredients)")]
        self.assertIn("product_ingredient_id", columns)
        pk = [row for row in self.conn.execute("PRAGMA table_info(product_ingredients)")
              if row["pk"]][0]
        self.assertEqual(pk["name"], "product_ingredient_id")
        # Same ingredient with NULL strength/salt twice is blocked.
        self.conn.execute(
            "INSERT INTO product_ingredients (product_id, ingredient_id, position) "
            "VALUES (?, ?, 1)", (product_id, ingredient_id),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO product_ingredients (product_id, ingredient_id, position) "
                "VALUES (?, ?, 2)", (product_id, ingredient_id),
            )
        # Different strength is allowed.
        self.conn.execute(
            "INSERT INTO product_ingredients (product_id, ingredient_id, strength_value, "
            " strength_unit, strength_text, position) VALUES (?, ?, 10, 'mg', '10mg', 3)",
            (product_id, ingredient_id),
        )
        # Value without unit is rejected by the CHECK.
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO product_ingredients (product_id, ingredient_id, strength_value, "
                " position) VALUES (?, ?, 5, 4)", (product_id, ingredient_id),
            )

    def test_05_drug_labels_null_unique_handling(self):
        now = utc_now()
        self.conn.execute(
            "INSERT INTO data_sources (source_code, display_name, created_at, updated_at) "
            "VALUES ('TEST', 'Test', ?, ?)", (now, now),
        )
        source_id = self.conn.execute("SELECT source_id FROM data_sources").fetchone()[0]
        # Two rows with NULL set_id and NULL source_label_id are allowed when
        # their record_key is different.
        self.conn.execute(
            "INSERT INTO drug_labels (source_id, record_key, set_id, source_label_id, retrieved_at) "
            "VALUES (?, 'local_json:1', NULL, NULL, ?)", (source_id, now),
        )
        self.conn.execute(
            "INSERT INTO drug_labels (source_id, record_key, set_id, source_label_id, retrieved_at) "
            "VALUES (?, 'local_json:2', NULL, NULL, ?)", (source_id, now),
        )
        # Same source + record_key is rejected.
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO drug_labels (source_id, record_key, retrieved_at) "
                "VALUES (?, 'local_json:1', ?)", (source_id, now),
            )
        # Same non-NULL set_id is rejected by the partial unique index.
        self.conn.execute(
            "INSERT INTO drug_labels (source_id, record_key, set_id, retrieved_at) "
            "VALUES (?, 'setid:a', 'abc', ?)", (source_id, now),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO drug_labels (source_id, record_key, set_id, retrieved_at) "
                "VALUES (?, 'setid:b', 'abc', ?)", (source_id, now),
            )
        # Same non-NULL source_label_id is rejected too.
        self.conn.execute(
            "INSERT INTO drug_labels (source_id, record_key, source_label_id, retrieved_at) "
            "VALUES (?, 'label:a', 'L1', ?)", (source_id, now),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO drug_labels (source_id, record_key, source_label_id, retrieved_at) "
                "VALUES (?, 'label:b', 'L1', ?)", (source_id, now),
            )


class NormalizeTests(unittest.TestCase):
    def test_case_accent_and_whitespace(self):
        self.assertEqual(normalize_text("  Paracétamol   Extra "), "paracetamol extra")
        self.assertEqual(normalize_text("Thần Dược"), normalize_text("than duoc"))
        self.assertEqual(normalize_text("ĐẶC TRỊ"), "dac tri")
        self.assertEqual(normalize_text("PANADOL"), "panadol")

    def test_unit_normalization(self):
        self.assertEqual(normalize_unit("MG"), "mg")
        self.assertEqual(normalize_unit(" mg "), "mg")
        self.assertEqual(normalize_unit("µg"), "mcg")
        self.assertEqual(normalize_unit("ug"), "mcg")
        self.assertEqual(normalize_unit("milligrams"), "mg")
        self.assertEqual(normalize_unit("mL"), "ml")
        self.assertEqual(normalize_unit("%"), "%")
        self.assertIsNone(normalize_unit("spoon"))

    def test_parse_combination_with_strengths(self):
        items, unparsed = parse_active_ingredients("Paracetamol 500mg, Caffeine 65mg")
        self.assertEqual(unparsed, [])
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["ingredient_name"], "Paracetamol")
        self.assertEqual(items[0]["strength_value"], 500.0)
        self.assertEqual(items[0]["strength_unit"], "mg")
        self.assertEqual(items[0]["strength_text"], "500mg")
        self.assertIsNone(items[0]["salt_or_form"])
        self.assertEqual(items[1]["ingredient_name"], "Caffeine")
        self.assertEqual(items[1]["strength_value"], 65.0)

    def test_parse_salt_forms(self):
        items, unparsed = parse_active_ingredients("Amoxicillin Trihydrate 500mg")
        self.assertEqual(unparsed, [])
        self.assertEqual(items[0]["ingredient_name"], "Amoxicillin")
        self.assertEqual(items[0]["salt_or_form"], "Trihydrate")
        self.assertEqual(items[0]["strength_value"], 500.0)
        self.assertEqual(items[0]["strength_text"], "500mg")

        items, _ = parse_active_ingredients("Cetirizine Dihydrochloride 10mg")
        self.assertEqual(items[0]["ingredient_name"], "Cetirizine")
        self.assertEqual(items[0]["salt_or_form"], "Dihydrochloride")

    def test_no_fabricated_strengths(self):
        # Plain name without strength -> ingredient row with NULL strength.
        items, unparsed = parse_active_ingredients("Mystery Herb")
        self.assertEqual(unparsed, [])
        self.assertEqual(len(items), 1)
        self.assertIsNone(items[0]["strength_value"])
        self.assertIsNone(items[0]["strength_unit"])
        self.assertIsNone(items[0]["strength_text"])
        self.assertIsNone(strength_signature(items))

        # Ratio or unclear text is not parsed at all.
        items, unparsed = parse_active_ingredients("Paracetamol 500mg/5ml")
        self.assertEqual(items, [])
        self.assertEqual(unparsed, ["Paracetamol 500mg/5ml"])
        items, unparsed = parse_active_ingredients("see package leaflet")
        self.assertEqual(items, [])
        self.assertEqual(unparsed, ["see package leaflet"])

        # No dosage form -> no dedupe key -> products never merge by name.
        good_items, _ = parse_active_ingredients("Paracetamol 500mg")
        sig = strength_signature(good_items)
        self.assertIsNotNone(sig)
        self.assertIsNone(make_dedupe_key("Panadol Extra 500mg", None, sig))
        self.assertIsNone(make_dedupe_key("Panadol Extra 500mg", "tablet", None))

    def test_barcode_checksum_is_read_only(self):
        self.assertTrue(barcode_checksum_ok("4006381333931"))   # valid EAN-13
        self.assertTrue(barcode_checksum_ok("036000291452"))    # valid UPC-A
        self.assertFalse(barcode_checksum_ok("8934567890123"))  # invalid sample
        self.assertIsNone(barcode_checksum_ok("ABC-123"))


class MigrationAndRepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.tmp.name) / "medguard_test.db"
        cls.records = load_records(JSON_PATH)
        conn = connect(cls.db_path)
        init_db(conn)
        cls.first = migrate(conn, cls.records, json_path=str(JSON_PATH))
        conn.close()
        conn = connect(cls.db_path)
        cls.second = migrate(conn, cls.records, json_path=str(JSON_PATH))
        conn.close()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.conn = connect(self.db_path)

    def tearDown(self):
        self.conn.close()

    def test_01_migration_is_idempotent(self):
        self.assertEqual(self.first["products_inserted"], 5)
        self.assertEqual(self.first["barcodes_inserted"], 5)
        self.assertEqual(self.second["products_inserted"], 0)
        self.assertEqual(self.second["barcodes_inserted"], 0)
        self.assertEqual(self.second["records_updated"], 5)
        self.assertEqual(count(self.conn, "products"), 5)
        self.assertEqual(count(self.conn, "barcodes"), 5)
        self.assertEqual(count(self.conn, "ingredients"), 6)
        self.assertEqual(count(self.conn, "product_ingredients"), 6)
        self.assertEqual(count(self.conn, "product_aliases"), 26)
        self.assertEqual(count(self.conn, "drug_labels"), 5)
        self.assertEqual(count(self.conn, "external_records"), 5)
        self.assertEqual(count(self.conn, "data_sources"), 1)
        # One sync_logs row per run, both successful.
        self.assertEqual(count(self.conn, "sync_logs"), 2)
        statuses = [r["status"] for r in self.conn.execute("SELECT status FROM sync_logs")]
        self.assertEqual(statuses, ["success", "success"])

    def test_02_panadol_extra_has_two_ingredients(self):
        rows = self.conn.execute(
            "SELECT i.inn_name, pi.strength_value, pi.strength_unit, pi.strength_text, "
            "pi.salt_or_form, pi.position "
            "FROM products p "
            "JOIN product_ingredients pi ON pi.product_id = p.product_id "
            "JOIN ingredients i ON i.ingredient_id = pi.ingredient_id "
            "WHERE p.product_name = 'Panadol Extra 500mg' "
            "ORDER BY pi.position"
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["inn_name"], "Paracetamol")
        self.assertEqual(rows[0]["strength_value"], 500.0)
        self.assertEqual(rows[0]["strength_unit"], "mg")
        self.assertIsNone(rows[0]["salt_or_form"])
        self.assertEqual(rows[1]["inn_name"], "Caffeine")
        self.assertEqual(rows[1]["strength_value"], 65.0)
        self.assertEqual(rows[1]["strength_unit"], "mg")
        self.assertIsNone(rows[1]["salt_or_form"])

    def test_03_all_strengths_come_from_source_text(self):
        rows = self.conn.execute(
            "SELECT p.product_name, i.inn_name, pi.strength_value, pi.strength_unit, "
            "pi.strength_text "
            "FROM product_ingredients pi "
            "JOIN products p ON p.product_id = pi.product_id "
            "JOIN ingredients i ON i.ingredient_id = pi.ingredient_id"
        ).fetchall()
        self.assertEqual(len(rows), 6)
        raw_by_name = {r["drug_name"]: r["active_ingredient"] for r in self.records}
        for row in rows:
            self.assertIsNotNone(row["strength_value"], row)
            self.assertIsNotNone(row["strength_unit"], row)
            self.assertIsNotNone(row["strength_text"], row)
            # The strength text is a literal substring of the source field.
            self.assertIn(row["strength_text"], raw_by_name[row["product_name"]])

    def test_04_barcodes_preserved_and_not_verified(self):
        codes = {
            row["code"] for row in self.conn.execute("SELECT code FROM barcodes")
        }
        self.assertEqual(codes, EXPECTED_BARCODES)
        self.assertEqual(len(self.records), 5)
        for rec in self.records:
            row = self.conn.execute(
                "SELECT code, checksum_ok, verification_status FROM barcodes WHERE code = ?",
                (rec["barcode"],),
            ).fetchone()
            self.assertEqual(row["code"], rec["barcode"])
            # The checksum is recorded as-is: 3 samples fail, 2 samples pass.
            self.assertEqual(row["checksum_ok"], 1 if barcode_checksum_ok(rec["barcode"]) else 0)
            self.assertEqual(row["verification_status"], "imported_unverified")
        statuses = {
            row["verification_status"]
            for row in self.conn.execute("SELECT verification_status FROM products")
        }
        self.assertEqual(statuses, {"imported_unverified"})
        # No product has a dedupe key, because the form is unknown.
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM products WHERE dedupe_key IS NOT NULL"
            ).fetchone()["n"],
            0,
        )

    def test_05_raw_payloads_preserved(self):
        rows = self.conn.execute(
            "SELECT entity_key, raw_payload FROM external_records "
            "WHERE entity_type = 'product' ORDER BY external_id"
        ).fetchall()
        self.assertEqual(len(rows), 5)
        for row, rec in zip(rows, self.records):
            self.assertEqual(row["entity_key"], f"local_json:{rec['barcode']}")
            self.assertEqual(json.loads(row["raw_payload"]), rec)

    def test_06_legacy_dataframe_matches_json(self):
        expected_rows = []
        for rec in self.records:
            expected_rows.append({
                "barcode": str(rec.get("barcode", "")).strip(),
                "keywords": [str(k).strip() for k in rec.get("keywords", [])],
                "drug_name": str(rec.get("drug_name", "")).strip(),
                "active_ingredient": str(rec.get("active_ingredient", "")).strip(),
                "dosage": str(rec.get("dosage", "")).strip(),
                "uses": str(rec.get("uses", "")).strip(),
                "contraindications": str(rec.get("contraindications", "")).strip(),
            })
        with MedicineRepository(conn=self.conn) as repo:
            df = repo.to_legacy_dataframe()
        self.assertEqual(list(df.columns), LEGACY_COLUMN_ORDER)
        self.assertEqual(list(df.columns), APP_COLUMN_ORDER)
        self.assertEqual(set(REQUIRED_COLUMNS), set(APP_COLUMN_ORDER))
        self.assertEqual(len(df), 5)
        df_sorted = df.sort_values("barcode").reset_index(drop=True)
        expected_rows.sort(key=lambda r: r["barcode"])
        for col in REQUIRED_COLUMNS:
            self.assertEqual(
                df_sorted[col].tolist(),
                [row[col] for row in expected_rows],
                msg=f"column mismatch: {col}",
            )
        for value in df["keywords"]:
            self.assertIsInstance(value, list)
            self.assertTrue(all(isinstance(k, str) for k in value))

    def test_07_matched_med_dict_contract(self):
        with MedicineRepository(conn=self.conn) as repo:
            for rec in self.records:
                med = repo.to_matched_med_dict(barcode=rec["barcode"])
                self.assertIsNotNone(med)
                self.assertEqual(
                    set(med.keys()),
                    {"barcode", "keywords", "drug_name", "active_ingredient",
                     "dosage", "uses", "contraindications"},
                )
                self.assertEqual(med["barcode"], rec["barcode"])
                self.assertEqual(med["drug_name"], rec["drug_name"])
                self.assertEqual(med["active_ingredient"], rec["active_ingredient"])
                self.assertEqual(med["dosage"], rec["dosage"])
                self.assertEqual(med["uses"], rec["uses"])
                self.assertEqual(med["contraindications"], rec["contraindications"])
                self.assertEqual(med["keywords"], rec["keywords"])
            self.assertIsNone(repo.to_matched_med_dict(barcode="0000000000000"))

    def test_08_phase_e_loader_and_json_file_unchanged(self):
        app_text = (APP_DIR / "app.py").read_text(encoding="utf-8")
        # Phase E: the loader supports SQLite behind MEDGUARD_DB_BACKEND.
        self.assertIn("MEDGUARD_DB_BACKEND", app_text)
        self.assertIn("from db.repository import MedicineRepository", app_text)
        self.assertIn("MedicineRepository(db_path=dataframe_path)", app_text)
        # The JSON backend and database.json stay in place.
        self.assertIn('db_path = os.path.join(os.path.dirname(__file__), "database.json")', app_text)
        self.assertEqual(
            sha256(APP_DIR / "database.json"), sha256(BACKUP_DIR / "database.json.bak")
        )
        # DEFAULT_DB_PATH points at the project folder.
        self.assertEqual(DEFAULT_DB_PATH, APP_DIR / "medguard.db")

    def test_09_parse_failure_keeps_raw_payload(self):
        """Uncertain ingredient text stays in the raw payload, no fake rows."""
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect(Path(tmp) / "edge.db")
            try:
                init_db(conn)
                synthetic = [{
                    "barcode": "8934567890123",
                    "keywords": ["herbal"],
                    "drug_name": "Herbal Blend",
                    "active_ingredient": "see package leaflet",
                    "dosage": "As directed.",
                    "uses": "General wellness.",
                    "contraindications": "None known.",
                }]
                summary = migrate(conn, synthetic, json_path="synthetic.json")
                self.assertEqual(summary["products_inserted"], 1)
                self.assertEqual(summary["product_ingredients_inserted"], 0)
                self.assertEqual(len(summary["unparsed_ingredients"]), 1)
                self.assertEqual(summary["unparsed_ingredients"][0]["part"], "see package leaflet")
                row = conn.execute(
                    "SELECT raw_payload FROM external_records WHERE entity_type = 'product'"
                ).fetchone()
                self.assertEqual(json.loads(row["raw_payload"]), synthetic[0])
                barcode = conn.execute("SELECT checksum_ok FROM barcodes").fetchone()
                # 8934567890123 has an invalid check digit: recorded, not repaired.
                self.assertEqual(barcode["checksum_ok"], 0)
                # A product with no parsed ingredients still keeps its legacy text.
                with MedicineRepository(conn=conn) as repo:
                    med = repo.to_matched_med_dict(barcode="8934567890123")
                self.assertEqual(med["active_ingredient"], "see package leaflet")
                self.assertEqual(med["drug_name"], "Herbal Blend")
            finally:
                conn.close()


class CliTests(unittest.TestCase):
    def test_01_dry_run_writes_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "dry_run.db"
            result = subprocess.run(
                [sys.executable, str(MIGRATE_SCRIPT), "--dry-run", "--db", str(db_path)],
                capture_output=True, text=True, cwd=str(APP_DIR),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertTrue(data["dry_run"])
            self.assertEqual(data["products_inserted"], 5)
            self.assertEqual(data["counts"]["products"], 5)
            self.assertEqual(data["counts"]["barcodes"], 5)
            self.assertFalse(db_path.exists())
            self.assertFalse(Path(str(db_path) + "-wal").exists())

    def test_02_cli_run_twice_no_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cli.db"
            args = [sys.executable, str(MIGRATE_SCRIPT), "--db", str(db_path)]
            first = subprocess.run(args, capture_output=True, text=True, cwd=str(APP_DIR))
            self.assertEqual(first.returncode, 0, first.stderr)
            first_data = json.loads(first.stdout)
            self.assertEqual(first_data["products_inserted"], 5)

            second = subprocess.run(args, capture_output=True, text=True, cwd=str(APP_DIR))
            self.assertEqual(second.returncode, 0, second.stderr)
            second_data = json.loads(second.stdout)
            self.assertEqual(second_data["products_inserted"], 0)
            self.assertEqual(second_data["counts"]["products"], 5)
            self.assertEqual(second_data["counts"]["barcodes"], 5)
            self.assertEqual(second_data["counts"]["sync_logs"], 2)
            self.assertTrue(db_path.exists())


if __name__ == "__main__":
    unittest.main()
