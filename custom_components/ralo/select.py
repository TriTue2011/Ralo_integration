"""Chọn loa, mic, camera mặc định cho cuộc gọi — ngay trên thiết bị (không cần bánh răng).

Danh sách lấy từ chính HA: loa = mọi media_player; camera = mọi camera; mic = camera,
vệ tinh Assist (camera Imou/Dahua, loa R1…) hoặc "URL" (ô Mic URL).
"""
from __future__ import annotations

from datetime import timedelta

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .bridge_core import entity_of_label, label
from .const import (AI_EMPHASIS, AI_FORMATS, CONF_AI_EMPHASIS, CONF_AI_FORMAT, CONF_TEXT_AI_AGENT, DOMAIN, NONE_LABEL, TEXT_STYLE_KEYS)
from .entity import ZaloCallEntity

REFRESH = timedelta(minutes=1)
# Kiểu chữ mặc định cho mọi tin tích hợp gửi (dịch vụ send_message ghi đè từng tin); mỗi ô có «auto» (tự theo nội dung chữ).
_TEXT_STYLE_SELECTS = (
    ("text_size", "Chữ: cỡ chữ", "mdi:format-size"),
    ("text_color", "Chữ: màu chữ", "mdi:palette"),
    ("text_bold", "Chữ: in đậm", "mdi:format-bold"),
    ("text_italic", "Chữ: in nghiêng", "mdi:format-italic"),
    ("text_underline", "Chữ: gạch chân", "mdi:format-underline"),
    ("text_heading", "Chữ: tiêu đề", "mdi:format-header-1"),
    ("text_auto_color", "Chữ: màu cho auto", "mdi:invert-colors"),
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            add: AddEntitiesCallback) -> None:
    rt = hass.data[DOMAIN][entry.entry_id]
    add([
        DeviceSelect(hass, entry, rt, CONF_TEXT_AI_AGENT, "Chữ: trợ lý auto", "mdi:forum-outline", ("conversation",), push=False),
        AiOptionSelect(entry, rt, CONF_AI_FORMAT, "AI: định dạng chữ", "mdi:format-text", AI_FORMATS),
        AiOptionSelect(entry, rt, CONF_AI_EMPHASIS, "AI: nhấn mạnh số", "mdi:palette", AI_EMPHASIS),
        *[AiOptionSelect(entry, rt, key, name, icon, TEXT_STYLE_KEYS[key][1]) for key, name, icon in _TEXT_STYLE_SELECTS],
        ZaloTtlExpiredSelect(hass, entry, rt),
    ])


class DeviceSelect(ZaloCallEntity, SelectEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hass, entry, rt, key, name, icon, domains, extra=(), push=True) -> None:
        super().__init__(entry, key)
        self._push = push
        self.hass = hass
        self._rt = rt
        self._key = key
        self._domains = domains
        self._extra = extra
        self._attr_name = name
        self._attr_icon = icon

    def _label_of(self, entity_id: str) -> str:
        st = self.hass.states.get(entity_id)
        return label(entity_id, st.attributes.get("friendly_name") if st else None)

    @property
    def options(self) -> list[str]:
        ids = sorted(e for d in self._domains
                     for e in self.hass.states.async_entity_ids(d))
        opts = [NONE_LABEL, *self._extra, *[self._label_of(e) for e in ids]]
        cur = self.current_option
        if cur and cur not in opts:                # thuc the da bi go: van hien de doi/chon lai
            opts.insert(1, cur)
        return opts

    @property
    def current_option(self) -> str:
        value = str(self._rt.defaults.get(self._key) or "")
        return self._label_of(entity_of_label(value)) if value else NONE_LABEL

    async def async_select_option(self, option: str) -> None:
        patch = {self._key: "" if option == NONE_LABEL else entity_of_label(option)}
        await self._rt.defaults.async_set(**patch)
        if self._push:
            await self._rt.bridge.async_push_defaults()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._rt.defaults.add_listener(self.async_write_ha_state))
        @callback
        def _lam_moi(_now) -> None:
            # PHẢI là @callback: hàm thường bị HA chạy ở luồng nền, và async_write_ha_state
            # gọi từ luồng ngoài vòng lặp thì HA báo lỗi mỗi phút (đo 10/11/2026).
            self.async_write_ha_state()

        self.async_on_remove(async_track_time_interval(self.hass, _lam_moi, REFRESH))


class AiOptionSelect(ZaloCallEntity, SelectEntity):
    """Ô chọn một giá trị cố định cho cách AI định dạng trả lời (chỉ dùng trong HA, không cần báo app)."""
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: ConfigEntry, rt, key: str, name: str, icon: str, options) -> None:
        super().__init__(entry, key)
        self._rt, self._key = rt, key
        self._attr_name, self._attr_icon, self._attr_options = name, icon, list(options)

    @property
    def current_option(self) -> str:
        return str(self._rt.defaults.get(self._key))

    async def async_select_option(self, option: str) -> None:
        await self._rt.defaults.async_set(**{self._key: option})

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._rt.defaults.add_listener(self.async_write_ha_state))


_TTL_POLICY = {"keep": "Giữ lại (ẩn, xem lại được)", "delete": "Xoá hẳn"}


class ZaloTtlExpiredSelect(ZaloCallEntity, SelectEntity):
    """Tin đã hết hạn tự xoá của Zalo: giữ lại trong kho Ralo (ẩn như app, bật «hiện tin đã hết hạn» để xem) hay xoá hẳn khỏi kho Ralo.
    Cài đặt THEO TÀI KHOẢN, lưu ở app (/api/settings/zalo_ttl_expired). Chọn «Xoá hẳn» là xoá ngay mọi tin đã hết hạn — không đảo ngược.
    Không ảnh hưởng tự xoá riêng của Ralo (ralo_tu_xoa_sau). App cũ chưa có API ⇒ ô này «không khả dụng»."""
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:timer-sand-complete"
    _attr_name = "Tin hết hạn tự xoá (Zalo)"
    _attr_options = list(_TTL_POLICY.values())

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, rt) -> None:
        super().__init__(entry, "zalo_ttl_expired_policy")
        self._hass, self._rt = hass, rt
        self._policy: str | None = None

    @property
    def available(self) -> bool:
        return self._policy in _TTL_POLICY

    @property
    def current_option(self) -> str | None:
        return _TTL_POLICY.get(self._policy or "")

    async def _refresh(self, *_: object) -> None:
        try:
            res = await self._rt.api.zalo_ttl_expired()
        except Exception:  # noqa: BLE001 - app cũ (404) hoặc mất kết nối: ô thành «không khả dụng», thử lại sau
            res = None
        policy = (res or {}).get("policy") if isinstance(res, dict) else None
        if policy != self._policy:
            self._policy = policy
            self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        want = next((k for k, v in _TTL_POLICY.items() if v == option), None)
        if want is None:
            return
        res = await self._rt.api.set_zalo_ttl_expired(want)
        self._policy = (res or {}).get("policy", want) if isinstance(res, dict) else want
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await self._refresh()
        self.async_on_remove(async_track_time_interval(self._hass, self._refresh, REFRESH))
