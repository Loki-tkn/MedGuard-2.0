"""Phase E tests for the MedGuard database backend switch.

Run from the "MedGuard 2.0" folder:
    python -m unittest tests/test_phase_e.py -v
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import app as medguard_app  # noqa: E402
from db.connection import connect, init_db  # noqa: E402
from db.repository import LEGACY_COLUMN_ORDER, REQUIRED_COLUMNS, MedicineRepository  # noqa: E402
from scripts.migrate_database_json import load_records, migrate  # noqa: E402

JSON_PATH = APP_DIR / "database.json"
LEGACY_KEYS = {
    "barcode", "keywords", "drug_name", "active_ingredient", "dosage", "uses",
    "contraindications",
}


class _FakeResponse:
    def __init__(self, text="", json_data=None, status=200):
        self.text = text
        self._json = json_data
        self.status = status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    def json(self):
        return self._json


def _build_db(db_path: Path):
    records = load_records(JSON_PATH)
    conn = connect(db_path)
    try:
        init_db(conn)
        migrate(conn, records, json_path=str(JSON_PATH))
    finally:
        conn.close()
    return records


class PhaseEBackendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.db_path = cls.dir / "medguard.db"
        cls.records = _build_db(cls.db_path)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self._old_backend = os.environ.get("MEDGUARD_DB_BACKEND")
        os.environ.pop("MEDGUARD_DB_BACKEND", None)
        medguard_app.st.cache_data.clear()

    def tearDown(self):
        if self._old_backend is None:
            os.environ.pop("MEDGUARD_DB_BACKEND", None)
        else:
            os.environ["MEDGUARD_DB_BACKEND"] = self._old_backend
        medguard_app.st.cache_data.clear()

    def _load(self, backend=None, source_url=None, sqlite_path=None):
        if backend is None:
            os.environ.pop("MEDGUARD_DB_BACKEND", None)
        else:
            os.environ["MEDGUARD_DB_BACKEND"] = backend
        medguard_app.st.cache_data.clear()
        patches = []
        if sqlite_path is not None:
            patches.append(
                mock.patch.object(medguard_app, "_get_sqlite_db_path", return_value=str(sqlite_path))
            )
        for patch in patches:
            patch.start()
        try:
            return medguard_app.load_medicine_database(source_url=source_url)
        finally:
            for patch in reversed(patches):
                patch.stop()

    # ------------------------------------------------------------------
    # JSON backend
    # ------------------------------------------------------------------
    def test_01_json_backend_default_and_unchanged(self):
        df, source_name, status_msg, is_fallback = self._load()
        self.assertEqual(len(df), 5)
        self.assertEqual(list(df.columns), LEGACY_COLUMN_ORDER)
        self.assertEqual(list(df.columns), list(medguard_app.REQUIRED_COLUMNS))
        self.assertEqual(set(df.columns), set(REQUIRED_COLUMNS))
        self.assertFalse(is_fallback)
        self.assertEqual(source_name, "Local File")
        self.assertIn("database.json", status_msg)
        by_barcode = {row["barcode"]: row for _, row in df.iterrows()}
        for rec in self.records:
            row = by_barcode[rec["barcode"]]
            for col in ("drug_name", "active_ingredient", "dosage", "uses", "contraindications"):
                self.assertEqual(row[col], rec[col])
            self.assertEqual(row["keywords"], rec["keywords"])
            self.assertIsInstance(row["keywords"], list)

    def test_02_json_search_input_and_matched_dict(self):
        df, _, _, _ = self._load()
        self.assertEqual(len(df), 5)  # Sidebar record count.
        med, mtype, conf, _reason = medguard_app.match_medicine(
            [{"data": "8934567890123", "type": "EAN13"}], "", df
        )
        self.assertEqual(mtype, "BARCODE")
        self.assertEqual(conf, 100)
        self.assertEqual(set(med.keys()), LEGACY_KEYS)
        self.assertEqual(med["drug_name"], "Panadol Extra 500mg")
        self.assertIsInstance(med["keywords"], list)

        with MedicineRepository(db_path=self.db_path) as repo:
            repo_med = repo.to_matched_med_dict(barcode="8934567890123")
        self.assertEqual(set(repo_med.keys()), set(med.keys()))

    def test_03_unknown_backend_uses_json(self):
        with self.assertLogs("medguard", level="WARNING"):
            df, source_name, status_msg, is_fallback = self._load(backend="oracle")
        self.assertEqual(len(df), 5)
        self.assertEqual(source_name, "Local File")
        self.assertIn("database.json", status_msg)
        self.assertFalse(is_fallback)

    # ------------------------------------------------------------------
    # SQLite backend
    # ------------------------------------------------------------------
    def test_04_sqlite_backend_matches_json_backend(self):
        json_df, _, _, _ = self._load()
        sql_df, source_name, status_msg, is_fallback = self._load(
            backend="sqlite", sqlite_path=self.db_path
        )
        self.assertEqual(len(sql_df), 5)
        self.assertEqual(list(sql_df.columns), list(json_df.columns))
        self.assertEqual(source_name, "Local SQLite")
        self.assertIn("SQLite", status_msg)
        self.assertFalse(is_fallback)
        left = sql_df.sort_values("barcode").reset_index(drop=True)
        right = json_df.sort_values("barcode").reset_index(drop=True)
        for col in REQUIRED_COLUMNS:
            self.assertEqual(left[col].tolist(), right[col].tolist(), msg=f"column {col}")
        for value in sql_df["keywords"]:
            self.assertIsInstance(value, list)
            self.assertTrue(all(isinstance(k, str) for k in value))

    def test_05_sqlite_real_default_database_loads(self):
        real_db = Path(medguard_app._get_sqlite_db_path())
        self.assertTrue(real_db.exists(), f"missing {real_db}")
        with mock.patch.object(medguard_app, "_get_sqlite_db_path", return_value=str(real_db)):
            df, source_name, _, is_fallback = self._load(backend="sqlite")
        self.assertGreaterEqual(len(df), 5)
        barcodes = set(df["barcode"].astype(str))
        for code in ("8937004567890", "8934567890123", "8935001234567", "8938001122334", "8936009876543"):
            self.assertIn(code, barcodes)
        self.assertEqual(source_name, "Local SQLite")
        self.assertFalse(is_fallback)

    def test_06_sqlite_search_input_and_matched_dict(self):
        df, _, _, _ = self._load(backend="sqlite", sqlite_path=self.db_path)
        self.assertEqual(len(df), 5)  # Sidebar record count.
        med, mtype, conf, _reason = medguard_app.match_medicine(
            [{"data": "8938001122334", "type": "EAN13"}], "", df
        )
        self.assertEqual(mtype, "BARCODE")
        self.assertEqual(conf, 100)
        self.assertEqual(med["drug_name"], "Prilosec / Omeprazole 20mg")
        self.assertEqual(set(med.keys()), LEGACY_KEYS)
        with MedicineRepository(db_path=self.db_path) as repo:
            repo_med = repo.to_matched_med_dict(barcode="8938001122334")
        self.assertEqual(set(repo_med.keys()), LEGACY_KEYS)
        self.assertEqual(repo_med["keywords"], med["keywords"])

    # ------------------------------------------------------------------
    # Original active-ingredient text
    # ------------------------------------------------------------------
    def test_07_original_ingredient_text_comes_from_raw_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "raw.db"
            _build_db(db_path)
            conn = connect(db_path)
            try:
                # Remove the local label rows, so only raw_payload remains.
                conn.execute(
                    "DELETE FROM drug_labels WHERE label_id IN ("
                    " SELECT l.label_id FROM drug_labels l"
                    " JOIN data_sources ds ON ds.source_id = l.source_id"
                    " WHERE ds.source_code = 'LOCAL_JSON')"
                )
                # Change the raw record text to keep its exact formatting.
                row = conn.execute(
                    "SELECT external_id, raw_payload FROM external_records "
                    "WHERE entity_key = 'local_json:8934567890123'"
                ).fetchone()
                payload = json.loads(row["raw_payload"])
                exact_text = "  Paracetamol   500mg,  Caffeine 65mg  "
                payload["active_ingredient"] = exact_text
                conn.execute(
                    "UPDATE external_records SET raw_payload = ? WHERE external_id = ?",
                    (json.dumps(payload, ensure_ascii=False), row["external_id"]),
                )
                conn.commit()
                with MedicineRepository(conn=conn) as repo:
                    med = repo.to_matched_med_dict(barcode="8934567890123")
                self.assertEqual(med["active_ingredient"], exact_text)
            finally:
                conn.close()

    def test_08_migration_updates_local_label_text_on_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "label.db"
            conn = connect(db_path)
            try:
                init_db(conn)
                first = [{
                    "barcode": "8934567890123",
                    "keywords": ["a"],
                    "drug_name": "Test Drug",
                    "active_ingredient": "Old  text 500mg",
                    "dosage": "Old dose",
                    "uses": "Old use",
                    "contraindications": "Old warning",
                }]
                migrate(conn, first, json_path="first.json")
                second = [dict(first[0], active_ingredient="New  text 500mg", uses="New use")]
                migrate(conn, second, json_path="second.json")
                row = conn.execute(
                    "SELECT active_ingredient_text, usage_text FROM drug_labels"
                ).fetchone()
                self.assertEqual(row["active_ingredient_text"], "New  text 500mg")
                self.assertEqual(row["usage_text"], "New use")
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) AS n FROM drug_labels").fetchone()["n"], 1
                )
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Failure handling
    # ------------------------------------------------------------------
    def test_09_missing_sqlite_falls_back_to_json(self):
        missing = self.dir / "does_not_exist.db"
        with self.assertLogs("medguard", level="ERROR") as logs:
            df, source_name, status_msg, is_fallback = self._load(
                backend="sqlite", sqlite_path=missing
            )
        self.assertFalse(missing.exists())
        self.assertEqual(len(df), 5)
        self.assertEqual(list(df.columns), list(medguard_app.REQUIRED_COLUMNS))
        self.assertEqual(set(df.columns), set(REQUIRED_COLUMNS))
        self.assertEqual(source_name, "Local JSON Fallback")
        self.assertIn("SQLite read failed", status_msg)
        self.assertIn("database.json", status_msg)
        self.assertFalse(is_fallback)
        self.assertIn("SQLite backend failed", "\n".join(logs.output))

    def test_10_corrupted_sqlite_falls_back_to_json(self):
        bad = self.dir / "corrupt.db"
        bad.write_bytes(b"this is not a sqlite database\x00\x01\x02" * 50)
        with self.assertLogs("medguard", level="ERROR") as logs:
            df, source_name, status_msg, is_fallback = self._load(
                backend="sqlite", sqlite_path=bad
            )
        self.assertEqual(len(df), 5)
        self.assertEqual(source_name, "Local JSON Fallback")
        self.assertIn("SQLite read failed", status_msg)
        self.assertIn("database.json", status_msg)
        self.assertFalse(is_fallback)
        self.assertIn("SQLite backend failed", "\n".join(logs.output))

    def test_11_empty_sqlite_file_falls_back_to_json(self):
        empty = self.dir / "empty.db"
        empty.write_bytes(b"")
        with self.assertLogs("medguard", level="ERROR"):
            df, source_name, status_msg, is_fallback = self._load(
                backend="sqlite", sqlite_path=empty
            )
        self.assertEqual(len(df), 5)
        self.assertEqual(source_name, "Local JSON Fallback")
        self.assertIn("SQLite read failed", status_msg)
        self.assertFalse(is_fallback)

    # ------------------------------------------------------------------
    # Remote configuration
    # ------------------------------------------------------------------
    def test_12_remote_json_is_used_not_ignored(self):
        remote = {"medicines": [{
            "barcode": "4006381333931",
            "keywords": ["remote", "test"],
            "drug_name": "Remote Drug",
            "active_ingredient": "Remoteine 10mg",
            "dosage": "Once daily.",
            "uses": "Test use.",
            "contraindications": "None known.",
        }]}
        fake = _FakeResponse(json_data=remote)
        with mock.patch.object(medguard_app.requests, "get", return_value=fake) as get:
            df, source_name, status_msg, is_fallback = self._load(
                backend="sqlite",
                source_url="https://example.test/api/medicines.json",
                sqlite_path=self.db_path,
            )
        self.assertTrue(get.called)
        self.assertEqual(source_name, "Remote JSON API")
        self.assertEqual(status_msg, "Successfully fetched live data from remote JSON API.")
        self.assertFalse(is_fallback)
        self.assertEqual(len(df), 1)
        self.assertEqual(df.iloc[0]["barcode"], "4006381333931")
        self.assertEqual(df.iloc[0]["keywords"], ["remote", "test"])

    def test_13_remote_csv_is_used(self):
        csv_text = (
            "barcode,keywords,drug_name,active_ingredient,dosage,uses,contraindications\n"
            "\"4006381333931\",\"a,b\",Remote CSV Drug,Remoteine 10mg,Once daily,Test use,None\n"
        )
        fake = _FakeResponse(text=csv_text)
        with mock.patch.object(medguard_app.requests, "get", return_value=fake):
            df, source_name, status_msg, is_fallback = self._load(
                backend="json",
                source_url="https://docs.google.com/spreadsheets/d/abc/export?format=csv",
            )
        self.assertEqual(source_name, "Remote CSV / Google Sheets")
        self.assertFalse(is_fallback)
        self.assertEqual(len(df), 1)
        self.assertEqual(df.iloc[0]["drug_name"], "Remote CSV Drug")
        self.assertEqual(df.iloc[0]["keywords"], ["a", "b"])

    def test_14_remote_failure_falls_back_to_sqlite(self):
        with mock.patch.object(
            medguard_app.requests, "get", side_effect=ConnectionError("down")
        ):
            df, source_name, status_msg, is_fallback = self._load(
                backend="sqlite",
                source_url="https://example.test/api/medicines.json",
                sqlite_path=self.db_path,
            )
        self.assertTrue(is_fallback)
        self.assertEqual(source_name, "Local Fallback")
        self.assertIn("Remote fetch failed", status_msg)
        self.assertIn("medguard.db", status_msg)
        self.assertEqual(len(df), 5)

    # ------------------------------------------------------------------
    # Cache invalidation
    # ------------------------------------------------------------------
    def test_15_sqlite_update_invalidates_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cache.db"
            _build_db(db_path)
            with mock.patch.object(
                medguard_app, "_get_sqlite_db_path", return_value=str(db_path)
            ):
                os.environ["MEDGUARD_DB_BACKEND"] = "sqlite"
                medguard_app.st.cache_data.clear()
                first = medguard_app.load_medicine_database()
                self.assertEqual(len(first[0]), 5)
                self.assertNotIn("Updated Panadol Extra Long Name", first[0]["drug_name"].tolist())

                conn = sqlite3.connect(str(db_path))
                try:
                    conn.execute(
                        "UPDATE products SET product_name = 'Updated Panadol Extra Long Name' "
                        "WHERE product_id = 1"
                    )
                    conn.commit()
                finally:
                    conn.close()

                # Do not clear the cache. The new DB file state must be seen.
                second = medguard_app.load_medicine_database()
                self.assertIn("Updated Panadol Extra Long Name", second[0]["drug_name"].tolist())


if __name__ == "__main__":
    unittest.main()
