"""Đăng ký 96 service Ralo + ~260 API gốc + make_call / end_call.

Danh mục nằm trong catalog.json, SINH từ chính app
(`tools/gen_ha_catalog.py` của app Ralo) nên không bao giờ lệch với app.
Bốn nhóm cách gọi: svc (POST /api/svc/<action>), chat (khung chat),
view (danh bạ), acct (webhook/tài khoản do tích hợp tự trả lời).
"""
from __future__ import annotations

import json
import logging
import mimetypes
import random
import os
import time
from typing import Any, Callable

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import RaloApi, RaloError
from .bridge_core import entity_of_label
from .call_voice import DEFAULT_GREETING, HELD_DEVICES, Claim, Plan, async_accept_video, async_apply_claim, explicit_devices, async_say, async_take_over, devices_for_mode, plan_from_service
from .rules import MAX_NOTE_LEN, parse_tags, CALL_TYPES, CONNECT, CONNECT_PARTS, MAX_ANNOUNCE_REPEAT, VIDEO_REQUEST, ECHO as RULE_ECHO, parse_connect, RULES_KEY, RuleError, SCOPES, get_rules, normalize as normalize_rule, resolve as resolve_rule, validate_scope
from .const import CONF_TEXT_AI_SMART, CONF_TEXT_AUTO_EMOJI, DOMAIN, ECHO_MODES, TEXT_STYLE_KEYS
from .styler import async_markup_for
from .album import album_plan, is_album_photo
from .call_voice import async_tts_audio
from .compat import normalize_thread_type, rename_aliases, unknown_keys
from . import app_settings, qr_login

_LOGGER = logging.getLogger(__name__)

MAX_FILE = 100 * 1024 * 1024
_ANY = cv.match_all


def _load_catalog() -> list[dict]:
    path = os.path.join(os.path.dirname(__file__), "catalog.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# Cài đặt âm thanh nằm ở APP (devices.json), không phải kho của HA: WebUI, set_default_devices và thực thể số cùng đọc/ghi một nơi
_APP_AUDIO_KEYS = ("mic_gain", "speaker_gain", "echo_delay_min_ms", "echo_delay_max_ms", "echo_ratio")


def _api(hass: HomeAssistant, call: ServiceCall) -> tuple[Any, RaloApi]:
    runtimes = hass.data.get(DOMAIN, {})
    wanted = call.data.get("entry_id") or None      # blueprint truyền chuỗi rỗng khi không chọn tài khoản = mục đầu tiên (như trước)
    for eid, rt in runtimes.items():
        if hasattr(rt, "api") and (wanted is None or wanted == eid):
            return rt, rt.api
    raise ServiceValidationError("Chưa có tích hợp Ralo nào đang chạy")


async def _read_source(hass: HomeAssistant, src: str) -> tuple[str, bytes, str]:
    """Đọc tệp từ đường dẫn HA (phải nằm trong thư mục được phép) hoặc URL."""
    src = str(src).strip()
    if src.startswith("media-source://"):                  # kho phương tiện của HA (kể cả giọng TTS): như tích hợp cũ
        from homeassistant.components import media_source
        from homeassistant.components.media_player import async_process_play_media_url
        try:
            play = await media_source.async_resolve_media(hass, src, None)
        except Exception as err:  # noqa: BLE001 - mọi lỗi của nguồn phương tiện thành lỗi dễ hiểu
            raise ServiceValidationError("Không mở được %s: %s" % (src, err)) from err
        url = async_process_play_media_url(hass, play.url)
        session = async_get_clientsession(hass)
        try:
            async with session.get(url) as r:
                if r.status != 200:
                    raise ServiceValidationError("Tải %s lỗi HTTP %s" % (src, r.status))
                data = await r.content.read(MAX_FILE + 1)
        except OSError as err:
            raise ServiceValidationError("Không tải được %s: %s" % (src, err)) from err
        if len(data) > MAX_FILE:
            raise ServiceValidationError("Tệp lớn hơn 100 MB")
        name = os.path.basename(url.split("?", 1)[0]) or "media"
        return name, data, (getattr(play, "mime_type", "") or mimetypes.guess_type(name)[0] or "application/octet-stream")
    if src.startswith(("http://", "https://")):
        session = async_get_clientsession(hass)
        try:
            async with session.get(src) as r:
                if r.status != 200:
                    raise ServiceValidationError("Tải %s lỗi HTTP %s" % (src, r.status))
                data = await r.content.read(MAX_FILE + 1)
        except OSError as err:
            raise ServiceValidationError("Không tải được %s: %s" % (src, err)) from err
        name = os.path.basename(src.split("?", 1)[0]) or "file"
    else:
        if not hass.config.is_allowed_path(src):
            raise ServiceValidationError(
                "Đường dẫn %s không nằm trong thư mục được phép "
                "(allowlist_external_dirs)" % src)

        def _read() -> bytes:
            with open(src, "rb") as f:
                return f.read(MAX_FILE + 1)
        try:
            data = await hass.async_add_executor_job(_read)
        except OSError as err:
            raise ServiceValidationError("Không đọc được %s: %s" % (src, err)) from err
        name = os.path.basename(src)
    if len(data) > MAX_FILE:
        raise ServiceValidationError("Tệp lớn hơn 100 MB")
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return name, data, mime


def _split(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value or "").split(",") if p.strip()]


_VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".webm", ".mkv", ".3gp")


RALO_CHE_DO = ("auto", "hai_phia", "phia_toi", "thu_hoi")
RALO_AUTO_DELETE_KEYS = {"ralo_tu_xoa_sau", "ralo_che_do", "ralo_bao_gio_xoa"}


def _ralo_auto_delete(d: dict) -> dict:
    """Tự xoá RIÊNG của Ralo (thời gian bất kỳ, khác `ttl` của máy chủ chỉ nhận mức cố định): `ralo_tu_xoa_sau` = số giây hoặc 90s/15m/2h/3d,
    `ralo_che_do` = auto | hai_phia | phia_toi | thu_hoi. Trống/0 = không đặt. App kiểm định dạng thời lượng và báo lỗi nếu sai."""
    raw = d.get("ralo_tu_xoa_sau")
    val = str(raw).strip() if raw not in (None, False) else ""
    if val in ("", "0"):
        return {}
    mode = str(d.get("ralo_che_do") or "auto").strip().lower()
    if mode not in RALO_CHE_DO:
        raise ServiceValidationError("ralo_che_do phải là một trong: %s" % ", ".join(RALO_CHE_DO))
    out = {"ralo_tu_xoa_sau": val, "ralo_che_do": mode}
    # Báo giờ xoá cho người nhận: app ghi «🕒 Tự xoá lúc HH:MM» vào tin (hoặc gửi kèm một tin báo, cũng tự xoá cùng giờ).
    if str(d.get("ralo_bao_gio_xoa", "")).strip().lower() in ("1", "true", "yes", "on"):
        out["ralo_bao_gio_xoa"] = "true"
    return out


async def _send_video(hass: HomeAssistant, api: RaloApi, ttype: str, tid: str, d: dict) -> Any:
    """Video THẬT (khung phát được, có chú thích) — làm như cách cũ (sendVideoByAccount): đọc nội dung video rồi để app TẢI LÊN máy chủ.
    Không đưa địa chỉ HA cho máy chủ: địa chỉ đó hết hạn (media ký 1 giờ), tên tệp camera bị ghi đè mỗi lần, và máy người nhận phải với tới HA mỗi lần
    mở. App tự tách khung hình đầu của CHÍNH video làm ảnh bìa và đo kích thước, thời lượng; `thumbnail` (đường dẫn hoặc URL) chỉ để ghi đè ảnh bìa."""
    fn, data, mime = await _read_source(hass, str(d["file"]).strip())
    if not fn.lower().endswith(_VIDEO_EXTS):                  # URL không có đuôi: app nhận video theo đuôi tên tệp
        ext = mimetypes.guess_extension(mime) if mime.startswith("video/") else None
        fn = (fn or "video") + (ext if ext in _VIDEO_EXTS else ".mp4")
    extra = None
    thumb = str(d.get("thumbnail") or "").strip()
    if thumb:
        tfn, tdata, tmime = await _read_source(hass, thumb)
        extra = {"thumb": (tfn, tdata, tmime)}
    fields: dict[str, Any] = dict(_ralo_auto_delete(d))
    if d.get("ttl"):
        fields["ttl"] = int(float(d["ttl"]))
    caption = str(d.get("message") or "").strip()
    if caption:
        fields["desc"] = caption
    return await api.thread_sendfile(ttype, tid, fn, data, mime, "file", d.get("recall_after"), fields or None, extra)


