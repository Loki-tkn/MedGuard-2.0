"""Phase F tests: ingestion, data quality, matching and compatibility.

Run from the "MedGuard 2.0" folder:
    python -m unittest tests/test_phase_f.py -v

All HTTP tests use fake sessions. No network access is needed.
"""
import csv
import html
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import pandas as pd
import requests

APP_DIR = Path(__file__).resolve().parent.parent
import sys  # noqa: E402
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import app as medguard_app  # noqa: E402
from db.admin import get_admin_stats, get_sync_history  # noqa: E402
from db.connection import connect, init_db, utc_now  # noqa: E402
from db.matching import (  # noqa: E402
    extract_ocr_ingredients,
    find_ocr_match,
    parse_composition,
)
from db.repository import LEGACY_COLUMN_ORDER, REQUIRED_COLUMNS, MedicineRepository  # noqa: E402
from ingestion.base import FetchError, HttpClient, SourceAdapter, SyncContext  # noqa: E402
from ingestion.persist import ensure_source, persist_record  # noqa: E402
from ingestion.runner import run_sync, sync_one  # noqa: E402
from ingestion.search import (  # noqa: E402
    build_search_query,
    search_local_products,
    select_sources,
)
from ingestion.sources import get_adapter  # noqa: E402
from ingestion.sources.dailymed import DailyMedAdapter  # noqa: E402
from ingestion.sources.dav import DAVAdapter, dav_ingredients  # noqa: E402
from ingestion.sources.ema import EMAAdapter, read_xlsx_rows  # noqa: E402
from ingestion.sources.italy import AIFAItalyAdapter  # noqa: E402
from ingestion.sources.openfda import OpenFDAAdapter  # noqa: E402
from ingestion.sources.poland import PolandAdapter  # noqa: E402
from ingestion.sources.rxnorm import RxNormAdapter  # noqa: E402
from scripts.migrate_database_json import load_records, migrate  # noqa: E402

JSON_PATH = APP_DIR / "database.json"


# ---------------------------------------------------------------------------
# Test doubles and helpers
# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", headers=None):
        self.status_code = status_code
        self._json = json_data
        self.text = text
        self.headers = headers or {}
        if json_data is not None:
            self.content = json.dumps(json_data, ensure_ascii=False).encode("utf-8")
        else:
            self.content = str(text or "").encode("utf-8")

    def json(self):
        if self._json is None:
            raise ValueError("response has no JSON")
        return self._json


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append({
            "method": method, "url": url, "params": params,
            "json": json, "headers": headers, "timeout": timeout,
        })
        if not self.responses:
            raise AssertionError(f"unexpected HTTP request: {method} {url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def make_client(responses, *, sleep=None, max_retries=0, backoff_base=1.0, min_interval=0.0, clock=None):
    sleeps = []
    session = FakeSession(responses)
    client = HttpClient(
        min_interval=min_interval,
        session=session,
        sleep=sleep or (lambda seconds: sleeps.append(seconds)),
        clock=clock,
        max_retries=max_retries,
        backoff_base=backoff_base,
        timeout=5,
    )
    return client, session, sleeps


def fresh_db():
    conn = connect(":memory:")
    init_db(conn)
    return conn


def migrated_db(path):
    conn = connect(path)
    init_db(conn)
    migrate(conn, load_records(JSON_PATH), json_path=str(JSON_PATH))
    return conn


def dummy_adapter(code="TEST_SRC", display=None):
    class _Adapter(SourceAdapter):
        pass

    _Adapter.code = code
    _Adapter.display_name = display or code
    return _Adapter()


def label_item(set_id, brand, generic, active, ptype="HUMAN OTC DRUG",
               effective="20240101", ndc="1234-567", manufacturer="Test Pharma"):
    openfda = {
        "brand_name": [brand],
        "generic_name": [generic],
        "substance_name": [generic],
        "product_type": [ptype],
        "dosage_form": ["TABLET"],
        "route": ["ORAL"],
        "product_ndc": [ndc],
    }
    if manufacturer:
        openfda["manufacturer_name"] = [manufacturer]
    return {
        "id": f"label-{set_id}",
        "set_id": set_id,
        "effective_time": effective,
        "active_ingredient": active,
        "indications_and_usage": ["Use for fever."],
        "dosage_and_administration": ["Take every 6 hours."],
        "warnings": ["Liver warning."],
        "openfda": openfda,
    }


def _col_letter(index):
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def make_ema_xlsx_bytes():
    headers = [
        "Category", "Name of medicine", "EMA product number", "Medicine status",
        "International non-proprietary name (INN) / common name",
        "Active substance", "ATC code (human)", "Therapeutic indication",
        "Marketing authorisation developer / applicant / holder",
        "European Commission decision date", "Last updated date", "Medicine URL",
    ]
    data = [
        "Human", "Testopa", "EMEA/H/C/999999", "Authorised", "paracetamol",
        "paracetamol", "N02BE01", "Treatment of fever", "Test Pharma AG",
        "01/02/2024", "02/02/2024", "https://example.test/ema/testopa",
    ]
    strings = ["Generated report"]
    strings.extend(headers)
    strings.extend(value for value in data if value not in strings)
    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + "".join(f"<si><t>{html.escape(s)}</t></si>" for s in strings)
        + "</sst>"
    )

    def cell(ref, text):
        return f'<c r="{ref}" t="s"><v>{strings.index(text)}</v></c>'

    rows_xml = []
    rows_xml.append(f'<row r="1">{cell("A1", "Generated report")}</row>')
    header_cells = "".join(cell(f"{_col_letter(i)}9", h) for i, h in enumerate(headers))
    rows_xml.append(f'<row r="9">{header_cells}</row>')
    data_cells = "".join(cell(f"{_col_letter(i)}10", v) for i, v in enumerate(data))
    rows_xml.append(f'<row r="10">{data_cells}</row>')
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>" + "".join(rows_xml) + "</sheetData></worksheet>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", ss_xml)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buffer.getvalue()


