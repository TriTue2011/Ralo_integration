# 🏠 Ralo — tích hợp Home Assistant

> **⚠️ MIỄN TRỪ TRÁCH NHIỆM — ĐỌC TRƯỚC KHI DÙNG**
>
> Kho này **chỉ phục vụ mục đích học tập và nghiên cứu cá nhân, phi thương mại**. Đây là dự án **không chính thức, không
> liên kết, không được nhà cung cấp dịch vụ gốc tài trợ hay xác nhận** dưới bất kỳ hình thức nào.
>
> Khi tải, dựng hoặc sử dụng mã nguồn trong kho này, **người dùng tự chịu trách nhiệm** tuân thủ **Điều khoản dịch vụ của
> nền tảng gốc** và **pháp luật hiện hành tại nơi cư trú**. Điều khoản dịch vụ của nền tảng gốc, mục *Hành vi vi phạm*, cấm người
> dùng (không giới hạn): sao chép/sửa đổi/tạo bản phái sinh của Dịch Vụ khi chưa được đồng ý; thiết kế lại, biên dịch,
> tháo gỡ, đảo ngược thiết kế Dịch Vụ; can thiệp, thay đổi, làm gián đoạn cơ chế hoạt động nguyên bản của Dịch Vụ. **Việc
> dùng kho này để làm những việc Điều khoản dịch vụ của nền tảng gốc cấm là lựa chọn và rủi ro của riêng người dùng** — tác giả
> không khuyến khích, không chịu trách nhiệm cho hậu quả đó.
>
> Tác giả **không chịu trách nhiệm** với bất kỳ thiệt hại, tranh chấp, hay hậu quả pháp lý nào phát sinh từ việc bên thứ ba
> tải về, sửa đổi, triển khai hoặc dùng mã nguồn này sai mục đích, kể cả khi dùng để vi phạm Điều khoản dịch vụ của nền tảng gốc
> hoặc pháp luật. Kho này được cung cấp **"nguyên trạng" (as-is)**, không bảo đảm dưới bất kỳ hình thức nào.

Gọi **thoại và video** từ Home Assistant: điện thoại đổ chuông, nghe máy xong tiếng bên kia ra **loa trong nhà**
(R1, loa camera, `media_player`), mic loa/camera gửi sang điện thoại, video phát hình từ **camera nhà**. Nhắn tin, gửi ảnh/tệp/ghi âm,
quy tắc trả lời tự động, blueprint.

> ⚠️ App không chính thức, đăng nhập bằng mã QR. **Dùng tài khoản phụ.**

Kho này chỉ chứa **phần tích hợp Home Assistant** (`custom_components/ralo`), cài được bằng HACS. Tích hợp cần **máy chủ Ralo**
(app đăng nhập QR + gọi thoại/video) chạy cạnh Home Assistant. Mã máy chủ để riêng; bạn cài máy chủ bằng add-on hoặc Docker như bên dưới.

## 1. Cài máy chủ Ralo (làm trước)

