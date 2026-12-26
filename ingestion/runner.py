"""Synchronization runner shared by the CLI and the admin UI."""
import json
import logging
import sqlite3
import tempfile
from pathlib import Path

from db.connection import DEFAULT_DB_PATH, connect, init_db, utc_now
from ingestion.base import HttpClient, SyncContext
from ingestion.persist import ensure_source, persist_record
from ingestion.sources import all_adapters, get_adapter

logger = logging.getLogger("medguard.ingestion")

BATCH_COMMIT_SIZE = 20
ERROR_TEXT_LIMIT = 4000


def _last_cursor(conn, source_id, query_term):
    row = conn.execute(
        "SELECT cursor_to FROM sync_logs WHERE source_id = ? AND query_term = ? "
        "AND status IN ('success', 'partial') AND cursor_to IS NOT NULL AND cursor_to != '' "
        "ORDER BY sync_id DESC LIMIT 1",
        (source_id, query_term),
    ).fetchone()
    return row["cursor_to"] if row else None


def sync_one(
    conn,
    adapter,
    *,
    query=None,
    limit=None,
    full=False,
    dry_run=False,
    page_size=None,
    resource=None,
    since=None,
    file=None,
    client=None,
    min_interval=None,
    max_retries=3,
    backoff_base=1.0,
    timeout=120.0,
):
    """Run one source adapter and return a summary dict."""
    started_at = utc_now()
    source_id = ensure_source(conn, adapter, started_at)
    query_term = query or file or resource or ""
    cursor_from = since
    if cursor_from is None and not full:
        cursor_from = _last_cursor(conn, source_id, query_term)
    resolved_limit = limit
    if resolved_limit is None and not full:
        resolved_limit = adapter.default_limit

    cur = conn.execute(
        "INSERT INTO sync_logs (source_id, action, query_term, cursor_from, status, started_at) "
        "VALUES (?, ?, ?, ?, 'running', ?)",
        (
            source_id,
            f"sync_{adapter.code.lower()}",
            query_term,
            cursor_from,
            started_at,
        ),
    )
    sync_id = cur.lastrowid
    if not dry_run:
        conn.commit()

    if client is None:
        interval = adapter.min_interval if min_interval is None else min_interval
        client = HttpClient(
            min_interval=interval,
            timeout=timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
        )
    ctx = SyncContext(
        conn,
        client,
        source_id,
        query=query,
        limit=resolved_limit,
        full=full,
        since=cursor_from,
        page_size=page_size,
        resource=resource,
        file=file,
        incremental=not full,
    )
    summary = {
        "source": adapter.code,
        "display_name": adapter.display_name,
        "sync_id": sync_id,
        "dry_run": bool(dry_run),
        "status": "success",
        "started_at": started_at,
        "finished_at": None,
        "records_fetched": 0,
        "records_inserted": 0,
        "records_updated": 0,
        "records_skipped": 0,
        "records_invalid": 0,
        "duplicate_barcodes": 0,
        "errors": [],
        "cursor_from": cursor_from,
        "cursor_to": None,
        "limit": resolved_limit,
        "query": query,
    }

    batch = 0
    try:
        for record in adapter.iter_records(ctx):
            summary["records_fetched"] += 1
            stats = {}
            entity_key = record.get("entity_key") if isinstance(record, dict) else "?"
            conn.execute("SAVEPOINT mg_record")
            try:
                action, reason = persist_record(
                    conn, record, source_id, now=utc_now(), stats=stats
                )
                conn.execute("RELEASE SAVEPOINT mg_record")
            except Exception as exc:
                conn.execute("ROLLBACK TO SAVEPOINT mg_record")
                conn.execute("RELEASE SAVEPOINT mg_record")
                message = f"record {entity_key}: {type(exc).__name__}: {exc}"
                logger.error("Source %s record failed: %s", adapter.code, message)
                summary["records_invalid"] += 1
                summary["errors"].append(message)
                summary["records_skipped"] += 1
                continue

            if action == "inserted":
                summary["records_inserted"] += 1
            elif action == "updated":
                summary["records_updated"] += 1
            else:
                summary["records_skipped"] += 1
                if str(reason).startswith("invalid"):
                    summary["records_invalid"] += 1
                    summary["errors"].append(f"record {entity_key}: {reason}")
            summary["duplicate_barcodes"] += stats.get("duplicate_barcodes", 0)
            batch += 1
            if not dry_run and batch >= BATCH_COMMIT_SIZE:
                conn.commit()
                batch = 0
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        logger.error("Source %s sync failed: %s", adapter.code, message)
        summary["errors"].append(message)
        summary["records_skipped"] += ctx.skipped
        summary["cursor_to"] = ctx.cursor_to
        if summary["records_inserted"] or summary["records_updated"]:
            summary["status"] = "partial"
        else:
            summary["status"] = "failed"
    else:
        summary["records_skipped"] += ctx.skipped
        summary["cursor_to"] = ctx.cursor_to
        if summary["records_invalid"] or summary["errors"]:
            summary["status"] = "partial"
        else:
            summary["status"] = "success"

    summary["finished_at"] = utc_now()
    error_text = None
    if summary["errors"]:
        error_text = "\n".join(str(e) for e in summary["errors"])[:ERROR_TEXT_LIMIT]
    if not dry_run:
        conn.execute(
            "UPDATE sync_logs SET status = ?, finished_at = ?, records_fetched = ?, "
            "records_inserted = ?, records_updated = ?, records_skipped = ?, "
            "cursor_to = ?, error_text = ? WHERE sync_id = ?",
            (
                summary["status"], summary["finished_at"], summary["records_fetched"],
                summary["records_inserted"], summary["records_updated"],
                summary["records_skipped"], summary["cursor_to"], error_text, sync_id,
            ),
        )
        conn.commit()
    return summary


