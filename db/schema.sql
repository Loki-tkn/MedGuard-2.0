-- MedGuard 2.0 hybrid medicine database schema (SQLite)
-- Phase B. All statements are idempotent so init_db() can run more than once.
--
-- Data rules built into this schema:
--   * Different strengths and dosage forms are different products.
--   * Combination products keep every ingredient in product_ingredients.
--   * Products are never merged by similar names (dedupe_key is NULL when
--     identity is incomplete, and SQLite allows many NULLs in a UNIQUE key).
--   * Missing strengths, barcodes and registration numbers stay NULL.
--   * Imported rows default to 'imported_unverified'.
--   * Every imported row keeps its source, source key and retrieval time.
--   * Country-specific registrations stay separate rows.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version        INTEGER PRIMARY KEY,
    applied_at     TEXT NOT NULL,             -- ISO-8601 UTC
    description    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS data_sources (
    source_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    source_code    TEXT NOT NULL UNIQUE,      -- LOCAL_JSON, OPENFDA, DAILYMED, RXNORM, DAV
    display_name   TEXT NOT NULL,
    base_url       TEXT,
    country_code   TEXT,                      -- US, VN, NULL for global terminologies
    authority      TEXT,                      -- FDA, NLM, DAV
    license_note   TEXT,
    is_active      INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS brands (
    brand_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    brand_name      TEXT NOT NULL,
    normalized_name TEXT NOT NULL UNIQUE,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingredients (
    ingredient_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    inn_name        TEXT NOT NULL,
    normalized_name TEXT NOT NULL UNIQUE,
    rxcui           TEXT,                     -- RxNorm ingredient CUI, nullable
    unii            TEXT,                     -- FDA UNII, nullable
    atc_code        TEXT,
    source_id       INTEGER REFERENCES data_sources(source_id),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingredients_rxcui ON ingredients(rxcui);

CREATE TABLE IF NOT EXISTS products (
    product_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    brand_id            INTEGER REFERENCES brands(brand_id),
    product_name        TEXT NOT NULL,        -- as shown on the source label
    normalized_name     TEXT NOT NULL,
    dosage_form         TEXT,                 -- tablet, capsule, syrup ...
    route               TEXT,
    generic_name        TEXT,
    product_category    TEXT NOT NULL DEFAULT 'unknown'
        CHECK (product_category IN
               ('prescription_medicine', 'otc_medicine', 'dietary_supplement',
                'medical_device', 'unknown')),
    manufacturer_name   TEXT,
    country_code        TEXT,
    strength_signature  TEXT,                 -- canonical text, NULL if any strength is unknown
    pack_description    TEXT,
    dedupe_key          TEXT UNIQUE,          -- NULL when identity is incomplete
    verification_status TEXT NOT NULL DEFAULT 'imported_unverified'
        CHECK (verification_status IN
               ('imported_unverified', 'source_matched', 'manually_reviewed',
                'regulator_verified', 'retired')),
    origin_source_id    INTEGER NOT NULL REFERENCES data_sources(source_id),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_products_norm_name ON products(normalized_name);
CREATE INDEX IF NOT EXISTS idx_products_brand ON products(brand_id);
CREATE INDEX IF NOT EXISTS idx_products_category ON products(product_category);
CREATE INDEX IF NOT EXISTS idx_products_country ON products(country_code);

CREATE TABLE IF NOT EXISTS product_aliases (
    alias_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id       INTEGER NOT NULL REFERENCES products(product_id) ON DELETE CASCADE,
    alias            TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    alias_type       TEXT NOT NULL DEFAULT 'keyword'
        CHECK (alias_type IN ('keyword', 'synonym', 'rxnorm', 'local')),
    source_id        INTEGER REFERENCES data_sources(source_id),
    UNIQUE (product_id, normalized_alias, alias_type)
);
CREATE INDEX IF NOT EXISTS idx_aliases_norm ON product_aliases(normalized_alias);

-- product_iningredient rows use their own surrogate key. A product can hold
-- several ingredient rows (combinations, different salts or strengths).
CREATE TABLE IF NOT EXISTS product_ingredients (
    product_ingredient_id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id     INTEGER NOT NULL REFERENCES products(product_id) ON DELETE CASCADE,
    ingredient_id  INTEGER NOT NULL REFERENCES ingredients(ingredient_id),
    strength_value REAL,                      -- NULL when not parsed reliably
    strength_unit  TEXT,                      -- normalized unit (mg, mcg, ml ...)
    strength_text  TEXT,                      -- exactly as written in the source
    salt_or_form   TEXT,                      -- trihydrate, dihydrochloride ...
    position       INTEGER NOT NULL DEFAULT 1,
    CHECK (
        (strength_value IS NULL AND strength_unit IS NULL)
        OR (strength_value IS NOT NULL AND strength_unit IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_pi_ingredient ON product_ingredients(ingredient_id);
CREATE INDEX IF NOT EXISTS idx_pi_product ON product_ingredients(product_id);
-- NULL-safe uniqueness: SQLite treats NULLs as different values in a normal
-- UNIQUE constraint, so the columns are wrapped in COALESCE here.
CREATE UNIQUE INDEX IF NOT EXISTS uq_pi_identity ON product_ingredients(
    product_id,
    ingredient_id,
    COALESCE(salt_or_form, ''),
    COALESCE(strength_text, '')
);

CREATE TABLE IF NOT EXISTS registrations (
    registration_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id          INTEGER NOT NULL REFERENCES products(product_id) ON DELETE CASCADE,
    country_code        TEXT NOT NULL,        -- VN, US ...
    authority           TEXT NOT NULL,        -- DAV, FDA ...
    registration_number TEXT NOT NULL,        -- VD-12345-67, NDC ...
    registration_type   TEXT,                 -- VD, VS, GC, VN, OTC, NDA ...
    status              TEXT NOT NULL DEFAULT 'unknown'
        CHECK (status IN ('active', 'expired', 'revoked', 'withdrawn', 'unknown')),
    issued_date         TEXT,
    expiry_date         TEXT,
    holder_name         TEXT,
    manufacturer_name   TEXT,
    manufacturer_address TEXT,
    source_id           INTEGER NOT NULL REFERENCES data_sources(source_id),
    source_record_id    TEXT,
    retrieved_at        TEXT NOT NULL,
    notes               TEXT,
    UNIQUE (authority, registration_number, product_id)
);
CREATE INDEX IF NOT EXISTS idx_reg_number ON registrations(registration_number);
CREATE INDEX IF NOT EXISTS idx_reg_product ON registrations(product_id);
CREATE INDEX IF NOT EXISTS idx_reg_country ON registrations(country_code);

CREATE TABLE IF NOT EXISTS barcodes (
    barcode_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id    INTEGER REFERENCES products(product_id) ON DELETE SET NULL,
    code          TEXT NOT NULL,              -- stored exactly as received
    symbology     TEXT,                       -- EAN13, UPC_A, QR, DATA_MATRIX ...
    code_role     TEXT NOT NULL DEFAULT 'package_gtin'
        CHECK (code_role IN ('package_gtin', 'ndc', 'qr_text', 'other')),
    is_primary    INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    checksum_ok   INTEGER CHECK (checksum_ok IN (0, 1)),   -- NULL = not checked
    verification_status TEXT NOT NULL DEFAULT 'imported_unverified'
        CHECK (verification_status IN
               ('imported_unverified', 'source_matched', 'manually_reviewed',
                'regulator_verified', 'retired')),
    source_id     INTEGER NOT NULL REFERENCES data_sources(source_id),
    retrieved_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_barcodes_code ON barcodes(code);
CREATE INDEX IF NOT EXISTS idx_barcodes_product ON barcodes(product_id);
-- Barcode provenance: the same code may be observed by different sources.
-- One source can record a given code+symbology only once.
CREATE UNIQUE INDEX IF NOT EXISTS uq_barcodes_code_symbology_source ON barcodes(
    code, COALESCE(symbology, ''), source_id
);

CREATE TABLE IF NOT EXISTS external_records (
    external_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id      INTEGER NOT NULL REFERENCES data_sources(source_id),
    entity_type    TEXT NOT NULL
        CHECK (entity_type IN ('product', 'ingredient', 'label', 'registration', 'recall')),
    entity_key     TEXT NOT NULL,             -- setid, rxcui, product_ndc, SĐK ...
    product_id     INTEGER REFERENCES products(product_id) ON DELETE SET NULL,
    ingredient_id  INTEGER REFERENCES ingredients(ingredient_id) ON DELETE SET NULL,
    source_url     TEXT,
    match_method   TEXT,
    match_confidence REAL,
    raw_payload    TEXT,                      -- original JSON text, values unchanged
    source_country TEXT,
    record_hash    TEXT,                      -- SHA-256 of the raw payload
    last_verified_at TEXT,
    verification_status TEXT NOT NULL DEFAULT 'imported_unverified'
        CHECK (verification_status IN
               ('imported_unverified', 'source_matched', 'manually_reviewed',
                'regulator_verified', 'retired')),
    fetched_at     TEXT NOT NULL,
    is_current     INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    UNIQUE (source_id, entity_type, entity_key)
);
CREATE INDEX IF NOT EXISTS idx_ext_product ON external_records(product_id);
CREATE INDEX IF NOT EXISTS idx_ext_ingredient ON external_records(ingredient_id);

CREATE TABLE IF NOT EXISTS ingredient_synonyms (
    synonym_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ingredient_id   INTEGER NOT NULL REFERENCES ingredients(ingredient_id) ON DELETE CASCADE,
    synonym         TEXT NOT NULL,
    normalized_synonym TEXT NOT NULL,
    synonym_type    TEXT NOT NULL DEFAULT 'ingredient'
        CHECK (synonym_type IN ('ingredient', 'brand', 'salt', 'foreign')),
    source_id       INTEGER REFERENCES data_sources(source_id),
    created_at      TEXT NOT NULL,
    UNIQUE (ingredient_id, normalized_synonym, synonym_type)
);
CREATE INDEX IF NOT EXISTS idx_ingredient_syn_norm ON ingredient_synonyms(normalized_synonym);

-- drug_labels keeps one row per source label. record_key is a NOT NULL key
-- for every row, because UNIQUE(set_id, source_label_id) is not safe when
-- either column is NULL (SQLite allows duplicate NULLs).
CREATE TABLE IF NOT EXISTS drug_labels (
    label_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id               INTEGER NOT NULL REFERENCES data_sources(source_id),
    external_id             INTEGER REFERENCES external_records(external_id) ON DELETE SET NULL,
    product_id              INTEGER REFERENCES products(product_id) ON DELETE SET NULL,
    record_key              TEXT NOT NULL,    -- e.g. setid:<id>, label:<id>, local_json:<barcode>
    set_id                  TEXT,             -- DailyMed SPL set ID, nullable
    source_label_id         TEXT,             -- OpenFDA label id, nullable
    title                   TEXT,
    brand_name              TEXT,
    generic_name            TEXT,
    active_ingredient_text  TEXT,
    usage_text              TEXT,
    dosage_text             TEXT,
    warnings_text           TEXT,
    interactions_text       TEXT,
    effectiveness_text      TEXT,
    label_version_date      TEXT,
    source_url              TEXT,
    retrieved_at            TEXT NOT NULL,
    UNIQUE (source_id, record_key)
);
CREATE INDEX IF NOT EXISTS idx_labels_setid ON drug_labels(set_id);
CREATE INDEX IF NOT EXISTS idx_labels_product ON drug_labels(product_id);
-- Partial unique indexes cover the non-NULL cases only.
CREATE UNIQUE INDEX IF NOT EXISTS uq_drug_labels_setid ON drug_labels(source_id, set_id)
    WHERE set_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_drug_labels_source_label ON drug_labels(source_id, source_label_id)
    WHERE source_label_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS sync_logs (
    sync_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id        INTEGER NOT NULL REFERENCES data_sources(source_id),
    action           TEXT NOT NULL,           -- migrate_json, fetch_label, lookup ...
    query_term       TEXT,
    cursor_from      TEXT,
    cursor_to        TEXT,
    status           TEXT NOT NULL CHECK (status IN ('running', 'success', 'partial', 'failed')),
    started_at       TEXT NOT NULL,
    finished_at      TEXT,
    records_fetched  INTEGER NOT NULL DEFAULT 0,
    records_inserted INTEGER NOT NULL DEFAULT 0,
    records_updated  INTEGER NOT NULL DEFAULT 0,
    records_skipped  INTEGER NOT NULL DEFAULT 0,
    error_text       TEXT
);
CREATE INDEX IF NOT EXISTS idx_sync_source_time ON sync_logs(source_id, started_at);
