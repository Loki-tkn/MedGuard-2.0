"""SQLite persistence for canonical ingestion records.

Rules:
    * Original source values are stored in external_records.raw_payload.
    * Imported products, barcodes and labels stay 'imported_unverified'.
    * Missing or empty incoming fields never overwrite existing good data.
    * Records are deduplicated by (source, entity type, entity key); same
      source + same payload is skipped on a new sync.
    * Barcodes keep the exact source value. A source can record a code once;
      other sources may add their own observation row.
"""
import hashlib
import json

from db.connection import utc_now
from db.normalize import (
    barcode_checksum_ok,
    make_dedupe_key,
    normalize_name,
    strength_signature,
)

VALID_CATEGORIES = {
    "prescription_medicine", "otc_medicine", "dietary_supplement",
    "medical_device", "unknown",
}
VALID_ALIAS_TYPES = {"keyword", "synonym", "rxnorm", "local"}
VALID_SYNONYM_TYPES = {"ingredient", "brand", "salt", "foreign"}
VALID_REG_STATUS = {"active", "expired", "revoked", "withdrawn", "unknown"}
VALID_ENTITY_TYPES = {"product", "ingredient", "label", "registration", "recall"}


def _clean(value) -> str:
    return "" if value is None else str(value).strip()


def merge_value(existing, incoming):
    """Keep existing good data when the incoming value is missing."""
    if incoming is None:
        return existing
    if isinstance(incoming, str) and not incoming.strip():
        return existing
    return incoming


def canonical_json(raw_payload) -> str:
    return json.dumps(raw_payload, ensure_ascii=False, sort_keys=True, default=str)


def payload_hash(raw_payload) -> str:
    return hashlib.sha256(canonical_json(raw_payload).encode("utf-8")).hexdigest()


def ensure_source(conn, adapter, now=None) -> int:
    """Insert or update one data_sources row. Returns source_id."""
    now = now or utc_now()
    row = conn.execute(
        "SELECT source_id FROM data_sources WHERE source_code = ?", (adapter.code,)
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE data_sources SET display_name = ?, base_url = ?, country_code = ?, "
            "authority = ?, license_note = ?, is_active = 1, updated_at = ? "
            "WHERE source_id = ?",
            (
                adapter.display_name, adapter.base_url, adapter.country_code,
                adapter.authority, adapter.license_note, now, row["source_id"],
            ),
        )
        return row["source_id"]
    cur = conn.execute(
        "INSERT INTO data_sources (source_code, display_name, base_url, country_code, "
        " authority, license_note, is_active, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
        (
            adapter.code, adapter.display_name, adapter.base_url,
            adapter.country_code, adapter.authority, adapter.license_note, now, now,
        ),
    )
    return cur.lastrowid


def _get_or_create_brand(conn, brand_name, now):
    name = _clean(brand_name)
    if not name:
        return None
    normalized = normalize_name(name)
    if not normalized:
        return None
    row = conn.execute(
        "SELECT brand_id FROM brands WHERE normalized_name = ?", (normalized,)
    ).fetchone()
    if row:
        return row["brand_id"]
    cur = conn.execute(
        "INSERT INTO brands (brand_name, normalized_name, created_at, updated_at) "
        "VALUES (?, ?, ?, ?)",
        (name, normalized, now, now),
    )
    return cur.lastrowid


def _get_or_create_ingredient(conn, name, source_id, now):
    clean = _clean(name)
    normalized = normalize_name(clean)
    if not normalized:
        return None
    row = conn.execute(
        "SELECT ingredient_id FROM ingredients WHERE normalized_name = ?",
        (normalized,),
    ).fetchone()
    if row:
        return row["ingredient_id"]
    cur = conn.execute(
        "INSERT INTO ingredients (inn_name, normalized_name, source_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (clean, normalized, source_id, now, now),
    )
    return cur.lastrowid


def _add_synonyms(conn, ingredient_id, synonyms, source_id, now):
    if not ingredient_id:
        return
    for item in synonyms or []:
        if isinstance(item, str):
            text, syn_type = item, "ingredient"
        elif isinstance(item, dict):
            text = _clean(item.get("text") or item.get("synonym") or item.get("name"))
            syn_type = _clean(item.get("type") or item.get("synonym_type")) or "ingredient"
        else:
            continue
        if not text:
            continue
        if syn_type not in VALID_SYNONYM_TYPES:
            syn_type = "ingredient"
        normalized = normalize_name(text)
        if not normalized:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO ingredient_synonyms "
            "(ingredient_id, synonym, normalized_synonym, synonym_type, source_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (ingredient_id, text, normalized, syn_type, source_id, now),
        )