async def _send_images(hass: HomeAssistant, api: RaloApi, ttype: str, tid: str, d: dict) -> Any:
    """Nhiều ảnh MỘT LÚC thành một album (như cách cũ / bản web): các ảnh jpg/png/webp cùng mang một groupLayoutId, idInGroup 0..N-1.
    Đọc hết ảnh trước khi gửi để một ảnh hỏng không làm album gửi dở."""
    srcs = _split(d["files"])
    if not srcs:
        raise ServiceValidationError("Chưa có ảnh nào để gửi")
    items = [await _read_source(hass, s) for s in srcs]
    plan = album_plan([(fn, mime) for fn, _data, mime in items], int(time.time() * 1000))
    ttl = {"ttl": int(float(d["ttl"]))} if d.get("ttl") else {}
    ttl.update(_ralo_auto_delete(d))
    for (fn, data, mime), fields in zip(items, plan):
        await api.thread_sendfile(ttype, tid, fn, data, mime, "photo", d.get("recall_after"), {**ttl, **(fields or {})} or None)
    return {"sent": len(items), "album": sum(1 for f in plan if f)}


async def _send_quote(api: RaloApi, ttype: str, tid: str, d: dict) -> Any:
    """send_message có `quote` (như tích hợp cũ: {content, uidFrom, msgId, cliMsgId, msgType, ts}): trả lời kèm trích dẫn bằng quote_message của app.
    Kiểu chữ (đậm, màu…) không áp dụng cho tin trích dẫn."""
    q = d["quote"]
    if isinstance(q, str):
        try:
            q = json.loads(q)
        except ValueError:
            q = None
    if not isinstance(q, dict):
        raise ServiceValidationError("quote phải là đối tượng {content, uidFrom, msgId, cliMsgId, msgType, ts}")
    missing = [k for k in ("uidFrom", "msgId") if q.get(k) in (None, "")]
    if missing:
        raise ServiceValidationError("quote thiếu %s: cần mã người gửi (uidFrom) và mã tin (msgId) để trích dẫn" % ", ".join(missing))
    content = q.get("content")
    if isinstance(content, dict):
        content = content.get("msg") or content.get("title") or ""
    mtype = q.get("msgType")
    try:
        ts = int(float(q.get("ts") or 0))
    except (TypeError, ValueError):
        ts = 0
    body = {"thread_id": tid, "type": ttype, "text": str(d["message"]), "qmsg_owner": str(q["uidFrom"]), "msg_id": str(q["msgId"]),
            "qmsg_cli_id": str(q.get("cliMsgId") or 0), "qmsg_type": int(mtype) if str(mtype).isdigit() else 1, "qmsg_ts": ts,
            "qmsg": str(content or ""), **_ralo_auto_delete(d)}
    if d.get("ttl"):
        body["ttl"] = int(float(d["ttl"]))
    return await api.svc("quote_message", body)


async def _do_chat(hass: HomeAssistant, api: RaloApi, e: dict, d: dict) -> Any:
    name = e["name"]
    tid = str(d["thread_id"])
    ttype = d.get("type") or "user"
    if name.endswith("_to_user"):
        ttype = "user"
    elif name.endswith("_to_group"):
        ttype = "group"
    if name == "send_message":
        if d.get("quote"):
            return await _send_quote(api, ttype, tid, d)
        return await api.thread_send(ttype, tid, str(d["message"]), d.get("format"),
                                     d.get("auto_emphasis"), d.get("emoji"),
                                     d.get("auto_emoji"), d.get("chat_emoji"), d.get("style"), d.get("ai_markup"),
                                     d.get("mentions"), d.get("recall_after"), d.get("ttl"), _ralo_auto_delete(d))
    if name == "send_link":
        return await api.thread_sendlink(ttype, tid, str(d["link"]),
                                         str(d.get("message") or ""), d.get("recall_after"), str(d.get("thumbnail") or ""), d.get("ttl"),
                                         _ralo_auto_delete(d))
    if name == "send_voice":
        text = str(d.get("message") or "").strip()
        if text:                                           # chữ -> giọng đọc của TTS trong HA (như cách cũ; có chữ thì chữ thắng tệp)
            try:
                ext, data = await async_tts_audio(hass, text, d.get("tts_entity"), d.get("language"), d.get("options"))
            except Exception as err:  # noqa: BLE001 - lỗi TTS (không có thực thể, quá hạn…) thành lỗi dễ hiểu
                raise ServiceValidationError("TTS không đọc được: %s" % err) from err
            fn = "tts.%s" % (ext or "mp3")
            mime = mimetypes.guess_type(fn)[0] or "audio/mpeg"
        elif d.get("file"):
            fn, data, mime = await _read_source(hass, d["file"])
        else:
            raise ServiceValidationError("send_voice cần `message` (chữ để TTS đọc) hoặc `file` (tệp, URL hoặc media-source://)")
        return await api.thread_sendvoice(ttype, tid, fn, data, mime, d.get("recall_after"), _ralo_auto_delete(d) or None)
    if name == "send_video":
        return await _send_video(hass, api, ttype, tid, d)
    if name == "send_card":
        uid = str(d["user_id"]).strip()
        friends = ((await api.contacts()).get("friends") or {}).get("rows") or []
        ban = next((f for f in friends if str(f.get("id")) == uid), {})
        return await api.thread_sendcontact(ttype, tid, uid, str(d.get("name") or ban.get("name") or ""), str(ban.get("avatar") or ""),
                                            str(d.get("phone") or "").strip(), _ralo_auto_delete(d))
    if name in ("send_images_to_user", "send_images_to_group"):
        return await _send_images(hass, api, ttype, tid, d)
    # send_file / send_image / send_image_to_* / send_video
    kind = "photo" if "image" in name else "file"
    fn, data, mime = await _read_source(hass, d["file"])
    fields: dict[str, Any] = {"ttl": int(float(d["ttl"]))} if d.get("ttl") else {}
    fields.update(_ralo_auto_delete(d))
    caption = str(d.get("message") or "").strip()
    if caption:
        # Chú thích (như cách cũ / bản web): ảnh đơn mang chú thích theo ảnh (desc); tệp khác thì tin chữ đi TRƯỚC rồi mới tới tệp.
        if kind == "photo" and is_album_photo(fn, mime):
            fields["desc"] = caption
        else:
            await api.thread_send(ttype, tid, caption, recall_after=d.get("recall_after"), ttl=d.get("ttl"), extra=_ralo_auto_delete(d))
    return await api.thread_sendfile(ttype, tid, fn, data, mime, kind, d.get("recall_after"), fields or None)


async def _do_acct(hass, rt, api: RaloApi, e: dict, d: dict) -> Any:
    name = e["name"]
    status = rt.coordinator.data["status"] if rt.coordinator.data else await api.status()
    if name in ("get_logged_accounts", "get_account_details"):
        acct = {"uid": status.get("uid"), "phone": status.get("phonenum"),
                "logged_in": bool(status.get("login"))}
        return [acct] if name == "get_logged_accounts" else acct
    if name in ("get_account_webhooks", "get_account_webhook"):
        return await api.get_webhooks()
    if name == "set_account_webhook":
        cfg = dict(await api.get_webhooks())
        for k in ("message_webhook_url", "group_event_webhook_url",
                  "reaction_webhook_url", "call_webhook_url"):
            if k in d:
                cfg[k] = str(d[k] or "")
        return await api.set_webhooks(cfg)
    if name == "delete_account_webhook":
        cfg = dict(await api.get_webhooks())
        for k in list(cfg):
            if k.endswith("_webhook_url"):
                cfg[k] = ""
        return await api.set_webhooks(cfg)
    if name == "get_login_qr":
        return await api.qr_new()
    raise ServiceValidationError(
        "%s không áp dụng: app Ralo dùng một tài khoản và không có proxy" % name)


