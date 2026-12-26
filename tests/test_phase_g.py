"""Regression tests for the Ac-Fast / DailyMed critical bug.

Run from the "MedGuard 2.0" folder:
    python -m unittest tests/test_phase_g.py -v
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import app as medguard_app  # noqa: E402
from db.connection import connect  # noqa: E402
from db.repository import MedicineRepository  # noqa: E402

REAL_DB = APP_DIR / "medguard.db"


class AcFastRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.db_path = cls.dir / "acfast.db"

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

    def _repo_df(self, path=REAL_DB):
        repo = MedicineRepository(db_path=str(path))
        try:
            return repo.to_legacy_dataframe()
        finally:
            repo.close()

    def test_01_ac_fast_found_by_exact_brand_name(self):
        df = self._repo_df()
        candidates = medguard_app.get_medicine_candidates("Ac-Fast", df)
        self.assertTrue(any("AC FAST" in c["drug_name"].upper() for c in candidates))

    def test_02_ac_fast_found_by_paracetamol_500_mg(self):
        df = self._repo_df()
        candidates = medguard_app.get_medicine_candidates("Paracetamol 500 mg", df)
        self.assertTrue(any("AC FAST" in c["drug_name"].upper() for c in candidates))

    def test_03_dailymed_set_id_retrievable(self):
        conn = connect(str(REAL_DB))
        try:
            row = conn.execute(
                "SELECT set_id FROM drug_labels WHERE set_id = ?",
                ("bf001b70-6164-1ec9-e053-2a95a90a1274",),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["set_id"], "bf001b70-6164-1ec9-e053-2a95a90a1274")
            er = conn.execute(
                "SELECT entity_key FROM external_records WHERE entity_key = ?",
                ("bf001b70-6164-1ec9-e053-2a95a90a1274",),
            ).fetchone()
            self.assertIsNotNone(er)
        finally:
            conn.close()

    def test_04_imported_unverified_candidates_labeled(self):
        df = self._repo_df()
        candidates = medguard_app.get_medicine_candidates("Ac-Fast", df)
        ac = [c for c in candidates if "AC FAST" in c["drug_name"].upper()][0]
        self.assertEqual(ac.get("verification_status"), "imported_unverified")

    def test_05_barcode_resolves_to_ac_fast_candidate(self):
        df = self._repo_df()
        med, mtype, conf, reason = medguard_app.match_medicine(
            [{"data": "7501385490217", "type": "EAN13"}],
            "Ac-Fast Paracetamol 500 mg",
            df,
        )
        self.assertIsNotNone(med)
        self.assertIn("AC FAST", str(med.get("drug_name", "")).upper())
        self.assertEqual(mtype, "BARCODE")

    def test_06_ndc_and_retail_barcode_not_confused(self):
        def _boom(*a, **k):
            raise AssertionError("NDC lookup called for retail barcode")

        df = self._repo_df()
        with mock.patch.object(medguard_app, "lookup_ndc_by_barcode", side_effect=_boom):
            med, mtype, conf, reason = medguard_app.match_medicine_extended(
                [{"data": "7501385490217", "type": "EAN13"}],
                "",
                df,
            )
        self.assertNotEqual(mtype, "NDC_MATCH")

    def test_07_backend_behavior_explicit(self):
        # Default is JSON.
        os.environ.pop("MEDGUARD_DB_BACKEND", None)
        medguard_app.st.cache_data.clear()
        df, source_name, _msg, _fb = medguard_app.load_medicine_database()
        self.assertEqual(source_name, "Local File")

        os.environ["MEDGUARD_DB_BACKEND"] = "sqlite"
        medguard_app.st.cache_data.clear()
        with mock.patch.object(medguard_app, "_get_sqlite_db_path",
                               return_value=str(self.db_path if self.db_path.exists() else REAL_DB)):
            # use a real existing db path
            pass
        # Just check sqlite path resolution with real db
        medguard_app.st.cache_data.clear()
        with mock.patch.object(medguard_app, "_get_sqlite_db_path",
                               return_value=str(REAL_DB)):
            df, source_name, _msg, _fb = medguard_app.load_medicine_database()
        self.assertEqual(source_name, "Local SQLite")

    def test_08_panadol_extra_false_positive_still_protected(self):
        df = self._repo_df()
        med, mtype, conf, reason = medguard_app.match_medicine(
            [], "Paracetamol 500 mg", df
        )
        self.assertIsNone(med)
        self.assertNotEqual(mtype, "PRODUCT_MATCH")
        self.assertLess(conf, 60)


if __name__ == "__main__":
    unittest.main()