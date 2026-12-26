"""External (live) medicine lookup for MedGuard 2.0.

This module queries the already-supported medicine sources (OpenFDA, DailyMed,
RxNorm, DAV, ...) at scan time, normalizes the returned records, deduplicates
them and (optionally) caches valid product records into SQLite through the
existing persistence layer.

It reuses the ingestion adapters instead of duplicating API integrations.
"""
from __future__ import annotations

import concurrent.futures
from typing import Any, Dict, List, Optional

from ingestion.base import HttpClient, SyncContext
from ingestion.persist import ensure_source, persist_record
from ingestion.search import build_search_query, select_sources
from ingestion.sources import get_adapter

__all__ = [
    "build_external_queries",
    "search_external_sources",
    "search_external_products",
    "records_to_candidates",
]


def _normalize_text(value):
    return " ".join(str(value or "").split()).strip()


def build_external_queries(ocr_text: str) -> List[str]:
    """Build several focused query strings from OCR text."""
    if not ocr_text or not str(ocr_text).strip():
        return []
    fields = build_search_query(ocr_text)
    queries: List[str] = []
    brand = fields.get("brand_candidate")
    if brand:
        queries.append(str(brand))
    ingredients = fields.get("ingredients") or []
    names = [str(i.get("canonical", "")).strip() for i in ingredients if i.get("canonical")]
    if names:
        queries.append(" ".join(names))
        for item in ingredients:
            name = str(item.get("canonical", "")).strip()
            strength = str(item.get("strength_text") or "").strip()
            if name:
                queries.append((name + " " + strength).strip() if strength else name)
        if len(names) >= 2:
            queries.append(" ".join(names[:2]))
    # fallback tokens
    if not queries:
        for token in str(ocr_text).split():
            if len(token) >= 4 and token.isalpha():
                queries.append(token)
                break
    seen = set()
    out = []
    for q in queries:
        q = _normalize_text(q)
        if q and q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
    return out


def _record_to_candidate(record: Dict[str, Any], source_code: str) -> Dict[str, Any]:
    product = record.get("product") or {}
    label = record.get("label") or {}
    active_text = label.get("active_ingredient_text")
    if not active_text:
        parts = []
        for item in record.get("ingredients") or []:
            name = item.get("ingredient_name") or item.get("canonical")
            strength = item.get("strength_text")
            if name:
                parts.append((str(name) + (" " + str(strength) if strength else "")).strip())
        active_text = "; ".join(parts)
    barcodes = record.get("barcodes") or []
    barcode = barcodes[0].get("code") if barcodes and isinstance(barcodes[0], dict) else ""
    registrations = record.get("registrations") or []
    reg_no = registrations[0].get("registration_number") if registrations and isinstance(registrations[0], dict) else None
    return {
        "drug_name": product.get("product_name"),
        "brand_name": product.get("brand_name"),
        "generic_name": product.get("generic_name"),
        "active_ingredient": active_text,
        "dosage_form": product.get("dosage_form"),
        "route": product.get("route"),
        "manufacturer_name": product.get("manufacturer_name"),
        "country_code": product.get("country_code") or record.get("source_country"),
        "product_category": product.get("product_category"),
        "barcode": barcode or "",
        "registration_number": reg_no,
        "source": source_code,
        "source_url": record.get("source_url") or label.get("source_url"),
        "match_method": record.get("match_method"),
        "verification_status": "imported_unverified",
        "external": True,
    }