async def _sticker_by_keyword(api: RaloApi, d: dict) -> dict:
    """send_sticker: co sticker_id thi gui thang; khong thi bat buoc co keyword -> search_sticker roi chon (first | random)."""
    if d.get("sticker_id"):
        return {k: v for k, v in d.items() if k not in ("keyword", "pick")}
    kw = str(d.get("keyword") or "").strip()
    if not kw:
        raise ServiceValidationError("send_sticker cần sticker_id (kèm cate_id) hoặc keyword")
    found = await api.svc("search_sticker", {"keyword": kw, "limit": 20})
    found = [x for x in (found if isinstance(found, list) else []) if isinstance(x, dict) and x.get("sticker_id")]
    if not found:
        raise ServiceValidationError("Không tìm thấy sticker nào cho từ khoá %r" % kw)
    pick = random.choice(found) if d.get("pick") == "random" else found[0]
    out = {k: v for k, v in d.items() if k not in ("keyword", "pick")}
    out.update(sticker_id=pick["sticker_id"], cate_id=pick.get("cate_id"), sticker_type=pick.get("type"))
    return {k: v for k, v in out.items() if v is not None}


def _with_text_style(rt, d: dict) -> dict:
    """send_message: kiểu chữ = mặc định trên thiết bị, trường nào có trong lời gọi thì ghi đè mặc định. Chỉ gửi ``style`` khi có mục nào bật."""
    out = {k: v for k, v in d.items() if k not in {f for _, _, f in TEXT_STYLE_KEYS.values()}}
    style = {}
    for key, (name, options, field) in TEXT_STYLE_KEYS.items():
        val = d.get(field)
        style[name] = str(val).strip().lower() if val not in (None, "") else rt.defaults.get(key)
        if style[name] not in options:
            raise ServiceValidationError("%s phải là một trong: %s" % (field, ", ".join(options)))
    if any(style[n] != "off" for n in ("size", "color", "bold", "italic", "underline", "heading")):
        out["style"] = style
    # auto_emoji: trường của lời gọi (true/false) ghi đè công tắc «Chữ: tự thêm emoji» trên thiết bị; bỏ trống = theo công tắc.
    flag = d.get("auto_emoji")
    flag = bool(rt.defaults.get(CONF_TEXT_AUTO_EMOJI)) if flag in (None, "") else (str(flag).strip().lower() not in ("false", "0", "off", "no"))
    out.pop("auto_emoji", None)
    if flag:
        out["auto_emoji"] = True
    return out


def _make_handler(hass: HomeAssistant, e: dict) -> Callable:
    async def handler(call: ServiceCall) -> dict:
        rt, api = _api(hass, call)
        d = {k: v for k, v in call.data.items() if k != "entry_id"}
        known = {f["key"] for f in e["fields"]}
        if e["name"].startswith("send_"):    # tự xoá riêng của Ralo khai ở services.yaml, không có trong danh mục
            known |= RALO_AUTO_DELETE_KEYS
        extra_keys = unknown_keys(d, known)
        if extra_keys:                       # trước đây bị bỏ lặng lẽ (ttl, quote, thumbnail_url của tích hợp cũ biến mất không dấu vết)
            _LOGGER.warning("%s: bỏ qua khoá không có trong dịch vụ này: %s", e["name"], ", ".join(extra_keys))
        try:
            if e["name"] == "get_stickers" and d.get("query"):
                return {"result": await api.svc("search_sticker", {"keyword": str(d["query"]), "limit": int(d.get("limit") or 20)})}
            if e["name"] == "send_sticker":
                d = await _sticker_by_keyword(api, d)
            if e["name"] == "send_message":
                d = _with_text_style(rt, d)
                # «auto» theo ngữ cảnh: có mục auto/emoji thì nhờ trợ lý đánh dấu; app chỉ nhận khi chữ không đổi (không thì dùng quy tắc cứng).
                smart = d.pop("ai_style", None)
                smart = bool(rt.defaults.get(CONF_TEXT_AI_SMART)) if smart in (None, "") else (str(smart).strip().lower() not in ("false", "0", "off", "no"))
                if smart and not d.get("quote") and str(d.get("format") or "plain") in ("plain", "markdown") and not d.get("emoji") and not d.get("chat_emoji"):
                    markup = await async_markup_for(hass, rt.defaults, str(d.get("message") or ""), d.get("style"), d.get("auto_emoji"))
                    if markup:
                        d["ai_markup"] = markup
            if e["kind"] in ("svc", "zca"):     # zca: app tu chuyen sang bo goi chung
                res = await api.svc(e["action"], d)
            elif e["kind"] == "chat":
                res = await _do_chat(hass, api, e, d)
            elif e["kind"] == "view":
                contacts = await api.contacts()
                res = contacts.get("friends" if e["name"] == "get_all_friends"
                                   else "groups", contacts)
            else:
                res = await _do_acct(hass, rt, api, e, d)
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"result": res}
    return handler


def _thread_type(value: Any) -> str:
    try:
        return normalize_thread_type(value)
    except ValueError as err:
        raise vol.Invalid(str(err)) from err


def _schema(e: dict) -> vol.Schema:
    fields: dict = {vol.Optional("entry_id"): cv.string}
    if e["thread"] != "none" and e["kind"] in ("svc", "chat"):
        fields[vol.Required("thread_id")] = cv.string
        fields[vol.Optional("type", default="user")] = _thread_type
    for f in e["fields"]:
        key = vol.Required(f["key"]) if f["required"] else vol.Optional(f["key"])
        fields[key] = _ANY
    known = {f["key"] for f in e["fields"]}
    inner = vol.Schema(fields, extra=vol.ALLOW_EXTRA)
    return vol.All(lambda data: rename_aliases(e["name"], data, known), inner)       # tên trường tích hợp cũ -> tên của ralo


_PART_LABEL = {"mic": "Mic", "speaker": "Loa", "camera": "Camera"}


def _require_devices(fields: dict[str, str], video: bool, silent_ok: bool) -> None:
    """Cuộc gọi đi THƯỜNG (không lời nhắn / AI / cảnh báo) mà KHÔNG khai thiết bị và cũng chưa đặt mặc định thì báo lỗi, không gọi một cuộc im lặng / hình đen mà người dùng không để ý.
    Thứ tự nguồn thiết bị: ô khai trong lần gọi dịch vụ → quy tắc automation (cuộc gọi ĐẾN) → thiết bị mặc định trên thiết bị «Ralo». ``connect_now`` = [] (chủ động trống) xin gọi
    im lặng. Gọi video thì cần camera; gọi thoại cần mic hoặc loa."""
    if silent_ok:
        return
    have = {"mic": bool(fields.get("mic_url")), "speaker": bool(fields.get("speaker_url")), "camera": bool(fields.get("camera_url"))}
    missing = (["Camera"] if video and not have["camera"] else []) + ([] if have["mic"] or have["speaker"] else ["mic hoặc loa"])
    if missing:
        raise ServiceValidationError(
            "Chưa có thiết bị để nối: %s. Điền ô tương ứng trong lời gọi, hoặc chọn thiết bị mặc định trên thiết bị «Ralo» (Mic / Loa / Camera). "
            "Muốn gọi im lặng thì để ô «Thiết bị nhà dùng NGAY khi người nhận nghe máy» trống (connect_now: [])." % ", ".join(missing))


def _schema_keys(schema: Any) -> set[str]:
    """Tên các khoá khai trong một schema voluptuous (đi vào cả vol.All / vol.Schema lồng)."""
    out: set[str] = set()

    def walk(x: Any) -> None:
        if isinstance(x, vol.Schema):
            walk(x.schema)
        elif isinstance(x, dict):
            out.update(str(k) for k in x)
        elif isinstance(x, vol.All):
            for v in x.validators:
                walk(v)
    walk(schema)
    return out


def _with_recipient(hass: HomeAssistant, schema: Any) -> Any:
    """Ô ``recipient``: chọn NGƯỜI hoặc NHÓM từ danh bạ (thực thể notify «Ralo <tên>») thay cho việc dán threadID. Người KHÔNG có trong danh bạ vẫn nhập tay ``thread_id``
    (mã người nhận; người lạ chỉ cần biết mã hoặc tìm bằng số điện thoại qua «Tìm người»). Giải trước khi kiểm schema nên ô bắt buộc ``thread_id`` vẫn thoả; ô khai tường minh luôn thắng."""
    keys = _schema_keys(schema)
    if "thread_id" not in keys:
        return schema

    def resolve(data: dict) -> dict:
        rid = data.get("recipient")
        out = {k: v for k, v in data.items() if k != "recipient"}
        if rid in (None, ""):
            return out
        st = hass.states.get(str(rid))
        tid = str((st.attributes.get("thread_id") if st is not None else "") or "").strip()
        if not tid.isdigit():
            raise vol.Invalid("Không tìm thấy người/nhóm «%s»: chọn một thực thể notify của Ralo (danh bạ) hoặc nhập thread_id." % rid)
        out.setdefault("thread_id", tid)
        if "type" in keys and st is not None and st.attributes.get("type"):
            out.setdefault("type", st.attributes["type"])
        return out
    return vol.All(resolve, schema)


