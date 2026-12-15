"""Người nhận Zalo thành thực thể ``notify``: bạn CHỌN người/nhóm từ danh sách danh bạ (Cài đặt → Thiết bị & dịch vụ → Zalo Call → Cấu hình → «Người/nhóm
nhận tin và cuộc gọi»), mỗi người được chọn là một thực thể ``notify.<tên>``.

Mục đích chính: blueprint và tự động hoá **chọn người nhận từ danh sách thực thể** thay vì gõ tay mã Zalo. Mỗi thực thể có thuộc tính ``thread_id`` và ``type``
(``user`` hoặc ``group``) để truyền thẳng cho ``ralo.send_message``, ``ralo.make_call``, ``ralo.alert_call``. Gọi ``notify.send_message`` vào thực
thể này cũng gửi tin chữ tới người đó."""
from __future__ import annotations

from datetime import timedelta

from homeassistant.components.notify import NotifyEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN
from .entity import device_info
from .identity_sync import (
    async_fetch_mobile_to_pc,
    canonical_recipient,
    migrate_notify_registry,
)

CONF_RECIPIENTS = "recipients"


def split_recipient(value: str) -> tuple[str, str]:
    """«user:123» / «group:456» → (loại, mã). Giá trị lạ thì coi là người dùng."""
    kind, _, rid = str(value).partition(":")
    return (kind, rid) if kind in ("user", "group") and rid else ("user", str(value))


REFRESH_EVERY = timedelta(hours=1)          # danh bạ đổi (bạn mới, nhóm mới) thì thêm thực thể mới sau tối đa chừng này


def _is_valid_display_name(name: str, raw_id: str, canonical_id: str) -> bool:
    stripped = name.strip()
    return bool(stripped) and stripped not in (raw_id, canonical_id)


async def _contact_names(
    hass: HomeAssistant,
    entry: ConfigEntry,
    mobile_to_pc: dict[tuple[str, str], str] | None = None,
) -> dict[str, str] | None:
    """{«user:<id>» | «group:<id>»: tên} của TOÀN BỘ danh bạ; None nếu app chưa lên (đừng xoá/đổi gì khi không đọc được)."""
    try:
        data = await hass.data[DOMAIN][entry.entry_id].api.contacts() or {}
    except Exception:  # noqa: BLE001 - app chưa lên thì giữ nguyên hiện trạng
        return None
    mapping = mobile_to_pc or {}
    names: dict[str, str] = {}
    pc_named: set[str] = set()
    valid_named: set[str] = set()
    for part, kind in (("friends", "user"), ("groups", "group")):
        for row in (data.get(part) or {}).get("rows", []):
            raw = row.get("id")
            if not raw:
                continue
            rid = str(raw).strip()
            if not rid:
                continue
            canonical_id = mapping.get((kind, rid), rid)
            key = "%s:%s" % (kind, canonical_id)
            name = str(row.get("name") or "")
            is_valid = _is_valid_display_name(name, rid, canonical_id)
            stored_name = name if is_valid else ""
            is_pc_row = rid == canonical_id
            if key not in names:
                names[key] = stored_name
                if is_valid:
                    valid_named.add(key)
                    if is_pc_row:
                        pc_named.add(key)
            else:
                cur_valid = key in valid_named
                if (not cur_valid and is_valid) or (is_pc_row and is_valid and key not in pc_named):
                    names[key] = stored_name
                    valid_named.add(key)
                    if is_pc_row:
                        pc_named.add(key)
    return names


def _display_names(names: dict[str, str]) -> dict[str, str]:
    """Tên hiển thị: trùng tên thì thêm 4 số cuối mã để phân biệt ngay trong ô chọn (tên có thể trùng, mã thì duy nhất)."""
    count: dict[str, int] = {}
    for v, n in names.items():
        count[n] = count.get(n, 0) + 1
    return {v: ("%s (…%s)" % (n, split_recipient(v)[1][-4:]) if n and count[n] > 1 else (n or split_recipient(v)[1])) for v, n in names.items()}