SPL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<document xmlns="urn:hl7-org:v3">
  <title>Test SPL (Paracetamol) Tablet</title>
  <setId root="SET-1"/>
  <effectiveTime value="20240101"/>
  <code code="34391-3" displayName="HUMAN OTC DRUG"/>
  <manufacturedProduct>
    <manufacturerOrganization><name>SPL Pharma</name></manufacturerOrganization>
    <manufacturedProduct>
      <formCode displayName="TABLET"/>
      <routeCode displayName="ORAL"/>
      <ingredient classCode="ACTI">
        <quantity><numerator value="500" unit="mg"/></quantity>
        <ingredientSubstance><name>Acetaminophen</name></ingredientSubstance>
      </ingredient>
      <ingredient classCode="IACT">
        <ingredientSubstance><name>Lactose</name></ingredientSubstance>
      </ingredient>
    </manufacturedProduct>
  </manufacturedProduct>
  <section><title>INDICATIONS AND USAGE</title><text>For fever.</text></section>
  <section><title>DOSAGE AND ADMINISTRATION</title><text>Take 1 tablet.</text></section>
  <section><title>WARNINGS</title><text>Liver warning.</text></section>
</document>
"""

DAV_ITEM = {
    "id": 70001,
    "tenThuoc": "Test Panadol Extra",
    "soDangKy": "990000000001",
    "soDangKyCu": "",
    "isHetHan": False,
    "isDaRutSoDangKy": False,
    "isDuocPhep": False,
    "thongTinDangKyThuoc": {
        "ngayCapSoDangKy": "2024-01-10T00:00:00+07:00",
        "ngayHetHanSoDangKy": "2029-01-10T00:00:00+07:00",
        "soQuyetDinh": "100/QD-QLD",
        "dotCap": "10",
    },
    "thongTinThuocCoBan": {
        "hoatChatChinh": "Paracetamol, Caffeine",
        "hamLuong": "Paracetamol 500mg; Caffeine 65mg",
        "dangBaoChe": "Viên nén",
        "dongGoi": "Hộp 10 vỉ x 10 viên",
        "tieuChuan": "NSX",
        "tuoiTho": "36 tháng",
    },
    "congTyDangKy": {"tenCongTyDangKy": "Test Pharma VN", "nuocDangKy": "Việt Nam"},
    "congTySanXuat": {
        "tenCongTySanXuat": "Test Maker VN",
        "nuocSanXuat": "Việt Nam",
        "diaChiSanXuat": "Hanoi, Vietnam",
    },
}


# ---------------------------------------------------------------------------
# HTTP client tests
# ---------------------------------------------------------------------------
class HttpClientTests(unittest.TestCase):
    def test_retry_with_exponential_backoff(self):
        client, session, sleeps = make_client(
            [requests.exceptions.ConnectionError("down"), FakeResponse(json_data={"ok": True})],
            max_retries=2, backoff_base=1.0,
        )
        data = client.get_json("https://example.test/data")
        self.assertEqual(data, {"ok": True})
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(len(session.calls), 2)

    def test_retry_gives_up_and_raises(self):
        client, _session, sleeps = make_client(
            [FakeResponse(status_code=500), FakeResponse(status_code=503)],
            max_retries=1, backoff_base=2.0,
        )
        with self.assertRaises(FetchError):
            client.get_json("https://example.test/data")
        self.assertEqual(sleeps, [2.0])

    def test_rate_limiting_waits_between_requests(self):
        clock = [0.0]
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        client = HttpClient(
            min_interval=0.5,
            session=FakeSession([FakeResponse(json_data={}), FakeResponse(json_data={})]),
            sleep=fake_sleep,
            clock=lambda: clock[0],
            max_retries=0,
        )
        client.get_json("https://example.test/1")
        clock[0] += 0.1
        client.get_json("https://example.test/2")
        self.assertEqual(sleeps, [0.4])


# ---------------------------------------------------------------------------
# OpenFDA tests
# ---------------------------------------------------------------------------
class OpenFDATests(unittest.TestCase):
    def test_pagination_records_and_provenance(self):
        conn = fresh_db()
        try:
            adapter = OpenFDAAdapter()
            source_id = ensure_source(conn, adapter)
            items1 = [
                label_item("SET-A", "Brand A", "acetaminophen", ["Acetaminophen 325 mg"]),
                label_item("SET-B", "Brand B", "acetaminophen, caffeine",
                           ["Acetaminophen 500 mg", "Caffeine 65 mg"],
                           ptype="HUMAN PRESCRIPTION DRUG", ndc="2222-222"),
            ]
            items2 = [label_item("SET-C", "Supplement C", "vitamin c", ["Vitamin C 500 mg"],
                                 ptype="DIETARY SUPPLEMENT", ndc="3333-333")]
            client, session, _ = make_client([
                FakeResponse(json_data={"results": items1, "meta": {}}),
                FakeResponse(json_data={"results": items2, "meta": {}}),
            ])
            ctx = SyncContext(conn, client, source_id, limit=10, page_size=2, resource="label")
            records = list(adapter.iter_records(ctx))
            self.assertEqual(len(records), 3)
            self.assertEqual([c["params"]["skip"] for c in session.calls], [0, 2])
            self.assertEqual(records[0]["source_country"], "US")
            self.assertEqual(records[0]["product"]["product_category"], "otc_medicine")
            self.assertEqual(records[1]["product"]["product_category"], "prescription_medicine")
            self.assertEqual(records[2]["product"]["product_category"], "dietary_supplement")
            self.assertEqual(len(records[1]["ingredients"]), 2)
            self.assertEqual(records[1]["ingredients"][1]["strength_value"], 65.0)
            self.assertEqual(ctx.cursor_to, "2024-01-01")

            for record in records:
                action, reason = persist_record(conn, record, source_id)
                self.assertEqual(action, "inserted", reason)
            row = conn.execute(
                "SELECT source_country, record_hash, last_verified_at, verification_status "
                "FROM external_records WHERE entity_type = 'product' ORDER BY external_id LIMIT 1"
            ).fetchone()
            self.assertEqual(row["source_country"], "US")
            self.assertEqual(len(row["record_hash"]), 64)
            self.assertTrue(row["last_verified_at"])
            self.assertEqual(row["verification_status"], "imported_unverified")
            self.assertEqual(
                conn.execute("SELECT verification_status FROM products LIMIT 1").fetchone()[0],
                "imported_unverified",
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM labels" if False else
                             "SELECT COUNT(*) FROM drug_labels").fetchone()[0], 3
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM registrations").fetchone()[0], 3)
        finally:
            conn.close()

    def test_ndc_links_to_same_fda_product_by_ndc(self):
        conn = fresh_db()
        try:
            adapter = OpenFDAAdapter()
            source_id = ensure_source(conn, adapter)
            label = adapter.map_label(label_item("SET-X", "Brand X", "acetaminophen",
                                                 ["Acetaminophen 500 mg"], ndc="1111-222"))
            ndc_item = {
                "product_ndc": "1111-222",
                "brand_name": "Brand X",
                "generic_name": "acetaminophen",
                "labeler_name": "Test Pharma",
                "dosage_form": "TABLET",
                "route": ["ORAL"],
                "product_type": "HUMAN OTC DRUG",
                "active_ingredients": [{"name": "Acetaminophen", "strength": "500 mg"}],
                "packaging": [{"description": "100 tablets in 1 bottle"}],
            }
            ndc = adapter.map_ndc(ndc_item)
            self.assertEqual(ndc["ingredients"][0]["strength_value"], 500.0)
            self.assertEqual(persist_record(conn, label, source_id)[0], "inserted")
            self.assertEqual(persist_record(conn, ndc, source_id)[0], "updated")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], 1)
            linked = conn.execute(
                "SELECT COUNT(DISTINCT product_id) FROM external_records WHERE entity_type='product'"
            ).fetchone()[0]
            self.assertEqual(linked, 1)
        finally:
            conn.close()

    def test_recall_mapping(self):
        adapter = OpenFDAAdapter()
        record = adapter.map_recall({
            "recall_number": "D-0001-2024", "product_description": "Test drug",
            "reason_for_recall": "Wrong label", "status": "Ongoing",
            "recall_initiation_date": "20240101", "recalling_firm": "Test Pharma",
        })
        self.assertEqual(record["entity_type"], "recall")
        self.assertEqual(record["entity_key"], "D-0001-2024")
        self.assertEqual(record["raw_payload"]["recall_number"], "D-0001-2024")

    def test_repeated_and_incremental_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sync.db"
            adapter = OpenFDAAdapter()
            first_client, first_session, _ = make_client([
                FakeResponse(json_data={"results": [
                    label_item("SET-R", "Repeatol", "acetaminophen",
                               ["Acetaminophen 500 mg"]),
                ], "meta": {}}),
            ])
            first = run_sync(
                db_path=db_path, sources=["openfda"], query="paracetamol", limit=10,
                resource="label", client=first_client,
            )
            self.assertEqual(first["status"], "success")
            result = first["results"][0]
            self.assertEqual(result["records_inserted"], 1)
            self.assertEqual(result["records_fetched"], 1)
            self.assertEqual(result["cursor_to"], "2024-01-01")

            # Repeated sync: same payload is skipped, not duplicated.
            second_client, second_session, _ = make_client([
                FakeResponse(json_data={"results": [
                    label_item("SET-R", "Repeatol", "acetaminophen", ["Acetaminophen 500 mg"]),
                ], "meta": {}}),
            ])
            second = run_sync(
                db_path=db_path, sources=["openfda"], query="paracetamol", limit=10,
                resource="label", client=second_client,
            )
            result2 = second["results"][0]
            self.assertEqual(result2["records_skipped"], 1)
            self.assertEqual(result2["records_inserted"], 0)
            self.assertEqual(result2["records_updated"], 0)
            self.assertEqual(result2["cursor_from"], "2024-01-01")
            search = second_session.calls[0]["params"]["search"]
            self.assertIn("effective_time:[20240101 TO *]", search)

            # Changed payload updates the record. Missing fields do not erase data.
            third_client, _third_session, _ = make_client([
                FakeResponse(json_data={"results": [
                    label_item("SET-R", "Repeatol Plus", "acetaminophen",
                               ["Acetaminophen 500 mg"], manufacturer=""),
                ], "meta": {}}),
            ])
            # Remove dosage form from the changed record to test merge protection.
            label = label_item("SET-R", "Repeatol Plus", "acetaminophen", ["Acetaminophen 500 mg"], manufacturer="")
            del label["openfda"]["dosage_form"]
            third_client.session.responses[0] = FakeResponse(
                json_data={"results": [label], "meta": {}}
            )
            third = run_sync(
                db_path=db_path, sources=["openfda"], query="paracetamol", limit=10,
                resource="label", client=third_client,
            )
            result3 = third["results"][0]
            self.assertEqual(result3["records_updated"], 1)
            conn = connect(db_path)
            try:
                row = conn.execute(
                    "SELECT product_name, dosage_form, manufacturer_name FROM products"
                ).fetchone()
                self.assertEqual(row["product_name"], "Repeatol Plus")
                self.assertEqual(row["dosage_form"], "TABLET")
                self.assertEqual(row["manufacturer_name"], "Test Pharma")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], 1)
                logs = conn.execute(
                    "SELECT status, records_inserted, records_updated, records_skipped "
                    "FROM sync_logs ORDER BY sync_id"
                ).fetchall()
                self.assertEqual([r["status"] for r in logs], ["success", "success", "success"])
                self.assertEqual(len(logs), 3)
                stats = get_admin_stats(conn)
                self.assertEqual(stats["totals"]["products"], 1)
                self.assertIsNotNone(stats["last_success"])
                self.assertTrue(stats["by_source"])
                self.assertTrue(stats["by_category"])
                self.assertTrue(get_sync_history(conn))
            finally:
                conn.close()

    def test_dry_run_does_not_change_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "preview.db"
            conn = connect(db_path)
            init_db(conn)
            conn.close()
            client, _session, _ = make_client([
                FakeResponse(json_data={"results": [
                    label_item("SET-D", "Dry Runol", "acetaminophen", ["Acetaminophen 500 mg"]),
                ], "meta": {}}),
            ])
            result = run_sync(
                db_path=db_path, sources=["openfda"], query="paracetamol", limit=10,
                resource="label", dry_run=True, client=client,
            )
            self.assertTrue(result["dry_run"])
            self.assertEqual(result["totals"]["records_inserted"], 1)
            conn = connect(db_path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sync_logs").fetchone()[0], 0)
            finally:
                conn.close()


# ---------------------------------------------------------------------------
# Adapter tests: DailyMed, DAV, EMA, Italy, RxNorm, Poland
# ---------------------------------------------------------------------------
class AdapterTests(unittest.TestCase):
    def test_dailymed_spl_parsing_and_persist(self):
        conn = fresh_db()
        try:
            adapter = DailyMedAdapter()
            source_id = ensure_source(conn, adapter)
            client, _session, _ = make_client([FakeResponse(text=SPL_XML)])
            ctx = SyncContext(conn, client, source_id, limit=5)
            record = adapter._build_record(
                ctx, {"setid": "SET-1", "title": "Test SPL (Paracetamol) Tablet",
                      "published_date": "Jan 02, 2024"}, {}
            )
            record.pop("_cursor", None)
            self.assertEqual(record["entity_key"], "SET-1")
            self.assertEqual(record["product"]["manufacturer_name"], "SPL Pharma")
            self.assertEqual(record["product"]["dosage_form"], "TABLET")
            self.assertEqual(record["product"]["route"], "ORAL")
            self.assertEqual(record["product"]["product_category"], "otc_medicine")
            names = [i["ingredient_name"] for i in record["ingredients"]]
            self.assertEqual(names, ["Acetaminophen"])
            self.assertEqual(record["ingredients"][0]["strength_value"], 500.0)
            self.assertEqual(record["ingredients"][0]["strength_unit"], "mg")
            self.assertIn("For fever", record["label"]["usage_text"])
            self.assertEqual(persist_record(conn, record, source_id)[0], "inserted")
            row = conn.execute(
                "SELECT active_ingredient_text, usage_text FROM drug_labels"
            ).fetchone()
            self.assertIn("Acetaminophen 500 mg", row["active_ingredient_text"])
        finally:
            conn.close()

    def test_dav_mapping_and_pagination(self):
        adapter = DAVAdapter()
        record = adapter.map_item(DAV_ITEM)
        self.assertEqual(record["product"]["product_name"], "Test Panadol Extra")
        self.assertEqual(record["source_country"], "VN")
        self.assertEqual(record["product"]["product_category"], "unknown")
        self.assertEqual(len(record["ingredients"]), 2)
        self.assertEqual(record["ingredients"][0]["ingredient_name"], "Paracetamol")
        self.assertEqual(record["ingredients"][0]["strength_value"], 500.0)
        self.assertEqual(record["ingredients"][1]["ingredient_name"], "Caffeine")
        self.assertEqual(record["ingredients"][1]["strength_value"], 65.0)
        reg = record["registrations"][0]
        self.assertEqual(reg["registration_number"], "990000000001")
        self.assertEqual(reg["authority"], "DAV")
        self.assertEqual(reg["status"], "active")
        self.assertEqual(reg["issued_date"], "2024-01-10")
        self.assertEqual(record["raw_payload"], DAV_ITEM)

        # Ratio context: 5 ml description + '250mg' must not become 250 mg.
        items = dav_ingredients("Mỗi 5ml hỗn dịch chứa Paracetamol", "250mg")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["ingredient_name"], "Paracetamol")
        self.assertIsNone(items[0]["strength_value"])

        conn = fresh_db()
        try:
            source_id = ensure_source(conn, adapter)
            item2 = dict(DAV_ITEM, id=70000, tenThuoc="Second Drug", soDangKy="990000000002")
            item3 = dict(DAV_ITEM, id=69999, tenThuoc="Third Drug", soDangKy="990000000003")
            client, session, _ = make_client([
                FakeResponse(json_data={"result": {"totalCount": 3, "items": [DAV_ITEM, item2]}}),
                FakeResponse(json_data={"result": {"totalCount": 3, "items": [item3]}}),
                FakeResponse(json_data={"result": {"totalCount": 3, "items": [DAV_ITEM, item2]}}),
            ])
            ctx = SyncContext(conn, client, source_id, limit=10, page_size=2)
            records = list(adapter.iter_records(ctx))
            self.assertEqual(len(records), 3)
            self.assertEqual(ctx.cursor_to, "70001")
            self.assertEqual(session.calls[0]["json"]["maxResultCount"], 2)
            self.assertEqual(session.calls[1]["json"]["skipCount"], 2)
            ctx2 = SyncContext(conn, client, source_id, limit=10, page_size=2, since="70001")
            self.assertEqual(list(adapter.iter_records(ctx2)), [])
        finally:
            conn.close()

    def test_ema_xlsx_and_mapping(self):
        content = make_ema_xlsx_bytes()
        rows, _generated = read_xlsx_rows(content)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["Name of medicine"], "Testopa")
        adapter = EMAAdapter()
        record = adapter.map_row(row)
        self.assertEqual(record["entity_key"], "EMEA/H/C/999999")
        self.assertEqual(record["source_country"], "EU")
        self.assertEqual(record["product"]["manufacturer_name"], "Test Pharma AG")
        self.assertEqual(record["registration_status"] if "registration_status" in record else
                         record["registrations"][0]["status"], "active")
        self.assertEqual(record["registrations"][0]["issued_date"], "2024-02-01")
        self.assertEqual(record["label"]["label_version_date"], "2024-02-02")
        self.assertEqual(record["ingredients"][0]["ingredient_name"], "paracetamol")
        self.assertEqual(record["ingredients"][0]["atc_code"], "N02BE01")
        self.assertEqual(record["product"]["product_category"], "unknown")
        self.assertEqual(record["label"]["usage_text"], "Treatment of fever")

    def test_italy_aifa_mapping_and_strength_rules(self):
        adapter = AIFAItalyAdapter()
        row = {
            "CODICE_AIC": "012745028", "DENOMINAZIONE": "TACHIPIRINA",
            "DESCRIZIONE": "500 MG COMPRESSE-10 COMPRESSE", "RAGIONE_SOCIALE": "Test Maker SPA",
            "STATO_AMMINISTRATIVO": "Autorizzata",
            "FORNITURA": "Medicinali non soggetti a prescrizione medica ma non da banco",
            "FORMA": "Compressa", "PA_ASSOCIATI": "PARACETAMOLO",
            "TIPO_PROCEDURA": "Procedura Nazionale",
            "LINK_RCP": "https://example.test/rcp",
        }
        pa_rows = [{"PRINCIPIO_ATTIVO": "PARACETAMOLO"}]
        record = adapter.map_row(row, pa_rows)
        self.assertEqual(record["source_country"], "IT")
        self.assertEqual(record["product"]["product_category"], "otc_medicine")
        self.assertEqual(record["product"]["dosage_form"], "Compressa")
        self.assertEqual(record["ingredients"][0]["strength_value"], 500.0)
        self.assertEqual(record["ingredients"][0]["strength_unit"], "mg")
        self.assertEqual(record["registrations"][0]["registration_number"], "012745028")
        self.assertEqual(record["registrations"][0]["authority"], "AIFA")
        self.assertEqual(record["registrations"][0]["status"], "active")

        # Combination product: no leading strength guessing.
        combo_row = dict(row, DESCRIZIONE="500 MG/30 MG COMPRESSE", PA_ASSOCIATI="PARACETAMOLO, CAFFEINA")
        combo = adapter.map_row(
            combo_row,
            [{"PRINCIPIO_ATTIVO": "PARACETAMOLO"}, {"PRINCIPIO_ATTIVO": "CAFFEINA"}],
        )
        self.assertEqual(len(combo["ingredients"]), 2)
        self.assertIsNone(combo["ingredients"][0]["strength_value"])
        self.assertIsNone(combo["ingredients"][1]["strength_value"])

        # Missing dosage form stays None.
        missing_form = adapter.map_row(dict(row, FORMA=""), pa_rows)
        self.assertIsNone(missing_form["product"]["dosage_form"])

    def test_rxnorm_normalization_and_synonyms(self):
        conn = fresh_db()
        try:
            migrate(conn, load_records(JSON_PATH), json_path=str(JSON_PATH))
            product_count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            adapter = RxNormAdapter()
            source_id = ensure_source(conn, adapter)
            related = {
                "relatedGroup": {"conceptGroup": [
                    {"tty": "IN", "conceptProperties": [
                        {"rxcui": "161", "name": "acetaminophen", "tty": "IN"},
                    ]},
                    {"tty": "MIN", "conceptProperties": [
                        {"rxcui": "999", "name": "acetaminophen / doxylamine", "tty": "MIN"},
                    ]},
                ]}
            }
            brands = {
                "brandGroup": {"conceptProperties": [
                    {"rxcui": "1013857", "name": "Little Fevers", "tty": "BN"},
                ]}
            }
            client, session, _ = make_client([
                FakeResponse(json_data={"idGroup": {"rxnormId": ["161"]}}),
                FakeResponse(json_data=related),
                FakeResponse(json_data=brands),
            ])
            ctx = SyncContext(conn, client, source_id, query="paracetamol", limit=5)
            records = list(adapter.iter_records(ctx))
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record["entity_type"], "ingredient")
            self.assertEqual(record["entity_key"], "161")
            synonyms = [s["text"] for s in record["ingredient"]["synonyms"]]
            self.assertIn("acetaminophen", synonyms)
            self.assertIn("Little Fevers", synonyms)
            self.assertNotIn("acetaminophen / doxylamine", synonyms)
            self.assertEqual(persist_record(conn, record, source_id)[0], "updated")

            ingredient = conn.execute(
                "SELECT ingredient_id, rxcui FROM ingredients WHERE normalized_name = 'paracetamol'"
            ).fetchone()
            self.assertEqual(ingredient["rxcui"], "161")
            syn_rows = conn.execute(
                "SELECT synonym, synonym_type FROM ingredient_synonyms WHERE ingredient_id = ?",
                (ingredient["ingredient_id"],),
            ).fetchall()
            pairs = {(r["synonym"], r["synonym_type"]) for r in syn_rows}
            self.assertIn(("acetaminophen", "ingredient"), pairs)
            self.assertIn(("Little Fevers", "brand"), pairs)
            self.assertNotIn(("acetaminophen / doxylamine", "ingredient"), pairs)
            # RxNorm is terminology only: no products added.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], product_count)
            self.assertEqual(session.calls[0]["params"]["name"], "paracetamol")
        finally:
            conn.close()

    def test_poland_manual_file_and_unreachable_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "rpl.csv"
            with open(csv_path, "w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle, delimiter=";")
                writer.writerow([
                    "Numer pozwolenia", "Nazwa produktu leczniczego",
                    "Nazwa powszechnie stosowana", "Postać farmaceutyczna", "Moc",
                    "Podmiot odpowiedzialny", "Status", "Kod ATC",
                ])
                writer.writerow([
                    "PL-0001", "Testopol", "testine", "Kapsułka", "100 mg",
                    "Test Pharma PL", "Aktualny", "A01AA01",
                ])
            adapter = PolandAdapter()
            conn = fresh_db()
            try:
                source_id = ensure_source(conn, adapter)
                client, _session, _ = make_client([])
                ctx = SyncContext(conn, client, source_id, limit=5, file=str(csv_path))
                records = list(adapter.iter_records(ctx))
                self.assertEqual(len(records), 1)
                record = records[0]
                self.assertEqual(record["product"]["product_name"], "Testopol")
                self.assertEqual(record["source_country"], "PL")
                self.assertEqual(record["registrations"][0]["registration_number"], "PL-0001")
                self.assertEqual(record["registrations"][0]["status"], "active")
            finally:
                conn.close()

            conn = fresh_db()
            try:
                source_id = ensure_source(conn, adapter)
                client, _session, _ = make_client(
                    [requests.exceptions.ConnectionError("timeout")], max_retries=0
                )
                ctx = SyncContext(conn, client, source_id, limit=5)
                with mock.patch.dict(os.environ, {"MEDGUARD_CACHE_DIR": tmp}):
                    with self.assertRaises(FetchError) as caught:
                        list(adapter.iter_records(ctx))
                self.assertIn("--file", str(caught.exception))
            finally:
                conn.close()


# ---------------------------------------------------------------------------
# Persistence, provenance, data quality and failure safety
# ---------------------------------------------------------------------------
class PersistenceAndQualityTests(unittest.TestCase):
    def _record(self, entity_key, name, active, **kwargs):
        product = {
            "product_name": name,
            "brand_name": kwargs.pop("brand_name", None),
            "generic_name": kwargs.pop("generic_name", None),
            "product_category": kwargs.pop("product_category", "unknown"),
            "dosage_form": kwargs.pop("dosage_form", None),
            "route": None,
            "manufacturer_name": kwargs.pop("manufacturer_name", None),
            "country_code": kwargs.pop("country_code", "US"),
            "pack_description": None,
        }
        from db.normalize import parse_active_ingredients
        items, _ = parse_active_ingredients(active)
        ingredients = []
        for item in items:
            entry = dict(item)
            entry["synonyms"] = kwargs.pop("ingredient_synonyms", []) if not ingredients else []
            ingredients.append(entry)
        return {
            "entity_type": "product",
            "entity_key": entity_key,
            "source_url": "https://example.test/" + entity_key,
            "source_country": product["country_code"],
            "match_method": "test",
            "product": product,
            "ingredients": ingredients,
            "aliases": kwargs.pop("aliases", []),
            "barcodes": kwargs.pop("barcodes", []),
            "registrations": kwargs.pop("registrations", []),
            "label": {
                "title": name,
                "active_ingredient_text": active,
                "usage_text": kwargs.pop("usage_text", None),
                "dosage_text": None,
                "warnings_text": None,
                "label_version_date": None,
                "source_url": "https://example.test/" + entity_key,
            },
            "raw_payload": kwargs.pop("raw_payload", {"name": name, "active": active}),
        }

    def test_barcode_provenance_across_and_within_sources(self):
        conn = fresh_db()
        try:
            src_a = dummy_adapter("SRC_A")
            src_b = dummy_adapter("SRC_B")
            sid_a = ensure_source(conn, src_a)
            sid_b = ensure_source(conn, src_b)
            rec_a = self._record(
                "a1", "Product A", "Paracetamol 500mg", country_code="US",
                barcodes=[{"code": "8934567890123", "symbology": None}],
            )
            rec_b = self._record(
                "b1", "Product B", "Paracetamol 500mg", country_code="VN",
                barcodes=[{"code": "8934567890123", "symbology": None}],
            )
            self.assertEqual(persist_record(conn, rec_a, sid_a)[0], "inserted")
            self.assertEqual(persist_record(conn, rec_b, sid_b)[0], "inserted")
            rows = conn.execute(
                "SELECT code, source_id, verification_status, checksum_ok FROM barcodes "
                "ORDER BY barcode_id"
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["code"], "8934567890123")
            self.assertEqual(rows[1]["code"], "8934567890123")
            self.assertEqual({r["source_id"] for r in rows}, {sid_a, sid_b})
            self.assertEqual({r["verification_status"] for r in rows}, {"imported_unverified"})
            self.assertEqual(rows[0]["checksum_ok"], 0)  # recorded, never repaired
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], 2)

            # Same source, same code, new record: duplicate observation is blocked.
            rec_a2 = self._record(
                "a2", "Product A2", "Paracetamol 500mg", country_code="US",
                barcodes=[{"code": "8934567890123", "symbology": None}],
            )
            stats = {}
            action, _reason = persist_record(conn, rec_a2, sid_a, stats=stats)
            self.assertEqual(action, "inserted")
            self.assertEqual(stats.get("duplicate_barcodes"), 1)
            # One observation row per source; the duplicate from the same source is blocked.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM barcodes").fetchone()[0], 2)
        finally:
            conn.close()

    def test_invalid_and_incomplete_records(self):
        conn = fresh_db()
        try:
            source_id = ensure_source(conn, dummy_adapter())
            invalid = {"entity_type": "product", "entity_key": "bad1",
                       "product": {"product_name": ""}, "raw_payload": {}}
            action, reason = persist_record(conn, invalid, source_id)
            self.assertEqual(action, "skipped")
            self.assertIn("invalid", reason)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], 0)

            incomplete = self._record("incomplete", "Liquid Med", "Paracetamol 500mg/5ml")
            action, reason = persist_record(conn, incomplete, source_id)
            self.assertEqual(action, "inserted", reason)
            row = conn.execute(
                "SELECT dosage_form, strength_signature, dedupe_key, product_category "
                "FROM products"
            ).fetchone()
            self.assertIsNone(row["dosage_form"])
            self.assertIsNone(row["strength_signature"])
            self.assertIsNone(row["dedupe_key"])
            self.assertEqual(row["product_category"], "unknown")
            # Uncertain ratio is not turned into a wrong ingredient strength.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM product_ingredients").fetchone()[0], 0)
            raw = conn.execute("SELECT raw_payload FROM external_records").fetchone()[0]
            self.assertEqual(json.loads(raw), incomplete["raw_payload"])
        finally:
            conn.close()

    def test_combination_single_salt_synonyms_and_manufacturers(self):
        conn = fresh_db()
        try:
            source_id = ensure_source(conn, dummy_adapter())
            combo = self._record(
                "combo", "Combo Brand", "Paracetamol 500 mg, Caffeine 65 mg",
                dosage_form="tablet", manufacturer_name="Maker One",
            )
            single = self._record(
                "single", "Single Brand", "Paracetamol 500 mg",
                dosage_form="tablet", manufacturer_name="Maker Two",
                ingredient_synonyms=[{"text": "Acetaminophen", "type": "ingredient"}],
            )
            self.assertEqual(persist_record(conn, combo, source_id)[0], "inserted")
            self.assertEqual(persist_record(conn, single, source_id)[0], "inserted")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], 2)
            ingredient_counts = [
                (row["product_name"], row["n"]) for row in conn.execute(
                    "SELECT p.product_name, COUNT(pi.product_ingredient_id) AS n "
                    "FROM products p JOIN product_ingredients pi ON pi.product_id = p.product_id "
                    "GROUP BY p.product_id ORDER BY p.product_name"
                ).fetchall()
            ]
            self.assertEqual(ingredient_counts, [("Combo Brand", 2), ("Single Brand", 1)])

            salt = self._record(
                "salt", "Salt Brand", "Cetirizine Dihydrochloride 10 mg",
                dosage_form="tablet", manufacturer_name="Maker Three",
            )
            self.assertEqual(persist_record(conn, salt, source_id)[0], "inserted")
            salt_row = conn.execute(
                "SELECT i.inn_name, pi.salt_or_form, pi.strength_value, pi.strength_unit "
                "FROM product_ingredients pi JOIN ingredients i ON i.ingredient_id = pi.ingredient_id "
                "JOIN products p ON p.product_id = pi.product_id WHERE p.product_name = 'Salt Brand'"
            ).fetchone()
            self.assertEqual(salt_row["inn_name"], "Cetirizine")
            self.assertEqual(salt_row["salt_or_form"], "Dihydrochloride")
            self.assertEqual(salt_row["strength_value"], 10.0)
            self.assertEqual(salt_row["strength_unit"], "mg")

            syn = conn.execute(
                "SELECT synonym, synonym_type FROM ingredient_synonyms "
                "WHERE normalized_synonym = 'acetaminophen'"
            ).fetchone()
            self.assertIsNotNone(syn)

            # Same name and composition, different manufacturer: still separate.
            same_other_maker = self._record(
                "other-maker", "Single Brand", "Paracetamol 500 mg",
                dosage_form="tablet", manufacturer_name="Maker Four",
            )
            persist_record(conn, same_other_maker, source_id)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], 4)
            makers = {
                row["manufacturer_name"] for row in conn.execute(
                    "SELECT manufacturer_name FROM products WHERE product_name = 'Single Brand'"
                ).fetchall()
            }
            self.assertEqual(makers, {"Maker Two", "Maker Four"})
        finally:
            conn.close()

    def test_failed_sync_keeps_existing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fail.db"
            conn = migrated_db(db_path)
            conn.close()
            before = None

            class _PartialAdapter(SourceAdapter):
                code = "PARTIAL"
                display_name = "Partial test source"
                min_interval = 0
                default_limit = 10

                def iter_records(self, ctx):
                    yield {
                        "entity_type": "product", "entity_key": "partial-1",
                        "source_url": "https://example.test/p1", "source_country": "US",
                        "product": {
                            "product_name": "Partial Product",
                            "product_category": "otc_medicine",
                            "dosage_form": "tablet",
                        },
                        "ingredients": [], "aliases": [], "barcodes": [],
                        "registrations": [],
                        "label": {"title": "Partial Product"},
                        "raw_payload": {"id": 1},
                    }
                    raise FetchError("page 2 failed")

            conn = connect(db_path)
            try:
                before = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
                summary = sync_one(conn, _PartialAdapter(), limit=10, client=make_client([])[0])
                self.assertEqual(summary["status"], "partial")
                self.assertEqual(summary["records_inserted"], 1)
                self.assertTrue(summary["errors"])
                # Existing records are intact; committed partial record stays.
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], before + 1)
                log = conn.execute(
                    "SELECT status, error_text, records_inserted FROM sync_logs "
                    "WHERE action = 'sync_partial' ORDER BY sync_id DESC LIMIT 1"
                ).fetchone()
                self.assertEqual(log["status"], "partial")
                self.assertIn("page 2 failed", log["error_text"])
                self.assertEqual(log["records_inserted"], 1)

                class _FailAdapter(SourceAdapter):
                    code = "FAILING"
                    display_name = "Failing test source"
                    min_interval = 0
                    default_limit = 10

                    def iter_records(self, ctx):
                        raise FetchError("API down")
                        yield  # pragma: no cover

                summary2 = sync_one(conn, _FailAdapter(), limit=10, client=make_client([])[0])
                self.assertEqual(summary2["status"], "failed")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], before + 1)
                failed_count = conn.execute(
                    "SELECT COUNT(*) FROM sync_logs WHERE status = 'failed'"
                ).fetchone()[0]
                self.assertEqual(failed_count, 1)
            finally:
                conn.close()


# ---------------------------------------------------------------------------
# Search, matching and compatibility tests
# ---------------------------------------------------------------------------
class MatchingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.db_path = cls.dir / "match.db"
        conn = migrated_db(cls.db_path)
        cls.conn = conn
        cls.df = MedicineRepository(conn=conn).to_legacy_dataframe()

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        cls.tmp.cleanup()

    def test_paracetamol_500_mg_does_not_match_panadol_extra(self):
        med, match_type, confidence, reason = medguard_app.match_medicine(
            [], "Paracetamol 500 mg", self.df
        )
        self.assertIsNone(med)
        self.assertNotEqual(match_type, "PRODUCT_MATCH")
        self.assertLess(confidence, 60)
        self.assertIn("not product identity", reason.lower())
        candidates = medguard_app.get_medicine_candidates("Paracetamol 500 mg", self.df)
        self.assertTrue(candidates)
        for cand in candidates:
            self.assertNotEqual(cand["confidence"], 100)
            self.assertLessEqual(cand["confidence"], 55)

    def test_acetaminophen_synonym_also_not_product_identity(self):
        med, match_type, confidence, _reason = medguard_app.match_medicine(
            [], "Acetaminophen 500 mg", self.df
        )
        self.assertIsNone(med)
        self.assertNotEqual(match_type, "PRODUCT_MATCH")
        self.assertLessEqual(confidence, 55)

    def test_exact_product_match_still_works(self):
        med, match_type, confidence, reason = medguard_app.match_medicine(
            [], "Panadol Extra 500mg Paracetamol 500mg Caffeine 65mg", self.df
        )
        self.assertIsNotNone(med)
        self.assertEqual(med["drug_name"], "Panadol Extra 500mg")
        self.assertEqual(match_type, "PRODUCT_MATCH")
        self.assertGreaterEqual(confidence, 90)
        self.assertLess(confidence, 100)
        self.assertIn("Product identity match", reason)

        # Product name without OCR ingredient text is still a product match,
        # but never 100% (only barcode can be 100%).
        med2, match_type2, confidence2, _ = medguard_app.match_medicine(
            [], "Panadol Extra 500 mg", self.df
        )
        self.assertIsNotNone(med2)
        self.assertEqual(match_type2, "PRODUCT_MATCH")
        self.assertLess(confidence2, 100)

    def test_combination_and_single_products_stay_distinct(self):
        rows = [
            {"barcode": "1", "keywords": [], "drug_name": "BrandCombo",
             "active_ingredient": "Paracetamol 500mg, Caffeine 65mg"},
            {"barcode": "2", "keywords": [], "drug_name": "BrandSingle",
             "active_ingredient": "Paracetamol 500mg"},
        ]
        result = find_ocr_match(rows, "BrandCombo Paracetamol 500 mg Caffeine 65 mg")
        self.assertIsNotNone(result["match"])
        self.assertEqual(result["match"]["barcode"], "1")
        self.assertEqual(result["confidence"], 95)

        # OCR without a brand name: ingredient candidates only, never identity.
        result2 = find_ocr_match(rows, "Paracetamol 500 mg Caffeine 65 mg")
        self.assertIsNone(result2["match"])
        self.assertIn(result2["match_type"], ("INGREDIENT_ONLY", "UNCERTAIN"))
        self.assertTrue(result2["candidates"])
        self.assertTrue(all(c["confidence"] <= 55 for c in result2["candidates"]))

    def test_strength_conflict_blocks_identity(self):
        rows = [
            {"barcode": "1", "keywords": [], "drug_name": "BrandStrong",
             "active_ingredient": "Paracetamol 1000mg"},
        ]
        result = find_ocr_match(rows, "Paracetamol 500 mg")
        self.assertIsNone(result["match"])
        self.assertEqual(result["match_type"], "UNCERTAIN")
        self.assertLess(result["confidence"], 60)

    def test_barcode_match_still_works(self):
        med, match_type, confidence, reason = medguard_app.match_medicine(
            [{"data": "8934567890123", "type": "EAN13"}], "", self.df
        )
        self.assertEqual(match_type, "BARCODE")
        self.assertEqual(confidence, 100)
        self.assertEqual(med["drug_name"], "Panadol Extra 500mg")
        self.assertIn("Exact Barcode Match", reason)

    def test_unknown_product_is_not_counterfeit(self):
        med, match_type, confidence, reason = medguard_app.match_medicine(
            [], "Zzzunknown 999 mg", self.df
        )
        self.assertIsNone(med)
        self.assertEqual(confidence, 0)
        self.assertNotIn("counterfeit product", reason.lower())
        result = search_local_products(self.conn, ocr_text="Zzzunknown 999 mg")
        self.assertEqual(result["status"], "not_verified")
        self.assertIn("does not prove the product is counterfeit", result["reason"].lower())

    def test_ingredient_identification_and_query_building(self):
        ingredients = extract_ocr_ingredients("Paracetamolo 500 mg")
        self.assertEqual(len(ingredients), 1)
        self.assertEqual(ingredients[0]["canonical"], "paracetamol")
        self.assertEqual(ingredients[0]["strength_value"], 500.0)
        self.assertEqual(ingredients[0]["strength_unit"], "mg")

        composition = parse_composition("Paracetamol 500mg, Caffeine 65mg")
        self.assertEqual({c["canonical"] for c in composition}, {"paracetamol", "caffeine"})

        noisy = ("Store in a cool dry place. Take one tablet every six hours. "
                 "Paracetamolo 500 mg. Keep away from children.")
        query = build_search_query(noisy)
        self.assertEqual(len(query["ingredients"]), 1)
        self.assertEqual(query["ingredients"][0]["canonical"], "paracetamol")
        self.assertEqual(query["ingredients"][0]["strength_value"], 500.0)
        self.assertTrue(query["brand_candidate"] is None or " " not in query["brand_candidate"])
        self.assertLess(len(str(query["brand_candidate"])), 60)

    def test_source_selection_by_market_and_category(self):
        self.assertEqual(select_sources("US"), ["OPENFDA", "DAILYMED", "RXNORM"])
        self.assertEqual(select_sources("VN")[0], "DAV")
        self.assertIn("AIFA_IT", select_sources("IT"))
        self.assertIn("EMA", select_sources("EU"))
        self.assertEqual(select_sources("PL")[0], "RPL_PL")
        self.assertEqual(select_sources("IT", "dietary_supplement"), ["RXNORM"])
        self.assertIn("OPENFDA", select_sources(None))

    def test_local_database_search_ingredient_and_barcode(self):
        result = search_local_products(self.conn, ocr_text="Paracetamol 500 mg")
        self.assertIn(result["status"], ("ingredient_match", "uncertain"))
        self.assertIsNone(result["match"])
        self.assertTrue(result["candidates"])
        self.assertEqual(result["query"]["ingredients"][0]["canonical"], "paracetamol")

        barcode_result = search_local_products(self.conn, barcode="8934567890123")
        self.assertEqual(barcode_result["status"], "barcode_match")
        self.assertEqual(barcode_result["confidence"], 100)
        self.assertEqual(barcode_result["source"], "LOCAL_JSON")

    def test_ingested_record_appears_in_legacy_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "compat.db"
            conn = migrated_db(db_path)
            try:
                adapter = OpenFDAAdapter()
                source_id = ensure_source(conn, adapter)
                record = adapter.map_label(label_item(
                    "SET-COMPAT", "Compatol", "acetaminophen",
                    ["Acetaminophen 500 mg"], ndc="5555-555",
                ))
                persist_record(conn, record, source_id)
                df = MedicineRepository(conn=conn).to_legacy_dataframe()
                self.assertEqual(list(df.columns), LEGACY_COLUMN_ORDER)
                self.assertEqual(set(REQUIRED_COLUMNS), set(df.columns))
                row = df[df["drug_name"] == "Compatol"].iloc[0]
                self.assertEqual(row["active_ingredient"], "Acetaminophen 500 mg")
                self.assertIsInstance(row["keywords"], list)
                self.assertEqual(len(df), 6)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
