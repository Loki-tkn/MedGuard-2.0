"""Vietnam DAV adapter (Drug Administration of Vietnam public list).

Public endpoint used by https://dichvucong.dav.gov.vn/congbothuoc:
    POST /api/services/app/soDangKy/GetAllPublicServerPaging
No login is needed for the public registration list. The API is paged and
returns the original data of issued registration numbers.
"""
import re

from db.normalize import parse_active_ingredients
from ingestion.base import FetchError, SourceAdapter
from ingestion.normalize_records import (
    as_text,
    clean_iso_utc,
    strength_from_pure_text,
)

ENDPOINT = "https://dichvucong.dav.gov.vn/api/services/app/soDangKy/GetAllPublicServerPaging"
PUBLIC_PAGE = "https://dichvucong.dav.gov.vn/congbothuoc"


def clean_ingredient_name(text):
    """Extract an ingredient name from a DAV active-ingredient description.

    Only clear lead phrases are removed. The original text stays in
    raw_payload and in the label text.
    """
    raw = as_text(text)
    if not raw:
        return None
    lowered = raw.lower()
    for marker in ("chứa", "gồm"):
        idx = lowered.rfind(marker)
        if idx != -1:
            raw = raw[idx + len(marker):].strip(" :;-")
            break
    else:
        if ":" in raw:
            raw = raw.rsplit(":", 1)[-1].strip()
    name = raw.split("(", 1)[0].strip(" ;,.-")
    name = re.sub(r"\s+", " ", name)
    if not name or len(name) > 120 or not re.search(r"[A-Za-zÀ-ỹ]", name):
        return None
    return name


def dav_ingredients(active_text, strength_text):
    """Build conservative ingredient rows from DAV fields.

    Strength comes from the source only. Ratios and unclear values stay NULL.
    """
    active = as_text(active_text)
    strength = as_text(strength_text)
    items = []

    # Case 1: the strength field itself holds 'Name strength; Name strength'.
    if strength:
        parsed, unparsed = parse_active_ingredients(strength)
        if parsed and not unparsed:
            return parsed

    # A strength next to an ml volume (for example 'Mỗi 5ml chứa ...' + '250mg')
    # is a concentration context. Keep the strength NULL instead of guessing.
    ratio_context = bool(re.search(r"\b\d+(?:[.,]\d+)?\s*ml\b", active, re.IGNORECASE))

    # Case 2: the active-ingredient field has a parsable list.
    if active:
        parsed, _unparsed = parse_active_ingredients(active)
        if parsed:
            items = parsed
            if (
                len(items) == 1
                and items[0]["strength_value"] is None
                and strength
                and not ratio_context
            ):
                pure = strength_from_pure_text(strength)
                if pure:
                    items[0].update(
                        strength_value=pure[0], strength_unit=pure[1], strength_text=pure[2]
                    )
            return items

    # Case 3: single ingredient description with a separate strength.
    name = clean_ingredient_name(active)
    if not name:
        return []
    item = {
        "ingredient_name": name,
        "strength_value": None,
        "strength_unit": None,
        "strength_text": None,
        "salt_or_form": None,
    }
    pure = strength_from_pure_text(strength) if (strength and not ratio_context) else None
    if pure:
        item.update(strength_value=pure[0], strength_unit=pure[1], strength_text=pure[2])
    return [item]


def dav_status(item):
    if item.get("isDaRutSoDangKy"):
        return "revoked"
    if item.get("isHetHan"):
        return "expired"
    return "active"


