"""OpenFDA adapter: drug labels, NDC directory and drug recalls.

API docs: https://open.fda.gov/apis/
Rate limit without a key: 240 requests/minute, 1,000/day per IP.
Set OPENFDA_API_KEY to raise the daily limit. The key is never logged.
"""
import os
import re

from db.normalize import parse_active_ingredients, parse_strength
from ingestion.base import FetchError, SourceAdapter
from ingestion.normalize_records import as_text, classify_product_type, clean_date

BASE = "https://api.fda.gov/drug"
US_RECORD_LIMIT = 25000

_QUERY_SYNONYMS = {
    "paracetamol": "acetaminophen",
    "acetylsalicylic acid": "aspirin",
}


def _api_key_param():
    key = os.environ.get("OPENFDA_API_KEY", "").strip()
    return {"api_key": key} if key else {}


def _long_text(value, limit=12000):
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        text = "\n".join(str(v).strip() for v in value if v is not None and str(v).strip())
    else:
        text = str(value)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    return text[:limit]


def _ingredients_from_text(text):
    items, _unparsed = parse_active_ingredients(text)
    return [
        {
            "ingredient_name": item["ingredient_name"],
            "strength_value": item["strength_value"],
            "strength_unit": item["strength_unit"],
            "strength_text": item["strength_text"],
            "salt_or_form": item["salt_or_form"],
        }
        for item in items
    ]


def _ingredients_from_ndc(active_ings):
    items = []
    for entry in active_ings or []:
        if not isinstance(entry, dict):
            continue
        name = as_text(entry.get("name"))
        if not name:
            continue
        strength = as_text(entry.get("strength"))
        parsed = parse_strength(f"{name} {strength}".strip()) if strength else None
        if parsed:
            base_name, value, unit, strength_text, salt = parsed
            items.append({
                "ingredient_name": base_name,
                "strength_value": value,
                "strength_unit": unit,
                "strength_text": strength_text,
                "salt_or_form": salt,
            })
        else:
            items.append({
                "ingredient_name": name,
                "strength_value": None,
                "strength_unit": None,
                "strength_text": strength or None,
                "salt_or_form": None,
            })
    return items