def records_to_candidates(records: List[Any]) -> List[Dict[str, Any]]:
    """Convert (source_code, record) pairs or records into candidate dicts."""
    out = []
    seen = set()
    for item in records or []:
        if isinstance(item, tuple) and len(item) == 2:
            source_code, record = item
        else:
            source_code = (item or {}).get("source_code") or (item or {}).get("_source")
            record = item
        if not isinstance(record, dict):
            continue
        if not source_code:
            source_code = (record.get("product") or {}).get("country_code") and "EXTERNAL" or "EXTERNAL"
        cand = _record_to_candidate(record, str(source_code))
        key = (
            str(cand.get("drug_name") or "").lower(),
            str(cand.get("active_ingredient") or "").lower(),
            str(cand.get("dosage_form") or "").lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
    return out


def _fetch_one_source(source_code, queries, timeout, max_results, client):
    adapter = get_adapter(source_code)
    if client is None:
        http = HttpClient(min_interval=getattr(adapter, "min_interval", 0.0), timeout=timeout, max_retries=1, backoff_base=0.5)
    elif isinstance(client, HttpClient):
        http = client
    elif hasattr(client, "request"):
        http = HttpClient(min_interval=getattr(adapter, "min_interval", 0.0), timeout=timeout, max_retries=0, session=client)
    else:
        http = HttpClient(min_interval=getattr(adapter, "min_interval", 0.0), timeout=timeout, max_retries=1, backoff_base=0.5)

    records = []
    errors = []
    fetched = 0
    status = "no_results"
    for q in queries or []:
        try:
            ctx = SyncContext(
                None, http, 0,
                query=q, limit=max_results, page_size=max_results,
                resource="label" if source_code == "OPENFDA" else None,
                full=True, incremental=False,
            )
            for record in adapter.iter_records(ctx):
                records.append((source_code, record))
                fetched += 1
        except Exception as exc:  # pragma: no cover - network dependent
            errors.append(f"{source_code} {q}: {type(exc).__name__}: {exc}")
    if errors and fetched == 0:
        status = "failed"
    elif fetched > 0:
        status = "success"
    return source_code, records, status, errors, fetched


def search_external_sources(
    conn=None,
    ocr_text=None,
    barcode=None,
    brand_query=None,
    generic_query=None,
    country_code=None,
    synonym_map=None,
    client=None,
    session=None,
    persist=True,
    timeout=10.0,
    max_results=5,
    concurrent=False,
    **kwargs,
) -> Dict[str, Any]:
    """Query external sources concurrently/sequentially and cache valid records."""
    # normalize queries
    queries: List[str] = []
    if brand_query:
        queries.append(str(brand_query))
    if generic_query and generic_query != brand_query:
        queries.append(str(generic_query))
    if not queries and ocr_text:
        queries = build_external_queries(ocr_text)
    if not queries and barcode:
        queries = [str(barcode)]
    # de-dup
    seen = set()
    deduped = []
    for q in queries:
        qn = _normalize_text(q)
        if qn and qn.lower() not in seen:
            seen.add(qn.lower())
            deduped.append(qn)
    queries = deduped

    sources = select_sources(country_code)
    # if barcode provided, still use selected sources

    http_client = None
    if client is not None:
        if isinstance(client, HttpClient):
            http_client = client
        elif hasattr(client, "request"):
            http_client = HttpClient(min_interval=0.0, timeout=timeout, max_retries=0, session=client)
        else:
            http_client = client
    elif session is not None:
        http_client = HttpClient(min_interval=0.0, timeout=timeout, max_retries=1, session=session)

    source_results: Dict[str, Any] = {}
    all_records: List[Any] = []
    cached_count = 0

    if concurrent and len(sources) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(sources)) as executor:
            futures = {
                executor.submit(_fetch_one_source, sc, queries, timeout, max_results, http_client): sc
                for sc in sources
            }
            for fut in concurrent.futures.as_completed(futures):
                sc, records, status, errors, fetched = fut.result()
                source_results[sc] = {
                    "status": status,
                    "fetched": fetched,
                    "cached": 0,
                    "errors": errors,
                }
                all_records.extend(records)
    else:
        for sc in sources:
            sc2, records, status, errors, fetched = _fetch_one_source(sc, queries, timeout, max_results, http_client)
            source_results[sc2] = {
                "status": status,
                "fetched": fetched,
                "cached": 0,
                "errors": errors,
            }
            all_records.extend(records)

    # Persist (cache) in the main thread.
    if persist and conn is not None:
        for source_code, record in all_records:
            try:
                adapter = get_adapter(source_code)
                source_id = ensure_source(conn, adapter)
                action, reason = persist_record(conn, record, source_id)
                if action in ("inserted", "updated"):
                    source_results[source_code]["cached"] = source_results[source_code].get("cached", 0) + (1 if action == "inserted" else 0)
                    if action == "inserted":
                        cached_count += 1
            except Exception as exc:
                source_results[source_code]["errors"].append(f"persist {type(exc).__name__}: {exc}")

    candidates = records_to_candidates(all_records)

    # overall status
    statuses = [v.get("status") for v in source_results.values()]
    if any(s == "success" for s in statuses):
        overall = "success"
    elif all(s == "failed" for s in statuses) and statuses:
        overall = "failed"
    else:
        overall = "no_results"

    return {
        "status": overall,
        "candidates": candidates,
        "sources": source_results,
        "cached_count": cached_count,
        "query_terms": queries,
        "source_count": len(sources),
    }


# Backwards/alternate names.
search_external_products = search_external_sources


def search_medicines(conn, ocr_text=None, barcode=None, country_code=None, synonym_map=None,
                     client=None, persist=True, timeout=10.0, max_results=5, **kwargs):
    """Local-first search with external fallback."""
    from ingestion.search import search_local_products

    local = search_local_products(
        conn, ocr_text=ocr_text, barcode=barcode, country_code=country_code, synonym_map=synonym_map
    )
    external = None
    if local.get("status") not in ("barcode_match", "product_match"):
        external = search_external_sources(
            conn=conn, ocr_text=ocr_text, barcode=barcode, country_code=country_code,
            synonym_map=synonym_map, client=client, persist=persist, timeout=timeout,
            max_results=max_results, **kwargs,
        )
    return {"local": local, "external": external}
