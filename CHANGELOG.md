# Changelog

## 1.2.0 — làm lại toàn bộ giao diện

- **Hệ thống giao diện mới** (`static/style.css` viết lại, có chú thích, không còn nén một dòng): nền nhung đỏ thẫm, vàng đồng marquee, "giấy vé" màu ngà cho vé, biên nhận và đơn hàng.
- **Phông chữ**: Be Vietnam Pro (nội dung, thiết kế riêng cho tiếng Việt) và Fraunces (tiêu đề). Cỡ chữ cơ bản tăng từ 14px lên 17px; không còn chữ dưới 14px.
- **Trang chủ**: hero có poster phim thật xếp quạt, dải đèn marquee, thẻ phim lớn, thanh tìm kiếm dạng viên thuốc, mục "Đặt vé chỉ với bốn bước".
- **Chi tiết phim**: nền mờ theo poster, suất chiếu dạng cuống vé (giờ lớn, ngày, phòng, định dạng).
- **Chọn ghế**: ghế lớn hơn có phân biệt thường/VIP/đã có người, màn hình cong phát sáng, thanh tổng kết cố định phía dưới hiện danh sách ghế đã chọn, thanh tiến trình 4 bước, điều khiển được bằng bàn phím.
- **Vé điện tử / biên nhận / thanh toán**: thiết kế dạng vé giấy có đường xé và QR lớn; in được.
- **Lịch sử đặt vé** chuyển từ bảng sang thẻ; **tài khoản** có thẻ thành viên; đăng nhập có nút điền nhanh tài khoản demo.
- **Quản trị / quầy vé**: thanh điều hướng nhanh giữa các khối, thẻ thống kê, bảng và biểu mẫu cỡ chữ lớn, dễ đọc.
- **Responsive**: menu thu gọn trên điện thoại, sơ đồ ghế cuộn ngang khi phòng lớn.
- Tôn trọng `prefers-reduced-motion`, có viền focus rõ ràng.
- Sửa lỗi: trang chi tiết phim không hiển thị định dạng phòng (2D/3D/IMAX) do câu truy vấn thiếu cột `format`.
- Nâng `cinema-static-v3` cho service worker để trình duyệt tải CSS mới.

## 1.1.0 — bản hoàn thiện

### Lỗi nghiêm trọng đã sửa
- **Mọi trang trả lỗi 500 `TemplateNotFound`**: Flask tìm `templates/` và `static/` trong `cinema/` trong khi chúng nằm ở thư mục gốc. Đã chỉ rõ `template_folder="../templates"`, `static_folder="../static"`.
- **Khách đăng ký không nhập số điện thoại bị lỗi 500 khi đặt vé** (`None[:20]` trong `services/booking.py`).
- **Host-header injection ở email đặt lại mật khẩu**: liên kết trước đây dựng từ header `Host` của request, nay dựng từ `PUBLIC_BASE_URL`.

### Bảo mật
- Giới hạn đăng nhập sai theo cặp email + IP và theo IP (HTTP 429); bảng mới `login_attempts` tự tạo khi khởi động, DB cũ vẫn dùng được.
- Giới hạn 3 yêu cầu quên mật khẩu / 15 phút / tài khoản.
- Làm đồng đều thời gian xử lý khi email không tồn tại (giảm lộ tài khoản qua độ trễ).
- Production/staging từ chối `SECRET_KEY` mẫu hoặc ngắn hơn 32 ký tự, `PAYMENT_PROVIDER` lạ, và PayOS thiếu khóa hoặc `PUBLIC_BASE_URL` không phải HTTPS.
- Không còn tự tạo tài khoản `admin@cinema.local` / dữ liệu demo ngoài môi trường development (`SEED_DEMO_DATA`); thêm lệnh `flask --app wsgi create-admin`.
- Trang đăng nhập chỉ hiển thị tài khoản demo ở môi trường local có seed dữ liệu demo (trước đây luôn hiển thị).
- Hỗ trợ `TRUSTED_PROXY_COUNT` để lấy đúng IP khách khi chạy sau reverse proxy.
- Đăng ký: chuẩn hóa/kiểm tra số điện thoại, giới hạn mật khẩu 8–128 ký tự, chỉ bắt `sqlite3.IntegrityError` thay vì nuốt mọi lỗi.

### Kiểm thử
- Thêm `tests/test_hardening.py` (33 test) và 20 dòng mới trong `tests/test_cases.csv` (tổng 82 test case, 113 test tự động).