def _safe_dedupe_key(conn, product_id, product_name, dosage_form, signature):
    key = make_dedupe_key(product_name, dosage_form, signature)
    if not key:
        return None
    row = conn.execute(
        "SELECT product_id FROM products WHERE dedupe_key = ? AND product_id != ?",
        (key, product_id or -1),
    ).fetchone()
    if row:
        # Never merge products by a key collision. Keep them separate.
        return None
    return key


def _find_product_by_registrations(conn, registrations):
    for reg in registrations or []:
        authority = _clean(reg.get("authority"))
        number = _clean(reg.get("registration_number"))
        if not authority or not number:
            continue
        row = conn.execute(
            "SELECT product_id FROM registrations WHERE authority = ? "
            "AND registration_number = ? AND product_id IS NOT NULL ORDER BY registration_id LIMIT 1",
            (authority, number),
        ).fetchone()
        if row:
            return row["product_id"]
    return None


def _find_product_id(conn, entity_type, entity_key):
    row = conn.execute(
        "SELECT product_id FROM external_records WHERE source_id = ? "
        "AND entity_type = ? AND entity_key = ?",
        (entity_key[0], entity_type, entity_key[1]),
    ).fetchone()
    return row["product_id"] if row else None


def is_record_unchanged(conn, source_id, record) -> bool:
    """True when this exact source record with the same payload is stored."""
    entity_type = _clean(record.get("entity_type") or "product")
    entity_key = _clean(record.get("entity_key"))
    if not entity_key:
        return False
    row = conn.execute(
        "SELECT product_id, ingredient_id, record_hash FROM external_records "
        "WHERE source_id = ? AND entity_type = ? AND entity_key = ?",
        (source_id, entity_type, entity_key),
    ).fetchone()
    if not row or row["record_hash"] != payload_hash(record.get("raw_payload") or {}):
        return False
    if entity_type == "product":
        return row["product_id"] is not None
    if entity_type == "ingredient":
        return row["ingredient_id"] is not None
    return True


def _upsert_external(conn, source_id, record, *, product_id, ingredient_id,
                     raw_text, record_hash, now, source_url, match_method):
    existing = conn.execute(
        "SELECT external_id FROM external_records WHERE source_id = ? "
        "AND entity_type = ? AND entity_key = ?",
        (source_id, record["entity_type"], record["entity_key"]),
    ).fetchone()
    source_country = record.get("source_country")
    if existing:
        conn.execute(
            "UPDATE external_records SET product_id = ?, ingredient_id = ?, source_url = ?, "
            "match_method = ?, raw_payload = ?, source_country = ?, record_hash = ?, "
            "last_verified_at = ?, fetched_at = ?, is_current = 1 WHERE external_id = ?",
            (
                product_id, ingredient_id, source_url, match_method, raw_text,
                source_country, record_hash, now, now, existing["external_id"],
            ),
        )
        return existing["external_id"]
    cur = conn.execute(
        "INSERT INTO external_records (source_id, entity_type, entity_key, product_id, "
        " ingredient_id, source_url, match_method, match_confidence, raw_payload, "
        " source_country, record_hash, last_verified_at, verification_status, fetched_at, is_current) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 'imported_unverified', ?, 1)",
        (
            source_id, record["entity_type"], record["entity_key"], product_id,
            ingredient_id, source_url, match_method, raw_text, source_country,
            record_hash, now, now,
        ),
    )
    return cur.lastrowid


