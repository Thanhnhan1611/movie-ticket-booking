# CINEMA — Phần mềm đặt vé và quản lý rạp chiếu phim

Ứng dụng web responsive có thể cài như PWA trên điện thoại. Một backend và một cơ sở dữ liệu dùng chung cho khách hàng, nhân viên quầy, quản lý rạp và quản trị viên.

## 1. Công nghệ

- Python 3.11+ / Flask.
- SQLite cho bản đồ án chạy local, có transaction `BEGIN IMMEDIATE`, WAL, foreign keys và unique index chống bán trùng ghế.
- Jinja2 + HTML/CSS/JavaScript responsive; PWA manifest và service worker.
- Flask-WTF CSRF protection; mật khẩu dùng Werkzeug scrypt; phân quyền kiểm tra ở server.
- QR vé điện tử bằng thư viện `qrcode`.
- PayOS cho thanh toán chuyển khoản trực tuyến; chế độ `mock` để chạy thử toàn bộ luồng không phát sinh tiền thật.

## 2. Cài đặt trên Windows

Mở PowerShell tại thư mục source code:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python run.py
```

Mở trình duyệt tại `http://127.0.0.1:5000`.

Nếu PowerShell không cho kích hoạt virtual environment, có thể chạy trực tiếp:

```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe run.py
```

### Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
python run.py
```

CSDL được tạo tự động tại `instance/cinema.sqlite3` khi chạy lần đầu. Dữ liệu mẫu được seed một lần khi các bảng tương ứng chưa có dữ liệu. Xóa file SQLite trong `instance/` để tạo lại dữ liệu demo từ đầu (chỉ làm khi không cần giữ dữ liệu hiện tại).

## 3. Tài khoản demo

| Vai trò | Email | Mật khẩu |
|---|---|---|
| Quản trị viên | `admin@cinema.local` | `Admin123!` |
| Quản lý rạp | `manager@cinema.local` | `Manager123!` |
| Nhân viên quầy | `staff@cinema.local` | `Staff123!` |
| Khách hàng | `user@cinema.local` | `User123!` |

Các tài khoản này chỉ được tạo tự động khi `FLASK_ENV=development` (mặc định trong `.env.example`) hoặc khi đặt `SEED_DEMO_DATA=1`. Khi `FLASK_ENV=production` (hoặc giá trị khác `development`) hệ thống **không** tạo tài khoản/dữ liệu demo; hãy tạo quản trị viên đầu tiên bằng lệnh `flask --app wsgi create-admin` (xem mục 8). Không dùng dữ liệu demo hoặc khóa mẫu cho người dùng thật.

## 4. Cấu hình thanh toán

### Chạy local an toàn

Mặc định `.env.example` có:

```env
PAYMENT_PROVIDER=mock
```

Chế độ này mô phỏng thao tác thanh toán thành công và giúp kiểm thử end-to-end: giữ ghế → tạo đơn → thanh toán mô phỏng → phát hành vé → QR → soát vé. Không có tiền thật được chuyển và không thay thế việc kiểm thử với nhà cung cấp thanh toán.

### Kết nối PayOS thật

1. Tạo và xác thực tài khoản PayOS, tạo kênh thanh toán.
2. Lấy `Client ID`, `API Key`, `Checksum Key` từ kênh thanh toán.
3. Đưa ba khóa vào `.env`, đặt `PAYMENT_PROVIDER=payos`.
4. Đặt `PUBLIC_BASE_URL` thành URL HTTPS công khai của website, ví dụ domain đã deploy. URL `localhost` không nhận được webhook từ PayOS.
5. Cấu hình webhook URL của kênh thanh toán thành `https://<domain-cua-ban>/webhooks/payos` trong bảng điều khiển PayOS.
6. Kiểm tra return URL và webhook; chỉ webhook có chữ ký hợp lệ mới cập nhật thanh toán thành công và phát hành vé.

Ví dụ cấu hình:

```env
PAYMENT_PROVIDER=payos
PUBLIC_BASE_URL=https://your-domain.example
PAYOS_API_URL=https://api-merchant.payos.vn
PAYOS_CLIENT_ID=YOUR_CLIENT_ID
PAYOS_API_KEY=YOUR_API_KEY
PAYOS_CHECKSUM_KEY=YOUR_CHECKSUM_KEY
COOKIE_SECURE=1
SECRET_KEY=REPLACE_WITH_A_LONG_RANDOM_SECRET
```