RETRY_WHEN_APP_DOWN = timedelta(seconds=60)    # app chưa đăng nhập lúc HA khởi động: thử lại mỗi phút cho tới khi đọc được danh bạ (trước đây phải chờ cả giờ)


def remembered_recipients(rows, entry_id: str) -> dict[str, str]:
    """{«user:<id>» | «group:<id>»: tên} từ các thực thể notify ĐÃ ĐĂNG KÝ của entry này. Dùng khi app Zalo chưa lên: không đọc được danh bạ thì vẫn dựng lại
    đúng các thực thể đã có (mã người nằm ngay trong unique_id «<entry>_to_<loại>_<mã>»), để thuộc tính ``thread_id`` không biến mất.
    18/11/2026: HA khởi động lúc app đăng xuất → tuỳ chọn rỗng + danh bạ None ⇒ KHÔNG dựng thực thể nào ⇒ notify.ralo_dai_ca «unavailable», blueprint nghe máy
    lấy state_attr(...,'thread_id') = None → danh sách ['None'] → quy tắc im lặng bỏ qua MỌI cuộc gọi cho tới lần làm mới kế (1 giờ).
    rows: iterable (domain, unique_id, tên gốc)."""
    prefix = "%s_to_" % entry_id
    out: dict[str, str] = {}
    for domain, uid, name in rows:
        if domain != "notify" or not (uid or "").startswith(prefix):
            continue
        kind, _, rid = (uid or "")[len(prefix):].partition("_")
        if kind in ("user", "group") and rid:
            out["%s:%s" % (kind, rid)] = str(name or "")
    return out


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    """Mỗi người/nhóm trong danh bạ Zalo là một thực thể ``notify`` (người ĐÃ CHỌN ở tuỳ chọn hiện bình thường, còn lại ẨN khỏi bảng điều khiển
    nhưng vẫn hiện trong ô chọn của blueprint, gõ chữ là lọc). Chọn xong blueprint tự lấy threadID; người lạ (không có trong danh bạ) thì dán mã."""
    api = hass.data[DOMAIN][entry.entry_id].api
    mobile_to_pc = await async_fetch_mobile_to_pc(api)
    migrate_notify_registry(hass, entry, mobile_to_pc)

    def _canonical_chosen(mapping: dict[tuple[str, str], str]) -> list[str]:
        return list(dict.fromkeys(
            canonical_recipient(str(v), mapping)
            for v in (entry.options.get(CONF_RECIPIENTS) or [])
        ))

    chosen = _canonical_chosen(mobile_to_pc)
    added: set[str] = set()
    entities_by_uid: dict[str, "ZaloRecipient"] = {}

    def build(
        values: list[str],
        shown: dict[str, str],
        chosen_values: list[str],
    ) -> list["ZaloRecipient"]:
        out = []
        for v in values:
            uid = "%s_to_%s_%s" % ((entry.entry_id,) + split_recipient(v))
            if uid not in added:
                added.add(uid)
                ent = ZaloRecipient(
                    entry,
                    v,
                    shown.get(v) or split_recipient(v)[1],
                    visible=v in chosen_values,
                )
                entities_by_uid[uid] = ent
                out.append(ent)
        return out

    names = await _contact_names(hass, entry, mobile_to_pc)
    registry = er.async_get(hass)
    known = remembered_recipients(
        ((e.domain, e.unique_id, e.original_name or e.name) for e in er.async_entries_for_config_entry(registry, entry.entry_id)),
        entry.entry_id,
    )
    shown = _display_names(names if names is not None else known)
    everyone = list(dict.fromkeys(chosen + list((names if names is not None else known).keys())))
    if names is not None:                                         # chỉ dọn sổ đăng ký khi đã đọc được danh bạ (app tắt không làm mất thực thể)
        keep = {"%s_to_%s_%s" % ((entry.entry_id,) + split_recipient(v)) for v in everyone}
        registry = er.async_get(hass)
        for ent in er.async_entries_for_config_entry(registry, entry.entry_id):
            if ent.domain == "notify" and (ent.unique_id or "").startswith("%s_to_" % entry.entry_id) and ent.unique_id not in keep:
                registry.async_remove(ent.entity_id)             # người đã xoá khỏi danh bạ và không được chọn
    registry = er.async_get(hass)
    for v in chosen:                                              # vừa được chọn: bỏ ẩn (thực thể có thể đã tạo sẵn ở dạng ẩn từ danh bạ)
        eid = registry.async_get_entity_id("notify", DOMAIN, "%s_to_%s_%s" % ((entry.entry_id,) + split_recipient(v)))
        ent = registry.async_get(eid) if eid else None
        if ent is not None and ent.hidden_by == er.RegistryEntryHider.INTEGRATION:
            registry.async_update_entity(eid, hidden_by=None)
    add(build(everyone, shown, chosen))

    retry_unsub = []

    async def refresh(_now) -> None:
        latest_map = await async_fetch_mobile_to_pc(api)
        if latest_map:
            migrate_notify_registry(hass, entry, latest_map)
            for (kind, mob_id), pc_id in latest_map.items():
                mob_uid = "%s_to_%s_%s" % (entry.entry_id, kind, mob_id)
                pc_uid = "%s_to_%s_%s" % (entry.entry_id, kind, pc_id)
                live = entities_by_uid.pop(mob_uid, None)
                if live is not None:
                    added.discard(mob_uid)
                    if pc_uid in entities_by_uid:
                        continue
                    live.update_canonical_id(pc_id)
                    entities_by_uid[pc_uid] = live
                    added.add(pc_uid)
        latest_chosen = _canonical_chosen(latest_map)
        if latest_chosen:
            reg = er.async_get(hass)
            for v in latest_chosen:
                eid = reg.async_get_entity_id("notify", DOMAIN, "%s_to_%s_%s" % ((entry.entry_id,) + split_recipient(v)))
                ent = reg.async_get(eid) if eid else None
                if ent is not None and ent.hidden_by == er.RegistryEntryHider.INTEGRATION:
                    reg.async_update_entity(eid, hidden_by=None)
        fresh = await _contact_names(hass, entry, latest_map)
        if fresh:
            new = build(list(fresh.keys()), _display_names(fresh), latest_chosen)
            if new:
                add(new)
            if retry_unsub:                                       # đọc được danh bạ rồi: thôi thử lại mỗi phút
                retry_unsub.pop()()

    entry.async_on_unload(async_track_time_interval(hass, refresh, REFRESH_EVERY))
    if names is None:
        retry_unsub.append(async_track_time_interval(hass, refresh, RETRY_WHEN_APP_DOWN))
        entry.async_on_unload(lambda: retry_unsub.pop()() if retry_unsub else None)


