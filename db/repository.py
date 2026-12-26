"""Read access to the MedGuard SQLite database for the legacy DataFrame contract.

The app still uses database.json in Phase D. This module returns the same
7 columns and the same matched-medicine dict that app.py expects, so Phase E
can switch the loader without changing UI code.
"""
import json

import pandas as pd

from .connection import DEFAULT_DB_PATH, connect
from .normalize import normalize_text

REQUIRED_COLUMNS = [
    "barcode",
    "drug_name",
    "active_ingredient",
    "dosage",
    "uses",
    "contraindications",
    "keywords",
]

# Column order used by app.py's standardize_dataframe (keywords is last).
LEGACY_COLUMN_ORDER = [
    "barcode",
    "keywords",
    "drug_name",
    "active_ingredient",
    "dosage",
    "uses",
    "contraindications",
]

# The label row that supplies the legacy free-text fields. LOCAL_JSON rows are
# preferred during the migration period; other labels are used when no local
# row exists for the product.
_DISPLAY_LABEL_SQL = """
    SELECT l.label_id, l.active_ingredient_text, l.usage_text, l.dosage_text,
           l.warnings_text, l.title
    FROM drug_labels l
    JOIN data_sources ds ON ds.source_id = l.source_id
    WHERE l.product_id = ?
    ORDER BY CASE WHEN ds.source_code = 'LOCAL_JSON' THEN 0 ELSE 1 END,
             l.label_id
    LIMIT 1
"""


class MedicineRepository:
    """Read-only repository over the MedGuard SQLite schema."""

    def __init__(self, db_path=None, conn=None):
        self._owns_connection = conn is None
        self.conn = conn if conn is not None else connect(db_path or DEFAULT_DB_PATH)

    def close(self):
        if self._owns_connection:
            self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _product_ids(self):
        rows = self.conn.execute(
            "SELECT product_id FROM products ORDER BY product_id"
        ).fetchall()
        return [row["product_id"] for row in rows]

    def _display_label(self, product_id):
        return self.conn.execute(_DISPLAY_LABEL_SQL, (product_id,)).fetchone()

    def _primary_barcode(self, product_id) -> str:
        row = self.conn.execute(
            "SELECT code FROM barcodes WHERE product_id = ? "
            "ORDER BY is_primary DESC, barcode_id ASC LIMIT 1",
            (product_id,),
        ).fetchone()
        return row["code"] if row else ""

    def _aliases(self, product_id) -> list:
        rows = self.conn.execute(
            "SELECT alias FROM product_aliases WHERE product_id = ? "
            "ORDER BY CASE WHEN alias_type = 'local' THEN 0 ELSE 1 END, alias_id",
            (product_id,),
        ).fetchall()
        return [row["alias"] for row in rows]

    def _ingredient_text(self, product_id) -> str:
        """Rebuild active-ingredient text from product_ingredients rows."""
        rows = self.conn.execute(
            """
            SELECT i.inn_name, pi.salt_or_form, pi.strength_text
            FROM product_ingredients pi
            JOIN ingredients i ON i.ingredient_id = pi.ingredient_id
            WHERE pi.product_id = ?
            ORDER BY pi.position, pi.product_ingredient_id
            """,
            (product_id,),
        ).fetchall()
        parts = []
        for row in rows:
            name = row["inn_name"] or ""
            if row["salt_or_form"]:
                name = f"{name} {row['salt_or_form']}"
            if row["strength_text"]:
                name = f"{name} {row['strength_text']}"
            if name.strip():
                parts.append(name.strip())
        return ", ".join(parts)

    def _raw_payload_active_ingredient(self, product_id):
        """Return the exact active_ingredient text from the imported raw record."""
        rows = self.conn.execute(
            """
            SELECT er.raw_payload
            FROM external_records er
            JOIN data_sources ds ON ds.source_id = er.source_id
            WHERE er.product_id = ? AND er.entity_type = 'product'
              AND er.raw_payload IS NOT NULL
            ORDER BY CASE WHEN ds.source_code = 'LOCAL_JSON' THEN 0 ELSE 1 END,
                     er.external_id
            """,
            (product_id,),
        ).fetchall()
        for row in rows:
            try:
                payload = json.loads(row["raw_payload"])
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and payload.get("active_ingredient") is not None:
                return str(payload["active_ingredient"])
        return None

    def _legacy_row(self, product_id) -> dict:
        product = self.conn.execute(
            "SELECT product_name FROM products WHERE product_id = ?", (product_id,)
        ).fetchone()
        if not product:
            return None
        label = self._display_label(product_id)
        raw_active = None
        dosage = ""
        uses = ""
        contraindications = ""
        if label is not None:
            # Keep the original text exactly, including an empty string.
            raw_active = label["active_ingredient_text"]
            dosage = label["dosage_text"] or ""
            uses = label["usage_text"] or ""
            contraindications = label["warnings_text"] or ""
        if raw_active is None:
            # No label text. Use the imported raw record before any rebuild.
            raw_active = self._raw_payload_active_ingredient(product_id)
        if raw_active is None:
            # Only rebuild when no original text exists anywhere.
            raw_active = self._ingredient_text(product_id)
        active_ingredient = raw_active or ""
        return {
            "barcode": self._primary_barcode(product_id),
            "keywords": self._aliases(product_id),
            "drug_name": product["product_name"] or "",
            "active_ingredient": active_ingredient,
            "dosage": dosage,
            "uses": uses,
            "contraindications": contraindications,
        }

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def to_legacy_dataframe(self) -> pd.DataFrame:
        """Return all products as the 7-column DataFrame expected by app.py."""
        rows = []
        for product_id in self._product_ids():
            row = self._legacy_row(product_id)
            if row is not None:
                rows.append(row)
        return pd.DataFrame(rows, columns=LEGACY_COLUMN_ORDER)

    def find_product_id_by_barcode(self, code):
        """Return the product_id linked to an exact barcode, or None."""
        row = self.conn.execute(
            "SELECT product_id FROM barcodes WHERE code = ? AND product_id IS NOT NULL "
            "ORDER BY is_primary DESC, barcode_id ASC LIMIT 1",
            (str(code or "").strip(),),
        ).fetchone()
        return row["product_id"] if row else None

    def to_matched_med_dict(self, product_id=None, barcode=None):
        """Return one product as the matched-medicine dict used by app.py.

        The dict has exactly the 7 legacy keys. Returns None when not found.
        """
        if product_id is None and barcode is not None:
            product_id = self.find_product_id_by_barcode(barcode)
        if product_id is None:
            return None
        return self._legacy_row(product_id)