def _persist_product(conn, source_id, record, raw_text, record_hash, now, stats):
    product = record.get("product") or {}
    product_name = _clean(product.get("product_name"))
    if not product_name:
        return "skipped", "invalid: missing product name"

    ingredients = record.get("ingredients") or []
    signature = product.get("strength_signature")
    if signature is None and ingredients:
        signature = strength_signature(ingredients)
    dosage_form = _clean(product.get("dosage_form")) or None
    generic_name = _clean(product.get("generic_name")) or None
    category = _clean(product.get("product_category")) or "unknown"
    if category not in VALID_CATEGORIES:
        category = "unknown"
    registrations = record.get("registrations") or []

    existing_ext = conn.execute(
        "SELECT external_id, product_id FROM external_records WHERE source_id = ? "
        "AND entity_type = 'product' AND entity_key = ?",
        (source_id, record["entity_key"]),
    ).fetchone()
    product_id = existing_ext["product_id"] if existing_ext else None
    if not product_id:
        product_id = _find_product_by_registrations(conn, registrations)

    if product_id:
        row = conn.execute(
            "SELECT * FROM products WHERE product_id = ?", (product_id,)
        ).fetchone()
        if row is None:
            product_id = None
    if product_id:
        brand_id = _get_or_create_brand(conn, product.get("brand_name"), now) or row["brand_id"]
        new_name = product_name or row["product_name"]
        new_form = merge_value(row["dosage_form"], dosage_form)
        new_sig = merge_value(row["strength_signature"], signature)
        conn.execute(
            "UPDATE products SET brand_id = ?, product_name = ?, normalized_name = ?, "
            "dosage_form = ?, route = ?, generic_name = ?, product_category = ?, "
            "manufacturer_name = ?, country_code = ?, strength_signature = ?, "
            "pack_description = ?, dedupe_key = ?, updated_at = ? WHERE product_id = ?",
            (
                brand_id,
                new_name,
                normalize_name(new_name),
                new_form,
                merge_value(row["route"], _clean(product.get("route")) or None),
                merge_value(row["generic_name"], generic_name),
                row["product_category"] if category == "unknown" else category,
                merge_value(row["manufacturer_name"], _clean(product.get("manufacturer_name")) or None),
                merge_value(row["country_code"], _clean(product.get("country_code")) or None),
                new_sig,
                merge_value(row["pack_description"], _clean(product.get("pack_description")) or None),
                _safe_dedupe_key(conn, product_id, new_name, new_form, new_sig),
                now,
                product_id,
            ),
        )
        action = "updated"
    else:
        brand_id = _get_or_create_brand(conn, product.get("brand_name"), now)
        dedupe_key = _safe_dedupe_key(conn, None, product_name, dosage_form, signature)
        cur = conn.execute(
            "INSERT INTO products (brand_id, product_name, normalized_name, dosage_form, "
            " route, generic_name, product_category, manufacturer_name, country_code, "
            " strength_signature, pack_description, dedupe_key, verification_status, "
            " origin_source_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'imported_unverified', ?, ?, ?)",
            (
                brand_id, product_name, normalize_name(product_name), dosage_form,
                _clean(product.get("route")) or None, generic_name, category,
                _clean(product.get("manufacturer_name")) or None,
                _clean(product.get("country_code")) or None,
                signature, _clean(product.get("pack_description")) or None,
                dedupe_key, source_id, now, now,
            ),
        )
        product_id = cur.lastrowid
        action = "inserted"

    # Ingredients, strengths and synonyms
    for position, item in enumerate(ingredients, start=1):
        if not isinstance(item, dict):
            continue
        ingredient_id = _get_or_create_ingredient(
            conn, item.get("ingredient_name"), source_id, now
        )
        if not ingredient_id:
            continue
        for column in ("rxcui", "unii", "atc_code"):
            value = _clean(item.get(column))
            if value:
                conn.execute(
                    f"UPDATE ingredients SET {column} = ?, updated_at = ? "
                    f"WHERE ingredient_id = ? AND ({column} IS NULL OR {column} = '')",
                    (value, now, ingredient_id),
                )
        _add_synonyms(conn, ingredient_id, item.get("synonyms"), source_id, now)
        strength_value = item.get("strength_value")
        strength_unit = _clean(item.get("strength_unit")) or None
        if strength_value is None or not strength_unit:
            strength_value, strength_unit = None, None
        conn.execute(
            "INSERT OR IGNORE INTO product_ingredients "
            "(product_id, ingredient_id, strength_value, strength_unit, strength_text, "
            " salt_or_form, position) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                product_id, ingredient_id, strength_value, strength_unit,
                _clean(item.get("strength_text")) or None,
                _clean(item.get("salt_or_form")) or None, position,
            ),
        )

    # Aliases
    for alias in record.get("aliases") or []:
        if isinstance(alias, str):
            text, alias_type = alias, "keyword"
        elif isinstance(alias, dict):
            text = _clean(alias.get("alias") or alias.get("text"))
            alias_type = _clean(alias.get("alias_type")) or "keyword"
        else:
            continue
        if alias_type not in VALID_ALIAS_TYPES:
            alias_type = "keyword"
        normalized = normalize_name(text)
        if not text or not normalized:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO product_aliases "
            "(product_id, alias, normalized_alias, alias_type, source_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (product_id, text, normalized, alias_type, source_id),
        )

    # Barcodes: exact code, provenance per source
    for index, barcode in enumerate(record.get("barcodes") or []):
        if not isinstance(barcode, dict):
            continue
        code = barcode.get("code")
        code = "" if code is None else str(code)
        if not code.strip():
            continue
        checksum = barcode.get("checksum_ok")
        if checksum is None:
            checksum = barcode_checksum_ok(code)
        checksum_value = None if checksum is None else (1 if checksum else 0)
        cur = conn.execute(
            "INSERT OR IGNORE INTO barcodes (product_id, code, symbology, code_role, "
            " is_primary, checksum_ok, verification_status, source_id, retrieved_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'imported_unverified', ?, ?)",
            (
                product_id, code, _clean(barcode.get("symbology")) or None,
                _clean(barcode.get("code_role")) or "package_gtin",
                1 if barcode.get("is_primary", index == 0) else 0,
                checksum_value, source_id, now,
            ),
        )
        if not cur.rowcount:
            stats["duplicate_barcodes"] = stats.get("duplicate_barcodes", 0) + 1

    # Registrations
    for reg in registrations:
        if not isinstance(reg, dict):
            continue
        country = _clean(reg.get("country_code"))
        authority = _clean(reg.get("authority"))
        number = _clean(reg.get("registration_number"))
        if not country or not authority or not number:
            continue
        status = _clean(reg.get("status")) or "unknown"
        if status not in VALID_REG_STATUS:
            status = "unknown"
        existing_reg = conn.execute(
            "SELECT registration_id FROM registrations WHERE authority = ? "
            "AND registration_number = ? AND product_id = ?",
            (authority, number, product_id),
        ).fetchone()
        if existing_reg:
            conn.execute(
                "UPDATE registrations SET registration_type = COALESCE(?, registration_type), "
                "status = ?, issued_date = COALESCE(?, issued_date), "
                "expiry_date = COALESCE(?, expiry_date), holder_name = COALESCE(?, holder_name), "
                "manufacturer_name = COALESCE(?, manufacturer_name), "
                "manufacturer_address = COALESCE(?, manufacturer_address), "
                "source_record_id = COALESCE(?, source_record_id), "
                "notes = COALESCE(?, notes), retrieved_at = ? WHERE registration_id = ?",
                (
                    _clean(reg.get("registration_type")) or None,
                    status,
                    _clean(reg.get("issued_date")) or None,
                    _clean(reg.get("expiry_date")) or None,
                    _clean(reg.get("holder_name")) or None,
                    _clean(reg.get("manufacturer_name")) or None,
                    _clean(reg.get("manufacturer_address")) or None,
                    _clean(reg.get("source_record_id")) or None,
                    _clean(reg.get("notes")) or None,
                    now, existing_reg["registration_id"],
                ),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO registrations (product_id, country_code, authority, "
                " registration_number, registration_type, status, issued_date, expiry_date, "
                " holder_name, manufacturer_name, manufacturer_address, source_id, "
                " source_record_id, retrieved_at, notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    product_id, country, authority, number,
                    _clean(reg.get("registration_type")) or None, status,
                    _clean(reg.get("issued_date")) or None,
                    _clean(reg.get("expiry_date")) or None,
                    _clean(reg.get("holder_name")) or None,
                    _clean(reg.get("manufacturer_name")) or None,
                    _clean(reg.get("manufacturer_address")) or None,
                    source_id, _clean(reg.get("source_record_id")) or record["entity_key"],
                    now, _clean(reg.get("notes")) or None,
                ),
            )

    # Label row
    label = record.get("label")
    if isinstance(label, dict):
        record_key = _clean(record.get("label_key")) or (
            f"{_clean(record.get('source_code')).lower() or 'src'}:{record['entity_key']}"
        )
        existing_label = conn.execute(
            "SELECT label_id FROM drug_labels WHERE source_id = ? AND record_key = ?",
            (source_id, record_key),
        ).fetchone()
        label_values = {
            "set_id": _clean(label.get("set_id")) or None,
            "source_label_id": _clean(label.get("source_label_id")) or None,
            "title": _clean(label.get("title")) or None,
            "brand_name": _clean(label.get("brand_name")) or None,
            "generic_name": _clean(label.get("generic_name")) or None,
            "active_ingredient_text": _clean(label.get("active_ingredient_text")) or None,
            "usage_text": _clean(label.get("usage_text")) or None,
            "dosage_text": _clean(label.get("dosage_text")) or None,
            "warnings_text": _clean(label.get("warnings_text")) or None,
            "interactions_text": _clean(label.get("interactions_text")) or None,
            "effectiveness_text": _clean(label.get("effectiveness_text")) or None,
            "label_version_date": _clean(label.get("label_version_date")) or None,
            "source_url": _clean(label.get("source_url")) or None,
        }
        if existing_label:
            row = conn.execute(
                "SELECT * FROM drug_labels WHERE label_id = ?",
                (existing_label["label_id"],),
            ).fetchone()
            fields = {k: merge_value(row[k], v) for k, v in label_values.items()}
            conn.execute(
                "UPDATE drug_labels SET product_id = ?, set_id = ?, source_label_id = ?, "
                "title = ?, brand_name = ?, generic_name = ?, active_ingredient_text = ?, "
                "usage_text = ?, dosage_text = ?, warnings_text = ?, interactions_text = ?, "
                "effectiveness_text = ?, label_version_date = ?, source_url = ?, retrieved_at = ? "
                "WHERE label_id = ?",
                (
                    product_id, fields["set_id"], fields["source_label_id"], fields["title"],
                    fields["brand_name"], fields["generic_name"],
                    fields["active_ingredient_text"], fields["usage_text"],
                    fields["dosage_text"], fields["warnings_text"],
                    fields["interactions_text"], fields["effectiveness_text"],
                    fields["label_version_date"], fields["source_url"], now,
                    existing_label["label_id"],
                ),
            )
        else:
            try:
                conn.execute(
                    "INSERT INTO drug_labels (source_id, external_id, product_id, record_key, "
                    " set_id, source_label_id, title, brand_name, generic_name, "
                    " active_ingredient_text, usage_text, dosage_text, warnings_text, "
                    " interactions_text, effectiveness_text, label_version_date, source_url, "
                    " retrieved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        source_id, None, product_id, record_key,
                        label_values["set_id"], label_values["source_label_id"],
                        label_values["title"], label_values["brand_name"],
                        label_values["generic_name"], label_values["active_ingredient_text"],
                        label_values["usage_text"], label_values["dosage_text"],
                        label_values["warnings_text"], label_values["interactions_text"],
                        label_values["effectiveness_text"], label_values["label_version_date"],
                        label_values["source_url"], now,
                    ),
                )
            except Exception:
                # A label unique-key collision must not drop the product.
                raise

    match_method = _clean(record.get("match_method")) or "source_ingest"
    _upsert_external(
        conn, source_id, record,
        product_id=product_id, ingredient_id=None,
        raw_text=raw_text, record_hash=record_hash, now=now,
        source_url=_clean(record.get("source_url")) or None,
        match_method=match_method,
    )
    # Link the label row to the external record when both exist.
    conn.execute(
        "UPDATE drug_labels SET external_id = ("
        " SELECT external_id FROM external_records WHERE source_id = ? "
        " AND entity_type = ? AND entity_key = ?) "
        "WHERE source_id = ? AND record_key = ? AND external_id IS NULL",
        (
            source_id, record["entity_type"], record["entity_key"], source_id,
            _clean(record.get("label_key")) or (
                f"{_clean(record.get('source_code')).lower() or 'src'}:{record['entity_key']}"
            ),
        ),
    )
    return action, ""


