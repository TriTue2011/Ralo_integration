"""Đồng bộ danh tính thống nhất (PC ID <-> Mobile ID) cho thực thể notify của Ralo."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

_LOGGER = logging.getLogger(__name__)


def _ascii_digits(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if s and s.isascii() and s.isdigit():
        return s
    return None


def parse_id_map_entries(payload: Any) -> dict[tuple[str, str], str]:
    """Trích các cặp (kind, mobile_id) -> pc_id đã xác nhận từ /api/mobile/id-map."""
    if not isinstance(payload, dict):
        return {}
    entries = payload.get("entries")
    if not isinstance(entries, list):
        return {}
    result: dict[tuple[str, str], str] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind not in ("user", "group"):
            continue
        pc_id = _ascii_digits(item.get("pc_id"))
        mobile_id = _ascii_digits(item.get("mobile_id"))
        if pc_id and mobile_id and pc_id != mobile_id:
            result[(kind, mobile_id)] = pc_id
    return result


def canonical_recipient(value: str, mobile_to_pc: dict[tuple[str, str], str]) -> str:
    """Quy đổi 'user:<mobile_id>' / 'group:<mobile_id>' sang ID PC chuẩn nếu đã có map."""
    raw = str(value).strip()
    kind, sep, rid = raw.partition(":")
    if sep == ":" and kind in ("user", "group") and rid:
        pc_id = mobile_to_pc.get((kind, rid))
        if pc_id:
            return f"{kind}:{pc_id}"
    return raw


async def async_fetch_mobile_to_pc(api: Any) -> dict[tuple[str, str], str]:
    """Lấy bảng ánh xạ mobile_id -> pc_id từ Ralo; trả {} khi ở chế độ PC (501) hoặc lỗi mạng."""
    if api is None:
        return {}
    try:
        payload = await api.mobile_id_map()
    except Exception as err:  # noqa: BLE001 - 501 ở chế độ PC hoặc lỗi mạng thì giữ nguyên danh bạ hiện tại
        _LOGGER.debug("Không lấy được /api/mobile/id-map, bỏ qua gộp danh tính: %s", err)
        return {}
    return parse_id_map_entries(payload)


def migrate_notify_registry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    mobile_to_pc: dict[tuple[str, str], str],
) -> dict[str, Any]:
    """Gộp thực thể notify trùng lặp (mobile -> PC) và chuẩn hoá entry.options['recipients']."""
    if not mobile_to_pc:
        return {"removed": [], "migrated": [], "options_updated": False}

    registry = er.async_get(hass)
    prefix = f"{entry.entry_id}_to_"
    by_uid: dict[str, Any] = {}
    candidates: list[tuple[Any, str, str, str]] = []

    for ent in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        if ent.domain != "notify":
            continue
        uid = ent.unique_id or ""
        if not uid.startswith(prefix):
            continue
        kind, _, rid = uid[len(prefix):].partition("_")
        if kind not in ("user", "group") or not rid:
            continue
        by_uid[uid] = ent
        candidates.append((ent, uid, kind, rid))

    removed: list[str] = []
    migrated: list[str] = []

    for ent, uid, kind, rid in candidates:
        pc_id = mobile_to_pc.get((kind, rid))
        if not pc_id:
            continue
        pc_uid = f"{entry.entry_id}_to_{kind}_{pc_id}"
        if pc_uid in by_uid:
            pc_ent = by_uid[pc_uid]
            if pc_ent.entity_id == ent.entity_id:
                continue
            if ent.hidden_by is None and pc_ent.hidden_by == er.RegistryEntryHider.INTEGRATION:
                updated_pc = registry.async_update_entity(pc_ent.entity_id, hidden_by=None)
                if updated_pc is not None:
                    by_uid[pc_uid] = updated_pc
            registry.async_remove(ent.entity_id)
            by_uid.pop(uid, None)
            removed.append(ent.entity_id)
        else:
            updated = registry.async_update_entity(ent.entity_id, new_unique_id=pc_uid)
            by_uid.pop(uid, None)
            by_uid[pc_uid] = updated or ent
            migrated.append(ent.entity_id)

    options_updated = False
    raw_recipients = entry.options.get("recipients")
    if isinstance(raw_recipients, (list, tuple)):
        old_chosen = [str(v) for v in raw_recipients]
        new_chosen = list(dict.fromkeys(canonical_recipient(str(v), mobile_to_pc) for v in old_chosen))
        if new_chosen != old_chosen:
            hass.config_entries.async_update_entry(
                entry,
                options={**entry.options, "recipients": new_chosen},
            )
            options_updated = True

    return {
        "removed": removed,
        "migrated": migrated,
        "options_updated": options_updated,
    }


async def async_cleanup_duplicate_notify_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    api: Any,
) -> dict[str, Any]:
    """Tải id-map mới nhất và chạy migrate_notify_registry."""
    mobile_to_pc = await async_fetch_mobile_to_pc(api)
    return migrate_notify_registry(hass, entry, mobile_to_pc)