**Lưu ý quan trọng:** PayOS hiện không có môi trường sandbox/staging riêng; kiểm thử tích hợp PayOS chạy trên API production và có thể phát sinh giao dịch tiền thật. Vì vậy hãy kiểm thử luồng nghiệp vụ bằng `mock` trước; khi xác nhận PayOS, bắt đầu với khoản nhỏ và chỉ thực hiện khi bạn hiểu rõ đây là giao dịch thật. Xem [tài liệu môi trường test PayOS](https://payos.vn/docs/moi-truong-test/) và [tài liệu API PayOS](https://payos.vn/docs/api/).

PayOS trong phiên bản này dùng thanh toán chuyển khoản ngân hàng/QR. Thanh toán tiền mặt được hỗ trợ tại quầy. Chưa tích hợp trực tiếp cổng thẻ ngân hàng hoặc ví điện tử khác. Chức năng hoàn tiền: hệ thống tạo yêu cầu và tính số tiền hoàn; quản lý thực hiện hoàn tiền tại nhà cung cấp/ngân hàng rồi nhập mã tham chiếu để ghi nhận kết quả, chưa tự động gọi API payout.

## 5. Quy tắc nghiệp vụ đang triển khai

- Một ghế chỉ được giữ/bán một lần trong một suất chiếu; kiểm tra ở backend và CSDL.
- Thời gian giữ ghế mặc định 10 phút; hết hạn tự giải phóng khi hệ thống xử lý yêu cầu tiếp theo.
- Mỗi đơn tối đa 8 ghế.
- Cùng một phòng không được xếp suất chiếu chồng nhau; giữ tối thiểu 15 phút vệ sinh giữa hai suất.
- Chặn độ tuổi theo nhãn P/K/T13/T16/T18; nhãn K yêu cầu người giám hộ với khán giả dưới 13 tuổi.
- Giá vé tính theo loại ghế, định dạng phòng, buổi tối và cuối tuần/ngày lễ.
- Chỉ phát hành QR sau khi xác nhận thanh toán.
- Khách hàng chỉ xem đơn của mình; quyền admin/manager/staff được xác minh ở server.
- Hủy đơn đang chờ sẽ giải phóng ghế. Hủy vé đã thanh toán chỉ được yêu cầu trước giờ chiếu tối thiểu 2 giờ; yêu cầu hoàn cần quản lý xác nhận. Nhân viên có thể đổi đơn còn toàn bộ vé hợp lệ sang suất khác hoặc yêu cầu hủy đơn trước mốc này; hệ thống giữ ghế mới, tính khoản chênh lệch, yêu cầu nhân viên xác nhận đã thu/hoàn tại quầy và chỉ vô hiệu vé cũ sau khi phát hành vé mới thành công. Quy trình đổi vé trong bản này yêu cầu số lượng ghế giữ nguyên.

Hệ số giá, tỷ lệ hoàn mặc định 80%, ngưỡng điểm thành viên và các giá trị minh họa có thể chỉnh trong trang Quản trị. Đây là tham số mặc định để demo, không phải biểu giá thương mại chính thức của một rạp cụ thể.

### Bảo mật tài khoản

- Đăng nhập sai quá `LOGIN_MAX_ATTEMPTS` lần (mặc định 5) trong `LOGIN_WINDOW_MINUTES` phút (mặc định 15) theo cặp email + IP sẽ bị từ chối (HTTP 429), kể cả khi sau đó nhập đúng mật khẩu. Có thêm ngưỡng chung `LOGIN_IP_MAX_ATTEMPTS` cho một IP để chặn việc thử nhiều email. Email không tồn tại cũng bị đếm và có thời gian xử lý tương đương email có thật.
- Khi chạy sau reverse proxy (Nginx, Cloudflare...) hãy đặt `TRUSTED_PROXY_COUNT` đúng số proxy để lấy IP thật của khách; để `0` nếu chạy trực tiếp (không tin header `X-Forwarded-For`).
- Quên mật khẩu: tối đa 3 yêu cầu/15 phút/tài khoản, liên kết đặt lại luôn dựng từ `PUBLIC_BASE_URL` (không dùng header `Host` của client), token chỉ lưu dạng băm, dùng một lần, hết hạn sau 30 phút.
- Mật khẩu 8–128 ký tự; số điện thoại (nếu nhập) được chuẩn hóa và phải gồm 8–15 chữ số.

## 6. Phân hệ

- Khách hàng: đăng ký/đăng nhập, hồ sơ, tìm phim, xem lịch chiếu, chọn ghế, giữ ghế, thanh toán, vé QR, lịch sử và yêu cầu hủy.
- Nhân viên: bán vé tiền mặt tại quầy, tra cứu/soát QR, xác nhận vé đã sử dụng và đổi vé tại quầy.
- Quản lý: CRUD phim, phòng, sơ đồ ghế, suất chiếu, coupon, ngày lễ, cấu hình quy tắc, hoàn tiền và báo cáo.
- Admin: toàn bộ quyền quản lý và phân quyền/kích hoạt tài khoản.

## 7. Kiểm thử

Cài dependencies như trên, sau đó chạy:

```bash
python -m pytest -q
```

Có ma trận 82 test case tại `tests/test_cases.csv`; kiểm thử tự động tại `tests/` (`test_app.py` cho nghiệp vụ chính, `test_hardening.py` cho các lỗi đã sửa, giới hạn đăng nhập, cấu hình production và lệnh `create-admin`). Một số kiểm thử phụ thuộc thời gian và cấu hình cục bộ; kết quả chạy tại máy của bạn là bằng chứng nghiệm thu cuối cùng.

### Ghi chú kiểm chứng bản source

Bản này đã được chạy `python -m pytest` với Python 3.12 trên Linux, cài đúng các gói trong `requirements.txt`: **113 test pass**. Các lỗi đã sửa so với bản trước (đường dẫn `templates/`–`static/`, lỗi 500 khi đặt vé với khách không có số điện thoại, link đặt lại mật khẩu dựng từ header `Host`) đều có test hồi quy. Xem `CHANGELOG.md`.

Chưa được kiểm chứng ở đây: chạy trên Windows, thanh toán PayOS thật, giao diện trên trình duyệt/điện thoại, và tải đồng thời lớn. Kết quả chạy tại máy của bạn vẫn là bằng chứng nghiệm thu cuối cùng.

## 8. Triển khai

Phục vụ local bằng `python run.py`. Khi deploy, dùng WSGI server (ví dụ Waitress) đặt sau reverse proxy HTTPS:

```bash
waitress-serve --listen=127.0.0.1:8000 wsgi:app
```

Checklist trước khi cho người dùng thật truy cập:

1. Trong `.env` đặt `FLASK_ENV=production`. Ứng dụng sẽ từ chối khởi động nếu `SECRET_KEY` là khóa mẫu hoặc ngắn hơn 32 ký tự (tạo khóa: `python -c "import secrets; print(secrets.token_hex(32))"`) và sẽ không tạo tài khoản/dữ liệu demo.
2. Bật `COOKIE_SECURE=1`, đặt `PUBLIC_BASE_URL` là URL HTTPS công khai, đặt `TRUSTED_PROXY_COUNT` theo số reverse proxy.
3. Đặt `PAYMENT_PROVIDER=payos` cùng ba khóa PayOS (ở môi trường production, thiếu khóa hoặc URL không phải HTTPS sẽ làm ứng dụng không khởi động). `mock` chỉ dành cho thử nghiệm.
4. Tạo quản trị viên đầu tiên: `flask --app wsgi create-admin` (hỏi email, họ tên, mật khẩu tối thiểu 12 ký tự). Sau đó tạo phim, phòng, suất chiếu trong trang Quản trị (không có dữ liệu mẫu ở production).
5. Cấu hình SMTP nếu muốn gửi email đặt lại mật khẩu; không có SMTP thì liên kết chỉ được in ra terminal ở môi trường development.
6. Bảo vệ file `.env`, sao lưu SQLite định kỳ (`instance/cinema.sqlite3`, kèm các file `-wal`/`-shm` nếu sao chép khi ứng dụng đang chạy; ưu tiên dùng `sqlite3 ... ".backup"`), và không commit dữ liệu database.

SQLite phù hợp cho bản đồ án/demo trên một instance; khi triển khai đa instance hoặc tải đồng thời lớn, cần chuyển Data Access Layer sang PostgreSQL/SQL Server và kiểm thử lại transaction/concurrency.

## 9. Cấu trúc chính

```text
cinema/
  routes/        # HTTP routes theo phân hệ
  services/      # quy tắc đặt vé và thanh toán
  schema.sql     # lược đồ CSDL
  db.py          # kết nối, seed dữ liệu mẫu
  security.py    # authentication/authorization helpers và audit
  utils.py       # thời gian, định dạng, quy tắc tiện ích
  cli.py         # lệnh flask create-admin
templates/       # giao diện Jinja2
static/          # CSS, PWA manifest, service worker, icon PNG/SVG
tests/           # automated tests và test case matrix
run.py           # chạy local
wsgi.py           # WSGI entrypoint
.env.example     # cấu hình mẫu, không chứa secret thật
```

## 10. Giới hạn được ghi nhận

- Ứng dụng là responsive web/PWA, cài được trên màn hình chính điện thoại; không phải hai ứng dụng native Android APK và iOS App Store.
- Bản local mặc định dùng SQLite và dữ liệu demo.
- PayOS chỉ hoạt động sau khi chủ dự án tự cấu hình thông tin kênh thanh toán và webhook công khai; chưa thể kiểm chứng giao dịch tiền thật chỉ bằng source code.
- Hoàn tiền là quy trình có người quản lý xác nhận mã tham chiếu, không phải chuyển tiền tự động.
- Giới hạn đăng nhập lưu trong SQLite của một instance; khi chạy nhiều instance hoặc cần bảo vệ mạnh hơn nên dùng thêm rate limit ở reverse proxy/WAF. Phiên đăng nhập là cookie ký phía client nên đổi mật khẩu chưa tự đăng xuất các thiết bị khác.
- Mã nguồn phù hợp làm đồ án học phần và demo; trước khi vận hành thương mại cần review bảo mật độc lập, quy trình backup, logging/monitoring, xử lý riêng tư dữ liệu và kiểm thử tải.