def _persist_ingredient(conn, source_id, record, raw_text, record_hash, now):
    ingredient = record.get("ingredient") or {}
    name = _clean(ingredient.get("inn_name"))
    rxcui = _clean(ingredient.get("rxcui"))
    local_name = _clean(ingredient.get("local_ingredient_name"))
    ingredient_id = None
    if rxcui:
        row = conn.execute(
            "SELECT ingredient_id FROM ingredients WHERE rxcui = ? LIMIT 1", (rxcui,)
        ).fetchone()
        if row:
            ingredient_id = row["ingredient_id"]
    if not ingredient_id and local_name:
        row = conn.execute(
            "SELECT ingredient_id FROM ingredients WHERE normalized_name = ?",
            (normalize_name(local_name),),
        ).fetchone()
        if row:
            ingredient_id = row["ingredient_id"]
    if not ingredient_id and name:
        row = conn.execute(
            "SELECT ingredient_id FROM ingredients WHERE normalized_name = ?",
            (normalize_name(name),),
        ).fetchone()
        if row:
            ingredient_id = row["ingredient_id"]
    if not ingredient_id:
        if not (name or rxcui):
            return "skipped", "invalid: missing ingredient name"
        if not name:
            name = rxcui
        cur = conn.execute(
            "INSERT INTO ingredients (inn_name, normalized_name, rxcui, source_id, "
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (name, normalize_name(name), rxcui or None, source_id, now, now),
        )
        ingredient_id = cur.lastrowid
        action = "inserted"
    else:
        action = "updated"
        if rxcui:
            conn.execute(
                "UPDATE ingredients SET rxcui = ?, updated_at = ? "
                "WHERE ingredient_id = ? AND (rxcui IS NULL OR rxcui = '')",
                (rxcui, now, ingredient_id),
            )
    # The queried/local term becomes an ingredient synonym too.
    synonyms = list(ingredient.get("synonyms") or [])
    if local_name:
        synonyms.append({"text": local_name, "type": "ingredient"})
    if name:
        synonyms.append({"text": name, "type": "ingredient"})
    _add_synonyms(conn, ingredient_id, synonyms, source_id, now)
    _upsert_external(
        conn, source_id, record, product_id=None, ingredient_id=ingredient_id,
        raw_text=raw_text, record_hash=record_hash, now=now,
        source_url=_clean(record.get("source_url")) or None,
        match_method=_clean(record.get("match_method")) or "terminology_normalize",
    )
    return action, ""


