"""DailyMed adapter: SPL metadata and structured SPL label XML.

API docs: https://dailymed.nlm.nih.gov/dailymed/app-support-web-services.cfm
The adapter fetches SPL metadata pages, then one SPL XML document per new
setid. Only a bounded number of documents is fetched per sync.
"""
import re
import xml.etree.ElementTree as ET

from ingestion.base import FetchError, SourceAdapter
from ingestion.normalize_records import as_text, classify_product_type, clean_date

BASE = "https://dailymed.nlm.nih.gov/dailymed/services/v2"
LOOKUP = "https://dailymed.nlm.nih.gov/dailymed/lookup.cfm?setid="


def _strip_ns(tag):
    return tag.split("}", 1)[1] if "}" in tag else tag


def _find_text(root, names):
    for elem in root.iter():
        if _strip_ns(elem.tag) in names:
            text = " ".join(elem.itertext()).strip()
            if text:
                return re.sub(r"\s+", " ", text)
    return None


class DailyMedAdapter(SourceAdapter):
    code = "DAILYMED"
    display_name = "DailyMed (US NLM)"
    base_url = "https://dailymed.nlm.nih.gov/"
    country_code = "US"
    authority = "NLM"
    license_note = "Public NLM SPL data. NLM web service terms apply."
    min_interval = 0.2
    default_limit = 10

    def iter_records(self, ctx):
        limit = ctx.limit
        page_size = min(max(1, int(ctx.page_size or 100)), 100)
        page = 1
        yielded = 0
        xml_cache = {}
        while True:
            params = {"pagesize": page_size, "page": page}
            if ctx.query:
                params["drug_name"] = ctx.query
            url = f"{BASE}/spls.json"
            data = ctx.client.get_json(
                url, params=params, headers={"User-Agent": "MedGuard/2.0 ingestion"}
            )
            if not data:
                break
            items = data.get("data") or data.get("spl") or []
            if not items:
                break
            stop = False
            for item in items:
                if not isinstance(item, dict):
                    continue
                setid = as_text(item.get("setid"))
                if not setid or not re.fullmatch(r"[A-Za-z0-9\-]+", setid):
                    continue
                published = clean_date(item.get("published_date"))
                if published and ctx.since and ctx.incremental and not ctx.full:
                    if published < str(ctx.since)[:10]:
                        ctx.record_skipped()
                        continue
                record = self._build_record(ctx, item, xml_cache)
                if not record:
                    ctx.record_skipped()
                    continue
                # Snapshot-style incremental: skip unchanged records before
                # they count against the limit.
                if ctx.incremental and not ctx.full and ctx.is_unchanged(record):
                    ctx.record_skipped()
                    if record.get("_cursor") and (
                        ctx.cursor_to is None or record["_cursor"] > ctx.cursor_to
                    ):
                        ctx.cursor_to = record["_cursor"]
                    continue
                cursor = record.pop("_cursor", None)
                if cursor and (ctx.cursor_to is None or cursor > ctx.cursor_to):
                    ctx.cursor_to = cursor
                yield record
                yielded += 1
                if limit and yielded >= limit:
                    stop = True
                    break
            if stop or len(items) < page_size:
                break
            page += 1
            if page > 1000:
                break

    def _fetch_xml(self, ctx, setid, cache):
        if setid in cache:
            return cache[setid]
        url = f"{BASE}/spls/{setid}.xml"
        response = ctx.client.request(
            "GET", url, headers={"User-Agent": "MedGuard/2.0 ingestion"}
        )
        xml_text = getattr(response, "text", "") or ""
        cache[setid] = xml_text
        return xml_text

    def _build_record(self, ctx, item, cache):
        setid = as_text(item.get("setid"))
        title_meta = as_text(item.get("title"))
        published = clean_date(item.get("published_date"))
        xml_text = ""
        try:
            xml_text = self._fetch_xml(ctx, setid, cache)
        except FetchError:
            # Metadata still has useful product identity. Store it and mark
            # that the XML was not available.
            xml_text = ""
        parsed = self._parse_spl(xml_text, title_meta) if xml_text else {}
        title = parsed.get("title") or title_meta
        if not title:
            return None
        ingredients = parsed.get("ingredients") or []
        generic_name = "; ".join(
            i["ingredient_name"] for i in ingredients if i.get("ingredient_name")
        ) or None
        active_text = parsed.get("active_ingredient_text") or generic_name
        category = classify_product_type(title, parsed.get("document_type"))
        source_url = f"{LOOKUP}{setid}"
        label = {
            "set_id": setid,
            "source_label_id": None,
            "title": title,
            "brand_name": None,
            "generic_name": generic_name,
            "active_ingredient_text": active_text,
            "usage_text": parsed.get("usage_text"),
            "dosage_text": parsed.get("dosage_text"),
            "warnings_text": parsed.get("warnings_text"),
            "interactions_text": None,
            "effectiveness_text": None,
            "label_version_date": parsed.get("effective_date") or published,
            "source_url": source_url,
        }
        return {
            "entity_type": "product",
            "entity_key": setid,
            "label_key": f"dailymed:{setid}",
            "source_url": source_url,
            "source_country": "US",
            "match_method": "dailymed_spl",
            "product": {
                "product_name": title,
                "brand_name": None,
                "generic_name": generic_name,
                "product_category": category,
                "dosage_form": parsed.get("dosage_form"),
                "route": parsed.get("route"),
                "manufacturer_name": parsed.get("manufacturer"),
                "country_code": "US",
                "pack_description": None,
            },
            "ingredients": ingredients,
            "aliases": [{"alias": title, "alias_type": "keyword"}],
            "barcodes": [],
            "registrations": [],
            "label": label,
            "raw_payload": {
                "metadata": item,
                "xml_fetched": bool(xml_text),
                "source_url": source_url,
                "parsed": parsed,
            },
            "_cursor": published,
        }

    def _parse_spl(self, xml_text, title_meta):
        result = {}
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return result
        result["title"] = _find_text(root, {"title"}) or title_meta
        effective = None
        for elem in root.iter():
            if _strip_ns(elem.tag) == "effectiveTime":
                effective = clean_date(elem.attrib.get("value"))
                if effective:
                    break
        if effective:
            result["effective_date"] = effective

        # Document type and dosage form display names
        doc_type = None
        dosage_form = None
        route = None
        for elem in root.iter():
            tag = _strip_ns(elem.tag)
            display = elem.attrib.get("displayName")
            if not display:
                continue
            if tag == "code" and not doc_type:
                doc_type = display
            elif tag == "formCode" and not dosage_form:
                dosage_form = display
            elif tag == "routeCode" and not route:
                route = display
        if doc_type:
            result["document_type"] = doc_type
        if dosage_form:
            result["dosage_form"] = dosage_form
        if route:
            result["route"] = route

        # Manufacturer
        manufacturer = None
        for elem in root.iter():
            if _strip_ns(elem.tag) == "manufacturerOrganization":
                manufacturer = _find_text(elem, {"name"})
                if manufacturer:
                    break
        result["manufacturer"] = manufacturer

        # Ingredients with strengths
        from db.normalize import normalize_unit

        ingredients = []
        for elem in root.iter():
            if _strip_ns(elem.tag) != "ingredient":
                continue
            # SPL uses ACTI for active ingredients and IACT for inactive ones.
            if elem.attrib.get("classCode") not in (None, "ACTI"):
                continue
            substance_name = None
            for child in elem.iter():
                if _strip_ns(child.tag) == "ingredientSubstance":
                    substance_name = _find_text(child, {"name"})
                    if substance_name:
                        break
            if not substance_name:
                continue
            value = None
            unit = None
            for child in elem.iter():
                tag = _strip_ns(child.tag)
                if tag == "numerator" and child.attrib.get("value"):
                    try:
                        value = float(child.attrib["value"])
                    except ValueError:
                        value = None
                    unit_text = child.attrib.get("unit")
                    unit = normalize_unit(unit_text) if unit_text else None
                    if unit is None and unit_text:
                        # SPL uses UCUM codes such as mg, mL, {units}.
                        cleaned = unit_text.strip("{}").lower()
                        unit = normalize_unit(cleaned)
                    break
            if value is None or not unit:
                value, unit = None, None
            ingredients.append({
                "ingredient_name": substance_name,
                "strength_value": value,
                "strength_unit": unit,
                "strength_text": f"{value:g} {unit}" if value is not None and unit else None,
                "salt_or_form": None,
            })
        # Deduplicate ingredient names while keeping first strength.
        seen = set()
        deduped = []
        for entry in ingredients:
            key = entry["ingredient_name"].lower()
            if key in seen:
                continue
            seen.add(key)
            deduped.append(entry)
        result["ingredients"] = deduped
        if deduped:
            result["active_ingredient_text"] = "; ".join(
                f"{i['ingredient_name']} {i['strength_text']}".strip() for i in deduped
            )

        # Key text sections: only pick sections whose title matches clearly.
        sections = {}
        for elem in root.iter():
            if _strip_ns(elem.tag) != "section":
                continue
            title = None
            for child in elem:
                if _strip_ns(child.tag) == "title":
                    title = " ".join(child.itertext()).strip().upper()
                    break
            if not title:
                continue
            text = re.sub(r"\s+", " ", " ".join(elem.itertext())).strip()
            if len(text) > 12000:
                text = text[:12000]
            if "INDICATIONS" in title and "usage_text" not in sections:
                sections["usage_text"] = text
            elif ("DOSAGE AND ADMINISTRATION" in title or title == "DOSAGE") and "dosage_text" not in sections:
                sections["dosage_text"] = text
            elif ("WARNINGS" in title or "CONTRAINDICATIONS" in title) and "warnings_text" not in sections:
                sections["warnings_text"] = text
        result.update(sections)
        return result