class DAVAdapter(SourceAdapter):
    code = "DAV"
    display_name = "Vietnam Drug Administration (DAV) public registration list"
    base_url = "https://dichvucong.dav.gov.vn/congbothuoc"
    country_code = "VN"
    authority = "DAV"
    license_note = "Public DAV registration publication page. Original registration data."
    min_interval = 0.3
    default_limit = 50

    def iter_records(self, ctx):
        limit = ctx.limit
        page_size = min(max(1, int(ctx.page_size or 50)), 100)
        skip = 0
        yielded = 0
        last_id = None
        if ctx.since and ctx.incremental and not ctx.full:
            try:
                last_id = int(str(ctx.since))
            except (TypeError, ValueError):
                last_id = None
        while True:
            payload = {
                "filterText": ctx.query or "",
                "SoDangKyThuoc": {},
                "KichHoat": True,
                "skipCount": skip,
                "maxResultCount": page_size,
                "sorting": None,
            }
            data = ctx.client.post_json(
                ENDPOINT,
                payload,
                headers={
                    "User-Agent": "MedGuard/2.0 ingestion",
                    "Content-Type": "application/json",
                },
                timeout=60,
            )
            if not data:
                break
            result = data.get("result") or {}
            items = result.get("items") or []
            if not items:
                break
            stop = False
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_id = item.get("id")
                if last_id is not None and isinstance(item_id, int) and item_id <= last_id:
                    # Newest first: everything after this is already stored.
                    stop = True
                    break
                record = self.map_item(item)
                if not record:
                    ctx.record_skipped()
                    continue
                if isinstance(item_id, int) and (
                    ctx.cursor_to is None or item_id > int(ctx.cursor_to)
                ):
                    ctx.cursor_to = str(item_id)
                yield record
                yielded += 1
                if limit and yielded >= limit:
                    stop = True
                    break
            if stop or len(items) < page_size:
                break
            skip += page_size
            total = result.get("totalCount")
            if isinstance(total, int) and skip >= total:
                break

    def map_item(self, item):
        name = as_text(item.get("tenThuoc"))
        so_dang_ky = as_text(item.get("soDangKy"))
        item_id = item.get("id")
        if not name:
            return None
        if not so_dang_ky and item_id is None:
            return None
        basic = item.get("thongTinThuocCoBan") or {}
        reg_info = item.get("thongTinDangKyThuoc") or {}
        holder = item.get("congTyDangKy") or {}
        maker = item.get("congTySanXuat") or {}
        active_text = as_text(basic.get("hoatChatChinh"))
        ham_luong = as_text(basic.get("hamLuong"))
        ingredients = dav_ingredients(active_text, ham_luong)
        holder_name = as_text(holder.get("tenCongTyDangKy")) or None
        manufacturer_name = as_text(maker.get("tenCongTySanXuat")) or holder_name
        manufacturer_address = as_text(maker.get("diaChiSanXuat")) or None
        dosage_form = as_text(basic.get("dangBaoChe")) or None
        pack = as_text(basic.get("dongGoi")) or None
        # Keep the dosage line (which contains names and strengths) as the
        # label text. Concatenating the short active-ingredient list first
        # made the strength attach to the wrong ingredient name.
        active_full = ham_luong or active_text
        registration_type = None
        prefix = re.match(r"^(VD|VS|GC|VN)\b", so_dang_ky.upper()) if so_dang_ky else None
        if prefix:
            registration_type = prefix.group(1)
        elif so_dang_ky:
            registration_type = "SDK"
        notes_parts = [
            as_text(reg_info.get("soQuyetDinh")),
            f"đợt {as_text(reg_info.get('dotCap'))}" if as_text(reg_info.get("dotCap")) else "",
        ]
        notes = "; ".join(p for p in notes_parts if p) or None
        entity_key = f"{so_dang_ky or 'no-sdk'}#{item_id}"
        aliases = [{"alias": name, "alias_type": "keyword"}]
        return {
            "entity_type": "product",
            "entity_key": entity_key,
            "label_key": f"dav:{entity_key}",
            "source_url": PUBLIC_PAGE,
            "source_country": "VN",
            "match_method": "dav_public_registration",
            "product": {
                "product_name": name,
                "brand_name": None,
                "generic_name": None,
                "product_category": "unknown",
                "dosage_form": dosage_form,
                "route": None,
                "manufacturer_name": manufacturer_name,
                "country_code": "VN",
                "pack_description": pack,
            },
            "ingredients": ingredients,
            "aliases": aliases,
            "barcodes": [],
            "registrations": [{
                "country_code": "VN",
                "authority": "DAV",
                "registration_number": so_dang_ky or str(item_id),
                "registration_type": registration_type,
                "status": dav_status(item),
                "issued_date": clean_iso_utc(reg_info.get("ngayCapSoDangKy")),
                "expiry_date": clean_iso_utc(reg_info.get("ngayHetHanSoDangKy")),
                "holder_name": holder_name,
                "manufacturer_name": manufacturer_name,
                "manufacturer_address": manufacturer_address,
                "source_record_id": so_dang_ky or str(item_id),
                "notes": notes,
            }],
            "label": {
                "set_id": None,
                "source_label_id": so_dang_ky or None,
                "title": name,
                "brand_name": None,
                "generic_name": None,
                "active_ingredient_text": active_full,
                "usage_text": None,
                "dosage_text": None,
                "warnings_text": None,
                "interactions_text": None,
                "effectiveness_text": None,
                "label_version_date": clean_iso_utc(reg_info.get("ngayCapSoDangKy")),
                "source_url": PUBLIC_PAGE,
            },
            "raw_payload": item,
        }