class OpenFDAAdapter(SourceAdapter):
    code = "OPENFDA"
    display_name = "openFDA (US FDA)"
    base_url = "https://api.fda.gov/"
    country_code = "US"
    authority = "FDA"
    license_note = "Public domain US government data. openFDA terms of service apply."
    min_interval = 0.26  # about 230 requests/minute
    default_limit = 50

    # ------------------------------------------------------------------
    # Fetching
    # ------------------------------------------------------------------
    def _page(self, resource, search, limit, skip, sort=None):
        params = {"limit": limit, "skip": skip}
        if search:
            params["search"] = search
        if sort:
            params["sort"] = sort
        params.update(_api_key_param())
        url = f"{BASE}/{resource}.json"
        data = self.client_get_json(url, params)
        if not data:
            return [], None
        return data.get("results", []) or [], data.get("meta", {})

    def client_get_json(self, url, params):
        # ctx is stored on the adapter during iter_records.
        return self._ctx.client.get_json(
            url, params=params, headers={"User-Agent": "MedGuard/2.0 ingestion"}
        )

    def iter_records(self, ctx):
        self._ctx = ctx
        limit = ctx.limit
        page_size = min(max(1, int(ctx.page_size or 50)), 1000)
        resource = (ctx.resource or "all").lower()
        resources = []
        if resource in ("all", "label", "labels"):
            resources.append("label")
        if resource in ("all", "ndc"):
            resources.append("ndc")
        if resource in ("all", "recall", "recalls"):
            resources.append("recalls")
        if not resources:
            raise FetchError(f"Unknown OpenFDA resource: {resource}")

        yielded = 0
        for res in resources:
            if limit and yielded >= limit:
                break
            iterator = {
                "label": self._iter_labels,
                "ndc": self._iter_ndc,
                "recalls": self._iter_recalls,
            }[res]
            for record in iterator(ctx, page_size):
                yield record
                yielded += 1
                if limit and yielded >= limit:
                    return

    def _search_term(self, query):
        raw = as_text(query)
        if not raw:
            return None
        return _QUERY_SYNONYMS.get(raw.lower(), raw).replace('"', "")

    def _iter_labels(self, ctx, page_size):
        term = self._search_term(ctx.query)
        parts = []
        if term:
            parts.append(
                f'(openfda.brand_name:"{term}" OR openfda.generic_name:"{term}" '
                f'OR openfda.substance_name:"{term}")'
            )
        if ctx.since:
            digits = re.sub(r"\D", "", str(ctx.since))[:8]
            if len(digits) == 8:
                parts.append(f"effective_time:[{digits} TO *]")
        search = " AND ".join(parts) if parts else None
        sort = None
        if not search:
            sort = "effective_time:desc"

        skip = 0
        while skip < US_RECORD_LIMIT:
            results, _meta = self._page("label", search, page_size, skip, sort)
            if not results:
                break
            for item in results:
                record = self.map_label(item)
                if record:
                    et = clean_date(item.get("effective_time"))
                    if et and (ctx.cursor_to is None or et > ctx.cursor_to):
                        ctx.cursor_to = et
                    yield record
            if len(results) < page_size:
                break
            skip += page_size

    def _iter_ndc(self, ctx, page_size):
        term = self._search_term(ctx.query)
        search = None
        if term:
            search = f'(generic_name:"{term}" OR brand_name:"{term}")'
        skip = 0
        while skip < US_RECORD_LIMIT:
            results, _meta = self._page("ndc", search, page_size, skip)
            if not results:
                break
            for item in results:
                record = self.map_ndc(item)
                if record:
                    yield record
            if len(results) < page_size:
                break
            skip += page_size

    def _iter_recalls(self, ctx, page_size):
        term = self._search_term(ctx.query)
        search = None
        if term:
            search = f'product_description:"{term}"'
        sort = None if search else "report_date:desc"
        skip = 0
        while skip < US_RECORD_LIMIT:
            results, _meta = self._page("enforcement", search, page_size, skip, sort)
            if not results:
                break
            for item in results:
                record = self.map_recall(item)
                if record:
                    date_value = clean_date(item.get("report_date"))
                    if date_value and (ctx.cursor_to is None or date_value > ctx.cursor_to):
                        ctx.cursor_to = date_value
                    yield record
            if len(results) < page_size:
                break
            skip += page_size

    # ------------------------------------------------------------------
    # Mapping
    # ------------------------------------------------------------------
    def map_label(self, item):
        if not isinstance(item, dict):
            return None
        of = item.get("openfda")
        if not isinstance(of, dict):
            of = {}
        brands = [str(x).strip() for x in (of.get("brand_name") or []) if str(x).strip()]
        generics = [str(x).strip() for x in (of.get("generic_name") or []) if str(x).strip()]
        substances = [str(x).strip() for x in (of.get("substance_name") or []) if str(x).strip()]
        product_name = (brands[0] if brands else None) or (generics[0] if generics else None) or (
            substances[0] if substances else None
        )
        if not product_name:
            return None
        set_id = as_text(item.get("set_id")) or None
        label_id = as_text(item.get("id")) or None
        entity_key = set_id or label_id
        if not entity_key:
            return None

        active_text = as_text(item.get("active_ingredient")) or as_text(of.get("substance_name")) or None
        ingredients = _ingredients_from_text(active_text) if active_text else []
        dosage_form = as_text(of.get("dosage_form")) or None
        route = as_text(of.get("route")) or None
        product_type = " ".join(
            str(x) for x in (of.get("product_type") or []) if x
        )
        category = classify_product_type(product_type)
        manufacturer = (
            as_text(of.get("manufacturer_name"))
            or as_text(of.get("labeler_name"))
            or as_text(item.get("labeler_name"))
            or None
        )
        generic_name = "; ".join(generics or substances) or None

        aliases = []
        if brands:
            aliases.append({"alias": brands[0], "alias_type": "keyword"})
        for gen in generics[:3]:
            aliases.append({"alias": gen, "alias_type": "synonym"})
        for sub in substances[:3]:
            aliases.append({"alias": sub, "alias_type": "synonym"})

        barcodes = []
        for upc in (of.get("upc") or []):
            code = as_text(upc)
            if code:
                barcodes.append({
                    "code": code,
                    "symbology": "UPC",
                    "code_role": "package_gtin",
                })

        registrations = []
        for ndc in (of.get("product_ndc") or [])[:10]:
            registrations.append({
                "country_code": "US", "authority": "FDA",
                "registration_number": str(ndc), "registration_type": "NDC",
                "status": "unknown", "holder_name": manufacturer,
            })
        for ndc in (of.get("package_ndc") or [])[:20]:
            registrations.append({
                "country_code": "US", "authority": "FDA",
                "registration_number": str(ndc), "registration_type": "PACKAGE_NDC",
                "status": "unknown", "holder_name": manufacturer,
            })

        usage = _long_text(item.get("indications_and_usage")) or _long_text(item.get("purpose"))
        warnings = _long_text(item.get("warnings")) or _long_text(item.get("warnings_and_cautions"))
        interactions = _long_text(item.get("drug_interactions"))
        effectiveness = _long_text(item.get("clinical_pharmacology")) or _long_text(item.get("clinical_studies"))
        dosage = _long_text(item.get("dosage_and_administration"))
        source_url = (
            f"https://dailymed.nlm.nih.gov/dailymed/lookup.cfm?setid={set_id}"
            if set_id else "https://open.fda.gov/apis/drug/label/"
        )
        if set_id:
            label_key = f"openfda:setid:{set_id}"
        else:
            label_key = f"openfda:label:{label_id}"

        return {
            "entity_type": "product",
            "entity_key": f"label:{entity_key}",
            "label_key": label_key,
            "source_url": source_url,
            "source_country": "US",
            "match_method": "openfda_label",
            "product": {
                "product_name": product_name,
                "brand_name": brands[0] if brands else None,
                "generic_name": generic_name,
                "product_category": category,
                "dosage_form": dosage_form,
                "route": route,
                "manufacturer_name": manufacturer,
                "country_code": "US",
                "pack_description": None,
            },
            "ingredients": ingredients,
            "aliases": aliases,
            "barcodes": barcodes,
            "registrations": registrations,
            "label": {
                "set_id": set_id,
                "source_label_id": label_id,
                "title": product_name,
                "brand_name": brands[0] if brands else None,
                "generic_name": generic_name,
                "active_ingredient_text": active_text,
                "usage_text": usage,
                "dosage_text": dosage,
                "warnings_text": warnings,
                "interactions_text": interactions,
                "effectiveness_text": effectiveness,
                "label_version_date": clean_date(item.get("effective_time")),
                "source_url": source_url,
            },
            "raw_payload": item,
        }

    def map_ndc(self, item):
        if not isinstance(item, dict):
            return None
        product_ndc = as_text(item.get("product_ndc"))
        if not product_ndc:
            return None
        brand_name = as_text(item.get("brand_name")) or None
        generic_name = as_text(item.get("generic_name")) or None
        product_name = brand_name or generic_name
        if not product_name:
            return None
        active_ings = item.get("active_ingredients") or []
        ingredients = _ingredients_from_ndc(active_ings)
        active_text = "; ".join(
            f"{as_text(a.get('name'))} {as_text(a.get('strength'))}".strip()
            for a in active_ings if isinstance(a, dict) and as_text(a.get("name"))
        ) or None
        dosage_form = as_text(item.get("dosage_form")) or None
        route = as_text(item.get("route")) or None
        category = classify_product_type(item.get("product_type"), item.get("marketing_category"))
        manufacturer = as_text(item.get("labeler_name")) or None
        packaging = item.get("packaging") or []
        pack_parts = [
            as_text(p.get("description")) for p in packaging
            if isinstance(p, dict) and as_text(p.get("description"))
        ]
        pack_description = "; ".join(pack_parts[:3]) or None
        source_url = "https://open.fda.gov/apis/drug/ndc/"
        aliases = []
        if brand_name:
            aliases.append({"alias": brand_name, "alias_type": "keyword"})
        if generic_name:
            aliases.append({"alias": generic_name, "alias_type": "synonym"})
        return {
            "entity_type": "product",
            "entity_key": f"ndc:{product_ndc}",
            "label_key": f"openfda:ndc:{product_ndc}",
            "source_url": source_url,
            "source_country": "US",
            "match_method": "openfda_ndc",
            "product": {
                "product_name": product_name,
                "brand_name": brand_name,
                "generic_name": generic_name,
                "product_category": category,
                "dosage_form": dosage_form,
                "route": route,
                "manufacturer_name": manufacturer,
                "country_code": "US",
                "pack_description": pack_description,
            },
            "ingredients": ingredients,
            "aliases": aliases,
            "barcodes": [],
            "registrations": [{
                "country_code": "US", "authority": "FDA",
                "registration_number": product_ndc, "registration_type": "NDC",
                "status": "unknown", "holder_name": manufacturer,
            }],
            "label": {
                "set_id": None,
                "source_label_id": None,
                "title": product_name,
                "brand_name": brand_name,
                "generic_name": generic_name,
                "active_ingredient_text": active_text,
                "usage_text": as_text(item.get("pharm_class")) or None,
                "dosage_text": ", ".join(x for x in (dosage_form, route) if x) or None,
                "warnings_text": None,
                "interactions_text": None,
                "effectiveness_text": None,
                "label_version_date": None,
                "source_url": source_url,
            },
            "raw_payload": item,
        }

    def map_recall(self, item):
        if not isinstance(item, dict):
            return None
        recall_number = as_text(item.get("recall_number"))
        if not recall_number:
            return None
        return {
            "entity_type": "recall",
            "entity_key": recall_number,
            "source_url": "https://open.fda.gov/apis/drug/enforcement/",
            "source_country": "US",
            "match_method": "openfda_recall",
            "raw_payload": item,
        }