| Cách | Dùng khi | Hướng dẫn |
|---|---|---|
| **Add-on Home Assistant** | Home Assistant OS / Supervised | Thêm kho add-on `https://github.com/TriTue2011/has-addons`, cài **Raling**: [hướng dẫn](https://github.com/TriTue2011/has-addons/blob/main/raling/DOCS.md) |
| **Docker / Portainer** | Docker, Container, Core | Image khởi động công khai `ghcr.io/tritue2011/zalo-calling-loader:latest` (có giao diện) hoặc `:noui` |

Máy chủ tải mã khi khởi động bằng **token GitHub chỉ đọc** (do chủ kho cấp: quyền *Contents: Read-only* trên kho mã máy chủ). Lần đầu cần token;
hết hạn token thì máy chủ vẫn chạy bản đã tải kèm cảnh báo. Cổng mặc định **8080**, dữ liệu ở `/data`.

## 2. Thêm tích hợp (HACS)

[![Mở trong HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=TriTue2011&repository=ralo&category=integration)

1. **HACS → ⋮ → Custom repositories** → dán `https://github.com/TriTue2011/Ralo_integration`, **Type = Integration** → **Add**.
2. Tìm **Ralo** trong HACS → **Download** → **khởi động lại Home Assistant**.
3. Không dùng HACS: tải `ralo.zip` ở [Releases](https://github.com/TriTue2011/Ralo_integration/releases/latest), giải nén vào `custom_components/ralo` của HA, khởi động lại.
4. Cập nhật: HACS báo khi có bản mới. Cần Home Assistant ≥ 2024.11.

## 3. Kết nối với máy chủ, đăng nhập tài khoản

[![Thêm tích hợp](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=ralo)

**Cài đặt → Thiết bị & Dịch vụ → Thêm tích hợp → Ralo**, điền:

| Ô | Giá trị |
|---|---|
| Địa chỉ app | `http://<IP máy chạy app>:8080`. Cùng mạng Docker thì dùng tên container: `http://zalo-calling:8080` |
| Tên đăng nhập / Mật khẩu | Cặp đặt ở biến môi trường của máy chủ, hoặc cặp máy chủ **tự sinh** (xem nhật ký container, tìm `TU SINH`) |

Báo «không gọi được tới app» → kiểm tra địa chỉ, cổng 8080 và container đang chạy; «sai tên đăng nhập hoặc mật khẩu» → xem lại cặp ở trên.
Tích hợp tự lo webhook sang Home Assistant. Sau khi kết nối có sẵn: cảm biến **Trạng thái đăng nhập**, ảnh **Mã QR đăng nhập**, nút đăng nhập/đăng xuất, cảm biến **Cuộc gọi** và **Sức khoẻ tài khoản**.

**Đăng nhập tài khoản (quét QR):** mở `http://<IP>:8080` → chọn **Qua PC** (gọi thoại/video) hoặc **Qua Web** (chỉ nhắn tin) → quét QR bằng app điện thoại.
Hoặc từ Home Assistant: dịch vụ `ralo.login_qr` (`type: pc` / `web`) rồi mở ảnh **Mã QR đăng nhập** và quét. Đăng xuất: `ralo.logout`.

**Chọn người nhận:** Cấu hình của tích hợp → «Người và nhóm nhận»: chọn từ danh bạ, mỗi người thành thực thể `notify.ralo_<tên>`.

## 4. Dịch vụ và blueprint

Mọi dịch vụ `ralo.*` (gọi, nhắn tin, ảnh/tệp, quy tắc, AI, cài đặt app…) hiện đủ mô tả và ô nhập ở **Công cụ nhà phát triển → Hành động**.
Blueprint mẫu ở kho [Blueprint](https://github.com/TriTue2011/Blueprint) của cùng tác giả.

### Lưu ý tự xoá (Ralo) — `ralo_tu_xoa_sau` + `ralo_che_do`

| Chế độ | Nhóm | Chat riêng |
|---|---|---|
| `hai_phia` | Xoá cho mọi người. **Tin của chính tài khoản gửi: thành viên thường cũng xoá được** (không cần trưởng/phó nhóm). Tin của người khác mới cần quyền trưởng/phó nhóm. Máy chủ từ chối thì giữ nguyên tin. | Không có xoá hai phía — job báo lỗi; dùng `thu_hoi`. |
| `auto` | Thử xoá cho mọi người, không được thì chỉ phía tôi. | Chỉ phía tôi. |
| `thu_hoi` | Thu hồi tin của mình (người khác thấy «tin đã thu hồi»), trong hạn máy chủ cho phép. | Như nhóm — đây là cách duy nhất để tin biến mất ở cả hai bên. |
| `phia_toi` | Chỉ xoá phía tôi + khỏi kho Ralo. | Như nhóm. |

Đã thử thật 15/12: tài khoản chỉ là thành viên (không phải trưởng/phó nhóm) gửi tin cảnh báo camera vào nhóm với `ralo_che_do: hai_phia` → tin bị xoá cho mọi người đúng giờ. Cần máy chủ Ralo phát hành từ 15/12/2026 trở đi (bản cũ hơn báo lỗi -219 «Invalid data»).

**Hạn 30 phút:** máy chủ chỉ cho «xoá cho mọi người» trong khoảng **30 phút** kể từ lúc gửi (đã thử `ralo_tu_xoa: 1800` vẫn xoá được). Đặt lâu hơn thì tới giờ máy chủ từ chối và tin được giữ nguyên (`hai_phia`) hoặc chỉ xoá phía tôi (`auto`). Muốn tin tự mất sau hàng giờ/ngày, dùng tự xoá của chính nhóm (cài đặt nhóm → Tin nhắn tự xoá).

**Người khác vẫn thấy dòng «<tên> đã xoá tin nhắn này»:** đó là cách máy chủ hiển thị việc xoá cho mọi người (app gốc cũng vậy), Ralo không tắt được.

`ralo_bao_gio_xoa: true` ghi thêm «🕒 Tự xoá lúc HH:MM» cho người nhận thấy (tin chữ: nối vào cuối; ảnh/video/tệp: gửi thêm một tin báo, tin báo cũng tự xoá cùng lúc).

## Báo lỗi

[Issues](https://github.com/TriTue2011/Ralo_integration/issues). Khi báo lỗi kèm phiên bản tích hợp, phiên bản máy chủ và đoạn nhật ký (che mật khẩu/token).

## Giấy phép

Phần tích hợp Home Assistant trong kho này (`custom_components/ralo`) phát hành theo **GNU AGPL-3.0** (xem [LICENSE](LICENSE)). Bản quyền © 2026 TriTue2011.
Ai sửa và phân phối, hoặc cho người khác dùng qua mạng, phải công khai mã đã sửa theo cùng giấy phép.
**Máy chủ Ralo** (app đăng nhập QR, gọi thoại/video) là phần mềm riêng, không thuộc giấy phép này.