class ZaloRecipient(NotifyEntity):
    """Một người hoặc nhóm Zalo để gửi tin / gọi."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:account-box-outline"

    def __init__(self, entry: ConfigEntry, value: str, name: str, visible: bool = True) -> None:
        self._entry = entry
        self._attr_entity_registry_visible_default = visible       # ngoài danh sách đã chọn: ẩn khỏi bảng điều khiển, vẫn chọn được trong blueprint
        self._kind, self._rid = split_recipient(value)
        self._attr_unique_id = "%s_to_%s_%s" % (entry.entry_id, self._kind, self._rid)
        self._attr_name = name                      # hiển thị «Zalo Call <tên>», mã thực thể notify.ralo_<tên>
        self._attr_device_info = device_info(entry)

    def update_canonical_id(self, canonical_id: str) -> None:
        """Cập nhật live entity tại chỗ khi ghép muộn mobile_id -> pc_id."""
        self._rid = canonical_id
        self._attr_unique_id = "%s_to_%s_%s" % (self._entry.entry_id, self._kind, self._rid)
        if self.hass is not None:
            self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        return {"thread_id": self._rid, "type": self._kind, "loai": "nhóm" if self._kind == "group" else "người"}

    async def async_send_message(self, message: str, title: str | None = None) -> None:
        text = "%s\n%s" % (title, message) if title else message
        await self.hass.services.async_call(
            DOMAIN,
            "send_message",
            {
                "entry_id": self._entry.entry_id,
                "thread_id": self._rid,
                "type": self._kind,
                "message": text,
            },
            blocking=True,
        )