async def async_register_services(hass: HomeAssistant) -> None:
    _register_service = hass.services.async_register

    def _register(domain: str, name: str, handler: Callable, schema: Any = None, **kw: Any) -> None:
        _register_service(domain, name, handler, schema=_with_recipient(hass, schema) if schema is not None else None, **kw)
    from .timeline_services import async_register_timeline_services
    async_register_timeline_services(hass, _api)
    catalog = await hass.async_add_executor_job(_load_catalog)
    for e in catalog:
        _register(
            DOMAIN, e["name"], _make_handler(hass, e), schema=_schema(e),
            supports_response=SupportsResponse.OPTIONAL)

    def _device_override(call: ServiceCall, plan=None) -> dict:
        """Thiet bi ghi de luc NGHE MAY (vang = dung mac dinh; "" = tat). Cuoc goi AI/canh bao giu may: tat het, chi noi khi chuyen may
        (thiet bi da cai nam trong plan.connect)."""
        if plan is not None and (plan.ai or plan.alert):          # AI giữ máy: chỉ nối ngay thứ đã tích «nối ngay», còn lại chờ người nhà nói trực tiếp
            return explicit_devices(plan.connect_now) if plan.connect_now else dict(HELD_DEVICES)
        return {k: call.data[k] for k in ("speaker", "mic", "mic_url", "camera", "volume", "mic_gain", "speaker_gain")
                if k in call.data}

    async def make_call(call: ServiceCall) -> dict:
        rt, api = _api(hass, call)
        plan = _build_plan(rt, call.data)                         # lỗi cấu hình thì báo TRƯỚC khi gọi
        override = _device_override(call, plan)
        rt.bridge.remember(None, override)
        try:
            fields = await rt.bridge.async_call_fields(override)
            ctype = _call_type(call.data, plan)
            if plan is None:                                       # gọi thường: phải có thiết bị (khai, hoặc mặc định), trừ khi chủ động xin gọi im lặng
                _require_devices(fields, ctype == "video", "connect_now" in call.data and not call.data["connect_now"])
            if plan is not None:
                plan.video = ctype == "video"
            res = await api.call_request(str(call.data["thread_id"]),
                                         ctype,
                                         call.data.get("peer_name", ""),
                                         call.data.get("srtp"),
                                         call.data.get("extend_profile"),
                                         fields)
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        _register_voice_plan(rt, (res or {}).get("call_id"), plan)
        return {"result": res}

    async def answer_call(call: ServiceCall) -> dict:
        rt, api = _api(hass, call)
        plan = _build_plan(rt, call.data)
        override = _device_override(call, plan)
        rt.bridge.remember(call.data.get("call_id"), override)
        try:
            fields = await rt.bridge.async_call_fields(override)
            res = await api.call_answer(call.data.get("call_id"), fields)
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        _register_voice_plan(rt, (res or {}).get("call_id") or call.data.get("call_id"), plan)
        return {"result": res}

    async def alert_call(call: ServiceCall) -> dict:
        """Cuộc gọi CẢNH BÁO (tách riêng khỏi make_call): đọc `message` bằng giọng pipeline rồi nối thẳng thiết bị nhà ĐÃ CÀI. Thiết bị lấy từ
        trường speaker/mic/camera của lời gọi, không có thì từ quy tắc threadID (theo `connect`); không có nữa thì chỉ đọc rồi cúp."""
        rt, api = _api(hass, call)
        data = call.data
        thread = str(data["thread_id"])
        rule = resolve_rule(get_rules(rt.defaults), thread, "user", None) or {}
        pipeline = _pipeline_id_of(data["pipeline"]) if data.get("pipeline") else (rule.get("pipeline") or "")
        plan = Plan(message=str(data["message"]).strip(), repeat=int(data.get("repeat") or 1), alert=True, hangup=True,
                    engine=data.get("tts_engine") or None, language=data.get("language") or None, pipeline_id=pipeline or None,
                    thread_id=thread, after=data.get("after") or "", connect=_connect_for(data, rule, allow_ai=False, alert=True)[0])
        if not plan.message:
            raise ServiceValidationError("message (nội dung cảnh báo) không được trống")
        rt.bridge.remember(None, dict(HELD_DEVICES))                  # lúc nghe máy mọi thiết bị nhà TẮT; chỉ nối sau khi đọc cảnh báo
        try:
            fields = await rt.bridge.async_call_fields(dict(HELD_DEVICES))
            ctype = _call_type(data, plan)
            plan.video = ctype == "video"
            res = await api.call_request(thread, ctype, data.get("peer_name", ""), None, None, fields)
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        _register_voice_plan(rt, (res or {}).get("call_id"), plan)
        return {"result": res}

    def _pipeline_id_of(value: str) -> str:
        """id pipeline từ id hoặc tên (không phân biệt hoa thường). Không có thì báo lỗi (không đoán)."""
        from homeassistant.components.assist_pipeline import pipeline as pipeline_mod
        v = (value or "").strip()
        if not v:
            return ""
        pls = pipeline_mod.async_get_pipelines(hass)
        for p in pls:
            if v == p.id or v.lower() == p.name.lower():
                return p.id
        raise ServiceValidationError("Không có Assist pipeline «%s»" % v)

    def _pipeline_name(pid: str) -> str:
        from homeassistant.components.assist_pipeline import pipeline as pipeline_mod
        return next((p.name for p in pipeline_mod.async_get_pipelines(hass) if p.id == pid), pid)

    _RULE_FIELDS = ("name", "answer", "answer_delay", "call_types", "ai", "pipeline", "agent", "greeting", "handover_rule", "trusted",
                    "reply_ai", "voice_text", "reply_trigger", "reply_senders", "reply_quote", "reply_prefix", "announce", "announce_to", "announce_text", "announce_repeat", "announce_volume", "connect", "connect_now", "video_request", "speaker", "mic", "mic_url", "camera", "volume", "mic_gain", "speaker_gain", "echo_guard")

    def _rules_copy(rt) -> dict:
        r = get_rules(rt.defaults)
        return {"threads": {k: dict(v) for k, v in r["threads"].items()}, "groups": dict(r["groups"]), "contacts": dict(r["contacts"]),
                "strangers": dict(r["strangers"]), "tags": {k: dict(v) for k, v in r["tags"].items()},
                "contact_meta": {k: dict(v) for k, v in r["contact_meta"].items()}}

    def _show(rule: dict) -> dict:
        return {**rule, "pipeline": _pipeline_name(rule["pipeline"]) if rule.get("pipeline") else ""}

    async def set_rule(call: ServiceCall) -> dict:
        """Quy tắc xử lý cuộc gọi đến / tin nhắn theo threadID (người hoặc nhóm), theo nhóm người trong danh bạ, người lạ, hoặc mọi nhóm.
        Trường nào không nêu thì giữ như cũ (quy tắc mới: mặc định TẮT hết). Không có quy tắc = không làm gì."""
        rt, _ = _api(hass, call)
        scope = call.data["scope"]
        try:
            tid = validate_scope(scope, call.data.get("thread_id"), call.data.get("tag"))
        except RuleError as err:
            raise ServiceValidationError(str(err)) from err
        rules = _rules_copy(rt)
        old = rules["threads"].get(tid) if scope == "thread" else rules["tags"].get(tid) if scope == "tag" else (rules[scope] or None)
        data = {k: call.data[k] for k in _RULE_FIELDS if k in call.data}
        if "pipeline" in data:
            data["pipeline"] = _pipeline_id_of(data["pipeline"])
        try:
            rule = normalize_rule(data, old)
        except RuleError as err:
            raise ServiceValidationError(str(err)) from err
        if scope == "thread":
            rules["threads"][tid] = rule
        elif scope == "tag":
            rules["tags"][tid] = rule
        else:
            rules[scope] = rule
        await rt.defaults.async_set(**{RULES_KEY: rules})
        return {"scope": scope, "thread_id": tid if scope == "thread" else "", "tag": tid if scope == "tag" else "", "rule": _show(rule)}

    async def apply_call_rule(call: ServiceCall) -> dict:
        """Một automation áp quy tắc của nó cho MỘT cuộc gọi đang diễn ra (gọi từ automation bắt sự kiện ralo_call_state). Không lưu gì: quy tắc chỉ có
        hiệu lực cho cuộc gọi này, nên tắt/xoá automation là hết quy tắc. Nhiều automation cùng khớp: quy tắc cụ thể hơn (scope) thay quy tắc kém hơn;
        cùng bậc thì mỗi quy tắc báo ra loa của riêng nó, còn nghe máy/thiết bị/AI theo quy tắc đầu tiên bật `answer`."""
        rt, _ = _api(hass, call)
        data = {k: call.data[k] for k in _RULE_FIELDS if k in call.data}
        if "pipeline" in data:
            data["pipeline"] = _pipeline_id_of(data["pipeline"])
        try:
            rule = normalize_rule(data, None)
        except RuleError as err:
            raise ServiceValidationError(str(err)) from err
        scope = call.data.get("scope", "thread")
        status = await async_apply_claim(hass, rt, call.data["call_id"], Claim(rule, SCOPES.index(scope), str(call.data.get("source") or "")))
        return {"call_id": str(call.data["call_id"]), "scope": scope, "status": status}

    async def remove_rule(call: ServiceCall) -> dict:
        rt, _ = _api(hass, call)
        scope = call.data["scope"]
        try:
            tid = validate_scope(scope, call.data.get("thread_id"), call.data.get("tag"))
        except RuleError as err:
            raise ServiceValidationError(str(err)) from err
        rules = _rules_copy(rt)
        if scope == "thread":
            removed = rules["threads"].pop(tid, None) is not None
        elif scope == "tag":
            removed = rules["tags"].pop(tid, None) is not None
        else:
            removed = bool(rules[scope])
            rules[scope] = {}
        await rt.defaults.async_set(**{RULES_KEY: rules})
        return {"scope": scope, "thread_id": tid if scope == "thread" else "", "tag": tid if scope == "tag" else "", "removed": removed}

    async def set_contact_tags(call: ServiceCall) -> dict:
        """Gắn thẻ và/hoặc ghi chú cho một người (hoặc nhóm). Thẻ có quy tắc riêng (set_rule scope = tag) thì mọi người mang thẻ đó dùng quy tắc ấy.
        Không nêu `tags` / `note` thì giữ nguyên; `tags` rỗng = gỡ hết thẻ."""
        rt, _ = _api(hass, call)
        try:
            tid = validate_scope("thread", call.data["thread_id"])
        except RuleError as err:
            raise ServiceValidationError(str(err)) from err
        rules = _rules_copy(rt)
        meta = dict(rules["contact_meta"].get(tid) or {})
        if "tags" in call.data:
            meta["tags"] = parse_tags(call.data["tags"])
        if "note" in call.data:
            meta["note"] = str(call.data["note"] or "").strip()[:MAX_NOTE_LEN]
        if meta.get("tags") or meta.get("note"):
            rules["contact_meta"][tid] = {"tags": meta.get("tags") or [], "note": meta.get("note") or ""}
        else:
            rules["contact_meta"].pop(tid, None)
        await rt.defaults.async_set(**{RULES_KEY: rules})
        out = rules["contact_meta"].get(tid) or {"tags": [], "note": ""}
        return {"thread_id": tid, "tags": out["tags"], "note": out["note"]}

    async def list_rules(call: ServiceCall) -> dict:
        rt, _ = _api(hass, call)
        r = get_rules(rt.defaults)
        return {"threads": {k: _show(v) for k, v in r["threads"].items()}, "groups": _show(r["groups"]) if r["groups"] else None,
                "contacts": _show(r["contacts"]) if r["contacts"] else None, "strangers": _show(r["strangers"]) if r["strangers"] else None,
                "tags": {k: _show(v) for k, v in r["tags"].items()}, "contact_meta": {k: dict(v) for k, v in r["contact_meta"].items()}}

    async def list_contacts(call: ServiceCall) -> dict:
        """Danh bạ của app (id + tên) để lấy threadID cho set_rule."""
        _, api = _api(hass, call)
        try:
            data = await api.contacts() or {}
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        pick = lambda part: [{"id": str(r.get("id")), "name": str(r.get("name") or "")} for r in (data.get(part) or {}).get("rows", [])]  # noqa: E731
        return {"friends": pick("friends"), "groups": pick("groups")}

    async def get_default_devices(call: ServiceCall) -> dict:
        rt, api = _api(hass, call)
        out = {k: rt.defaults.get(k) for k in ("auto_mic", "auto_video", "video_consent", "auto_video_delay",
                                                 "call_volume", "echo_guard", "ha_url")}
        client = call.data.get("client")                       # bộ của kiểu đăng nhập nào (bỏ trống = kiểu đang dùng)
        try:                                                 # độ to mic/loa và chống vọng nằm ở APP (cùng nơi WebUI ghi): đọc thẳng từ đó
            state = await api.devices_state(client)
        except RaloError:
            state = {}
        app = state.get("devices") or {}
        out.update({k: app.get(k) for k in _APP_AUDIO_KEYS if k in app})
        out.update(kieu_dang_nhap=state.get("client"), kieu_dang_nhap_dang_dung=state.get("active"))
        return out

    async def take_over_call(call: ServiceCall) -> dict:
        """Tiếp quản cuộc gọi đang do AI/thông báo giữ: dừng AI, trả mic nhà về."""
        rt, _ = _api(hass, call)
        try:
            return await async_take_over(rt, call.data.get("call_id"))
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err

    async def accept_video(call: ServiceCall) -> dict:
        """Đồng ý lời xin chuyển cuộc thoại sang video của người gọi (camera trống = chỉ đồng ý, không gửi hình trong nhà)."""
        rt, api = _api(hass, call)
        call_id = call.data.get("call_id")
        try:
            if call_id in (None, ""):
                active = (await api.calls() or {}).get("active")
                if not active or active.get("status") != "answered":
                    raise RaloError("Không có cuộc gọi nào đang nói")
                call_id = active["call_id"]
            await async_accept_video(rt, call_id, call.data.get("camera") or "")
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"call_id": str(call_id), "accepted": True, "camera": bool(call.data.get("camera"))}

    async def say_in_call(call: ServiceCall) -> dict:
        """Đọc (TTS) một câu lên cuộc gọi đang nói."""
        rt, api = _api(hass, call)
        call_id = call.data.get("call_id")
        try:
            if call_id in (None, ""):
                active = (await api.calls() or {}).get("active")
                if not active or active.get("status") != "answered":
                    raise HomeAssistantError("Không có cuộc gọi nào đang nói")
                call_id = active["call_id"]
            await async_say(hass, api, str(call_id), str(call.data["message"]), call.data.get("tts_engine"),
                            call.data.get("language"), wait=bool(call.data.get("wait", True)), restore_mic=True)
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"call_id": call_id}

    async def reject_call(call: ServiceCall) -> dict:
        _, api = _api(hass, call)
        try:
            res = await api.call_reject(call.data.get("call_id"))
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"result": res}

    async def voice_to_text(call: ServiceCall) -> dict:
        _, api = _api(hass, call)
        try:
            res = await api.voice_to_text(str(call.data["url"]),
                                          float(call.data.get("wait", 25)))
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        if res.get("done") and res.get("error"):
            raise HomeAssistantError("AI máy chủ không chuyển được giọng nói (mã %s)"
                                     % res["error"])
        return {"req_id": res.get("req_id"), "done": bool(res.get("done")),
                "text": res.get("text", "")}

    def _explicit_devices(data) -> dict:
        return {k: data[k] for k in ("speaker", "mic", "mic_url", "camera", "volume", "mic_gain", "speaker_gain") if data.get(k) not in (None, "")}

    def _device_source(explicit, rule) -> dict:
        return explicit or {k: rule[k] for k in ("speaker", "mic", "mic_url", "camera", "volume", "mic_gain", "speaker_gain") if rule.get(k)}

    def _call_type(data, plan) -> str:
        """Loại cuộc gọi đi. Nêu `type` thì theo đó; không nêu: tích camera (chắc chắn nối camera) = gọi VIDEO, không thì thoại. AI tự chọn camera
        (connect có «ai») thì không ép video: camera chỉ vào khi AI quyết (thoại được nâng lên video)."""
        if data.get("type"):
            return str(data["type"])
        if plan is not None and (plan.ai or plan.alert) and (("camera" in plan.connect and not plan.connect_ai) or "camera" in plan.connect_now):
            return "video"
        return "user"

    def _connect_for(data, rule, allow_ai: bool = True, alert: bool = False) -> tuple[dict, bool]:
        """(thiết bị, AI chọn lúc chuyển máy). Phần nối (`connect`, chọn nhiều): của lời gọi; không nêu thì các phần ứng với thiết bị lời gọi
        đã nêu (nêu loa → nối loa...); không nêu gì thì của quy tắc threadID; không có thì không nối. Thiết bị: nêu trong lời gọi, không thì của
        quy tắc. "ai" chỉ có nghĩa khi có AI trò chuyện (cuộc gọi cảnh báo không có AI để chọn → voice). Cảnh báo (alert) mà không nêu gì: nối TẤT CẢ
        thiết bị đã cài kể cả camera (báo động thì người nhận phải thấy hiện trường), bất kể quy tắc đang để chế độ nào cho cuộc gọi đến."""
        explicit, rule = _explicit_devices(data), rule or {}
        if data.get("connect") is not None:
            parts = parse_connect(data["connect"])
        elif explicit:
            parts = [p for p, keys in (("mic", ("mic", "mic_url")), ("speaker", ("speaker",)), ("camera", ("camera",))) if any(k in explicit for k in keys)]
        else:
            parts = list(CONNECT_PARTS) if alert else parse_connect(rule.get("connect"))
        if "ai" in parts and not allow_ai:                  # không có AI để chọn: chỉ các phần đã tích, bỏ camera (kín hơn)
            parts = [p for p in parts if p not in ("ai", "camera")]
        devices = devices_for_mode(_device_source(explicit, rule), parts)
        return devices, bool(devices) and "ai" in parts

    def _connect_now_for(data, rule) -> dict:
        """Thiết bị nối NGAY khi nghe máy (ô `connect_now`: của lời gọi, không nêu thì của quy tắc). Mặc định trống: mọi thứ chờ tới lúc người nhà
        nói trực tiếp. Thiết bị lấy như `connect` (nêu trong lời gọi, không thì của quy tắc); chưa cài thì không nối."""
        rule = rule or {}
        parts = parse_connect(data["connect_now"] if data.get("connect_now") is not None else rule.get("connect_now"))
        return devices_for_mode(_device_source(_explicit_devices(data), rule), [p for p in parts if p != "ai"])

    def _build_plan(rt, data):
        """Kế hoạch giọng nói (message/ai/alert) của make_call/answer_call, KIỂM TRA TRƯỚC khi gọi/nghe. ai: true cần pipeline/agent nêu rõ hoặc theo
        quy tắc của threadID đó (không tự rơi về pipeline ưu tiên: nó có quyền thiết bị nhà). Thiết bị nhà (plan.connect) chỉ gồm thứ ĐÃ CÀI:
        trường speaker/mic/camera nêu ngay trong lời gọi, hoặc của quy tắc threadID (theo `connect`); không có thì không nối gì."""
        plan = plan_from_service(data)
        if plan is None:
            return None
        plan.thread_id = str(data.get("thread_id") or "")
        if not plan.ai:
            return plan
        rule = None
        if data.get("thread_id"):
            rule = resolve_rule(get_rules(rt.defaults), data.get("thread_id"), "group" if data.get("type") == "group" else "user", None)
        if rule and not (plan.pipeline_id or plan.agent_id):
            plan.pipeline_id = rule.get("pipeline") or None
            plan.agent_id = rule.get("agent") or ""
            plan.trusted = bool(rule.get("trusted"))
        if not (plan.pipeline_id or plan.agent_id):
            raise ServiceValidationError("ai: true cần chọn pipeline (Assist pipeline) hoặc agent (trợ lý), hoặc đặt quy tắc cho threadID này "
                                         "bằng set_rule — không tự dùng pipeline ưu tiên vì nó có quyền thiết bị nhà")
        plan.connect, plan.connect_ai = _connect_for(data, rule)
        plan.connect_now = _connect_now_for(data, rule)
        if not plan.message and not plan.greeting:           # gọi đi có AI mà không có thông báo: AI chào trước (không để người nghe máy gặp im lặng)
            plan.greeting = (rule or {}).get("greeting") or DEFAULT_GREETING
        return plan

    def _register_voice_plan(rt, call_id, plan) -> None:
        if plan is not None and call_id not in (None, ""):
            rt.voice.plans[str(call_id)] = plan

    async def end_call(call: ServiceCall) -> dict:
        _, api = _api(hass, call)
        try:
            res = await api.call_end(call.data.get("call_id"))
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"result": res}

    async def _refresh_qr_entity(rt_entry_id: str | None) -> None:
        ents = hass.data.get(DOMAIN + "_qr_entities", {})
        for eid, ent in ents.items():
            if rt_entry_id is None or rt_entry_id == eid:
                await ent.async_refresh_now()

    async def login_qr(call: ServiceCall) -> dict:
        """Đăng nhập tài khoản bằng mã QR theo kiểu `type` (web | pc; bỏ trống = giữ kiểu hiện tại). Mã hiện ở thực thể ảnh «Mã QR đăng nhập»."""
        rt, api = _api(hass, call)
        try:
            client = qr_login.normalize_client(call.data.get("type"))
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        if qr_login.logged_in(rt.coordinator.data) is True and not call.data.get("force"):
            raise ServiceValidationError("Tài khoản đang đăng nhập. Hãy đăng xuất trước (dịch vụ ralo.logout), hoặc đặt force: true để đăng nhập lại.")
        try:
            await api.qr_new(client)
            await _refresh_qr_entity(call.data.get("entry_id") or None)
            await rt.coordinator.async_request_refresh()
            status = await api.qr_status()
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"ok": True, **qr_login.attributes(status)}

    async def logout_account(call: ServiceCall) -> dict:
        """Đăng xuất tài khoản (xóa phiên của app, về màn hình QR); không đụng tài khoản/mật khẩu đăng nhập app."""
        rt, api = _api(hass, call)
        try:
            await api.account_logout()
            await _refresh_qr_entity(call.data.get("entry_id") or None)
            await rt.coordinator.async_request_refresh()
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"ok": True}

    def _entry_and_api(call: ServiceCall):
        """(entry_id, runtime, api) của tích hợp được chọn (hoặc cái đầu tiên)."""
        wanted = call.data.get("entry_id") or None      # blueprint truyền chuỗi rỗng khi không chọn tài khoản = mục đầu tiên (như trước)
        for eid, rt in hass.data.get(DOMAIN, {}).items():
            if hasattr(rt, "api") and (wanted is None or wanted == eid):
                return eid, rt, rt.api
        raise ServiceValidationError("Chưa có tích hợp Ralo nào đang chạy")

    async def get_app_settings(call: ServiceCall) -> dict:
        """Đọc MỌI cài đặt của app (webhook, thiết bị, lưu trữ, proxy, bảo mật, đồng bộ lịch sử, tài khoản app) + cài đặt phía HA. Bí mật bị che trừ khi reveal_secrets."""
        eid, rt, api = _entry_and_api(call)
        try:
            sections = app_settings.normalize_sections(call.data.get("sections"))
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        fetch = {"app": api.app_status, "webhooks": api.get_webhooks, "devices": api.devices_get, "retention": api.retention_get,
                 "proxy": api.proxy_get, "security": api.security_get, "history_sync": api.history_sync_status}
        raw: dict[str, Any] = {}
        for sec in sections:
            try:
                raw[sec] = await fetch[sec]()
            except RaloError as err:                       # một mục lỗi không làm hỏng cả bản đọc
                raw[sec] = err
        entry = hass.config_entries.async_get_entry(eid)
        data = dict(entry.data) if entry is not None else {}
        reveal = bool(call.data.get("reveal_secrets"))
        snap = app_settings.build_snapshot(raw, app_settings.mask_connection(data.get("url", ""), data.get("username", ""), data.get("password", ""), reveal), reveal)
        snap["ha"] = {k: rt.defaults.get(k) for k in ("auto_mic", "auto_video", "video_consent", "auto_video_delay", "call_volume", "echo_guard", "ha_url")}
        return snap

    async def set_app_settings(call: ServiceCall) -> dict:
        """Ghi một mục cài đặt của app (webhooks | devices | retention | proxy | security). App tự kiểm giá trị và báo lỗi rõ ràng."""
        _, rt, api = _entry_and_api(call)
        try:
            section, values = app_settings.check_write(call.data.get("section"), call.data.get("values"))
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        send = {"webhooks": api.set_webhooks, "devices": api.devices_set, "retention": api.retention_set,
                "proxy": api.proxy_action, "security": api.security_action}[section]
        try:
            res = await send(values)
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        if section == "webhooks" and isinstance(res, dict) and "config" in res:
            res = dict(res, config=app_settings.mask_webhooks(res["config"]))        # phản hồi không lộ mã webhook
        elif section == "proxy":
            res = app_settings.build_snapshot({"proxy": res}, {}, False)["proxy"]
        return {"ok": True, "section": section, "result": res}

    async def set_app_password(call: ServiceCall) -> dict:
        """Đổi mật khẩu đăng nhập app và cập nhật luôn mật khẩu HA dùng để nói chuyện với app (các phiên khác của app bị thu hồi)."""
        eid, rt, api = _entry_and_api(call)
        try:
            old, new = app_settings.check_password_change(call.data.get("old_password"), call.data.get("new_password"))
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        try:
            res = await api.change_app_password(old, new)
        except RaloError as err:
            raise HomeAssistantError(app_settings.password_error_text(str(err))) from err
        entry = hass.config_entries.async_get_entry(eid)
        if entry is not None:
            hass.config_entries.async_update_entry(entry, data={**entry.data, "password": new})      # HA nhớ mật khẩu mới (tích hợp tự tải lại)
        return {"ok": True, "other_sessions_revoked": (res or {}).get("other_sessions_revoked", 0)}

    async def test_webhook(call: ServiceCall) -> dict:
        """Gửi thử một loại webhook (message | group_event | reaction | call) từ app sang HA để kiểm đường nhận."""
        _, _, api = _entry_and_api(call)
        try:
            return {"result": await api.webhook_test(call.data["kind"])}
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err

    async def _camera_url(rt, call: ServiceCall) -> str:
        """URL camera cua service: camera_url thang camera (thuc the) thang mac dinh."""
        if call.data.get("camera_url"):
            return str(call.data["camera_url"]).strip()
        devices = rt.bridge.devices_for(
            {"camera": call.data["camera"]} if "camera" in call.data else None)
        cam = entity_of_label(devices.get("camera", ""))
        return await rt.bridge.async_camera_url(cam) if cam else ""

    def _call_body(call: ServiceCall, **extra: Any) -> dict:
        body = dict(extra)
        if call.data.get("call_id") not in (None, ""):
            body["call_id"] = call.data["call_id"]
        return body

    async def upgrade_to_video(call: ServiceCall) -> dict:
        rt, api = _api(hass, call)
        url = await _camera_url(rt, call)
        try:
            res = await api.upgrade_video(_call_body(call, **({"camera_url": url} if url else {})))
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"result": res}

    async def start_call_video(call: ServiceCall) -> dict:
        rt, api = _api(hass, call)
        url = await _camera_url(rt, call)
        try:
            res = await api.media_control(_call_body(
                call, action="start", target="video",
                **({"camera_url": url} if url else {})))
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"result": res}

    async def stop_call_video(call: ServiceCall) -> dict:
        _, api = _api(hass, call)
        try:
            res = await api.media_control(_call_body(call, action="stop", target="video"))
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"result": res}

    async def start_call_mic(call: ServiceCall) -> dict:
        rt, api = _api(hass, call)
        override = {k: call.data[k] for k in ("mic", "mic_url") if k in call.data}
        url, fmt = await rt.bridge.async_mic_source(rt.bridge.devices_for(override))
        if not url:
            raise ServiceValidationError(
                "Chưa có nguồn mic: chọn Mic mặc định hoặc truyền mic/mic_url hợp lệ")
        try:
            res = await api.media_control(_call_body(
                call, action="start", target="mic", mic_url=url, mic_format=fmt))
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"result": res}

    async def stop_call_mic(call: ServiceCall) -> dict:
        _, api = _api(hass, call)
        try:
            res = await api.media_control(_call_body(call, action="stop", target="mic"))
        except RaloError as err:
            raise HomeAssistantError(str(err)) from err
        return {"result": res}

    async def set_default_devices(call: ServiceCall) -> None:
        rt, api = _api(hass, call)
        patch = {k: call.data[k] for k in
                 ("auto_mic", "auto_video", "video_consent",
                  "auto_video_delay",
                  "echo_guard", "call_volume")
                 if k in call.data}
        await rt.defaults.async_set(**patch)
        app_patch = {k: call.data[k] for k in _APP_AUDIO_KEYS if k in call.data}
        if call.data.get("echo_use_default"):                # bỏ trống cả ba = app theo mặc định / biến môi trường của máy chủ
            app_patch.update(echo_delay_min_ms="", echo_delay_max_ms="", echo_ratio="")
        client = call.data.get("client")                      # sửa bộ cài đặt của kiểu đăng nhập nào (web | pc); bỏ trống = kiểu đang dùng
        if client and app_patch:
            app_patch["client"] = client
        if app_patch:                                         # ghi thẳng vào app (devices.json): WebUI và HA dùng chung một nguồn, không lệch nhau
            try:
                lo, hi = "echo_delay_min_ms", "echo_delay_max_ms"
                if (lo in app_patch) != (hi in app_patch) and "" not in (app_patch.get(lo), app_patch.get(hi)):      # app kiểm cặp (thấp < cao): đưa một ô thì lấy ô kia từ app
                    cur = await api.devices_get(client)
                    other = hi if lo in app_patch else lo
                    app_patch[other] = cur.get(other) if isinstance(cur.get(other), (int, float)) else (750 if other == hi else 300)
                await api.devices_set(app_patch)
            except RaloError as err:
                raise HomeAssistantError(str(err)) from err
        await rt.bridge.async_push_defaults()

    call_id_only = {vol.Optional("entry_id"): cv.string,
                    vol.Optional("call_id"): vol.Any(int, cv.string)}
    for name, fn, extra in (
            ("upgrade_to_video", upgrade_to_video,
             {vol.Optional("camera"): cv.string, vol.Optional("camera_url"): cv.string}),
            ("start_call_video", start_call_video,
             {vol.Optional("camera"): cv.string, vol.Optional("camera_url"): cv.string}),
            ("stop_call_video", stop_call_video, {}),
            ("start_call_mic", start_call_mic,
             {vol.Optional("mic"): cv.string, vol.Optional("mic_url"): cv.string}),
            ("stop_call_mic", stop_call_mic, {})):
        _register(
            DOMAIN, name, fn, schema=vol.Schema({**call_id_only, **extra}),
            supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "set_default_devices", set_default_devices,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string,
                           vol.Optional("auto_mic"): cv.boolean,
                           vol.Optional("auto_video"): cv.boolean,
                           vol.Optional("video_consent"): cv.boolean,
                           vol.Optional("echo_guard"): vol.In(list(ECHO_MODES)),
                           vol.Optional("call_volume"):
                               vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
                           vol.Optional("auto_video_delay"):
                               vol.All(vol.Coerce(int), vol.Range(min=0, max=120)),
                           vol.Optional("mic_gain"): vol.All(vol.Coerce(int), vol.Range(min=0, max=300)),
                           vol.Optional("speaker_gain"): vol.All(vol.Coerce(int), vol.Range(min=0, max=300)),
                           vol.Optional("echo_delay_min_ms"): vol.All(vol.Coerce(int), vol.Range(min=0, max=3000)),
                           vol.Optional("echo_delay_max_ms"): vol.All(vol.Coerce(int), vol.Range(min=0, max=3000)),
                           vol.Optional("echo_ratio"): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=10)),
                           vol.Optional("echo_use_default"): cv.boolean,
                           vol.Optional("client"): vol.In(["web", "pc"]),
                           }))

    devices = {vol.Optional("connect"): vol.All(cv.ensure_list, [vol.In(list(CONNECT))]),
               vol.Optional("speaker"): cv.string,
               vol.Optional("mic"): cv.string,
               vol.Optional("mic_url"): cv.string,
               vol.Optional("camera"): cv.string,
               vol.Optional("volume"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
               vol.Optional("mic_gain"): vol.All(vol.Coerce(int), vol.Range(min=0, max=300)),
               vol.Optional("speaker_gain"): vol.All(vol.Coerce(int), vol.Range(min=0, max=300))}
    now = {vol.Optional("connect_now"): vol.All(cv.ensure_list, [vol.In(list(CONNECT))])}     # chỉ make_call/answer_call (cảnh báo nối ngay sau khi đọc)
    voice = {vol.Optional("message"): cv.string,
             vol.Optional("repeat"): vol.All(vol.Coerce(int), vol.Range(min=1, max=3)),
             vol.Optional("ai"): cv.boolean,
             vol.Optional("hangup_after"): cv.boolean,
             vol.Optional("greeting"): cv.string,
             vol.Optional("handover_rule"): cv.string,
             vol.Optional("tts_engine"): cv.entity_id,
             vol.Optional("language"): cv.string,
             vol.Optional("pipeline_id"): cv.string,
             vol.Optional("pipeline"): cv.string,
             vol.Optional("agent"): cv.entity_id}
    rule_schema = {vol.Optional("entry_id"): cv.string,
                   vol.Required("scope"): vol.In(list(SCOPES)),
                   vol.Optional("thread_id"): vol.Any(int, cv.string),
                   vol.Optional("tag"): cv.string,
                   vol.Optional("name"): cv.string,
                   vol.Optional("answer"): cv.boolean,
                   vol.Optional("answer_delay"): vol.All(vol.Coerce(int), vol.Range(min=0, max=120)),
                   vol.Optional("call_types"): vol.All(cv.ensure_list, [vol.In(list(CALL_TYPES))]),
                   vol.Optional("ai"): cv.boolean,
                   vol.Optional("pipeline"): cv.string,
                   vol.Optional("agent"): cv.entity_id,
                   vol.Optional("greeting"): cv.string,
                   vol.Optional("handover_rule"): cv.string,
                   vol.Optional("trusted"): cv.boolean,
                   vol.Optional("reply_ai"): cv.boolean,
                   vol.Optional("voice_text"): cv.boolean,
                   vol.Optional("reply_trigger"): cv.string,
                   vol.Optional("reply_senders"): vol.Any(cv.string, [cv.string]),
                   vol.Optional("reply_quote"): cv.boolean,
                   vol.Optional("reply_prefix"): cv.string,
                   vol.Optional("announce"): cv.boolean,
                   vol.Optional("announce_to"): cv.string,
                   vol.Optional("announce_text"): cv.string,
                   vol.Optional("announce_volume"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
                   vol.Optional("announce_repeat"): vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_ANNOUNCE_REPEAT)),
                   vol.Optional("connect"): vol.All(cv.ensure_list, [vol.In(list(CONNECT))]),
                   vol.Optional("connect_now"): vol.All(cv.ensure_list, [vol.In(list(CONNECT))]),
                   vol.Optional("video_request"): vol.In(list(VIDEO_REQUEST)),
                   vol.Optional("speaker"): cv.string,
                   vol.Optional("mic"): cv.string,
                   vol.Optional("mic_url"): cv.string,
                   vol.Optional("camera"): cv.string,
                   vol.Optional("volume"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
                   vol.Optional("mic_gain"): vol.All(vol.Coerce(int), vol.Range(min=0, max=300)),
                   vol.Optional("speaker_gain"): vol.All(vol.Coerce(int), vol.Range(min=0, max=300)),
                   vol.Optional("echo_guard"): vol.In(list(RULE_ECHO))}
    _register(DOMAIN, "set_rule", set_rule, schema=vol.Schema(rule_schema), supports_response=SupportsResponse.OPTIONAL)
    apply_schema = {k: v for k, v in rule_schema.items() if str(k) not in ("scope", "thread_id", "tag")}
    apply_schema.update({vol.Required("call_id"): vol.Any(int, cv.string), vol.Optional("scope", default="thread"): vol.In(list(SCOPES)),
                         vol.Optional("source"): cv.string})
    _register(DOMAIN, "apply_call_rule", apply_call_rule, schema=vol.Schema(apply_schema), supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "remove_rule", remove_rule,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Required("scope"): vol.In(list(SCOPES)),
                           vol.Optional("thread_id"): vol.Any(int, cv.string), vol.Optional("tag"): cv.string}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "set_contact_tags", set_contact_tags,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Required("thread_id"): vol.Any(int, cv.string),
                           vol.Optional("tags"): vol.Any(cv.string, [cv.string]), vol.Optional("note"): cv.string}),
        supports_response=SupportsResponse.OPTIONAL)
    for _name, _fn in (("list_rules", list_rules), ("list_contacts", list_contacts), ("get_default_devices", get_default_devices)):
        _register(DOMAIN, _name, _fn, schema=vol.Schema({vol.Optional("entry_id"): cv.string, **({vol.Optional("client"): vol.In(["web", "pc"])} if _name == "get_default_devices" else {})}),
                                     supports_response=SupportsResponse.ONLY)
    _register(
        DOMAIN, "accept_video", accept_video,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Optional("call_id"): vol.Any(int, cv.string), vol.Optional("camera"): cv.string}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "take_over_call", take_over_call,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Optional("call_id"): vol.Any(int, cv.string)}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "say_in_call", say_in_call,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string,
                           vol.Optional("call_id"): vol.Any(int, cv.string),
                           vol.Required("message"): cv.string,
                           vol.Optional("tts_engine"): cv.entity_id,
                           vol.Optional("language"): cv.string,
                           vol.Optional("wait"): cv.boolean}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "make_call", make_call,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Required("thread_id"): cv.string,
            vol.Optional("type"): vol.In(["user", "video", "group"]),
            vol.Optional("peer_name"): cv.string,
            vol.Optional("srtp"): vol.In(["sess", "off", "key"]),
            vol.Optional("extend_profile"): vol.In(["native", "pc", "zca"]),
            **voice, **devices, **now}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "alert_call", alert_call,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Required("thread_id"): cv.string,
            vol.Required("message"): cv.string,
            vol.Optional("type"): vol.In(["user", "video"]),
            vol.Optional("peer_name"): cv.string,
            vol.Optional("after"): vol.In(["hangup", "connect", "wait"]),
            vol.Optional("pipeline"): cv.string,
            vol.Optional("tts_engine"): cv.entity_id,
            vol.Optional("language"): cv.string,
            vol.Optional("repeat"): vol.All(vol.Coerce(int), vol.Range(min=1, max=3)),
            **devices}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "answer_call", answer_call,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string,
                           vol.Optional("call_id"): vol.Any(int, cv.string),
                           **voice, **devices, **now}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "reject_call", reject_call,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string,
                           vol.Optional("call_id"): vol.Any(int, cv.string)}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "voice_to_text", voice_to_text,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string,
                           vol.Required("url"): cv.string,
                           vol.Optional("wait", default=25):
                               vol.All(vol.Coerce(float), vol.Range(min=0, max=60))}),
        supports_response=SupportsResponse.ONLY)
    _register(
        DOMAIN, "get_app_settings", get_app_settings,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Optional("sections"): vol.All(cv.ensure_list, [vol.In(list(app_settings.READ_SECTIONS))]),
                           vol.Optional("reveal_secrets", default=False): cv.boolean}),
        supports_response=SupportsResponse.ONLY)
    _register(
        DOMAIN, "set_app_settings", set_app_settings,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Required("section"): vol.In(list(app_settings.WRITE_SECTIONS)), vol.Required("values"): dict}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "set_app_password", set_app_password,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Required("old_password"): cv.string, vol.Required("new_password"): cv.string}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "test_webhook", test_webhook,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Required("kind"): vol.In(["message", "group_event", "reaction", "call"])}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "login_qr", login_qr,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string, vol.Optional("type"): vol.In(list(qr_login.CLIENTS)), vol.Optional("force", default=False): cv.boolean}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "logout", logout_account,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
        supports_response=SupportsResponse.OPTIONAL)
    _register(
        DOMAIN, "end_call", end_call,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string,
                           vol.Optional("call_id"): vol.Any(int, cv.string)}),
        supports_response=SupportsResponse.OPTIONAL)
