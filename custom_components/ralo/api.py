"""Lop goi API cua app Ralo (cong 8080).

App bat dang nhap (user/mat khau) va giu phien bang cookie; lop nay tu
dang nhap lai mot lan khi gap 401.
"""
from __future__ import annotations

import asyncio
from typing import Any

import aiohttp

TIMEOUT = aiohttp.ClientTimeout(total=60)


class RaloError(Exception):
    """Loi goi app hoac may chu (kem ma HTTP khi co)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RaloAuthError(RaloError):
    """Sai tai khoan/mat khau cua app."""


class RaloApi:
    def __init__(self, session: aiohttp.ClientSession, url: str,
                 username: str, password: str, account: str | None = None) -> None:
        self._s = session
        # Máy chủ app chạy được NHIỀU tài khoản; mọi lời gọi theo tài khoản mang `?account=<uid>` (đường nào không theo tài khoản thì máy chủ bỏ qua).
        self.account = account or None
        self.url = url.rstrip("/")
        self._user = username
        self._pw = password
        self._lock = asyncio.Lock()
        self._logins = 0          # số lần đã đăng nhập: nhiều lời gọi cùng gặp 401 chỉ đăng nhập một lần

    async def login(self) -> None:
        try:
            async with self._s.post(
                    self.url + "/api/app/login",
                    json={"username": self._user, "password": self._pw},
                    timeout=TIMEOUT) as r:
                if r.status in (401, 403):
                    raise RaloAuthError("Sai tài khoản hoặc mật khẩu app",
                                        r.status)
                if r.status == 429:
                    raise RaloError("App khoá tạm vì đăng nhập sai nhiều lần",
                                    r.status)
                if r.status != 200:
                    raise RaloError("Đăng nhập app lỗi HTTP %s" % r.status,
                                    r.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise RaloError("Không gọi được tới app: %s" % err) from err
        self._logins += 1

    async def _request(self, method: str, path: str, *, retry: bool = True,
                       timeout: aiohttp.ClientTimeout = TIMEOUT, **kw: Any) -> Any:
        if self.account:
            kw["params"] = {**(kw.get("params") or {}), "account": self.account}
        seen = self._logins
        try:
            async with self._s.request(method, self.url + path,
                                       timeout=timeout, **kw) as r:
                try:
                    data = await r.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    data = {}
                # 401 có hai nghĩa: hết phiên APP (đăng nhập lại là xong) hoặc TÀI KHOẢN chưa đăng nhập
                # («chua_dang_nhap», đăng nhập app lại không đổi được gì ⇒ trước đây lặp mỗi chu kỳ).
                error = data.get("error") if isinstance(data, dict) else None
                if r.status == 401 and retry and error in (None, "chua_dang_nhap_app"):
                    async with self._lock:
                        if self._logins == seen:
                            await self.login()
                    return await self._request(method, path, retry=False, timeout=timeout, **kw)
                if r.status >= 400:
                    msg = (data.get("error") if isinstance(data, dict) else None) \
                        or "HTTP %s" % r.status
                    raise RaloError(str(msg), r.status)
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise RaloError("Không gọi được tới app: %s" % err) from err

    async def timeline_post_options(self) -> dict:
        return await self._request("GET", "/api/timeline/post_options")

    async def timeline_post(self, body: dict, image: bytes | None = None) -> dict:
        if image is None:
            return await self._request("POST", "/api/timeline/post", json=body, retry=False)
        import json
        form = aiohttp.FormData()
        for key, value in body.items():
            form.add_field(key, json.dumps(value) if not isinstance(value, str) else value)
        form.add_field("file", image, filename="timeline-image", content_type="application/octet-stream")
        # Multipart cannot be replayed after consumption; never retry a publishing request.
        return await self._request("POST", "/api/timeline/post", data=form, retry=False)

    # -- tai khoan tren may chu (khong gioi han boi `account`) ------------------
    async def accounts(self) -> dict:
        """GET /api/accounts: {accounts:[{uid, phonenum, login, label, default}], default}."""
        return await self._request("GET", "/api/accounts")

    # -- trang thai ---------------------------------------------------------
    async def status(self) -> dict:
        return await self._request("GET", "/api/status")

    async def calls(self) -> dict:
        return await self._request("GET", "/api/calls")

    async def contacts(self) -> dict:
        return await self._request("GET", "/api/contacts")

    async def mobile_id_map(self) -> dict:
        return await self._request("GET", "/api/mobile/id-map")

    async def ttl_expired_policy(self) -> dict:
        """Cách xử lý tin đã hết hạn tự xoá trên máy chủ (theo tài khoản): {"policy": "keep" | "delete"}."""
        return await self._request("GET", "/api/settings/zalo_ttl_expired")

    async def set_ttl_expired_policy(self, policy: str) -> dict:
        """keep = giữ lại trong kho Ralo (ẩn như app, xem lại được); delete = xoá hẳn tin hết hạn khỏi kho Ralo (không đảo ngược)."""
        return await self._request("POST", "/api/settings/zalo_ttl_expired", json={"policy": policy})

    # -- 96 service ---------------------------------------------------------
    async def svc(self, action: str, body: dict) -> Any:
        res = await self._request("POST", "/api/svc/" + action, json=body)
        return res.get("data", res) if isinstance(res, dict) else res

    # -- tin nhan -----------------------------------------------------------
    async def thread_send(self, ttype: str, thread_id: str, message: str,
                          fmt: str | None = None,
                          auto_emphasis: Any = None,
                          emoji: str | None = None,
                          auto_emoji: Any = None,
                          chat_emoji: str | None = None,
                          style: dict | None = None,
                          ai_markup: str | None = None,
                          mentions: list | None = None,
                          recall_after: Any = None, ttl: Any = None, extra: dict | None = None) -> Any:
        body: dict[str, Any] = {"type": ttype, "message": message, **(extra or {})}
        if recall_after not in (None, "", 0, "0"):
            body["recall_after"] = recall_after
        if ttl not in (None, "", 0, "0"):
            body["ttl"] = int(float(ttl))            # tự huỷ phía máy chủ (mili giây, như tích hợp cũ)
        if mentions:
            body["mentions"] = list(mentions)
        if fmt:
            body["format"] = str(fmt)
        if style:
            body["style"] = dict(style)
        if ai_markup:
            body["ai_markup"] = ai_markup
        for key, val in (("auto_emphasis", auto_emphasis), ("emoji", emoji),
                         ("auto_emoji", auto_emoji), ("zalo_emoji", chat_emoji)):
            if val not in (None, "", False):
                body[key] = val
        return await self._request(
            "POST", "/api/thread/%s/send" % thread_id, json=body)

    async def thread_sendlink(self, ttype: str, thread_id: str, link: str,
                              message: str = "", recall_after: Any = None, thumbnail: str = "", ttl: Any = None,
                              extra: dict | None = None) -> Any:
        body: dict[str, Any] = {"type": ttype, "link": link, "message": message, **(extra or {})}
        if recall_after not in (None, "", 0, "0"):
            body["recall_after"] = recall_after
        if thumbnail:
            body["thumbnail"] = str(thumbnail)
        if ttl not in (None, "", 0, "0"):
            body["ttl"] = int(float(ttl))
        return await self._request(
            "POST", "/api/thread/%s/sendlink" % thread_id, json=body)

    async def thread_sendcontact(self, ttype: str, thread_id: str, contact_id: str, name: str = "", avatar: str = "",
                                 phone: str = "", extra: dict | None = None) -> Any:
        body: dict[str, Any] = {"type": ttype, "contact_id": contact_id, "name": name, "avatar": avatar, **(extra or {})}
        if phone:
            body["phone"] = phone
        return await self._request("POST", "/api/thread/%s/sendcontact" % thread_id, json=body)

    async def _multipart(self, action: str, ttype: str, thread_id: str,
                         filename: str, data: bytes, mime: str,
                         kind: str | None, recall_after: Any = None, fields: dict | None = None,
                         extra_files: dict | None = None) -> Any:
        form = aiohttp.FormData()
        form.add_field("type", ttype)
        if recall_after not in (None, "", 0, "0"):
            form.add_field("recall_after", str(recall_after))
        if kind:
            form.add_field("kind", kind)
        for key, value in (fields or {}).items():           # trường phụ của app (ví dụ 4 trường gộp album: groupLayoutId…)
            form.add_field(key, str(value))
        form.add_field("file", data, filename=filename, content_type=mime)
        for name, (fn, blob, ctype) in (extra_files or {}).items():       # tệp phụ (ảnh bìa video: trường `thumb`)
            form.add_field(name, blob, filename=fn, content_type=ctype)
        return await self._request(
            "POST", "/api/thread/%s/%s" % (thread_id, action), data=form)

    async def thread_sendfile(self, ttype, thread_id, filename, data, mime,
                              kind="file", recall_after=None, fields=None, extra_files=None) -> Any:
        return await self._multipart("sendfile", ttype, thread_id, filename,
                                     data, mime, kind, recall_after, fields, extra_files)

    async def thread_sendvoice(self, ttype, thread_id, filename, data,
                               mime, recall_after=None, fields=None) -> Any:
        return await self._multipart("sendvoice", ttype, thread_id, filename,
                                     data, mime, None, recall_after, fields)

    # -- cuoc goi -----------------------------------------------------------
    async def call_request(self, thread_id: str, call_type: str,
                           peer_name: str = "", srtp: str | None = None,
                           extend_profile: str | None = None,
                           devices: dict | None = None) -> dict:
        body = {"callee_id": thread_id, "type": call_type,
                "peer_name": peer_name or thread_id}
        if srtp in ("sess", "off", "key"):      # bo trong = app tu chon (auto)
            body["srtp"] = srtp
        if extend_profile in ("native", "pc", "zca"):
            body["extend_profile"] = extend_profile
        body.update(devices or {})              # mic_url / mic_format / camera_url
        return await self._request("POST", "/api/call/request", json=body)

    async def call_answer(self, call_id: str | int | None = None,
                          devices: dict | None = None) -> dict:
        body = {"call_id": call_id if call_id is not None else ""}
        body.update(devices or {})
        return await self._request("POST", "/api/call/answer", json=body)

    async def call_reject(self, call_id: str | int | None = None) -> dict:
        return await self._request(
            "POST", "/api/call/reject",
            json={"call_id": call_id if call_id is not None else ""})

    async def call_say(self, call_id: str | int, filename: str, data: bytes) -> dict:
        """Phat mot doan am thanh (TTS) len cuoc goi dang noi qua duong mic cua app: POST /api/call/say."""
        form = aiohttp.FormData()
        form.add_field("call_id", str(call_id))
        form.add_field("file", data, filename=filename, content_type="application/octet-stream")
        return await self._request("POST", "/api/call/say", data=form, timeout=aiohttp.ClientTimeout(total=60))

    async def call_media_status(self, call_id: str | int) -> dict | None:
        """Trang thai media (kem audio_token) cua mot cuoc goi dang song."""
        data = await self.calls()
        for c in (data or {}).get("calls", []):
            if str(c.get("call_id")) == str(call_id):
                return c.get("media")
        return None

    async def devices_get(self, client: str | None = None) -> dict:
        """Cai dat thiet bi cua kieu dang nhap `client` (web | pc); bo trong = kieu DANG DUNG."""
        return (await self.devices_state(client)).get("devices", {})

    async def devices_state(self, client: str | None = None) -> dict:
        """Phan hoi day du: devices (bo cua `client`), client, active (kieu dang dung) va all (ca hai bo)."""
        return await self._request("GET", "/api/settings/devices" + ("?client=%s" % client if client else ""))

    async def devices_set(self, patch: dict) -> dict:
        """Dat thiet bi mac dinh cua app (mic_url, mic_format, camera_url, video, auto_*)."""
        return await self._request("POST", "/api/settings/devices", json=patch)

    async def ha_devices_set(self, catalog: dict) -> dict:
        """Danh sách thiết bị trong HA cho WebUI «Thêm thiết bị» ({mic|speaker|camera: [{id, name, url, format}]}); app chỉ cho giao diện thấy id + tên."""
        return await self._request("POST", "/api/settings/ha_devices", json=catalog)

    async def media_control(self, body: dict) -> dict:
        """Bat/tat mic hoac hinh cua cuoc goi: {call_id?, action, target, mic_url, camera_url...}."""
        return await self._request("POST", "/api/call/media", json=body)

    async def upgrade_video(self, body: dict) -> dict:
        """Chuyen cuoc goi THOAI dang dien ra sang VIDEO: {call_id?, camera_url?}."""
        return await self._request("POST", "/api/call/upgrade_video", json=body)

    async def call_end(self, call_id: str | int | None = None) -> dict:
        return await self._request(
            "POST", "/api/call/end",
            json={"call_id": call_id if call_id is not None else ""})

    async def voice_to_text(self, url: str, wait: float = 25) -> dict:
        """AI máy chủ chuyen TIN NHAN THOAI (URL tep tren may chu) thanh van ban.
        wait > 0: app cho toi ngan ay giay roi tra {done, text}."""
        return await self._request(
            "POST", "/api/voice2text", json={"url": url, "wait": wait})

    # -- webhook va dang nhap tai khoan --------------------------------------
    async def get_webhooks(self) -> dict:
        return await self._request("GET", "/api/webhooks")

    async def set_webhooks(self, cfg: dict) -> dict:
        return await self._request("POST", "/api/webhooks", json=cfg)

    # -- cài đặt của app (để cấu hình toàn bộ từ HA, sau này chạy được bản không WebUI) --------------
    async def app_status(self) -> dict:
        return await self._request("GET", "/api/app/status")

    async def retention_get(self) -> dict:
        return await self._request("GET", "/api/retention")

    async def retention_set(self, patch: dict) -> dict:
        return await self._request("POST", "/api/retention", json=patch)

    async def proxy_get(self) -> dict:
        return await self._request("GET", "/api/proxy")

    async def proxy_action(self, body: dict) -> dict:
        return await self._request("POST", "/api/proxy", json=body)

    async def security_get(self) -> dict:
        return await self._request("GET", "/api/security")

    async def security_action(self, body: dict) -> dict:
        return await self._request("POST", "/api/security", json=body)

    async def history_sync_status(self) -> dict:
        return await self._request("GET", "/api/history-sync/status")

    async def webhook_test(self, kind: str) -> dict:
        return await self._request("POST", "/api/webhooks/test", json={"kind": kind})

    async def change_app_password(self, old: str, new: str) -> dict:
        """Đổi mật khẩu đăng nhập app. Lỗi: sai_mat_khau_cu (403), managed_by_env (409: mật khẩu đặt bằng biến môi trường), qua_nhieu_lan_sai (429)…"""
        r = await self._request("POST", "/api/app/password", json={"old_password": old, "new_password": new})
        self._pw = new                       # phiên đang dùng tiếp với mật khẩu mới (đăng nhập lại khi gặp 401)
        return r

    async def qr_new(self, client: str | None = None) -> dict:
        """Bắt đầu đăng nhập bằng QR. client "web" | "pc" chọn kiểu đăng nhập; None = giữ kiểu hiện tại của app."""
        return await self._request("POST", "/api/qr/new", json={"client": client} if client else {})

    async def qr_status(self) -> dict:
        """Trạng thái đăng nhập QR: state, qr_image (data URL PNG), countdown, client, uid, error…"""
        return await self._request("GET", "/api/qr/status")

    async def account_logout(self) -> dict:
        """Đăng xuất tài khoản (xóa phiên đăng nhập, về màn hình QR); GIỮ phiên của app (user/mật khẩu)."""
        return await self._request("POST", "/api/zalo/logout", json={})