def _resolve_adapters(sources):
    codes = []
    for item in sources or []:
        codes.extend(str(item).split(","))
    codes = [c.strip().lower() for c in codes if c.strip()]
    if not codes or "all" in codes:
        return all_adapters()
    adapters = []
    for code in codes:
        adapters.append(get_adapter(code))
    return adapters


def _run_adapters(conn, adapters, kwargs):
    results = []
    for adapter in adapters:
        results.append(sync_one(conn, adapter, **kwargs))
    return results


def _aggregate(results, dry_run):
    totals = {
        "records_fetched": sum(r["records_fetched"] for r in results),
        "records_inserted": sum(r["records_inserted"] for r in results),
        "records_updated": sum(r["records_updated"] for r in results),
        "records_skipped": sum(r["records_skipped"] for r in results),
        "records_invalid": sum(r["records_invalid"] for r in results),
        "duplicate_barcodes": sum(r["duplicate_barcodes"] for r in results),
    }
    status = "success"
    if any(r["status"] == "failed" for r in results):
        status = "failed" if all(r["status"] == "failed" for r in results) else "partial"
    elif any(r["status"] == "partial" for r in results):
        status = "partial"
    return {
        "dry_run": bool(dry_run),
        "status": status,
        "totals": totals,
        "results": results,
    }


def run_sync(
    db_path=None,
    sources=None,
    *,
    dry_run=False,
    query=None,
    limit=None,
    full=False,
    page_size=None,
    resource=None,
    since=None,
    file=None,
    client=None,
    min_interval=None,
    max_retries=3,
    backoff_base=1.0,
    timeout=120.0,
):
    """Sync one, several or all sources.

    dry_run copies the database to a temporary file and rolls back all
    writes, so a preview never changes the real database.
    """
    db_path = str(db_path or DEFAULT_DB_PATH)
    adapters = _resolve_adapters(sources)
    kwargs = dict(
        query=query, limit=limit, full=full, dry_run=dry_run,
        page_size=page_size, resource=resource, since=since, file=file,
        client=client, min_interval=min_interval, max_retries=max_retries,
        backoff_base=backoff_base, timeout=timeout,
    )
    if dry_run:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_db = Path(tmp) / "preview.db"
            if Path(db_path).exists():
                source_conn = connect(db_path)
                target_conn = sqlite3.connect(str(tmp_db))
                try:
                    source_conn.backup(target_conn)
                finally:
                    target_conn.close()
                    source_conn.close()
            conn = connect(tmp_db)
            try:
                init_db(conn)
                results = _run_adapters(conn, adapters, kwargs)
            finally:
                conn.close()
        return _aggregate(results, True)

    conn = connect(db_path)
    try:
        init_db(conn)
        results = _run_adapters(conn, adapters, kwargs)
    finally:
        conn.close()
    return _aggregate(results, False)


def results_as_json(result):
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)
