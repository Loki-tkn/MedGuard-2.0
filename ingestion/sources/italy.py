"""Italy AIFA adapter: Banca Dati Farmaci open CSV downloads.

Data page: https://www.aifa.gov.it/liste-dei-farmaci
Files are public CSV downloads under the AIFA open data policy (CC BY 4.0).
    confezioni_fornitura.csv : medicine package records
    PA_confezioni.csv        : active ingredients per AIC code
The 82 MB packages file is cached locally and reused for 24 hours.
"""
import csv
from pathlib import Path

from db.normalize import parse_active_ingredients
from ingestion.base import FetchError, SourceAdapter
from ingestion.normalize_records import (
    as_text,
    classify_product_type,
    leading_strength,
)
from ingestion.sources.files import ensure_cached_file

CONFEZIONI_URL = "https://drive.aifa.gov.it/farmaci/confezioni_fornitura.csv"
PA_URL = "https://drive.aifa.gov.it/farmaci/PA_confezioni.csv"


def aifa_status(value):
    text = as_text(value).lower()
    if "autorizzat" in text:
        return "active"
    if "revocat" in text:
        return "revoked"
    if "decadut" in text or "scadut" in text or "cessat" in text:
        return "expired"
    if "sospes" in text:
        return "withdrawn"
    return "unknown"


def _load_pa_map(path: Path):
    mapping = {}
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=";")
        for row in reader:
            aic = as_text(row.get("CODICE_AIC"))
            name = as_text(row.get("PRINCIPIO_ATTIVO"))
            if not aic or not name or name.upper() == "N.D.":
                continue
            mapping.setdefault(aic, []).append(row)
    return mapping


class AIFAItalyAdapter(SourceAdapter):
    code = "AIFA_IT"
    display_name = "AIFA Banca Dati Farmaci (Italy)"
    base_url = "https://www.aifa.gov.it/liste-dei-farmaci"
    country_code = "IT"
    authority = "AIFA"
    license_note = "AIFA open data (CC BY 4.0). Public CSV downloads, no authentication."
    min_interval = 0.0
    default_limit = 20
    supports_file = True

    def iter_records(self, ctx):
        if ctx.full:
            force = True
        else:
            force = False
        conf_path = ensure_cached_file(
            ctx.client, CONFEZIONI_URL, "aifa_confezioni_fornitura.csv",
            force=force, timeout=300,
        )
        pa_path = ensure_cached_file(
            ctx.client, PA_URL, "aifa_PA_confezioni.csv",
            force=force, timeout=180,
        )
        pa_map = _load_pa_map(pa_path)
        query_norm = as_text(ctx.query).lower()
        yielded = 0
        with open(conf_path, "r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, delimiter=";")
            if not reader.fieldnames or "DENOMINAZIONE" not in reader.fieldnames:
                raise FetchError(
                    "AIFA package CSV has an unexpected header: "
                    f"{reader.fieldnames[:5] if reader.fieldnames else None}"
                )
            for row in reader:
                if not row:
                    continue
                aic = as_text(row.get("CODICE_AIC"))
                name = as_text(row.get("DENOMINAZIONE"))
                if not aic or not name:
                    ctx.record_skipped()
                    continue
                if query_norm:
                    haystack = " ".join(
                        as_text(row.get(k)) for k in
                        ("DENOMINAZIONE", "PA_ASSOCIATI", "DESCRIZIONE", "CODICE_AIC")
                    ).lower()
                    if query_norm not in haystack:
                        continue
                record = self.map_row(row, pa_map.get(aic, []))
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

    def map_row(self, row, pa_rows):
        aic = as_text(row.get("CODICE_AIC"))
        name = as_text(row.get("DENOMINAZIONE"))
        if not aic or not name:
            return None
        description = as_text(row.get("DESCRIZIONE"))
        forma = as_text(row.get("FORMA"))
        supplier = as_text(row.get("RAGIONE_SOCIALE"))
        pa_text = as_text(row.get("PA_ASSOCIATI"))
        ingredients = []
        names = []
        for pa in pa_rows:
            ingredient_name = as_text(pa.get("PRINCIPIO_ATTIVO"))
            if not ingredient_name or ingredient_name.upper() == "N.D.":
                continue
            if ingredient_name in names:
                continue
            names.append(ingredient_name)
            ingredients.append({
                "ingredient_name": ingredient_name,
                "strength_value": None,
                "strength_unit": None,
                "strength_text": None,
                "salt_or_form": None,
            })
        if not ingredients and pa_text:
            parsed, _unparsed = parse_active_ingredients(pa_text)
            for item in parsed:
                ingredients.append({
                    "ingredient_name": item["ingredient_name"],
                    "strength_value": item["strength_value"],
                    "strength_unit": item["strength_unit"],
                    "strength_text": item["strength_text"],
                    "salt_or_form": item["salt_or_form"],
                })
                names.append(item["ingredient_name"])
            if not ingredients:
                for part in pa_text.replace(";", ",").split(","):
                    part = as_text(part)
                    if part and part.upper() != "N.D." and len(part) <= 80:
                        names.append(part)
                        ingredients.append({
                            "ingredient_name": part,
                            "strength_value": None,
                            "strength_unit": None,
                            "strength_text": None,
                            "salt_or_form": None,
                        })
        # A leading strength in the package description is reliable only when
        # the product has one active ingredient. Otherwise keep strengths NULL.
        if len(ingredients) == 1:
            strength = leading_strength(description)
            if strength:
                ingredients[0].update(
                    strength_value=strength[0],
                    strength_unit=strength[1],
                    strength_text=strength[2],
                )
        active_text = pa_text or ("; ".join(names) if names else None)
        category = classify_product_type(as_text(row.get("FORNITURA")))
        status = aifa_status(row.get("STATO_AMMINISTRATIVO"))
        source_url = as_text(row.get("LINK_RCP")) or as_text(row.get("LINK_FI")) or None
        return {
            "entity_type": "product",
            "entity_key": aic,
            "label_key": f"aifa:{aic}",
            "source_url": source_url,
            "source_country": "IT",
            "match_method": "aifa_open_data",
            "product": {
                "product_name": name,
                "brand_name": name,
                "generic_name": None,
                "product_category": category,
                "dosage_form": forma or None,
                "route": None,
                "manufacturer_name": supplier or None,
                "country_code": "IT",
                "pack_description": description or None,
            },
            "ingredients": ingredients,
            "aliases": [{"alias": name, "alias_type": "keyword"}],
            "barcodes": [],
            "registrations": [{
                "country_code": "IT",
                "authority": "AIFA",
                "registration_number": aic,
                "registration_type": "AIC",
                "status": status,
                "holder_name": supplier or None,
                "manufacturer_name": supplier or None,
                "source_record_id": aic,
                "notes": as_text(row.get("TIPO_PROCEDURA")) or None,
            }],
            "label": {
                "set_id": None,
                "source_label_id": aic,
                "title": name,
                "brand_name": name,
                "generic_name": None,
                "active_ingredient_text": active_text,
                "usage_text": None,
                "dosage_text": None,
                "warnings_text": None,
                "interactions_text": None,
                "effectiveness_text": None,
                "label_version_date": None,
                "source_url": source_url,
            },
            "raw_payload": dict(row),
        }
