"""RxNorm / RxNav adapter: ingredient normalization and synonyms.

RxNorm is a terminology source. It never creates medicine products and a
RxNorm match is not proof that a physical product is registered or authentic.
API docs: https://lhncbc.nlm.nih.gov/RxNav/APIs/
Rate limit: 20 requests/second per IP without a key.
"""
import re

from ingestion.base import FetchError, SourceAdapter
from ingestion.normalize_records import as_text

BASE = "https://rxnav.nlm.nih.gov/REST"


def _walk_properties(node, out):
    """Collect (name, rxcui, tty) from conceptProperties lists."""
    if isinstance(node, dict):
        if "name" in node or "brandName" in node:
            name = node.get("name") or node.get("brandName")
            if isinstance(name, str) and name.strip():
                out.append((name.strip(), node.get("rxcui"), node.get("tty")))
        for value in node.values():
            _walk_properties(value, out)
    elif isinstance(node, list):
        for item in node:
            _walk_properties(item, out)


class RxNormAdapter(SourceAdapter):
    code = "RXNORM"
    display_name = "RxNorm / RxNav (US NLM)"
    base_url = "https://rxnav.nlm.nih.gov/"
    country_code = None
    authority = "NLM"
    license_note = "US NLM RxNorm terminology. RxNorm is terminology, not product verification."
    min_interval = 0.06  # under 20 requests/second
    default_limit = 25

    def iter_records(self, ctx):
        limit = ctx.limit
        terms = []
        if ctx.query:
            terms = [ctx.query]
        else:
            rows = ctx.conn.execute(
                "SELECT i.ingredient_id, i.inn_name, i.rxcui FROM ingredients i "
                "WHERE NOT EXISTS ("
                " SELECT 1 FROM external_records er "
                " JOIN data_sources ds ON ds.source_id = er.source_id "
                " WHERE ds.source_code = 'RXNORM' AND er.entity_type = 'ingredient' "
                " AND er.ingredient_id = i.ingredient_id) "
                "ORDER BY i.ingredient_id"
            ).fetchall()
            terms = [row["inn_name"] for row in rows if row["inn_name"]]

        yielded = 0
        for term in terms:
            if limit and yielded >= limit:
                break
            record = self._normalize(ctx, term)
            if not record:
                ctx.record_skipped()
                continue
            if ctx.incremental and not ctx.full and ctx.is_unchanged(record):
                ctx.record_skipped()
                continue
            yield record
            yielded += 1

    def _normalize(self, ctx, term):
        term = as_text(term)
        if not term:
            return None
        headers = {"User-Agent": "MedGuard/2.0 ingestion"}
        rxcui = None
        canonical_name = None
        try:
            found = ctx.client.get_json(
                f"{BASE}/rxcui.json",
                params={"name": term, "search": 1},
                headers=headers,
            )
        except FetchError:
            raise
        if found:
            ids = (found.get("idGroup") or {}).get("rxnormId") or []
            if ids:
                rxcui = str(ids[0])
        if not rxcui:
            approx = ctx.client.get_json(
                f"{BASE}/approximateTerm.json",
                params={"term": term, "maxEntries": 1},
                headers=headers,
            )
            candidates = (approx or {}).get("approximateGroup", {}).get("candidate", [])
            if candidates and isinstance(candidates[0], dict):
                rxcui = candidates[0].get("rxcui")
                canonical_name = candidates[0].get("name")
        if not rxcui:
            return None
        rxcui = str(rxcui)

        # Only IN/PIN concepts name this ingredient (or its salt form). MIN
        # concepts are other combination products and must not become synonyms.
        related = ctx.client.get_json(
            f"{BASE}/rxcui/{rxcui}/related.json",
            params={"tty": "IN PIN"},
            headers=headers,
        )
        properties = []
        _walk_properties(related, properties)
        synonyms = []
        seen = set()
        for name, _name_cui, tty in properties:
            if tty not in (None, "IN", "PIN"):
                continue
            normalized = re.sub(r"\s+", " ", name).strip()
            if not normalized or normalized.lower() in seen:
                continue
            seen.add(normalized.lower())
            synonyms.append({"text": normalized, "type": "ingredient"})
            if canonical_name is None and tty == "IN":
                canonical_name = normalized
            if len(synonyms) >= 20:
                break

        brands_payload = ctx.client.get_json(
            f"{BASE}/brands.json",
            params={"ingredientids": rxcui},
            headers=headers,
        )
        brand_properties = []
        _walk_properties(brands_payload, brand_properties)
        brands = []
        seen_brands = set()
        for name, _name_cui, _tty in brand_properties:
            normalized = re.sub(r"\s+", " ", name).strip()
            if not normalized or normalized.lower() in seen_brands:
                continue
            seen_brands.add(normalized.lower())
            brands.append({"text": normalized, "type": "brand"})
            if len(brands) >= 30:
                break
        synonyms.extend(brands)

        return {
            "entity_type": "ingredient",
            "entity_key": rxcui,
            "source_url": f"{BASE}/rxcui/{rxcui}",
            "source_country": None,
            "match_method": "rxnorm_normalize",
            "ingredient": {
                "inn_name": canonical_name or term,
                "rxcui": rxcui,
                "local_ingredient_name": term,
                "synonyms": synonyms,
            },
            "raw_payload": {
                "query": term,
                "rxcui": rxcui,
                "found": found,
                "related": related,
                "brands": brands_payload,
            },
        }
