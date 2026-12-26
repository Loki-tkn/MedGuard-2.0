"""Read-only statistics and sync history for the database admin section."""
from db.connection import utc_now


def _count(conn, sql, params=()):
    row = conn.execute(sql, params).fetchone()
    return row[0] if row else 0


def get_admin_stats(conn):
    """Return counts, source/country/category breakdowns and sync status."""
    stats = {
        "totals": {
            "products": _count(conn, "SELECT COUNT(*) FROM products"),
            "ingredients": _count(conn, "SELECT COUNT(*) FROM ingredients"),
            "brands": _count(conn, "SELECT COUNT(*) FROM brands"),
            "registrations": _count(conn, "SELECT COUNT(*) FROM registrations"),
            "barcodes": _count(conn, "SELECT COUNT(*) FROM barcodes"),
            "labels": _count(conn, "SELECT COUNT(*) FROM drug_labels"),
            "external_records": _count(conn, "SELECT COUNT(*) FROM external_records"),
        },
        "by_source": [],
        "by_country": [],
        "by_category": [],
        "last_success": None,
        "failed_jobs": [],
        "sync_history": [],
    }
    stats["by_source"] = [
        {"source": row["source_code"], "display_name": row["display_name"], "products": row["n"]}
        for row in conn.execute(
            "SELECT ds.source_code, ds.display_name, COUNT(p.product_id) AS n "
            "FROM data_sources ds LEFT JOIN products p ON p.origin_source_id = ds.source_id "
            "GROUP BY ds.source_id ORDER BY ds.source_code"
        ).fetchall()
    ]
    stats["by_country"] = [
        {"country_code": row["country_code"] or "(unknown)", "products": row["n"]}
        for row in conn.execute(
            "SELECT country_code, COUNT(*) AS n FROM products "
            "GROUP BY country_code ORDER BY n DESC, country_code"
        ).fetchall()
    ]
    stats["by_category"] = [
        {"product_category": row["product_category"], "products": row["n"]}
        for row in conn.execute(
            "SELECT product_category, COUNT(*) AS n FROM products "
            "GROUP BY product_category ORDER BY n DESC, product_category"
        ).fetchall()
    ]
    last = conn.execute(
        "SELECT sl.*, ds.source_code FROM sync_logs sl "
        "JOIN data_sources ds ON ds.source_id = sl.source_id "
        "WHERE sl.status = 'success' ORDER BY sl.finished_at DESC, sl.sync_id DESC LIMIT 1"
    ).fetchone()
    if last:
        stats["last_success"] = dict(last)
    rows = conn.execute(
        "SELECT sl.*, ds.source_code FROM sync_logs sl "
        "JOIN data_sources ds ON ds.source_id = sl.source_id "
        "ORDER BY sl.sync_id DESC LIMIT 25"
    ).fetchall()
    history = [dict(row) for row in rows]
    stats["sync_history"] = history
    stats["failed_jobs"] = [
        row for row in history if row["status"] in ("failed", "partial")
    ]
    return stats


def get_sync_history(conn, limit=50):
    rows = conn.execute(
        "SELECT sl.*, ds.source_code FROM sync_logs sl "
        "JOIN data_sources ds ON ds.source_id = sl.source_id "
        "ORDER BY sl.sync_id DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    return [dict(row) for row in rows]