def _persist_recall(conn, source_id, record, raw_text, record_hash, now):
    _upsert_external(
        conn, source_id, record, product_id=None, ingredient_id=None,
        raw_text=raw_text, record_hash=record_hash, now=now,
        source_url=_clean(record.get("source_url")) or None,
        match_method=_clean(record.get("match_method")) or "recall_ingest",
    )
    return "inserted", ""


def persist_record(conn, record, source_id, now=None, stats=None):
    """Persist one canonical record. Returns (action, reason).

    action is 'inserted', 'updated' or 'skipped'. A skipped record either has
    an unchanged payload or failed validation.
    """
    stats = stats if stats is not None else {}
    now = now or utc_now()
    record = dict(record or {})
    entity_type = _clean(record.get("entity_type") or "product")
    if entity_type not in VALID_ENTITY_TYPES:
        return "skipped", f"invalid: unknown entity type {entity_type}"
    record["entity_type"] = entity_type
    record["entity_key"] = _clean(record.get("entity_key"))
    if not record["entity_key"]:
        return "skipped", "invalid: missing entity key"
    raw_payload = record.get("raw_payload")
    if raw_payload is None:
        raw_payload = {}
    raw_text = canonical_json(raw_payload)
    record_hash = payload_hash(raw_payload)

    existing = conn.execute(
        "SELECT product_id, ingredient_id, record_hash FROM external_records "
        "WHERE source_id = ? AND entity_type = ? AND entity_key = ?",
        (source_id, entity_type, record["entity_key"]),
    ).fetchone()
    if existing and existing["record_hash"] == record_hash:
        linked = True
        if entity_type == "product":
            linked = existing["product_id"] is not None
        elif entity_type == "ingredient":
            linked = existing["ingredient_id"] is not None
        if linked:
            return "skipped", "unchanged"

    if entity_type == "product":
        return _persist_product(conn, source_id, record, raw_text, record_hash, now, stats)
    if entity_type == "ingredient":
        return _persist_ingredient(conn, source_id, record, raw_text, record_hash, now)
    if entity_type == "recall":
        return _persist_recall(conn, source_id, record, raw_text, record_hash, now)
    _upsert_external(
        conn, source_id, record, product_id=None, ingredient_id=None,
        raw_text=raw_text, record_hash=record_hash, now=now,
        source_url=_clean(record.get("source_url")) or None,
        match_method=_clean(record.get("match_method")) or "source_ingest",
    )
    return "inserted", ""
