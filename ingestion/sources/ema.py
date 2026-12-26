"""EMA adapter: European Medicines Agency medicine data spreadsheet.

Dataset page: https://www.ema.europa.eu/en/medicines/download-medicine-data
File: medicines-output-medicines-report_en.xlsx (updated overnight).
Uses only the standard library (zipfile + XML) to read the XLSX file.
"""
import io
import re
import xml.etree.ElementTree as ET
import zipfile

from ingestion.base import FetchError, SourceAdapter
from ingestion.normalize_records import as_text, classify_product_type, clean_date
from ingestion.sources.files import ensure_cached_file

REPORT_URL = "https://www.ema.europa.eu/en/documents/report/medicines-output-medicines-report_en.xlsx"
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _col_index(ref):
    match = re.match(r"([A-Z]+)", ref or "")
    if not match:
        return None
    index = 0
    for ch in match.group(1):
        index = index * 26 + (ord(ch) - 64)
    return index - 1


def read_xlsx_rows(content: bytes):
    """Return (rows, generated_text). Rows are dicts keyed by header text."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise FetchError(f"EMA XLSX file is invalid: {exc}") from exc
    shared = []
    if "xl/sharedStrings.xml" in archive.namelist():
        root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
        for si in root.findall(NS + "si"):
            shared.append("".join(t.text or "" for t in si.iter(NS + "t")))
    sheet_name = "xl/worksheets/sheet1.xml"
    if sheet_name not in archive.namelist():
        candidates = [n for n in archive.namelist() if n.startswith("xl/worksheets/sheet")]
        if not candidates:
            raise FetchError("EMA XLSX file has no worksheet")
        sheet_name = candidates[0]
    sheet = ET.fromstring(archive.read(sheet_name))

    def cell_value(cell):
        cell_type = cell.get("t")
        if cell_type == "inlineStr":
            return "".join(t.text or "" for t in cell.iter(NS + "t"))
        value_elem = cell.find(NS + "v")
        if value_elem is None or value_elem.text is None:
            return ""
        if cell_type == "s":
            try:
                return shared[int(value_elem.text)]
            except (ValueError, IndexError):
                return ""
        return value_elem.text

    rows = []
    for row in sheet.findall(".//" + NS + "row"):
        values = {}
        for cell in row.findall(NS + "c"):
            idx = _col_index(cell.get("r"))
            if idx is None:
                continue
            text = cell_value(cell)
            if text:
                values[idx] = text
        if values:
            rows.append((row.get("r"), values))

    generated = None
    if rows:
        first = rows[0][1]
        for value in first.values():
            if "generated" in str(value).lower():
                generated = value
    header_row_index = None
    header_map = {}
    for pos, (_ref, values) in enumerate(rows):
        joined = " ".join(values.values()).lower()
        if "name of medicine" in joined and "ema product number" in joined:
            header_row_index = pos
            for idx, text in values.items():
                header_map[idx] = re.sub(r"\s+", " ", text).strip()
            break
    if header_row_index is None:
        raise FetchError("EMA spreadsheet header row was not found")
    data_rows = []
    for _ref, values in rows[header_row_index + 1:]:
        record = {}
        for idx, text in values.items():
            header = header_map.get(idx)
            if header:
                record[header] = text
        if record:
            data_rows.append(record)
    return data_rows, generated


def _get(row, *fragments):
    for key, value in row.items():
        low = key.lower()
        if all(fragment.lower() in low for fragment in fragments):
            return as_text(value)
    return ""


def _clean_indication(text):
    return re.sub(r"&nbsp;?", " ", str(text or "")).strip() or None


def ema_status(value):
    text = as_text(value).lower()
    if not text:
        return "unknown"
    if text.startswith("authorised"):
        return "active"
    if "withdraw" in text:
        return "withdrawn"
    if "revok" in text:
        return "revoked"
    if "expire" in text or "lapse" in text:
        return "expired"
    if "suspend" in text:
        return "withdrawn"
    return "unknown"


class EMAAdapter(SourceAdapter):
    code = "EMA"
    display_name = "European Medicines Agency (EMA) medicine report"
    base_url = "https://www.ema.europa.eu/en/medicines/download-medicine-data"
    country_code = "EU"
    authority = "EMA"
    license_note = "EMA website medicine data report. EMA reuse policy applies."
    min_interval = 0.0
    default_limit = 50
    supports_file = True

    def iter_records(self, ctx):
        if ctx.file:
            with open(ctx.file, "rb") as handle:
                content = handle.read()
        else:
            path = ensure_cached_file(
                ctx.client, REPORT_URL, "ema_medicines_report_en.xlsx",
                force=ctx.full, timeout=180,
            )
            content = path.read_bytes()
        rows, generated = read_xlsx_rows(content)
        query_norm = as_text(ctx.query).lower()
        yielded = 0
        for row in rows:
            name = _get(row, "name of medicine")
            product_number = _get(row, "ema product number")
            if not name or not product_number:
                ctx.record_skipped()
                continue
            inn = _get(row, "international non-proprietary")
            substance = _get(row, "active substance")
            if query_norm:
                haystack = " ".join([name, product_number, inn, substance]).lower()
                if query_norm not in haystack:
                    continue
            record = self.map_row(row)
            if not record:
                ctx.record_skipped()
                continue
            if not ctx.full and ctx.incremental and ctx.is_unchanged(record):
                ctx.record_skipped()
                continue
            yield record
            yielded += 1
            if ctx.limit and yielded >= ctx.limit:
                break

    def map_row(self, row):
        name = _get(row, "name of medicine")
        product_number = _get(row, "ema product number")
        if not name or not product_number:
            return None
        inn = _get(row, "international non-proprietary")
        substance = _get(row, "active substance")
        atc = _get(row, "atc code (human)")
        indication = _clean_indication(_get(row, "therapeutic indication"))
        holder = _get(row, "marketing authorisation developer")
        decision = clean_date(_get(row, "european commission decision date"))
        updated = clean_date(_get(row, "last updated date"))
        url = _get(row, "medicine url") or self.base_url
        status = ema_status(_get(row, "medicine status"))
        category = classify_product_type(_get(row, "category"))
        ingredients = []
        active_names = []
        from db.normalize import parse_active_ingredients

        parsed, _unparsed = parse_active_ingredients(substance)
        for item in parsed:
            entry = {
                "ingredient_name": item["ingredient_name"],
                "strength_value": item["strength_value"],
                "strength_unit": item["strength_unit"],
                "strength_text": item["strength_text"],
                "salt_or_form": item["salt_or_form"],
            }
            if atc:
                entry["atc_code"] = atc
            ingredients.append(entry)
            active_names.append(item["ingredient_name"])
        if not ingredients and substance:
            name_clean = substance.split("(", 1)[0].strip(" ;,.-")
            if name_clean and len(name_clean) <= 120:
                entry = {
                    "ingredient_name": name_clean,
                    "strength_value": None, "strength_unit": None,
                    "strength_text": None, "salt_or_form": None,
                }
                if atc:
                    entry["atc_code"] = atc
                ingredients.append(entry)
                active_names.append(name_clean)
        aliases = [{"alias": name, "alias_type": "keyword"}]
        for value in (inn, substance):
            if value and value.lower() != name.lower():
                aliases.append({"alias": value, "alias_type": "synonym"})
        generic_name = inn or substance or None
        return {
            "entity_type": "product",
            "entity_key": product_number,
            "label_key": f"ema:{product_number}",
            "source_url": url,
            "source_country": "EU",
            "match_method": "ema_report",
            "product": {
                "product_name": name,
                "brand_name": name,
                "generic_name": generic_name,
                "product_category": category,
                "dosage_form": None,
                "route": None,
                "manufacturer_name": holder or None,
                "country_code": "EU",
                "pack_description": None,
            },
            "ingredients": ingredients,
            "aliases": aliases,
            "barcodes": [],
            "registrations": [{
                "country_code": "EU",
                "authority": "EMA",
                "registration_number": product_number,
                "registration_type": "EMA central authorisation",
                "status": status,
                "issued_date": decision,
                "holder_name": holder or None,
                "manufacturer_name": holder or None,
                "source_record_id": product_number,
                "notes": f"Category: {_get(row, 'category')}" if _get(row, "category") else None,
            }],
            "label": {
                "set_id": None,
                "source_label_id": product_number,
                "title": name,
                "brand_name": name,
                "generic_name": generic_name,
                "active_ingredient_text": substance or inn or None,
                "usage_text": indication,
                "dosage_text": None,
                "warnings_text": None,
                "interactions_text": None,
                "effectiveness_text": None,
                "label_version_date": updated or decision,
                "source_url": url,
            },
            "raw_payload": row,
        }
