"""Poland RPL adapter (Rejestr Produktow Leczniczych, eZdrowie).

Documented public downloads:
    https://rejestry.ezdrowie.gov.pl/registry/rpl
    https://rejestry.ezdrowie.gov.pl/api/rpl/medicinal-products/public-pl-report/get-csv
The endpoint could not be reached from the development network (connection
timeout). Use --file with the official RPL CSV export when the network blocks
the endpoint. Column names are matched by known Polish and English labels.
"""
import csv

from ingestion.base import FetchError, SourceAdapter
from ingestion.normalize_records import as_text, classify_product_type
from ingestion.sources.files import ensure_cached_file

RPL_URL = "https://rejestry.ezdrowie.gov.pl/api/rpl/medicinal-products/public-pl-report/get-csv"

_COLUMNS = {
    "registration_number": ["numer pozwolenia", "nr pozwolenia", "numer_pozwolenia", "pozwolenie"],
    "product_name": ["nazwa produktu leczniczego", "nazwa produktu", "nazwa_produktu"],
    "generic_name": ["nazwa powszechnie stosowana", "inn", "nazwa_powszechnie_stosowana"],
    "dosage_form": ["posta\u0107 farmaceutyczna", "postac farmaceutyczna", "posta\u0107"],
    "strength": ["moc", "moc jednostkowa"],
    "holder": ["podmiot odpowiedzialny", "podmiot_odpowiedzialny", "wnioskodawca"],
    "manufacturer": ["wytworca", "wytw\u00f3rca", "producent"],
    "status": ["status", "stan"],
    "atc": ["kod atc", "atc"],
    "pack": ["wielko\u015b\u0107 opakowania", "opakowanie"],
}


def _pick(row, key):
    lowered = {str(k).strip().lower(): v for k, v in row.items() if k}
    for candidate in _COLUMNS[key]:
        for header, value in lowered.items():
            if candidate in header:
                return as_text(value)
    return ""


class PolandAdapter(SourceAdapter):
    code = "RPL_PL"
    display_name = "Rejestr Produktow Leczniczych (Poland, RPL)"
    base_url = "https://rejestry.ezdrowie.gov.pl/registry/rpl"
    country_code = "PL"
    authority = "URPL"
    license_note = "Public RPL download endpoints published by eZdrowie."
    min_interval = 0.0
    default_limit = 50
    supports_file = True
    enabled_by_default = False  # endpoint unreachable here; use --file or --source rpl_pl

    def iter_records(self, ctx):
        if ctx.file:
            path = ctx.file
        else:
            try:
                path = ensure_cached_file(
                    ctx.client, RPL_URL, "rpl_pl_report.csv",
                    force=ctx.full, timeout=20,
                )
            except Exception as exc:
                raise FetchError(
                    "Poland RPL endpoint is not reachable from this network "
                    f"({exc}). Use --file with the official RPL CSV export."
                ) from exc
        with open(path, "r", encoding="utf-8-sig", newline="") as handle:
            sample = handle.read(4096)
            handle.seek(0)
            delimiter = ";" if sample.count(";") >= sample.count(",") else ","
            reader = csv.DictReader(handle, delimiter=delimiter)
            if not reader.fieldnames:
                raise FetchError("Poland RPL CSV has no header row")
            has_name = any(
                candidate in " ".join(reader.fieldnames).lower()
                for candidate in _COLUMNS["product_name"]
            )
            if not has_name:
                raise FetchError(
                    "Poland RPL CSV header is not recognized. Columns: "
                    + ", ".join(reader.fieldnames[:10])
                )
            yielded = 0
            for row in reader:
                if not row:
                    continue
                name = _pick(row, "product_name")
                if not name:
                    ctx.record_skipped()
                    continue
                if ctx.query and ctx.query.lower() not in " ".join(
                    as_text(v) for v in row.values()
                ).lower():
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
        name = _pick(row, "product_name")
        reg_number = _pick(row, "registration_number")
        if not name:
            return None
        entity_key = reg_number or name
        status_text = _pick(row, "status").lower()
        status = "unknown"
        if "akt" in status_text or "active" in status_text or "obowiaz" in status_text:
            status = "active"
        elif "wycof" in status_text or "withdraw" in status_text:
            status = "withdrawn"
        elif "wyga" in status_text or "expire" in status_text:
            status = "expired"
        active_text = _pick(row, "generic_name")
        ingredients = []
        if active_text:
            from db.normalize import parse_active_ingredients

            parsed, _unparsed = parse_active_ingredients(active_text)
            for item in parsed:
                entry = {
                    "ingredient_name": item["ingredient_name"],
                    "strength_value": item["strength_value"],
                    "strength_unit": item["strength_unit"],
                    "strength_text": item["strength_text"],
                    "salt_or_form": item["salt_or_form"],
                }
                atc = _pick(row, "atc")
                if atc:
                    entry["atc_code"] = atc
                ingredients.append(entry)
        holder = _pick(row, "holder")
        manufacturer = _pick(row, "manufacturer") or holder
        category = classify_product_type(name, active_text)
        registration_number = reg_number or entity_key
        return {
            "entity_type": "product",
            "entity_key": entity_key,
            "label_key": f"rpl:{entity_key}",
            "source_url": self.base_url,
            "source_country": "PL",
            "match_method": "poland_rpl_csv",
            "product": {
                "product_name": name,
                "brand_name": name,
                "generic_name": active_text or None,
                "product_category": category,
                "dosage_form": _pick(row, "dosage_form") or None,
                "route": None,
                "manufacturer_name": manufacturer or None,
                "country_code": "PL",
                "pack_description": _pick(row, "pack") or None,
            },
            "ingredients": ingredients,
            "aliases": [{"alias": name, "alias_type": "keyword"}],
            "barcodes": [],
            "registrations": [{
                "country_code": "PL",
                "authority": "URPL",
                "registration_number": registration_number,
                "registration_type": "PL",
                "status": status,
                "holder_name": holder or None,
                "manufacturer_name": manufacturer or None,
                "source_record_id": registration_number,
            }],
            "label": {
                "set_id": None,
                "source_label_id": registration_number,
                "title": name,
                "brand_name": name,
                "generic_name": active_text or None,
                "active_ingredient_text": active_text or None,
                "usage_text": None,
                "dosage_text": None,
                "warnings_text": None,
                "interactions_text": None,
                "effectiveness_text": None,
                "label_version_date": None,
                "source_url": self.base_url,
            },
            "raw_payload": dict(row),
        }
