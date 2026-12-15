from __future__ import annotations

import secrets
import string
from datetime import datetime, timedelta

from cinema.db import get_db
from cinema.security import audit
from cinema.utils import age_on, now, now_iso


class BookingError(ValueError):
    pass


def setting(conn, key: str, default: str) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def setting_int(conn, key: str, default: int) -> int:
    try:
        return int(setting(conn, key, str(default)))
    except (TypeError, ValueError):
        return default


def setting_float(conn, key: str, default: float) -> float:
    try:
        return float(setting(conn, key, str(default)))
    except (TypeError, ValueError):
        return default


def expire_holds(conn=None):
    """Expire pending bookings atomically and return seats/coupon quota to the pool."""
    conn = conn or get_db()
    now_value = now_iso()
    rows = conn.execute(
        "SELECT id,coupon_code FROM bookings WHERE status='pending' AND hold_until < ?",
        (now_value,),
    ).fetchall()
    for row in rows:
        conn.execute("UPDATE bookings SET status='expired' WHERE id=? AND status='pending'", (row["id"],))
        conn.execute("DELETE FROM seat_holds WHERE booking_id=?", (row["id"],))
        conn.execute("UPDATE payments SET status='cancelled',updated_at=? WHERE booking_id=? AND status='pending'", (now_value, row["id"]))
        if row["coupon_code"]:
            conn.execute("UPDATE coupons SET uses=MAX(0,uses-1) WHERE code=? COLLATE NOCASE", (row["coupon_code"],))
    return len(rows)


def _coupon_discount(conn, code, subtotal):
    if not code:
        return 0, None
    coupon = conn.execute(
        "SELECT * FROM coupons WHERE code=? COLLATE NOCASE AND is_active=1", (code.strip(),)
    ).fetchone()
    if not coupon:
        raise BookingError("Mã ưu đãi không tồn tại hoặc đã bị tắt.")
    today = now().date().isoformat()
    if coupon["starts_at"] and coupon["starts_at"] > today:
        raise BookingError("Mã ưu đãi chưa đến thời gian sử dụng.")
    if coupon["ends_at"] and coupon["ends_at"] < today:
        raise BookingError("Mã ưu đãi đã hết hạn.")
    if coupon["max_uses"] is not None and coupon["uses"] >= coupon["max_uses"]:
        raise BookingError("Mã ưu đãi đã hết lượt sử dụng.")
    discount = round(subtotal * coupon["discount_value"] / 100) if coupon["discount_type"] == "percent" else coupon["discount_value"]
    return min(subtotal, discount), coupon["code"]


def calculate_seat_price(conn, show, room, seat, at=None):
    at = at or datetime.fromisoformat(show["starts_at"])
    format_key = {"2D": "format_2d_multiplier", "3D": "format_3d_multiplier", "IMAX": "format_imax_multiplier"}.get(room["format"], "format_2d_multiplier")
    format_factor = setting_float(conn, format_key, 1.0)
    evening_factor = setting_float(conn, "evening_multiplier", 1.0) if at.hour >= 17 else 1.0
    holiday = conn.execute("SELECT 1 FROM holidays WHERE day=?", (at.date().isoformat(),)).fetchone()
    weekend_factor = setting_float(conn, "weekend_multiplier", 1.0) if at.weekday() >= 5 or holiday else 1.0
    return max(0, round(show["base_price"] * seat["price_multiplier"] * format_factor * evening_factor * weekend_factor))


def _age_is_allowed(age_rating, birth_date, show_starts, guardian_name=""):
    age = age_on(birth_date, show_starts)
    if age_rating == "P":
        return True
    if age is None:
        raise BookingError("Vui lòng cập nhật ngày sinh trong hồ sơ trước khi đặt phim có giới hạn độ tuổi.")
    if age_rating == "K":
        if age < 13 and not guardian_name.strip():
            raise BookingError("Khán giả dưới 13 tuổi xem phim nhãn K cần có cha/mẹ hoặc người giám hộ đi cùng.")
        return True
    minimum = {"T13": 13, "T16": 16, "T18": 18}.get(age_rating)
    if minimum and age < minimum:
        raise BookingError(f"Phim {age_rating} yêu cầu khán giả từ {minimum} tuổi trở lên.")
    return True


def _get_show_room(conn, showtime_id):
    row = conn.execute(
        """SELECT s.*,m.duration,m.title,m.age_rating,r.id AS room_id,r.name AS room_name,
                  r.format,r.rows_count,r.cols_count
           FROM showtimes s JOIN movies m ON m.id=s.movie_id JOIN rooms r ON r.id=s.room_id
           WHERE s.id=? AND s.status='open' AND r.is_active=1""",
        (showtime_id,),
    ).fetchone()
    return row


def create_booking(
    showtime_id,
    seat_labels,
    *,
    user_id=None,
    created_by=None,
    buyer_name="",
    buyer_email="",
    buyer_phone="",
    buyer_birth_date="",
    guardian_name="",
    sales_channel="online",
    coupon_code=None,
):
    conn = get_db()
    selected = sorted({str(label).strip().upper() for label in seat_labels if str(label).strip()})
    if not selected:
        raise BookingError("Bạn cần chọn ít nhất một ghế.")
    max_seats = setting_int(conn, "max_seats_per_booking", 8)
    if len(selected) > max_seats:
        raise BookingError(f"Mỗi lần đặt tối đa {max_seats} ghế.")
    if sales_channel not in ("online", "counter"):
        raise BookingError("Kênh bán vé không hợp lệ.")

    current = now()
    hold_minutes = setting_int(conn, "hold_minutes", 10)
    hold_until = (current + timedelta(minutes=hold_minutes)).isoformat(timespec="seconds")
    booking_code = "CIN" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(9))

    try:
        conn.execute("BEGIN IMMEDIATE")
        expire_holds(conn)
        show = _get_show_room(conn, showtime_id)
        if not show or datetime.fromisoformat(show["starts_at"]) <= current:
            raise BookingError("Suất chiếu không tồn tại, đã đóng hoặc đã bắt đầu.")

        user = conn.execute("SELECT name,email,phone,date_of_birth FROM users WHERE id=? AND is_active=1", (user_id,)).fetchone() if user_id else None
        if user_id and not user:
            raise BookingError("Tài khoản không còn hoạt động.")
        if not buyer_name:
            buyer_name = user["name"] if user else "Khách mua tại quầy"
        buyer_email = buyer_email or (user["email"] if user else "")
        buyer_phone = buyer_phone or ((user["phone"] or "") if user else "")
        buyer_birth_date = buyer_birth_date or (user["date_of_birth"] if user else "")
        _age_is_allowed(show["age_rating"], buyer_birth_date, datetime.fromisoformat(show["starts_at"]), guardian_name or "")

        placeholders = ",".join("?" for _ in selected)
        seats = conn.execute(
            f"SELECT * FROM seats WHERE room_id=? AND is_active=1 AND label IN ({placeholders}) ORDER BY label",
            [show["room_id"], *selected],
        ).fetchall()
        if len(seats) != len(selected):
            raise BookingError("Có ghế không hợp lệ hoặc không thuộc phòng chiếu.")
        held = conn.execute(
            f"SELECT seat_label FROM seat_holds WHERE showtime_id=? AND expires_at>=? AND seat_label IN ({placeholders})",
            [showtime_id, now_iso(), *selected],
        ).fetchall()
        sold = conn.execute(
            f"SELECT seat_label FROM tickets WHERE showtime_id=? AND status IN ('valid','used','refund_pending') AND seat_label IN ({placeholders})",
            [showtime_id, *selected],
        ).fetchall()
        if held or sold:
            busy = sorted({r["seat_label"] for r in [*held, *sold]})
            raise BookingError("Ghế vừa được người khác giữ hoặc mua: " + ", ".join(busy) + ". Vui lòng tải lại sơ đồ ghế.")

        room = conn.execute("SELECT format FROM rooms WHERE id=?", (show["room_id"],)).fetchone()
        prices = [(seat["label"], calculate_seat_price(conn, show, room, seat)) for seat in seats]
        subtotal = sum(price for _, price in prices)
        discount, coupon = _coupon_discount(conn, coupon_code, subtotal)
        if subtotal - discount < 1000:
            raise BookingError("Tổng tiền sau ưu đãi phải tối thiểu 1.000 đồng để tạo giao dịch.")

        cur = conn.execute(
            """INSERT INTO bookings(user_id,created_by,showtime_id,code,buyer_name,buyer_email,buyer_phone,
               buyer_birth_date,guardian_name,sales_channel,subtotal,discount,total,coupon_code,status,created_at,hold_until)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)""",
            (user_id, created_by, showtime_id, booking_code, buyer_name[:120], buyer_email[:160], buyer_phone[:20],
             buyer_birth_date or None, guardian_name[:120], sales_channel, subtotal, discount, subtotal - discount,
             coupon, now_iso(), hold_until),
        )
        booking_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO booking_seats(booking_id,seat_label,unit_price) VALUES(?,?,?)",
            [(booking_id, label, price) for label, price in prices],
        )
        conn.executemany(
            "INSERT INTO seat_holds(showtime_id,seat_label,booking_id,expires_at) VALUES(?,?,?,?)",
            [(showtime_id, label, booking_id, hold_until) for label, _ in prices],
        )
        if coupon:
            conn.execute("UPDATE coupons SET uses=uses+1 WHERE code=? COLLATE NOCASE", (coupon,))
        conn.commit()
        audit("booking_created", "booking", booking_id, booking_code)
        return booking_id
    except BookingError:
        if conn.in_transaction:
            conn.rollback()
        raise
    except Exception as exc:
        if conn.in_transaction:
            conn.rollback()
        if "UNIQUE constraint failed: seat_holds" in str(exc) or "idx_ticket_active_seat" in str(exc):
            raise BookingError("Ghế vừa được một khách hàng khác giữ hoặc mua. Vui lòng chọn lại.") from exc
        raise


def release_booking_holds(conn, booking_id):
    conn.execute("DELETE FROM seat_holds WHERE booking_id=?", (booking_id,))


def complete_booking_payment(conn, booking_id, payment_id=None, provider_reference=None):
    booking = conn.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
    if not booking:
        raise BookingError("Không tìm thấy đơn đặt vé.")
    if booking["status"] in ("paid", "used"):
        if payment_id:
            conn.execute("UPDATE payments SET status='success',provider_reference=?,updated_at=? WHERE id=?", (provider_reference, now_iso(), payment_id))
        return "already_paid"
    if booking["status"] != "pending":
        if booking["status"] in ("expired", "cancelled", "payment_failed"):
            conn.execute("UPDATE bookings SET status='payment_review',cancel_reason='Nhà cung cấp báo đã thu tiền sau khi đơn hết hiệu lực; cần đối soát' WHERE id=?", (booking_id,))
        release_booking_holds(conn, booking_id)
        if payment_id:
            conn.execute("UPDATE payments SET status='needs_review',provider_reference=?,updated_at=? WHERE id=?", (provider_reference, now_iso(), payment_id))
        return "needs_review"

    expected = conn.execute("SELECT seat_label FROM booking_seats WHERE booking_id=? ORDER BY seat_label", (booking_id,)).fetchall()
    held = conn.execute(
        "SELECT seat_label FROM seat_holds WHERE booking_id=? AND expires_at>=? ORDER BY seat_label",
        (booking_id, now_iso()),
    ).fetchall()
    if not expected or [r["seat_label"] for r in expected] != [r["seat_label"] for r in held]:
        conn.execute("UPDATE bookings SET status='payment_review' WHERE id=?", (booking_id,))
        release_booking_holds(conn, booking_id)
        if payment_id:
            conn.execute("UPDATE payments SET status='needs_review',provider_reference=?,updated_at=? WHERE id=?", (provider_reference, now_iso(), payment_id))
        return "needs_review"

    show = conn.execute("SELECT starts_at FROM showtimes WHERE id=? AND status='open'", (booking["showtime_id"],)).fetchone()
    if not show or datetime.fromisoformat(show["starts_at"]) <= now():
        conn.execute("UPDATE bookings SET status='payment_review' WHERE id=?", (booking_id,))
        release_booking_holds(conn, booking_id)
        if payment_id:
            conn.execute("UPDATE payments SET status='needs_review',provider_reference=?,updated_at=? WHERE id=?", (provider_reference, now_iso(), payment_id))
        return "needs_review"

    conn.execute("SAVEPOINT issue_tickets")
    try:
        for seat in expected:
            conn.execute(
                "INSERT INTO tickets(booking_id,showtime_id,seat_label,token,status,created_at) VALUES(?,?,?,?, 'valid',?)",
                (booking_id, booking["showtime_id"], seat["seat_label"], secrets.token_urlsafe(24), now_iso()),
            )
        conn.execute("RELEASE SAVEPOINT issue_tickets")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT issue_tickets")
        conn.execute("RELEASE SAVEPOINT issue_tickets")
        conn.execute("UPDATE bookings SET status='payment_review' WHERE id=?", (booking_id,))
        release_booking_holds(conn, booking_id)
        if payment_id:
            conn.execute("UPDATE payments SET status='needs_review',provider_reference=?,updated_at=? WHERE id=?", (provider_reference, now_iso(), payment_id))
        return "needs_review"

    conn.execute("UPDATE bookings SET status='paid' WHERE id=?", (booking_id,))
    release_booking_holds(conn, booking_id)
    if booking["user_id"]:
        points_per_10k = setting_int(conn, "points_per_10000", 1)
        earned = int(booking["total"] // 10000) * points_per_10k
        if earned:
            conn.execute("UPDATE users SET points=points+? WHERE id=?", (earned, booking["user_id"]))
        user_points = conn.execute("SELECT points FROM users WHERE id=?", (booking["user_id"],)).fetchone()["points"]
        silver = setting_int(conn, "silver_threshold", 500)
        gold = setting_int(conn, "gold_threshold", 1500)
        tier = "Vàng" if user_points >= gold else "Bạc" if user_points >= silver else "Thường"
        conn.execute("UPDATE users SET member_tier=? WHERE id=?", (tier, booking["user_id"]))
    if payment_id:
        conn.execute("UPDATE payments SET status='success',provider_reference=?,updated_at=? WHERE id=?", (provider_reference, now_iso(), payment_id))
    payment_method = conn.execute("SELECT method FROM payments WHERE id=?", (payment_id,)).fetchone()["method"] if payment_id else "unknown"
    conn.execute(
        """INSERT OR IGNORE INTO invoices(booking_id,invoice_number,buyer_name,buyer_email,subtotal,discount,total,payment_method,issued_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (booking_id, f"INV-{booking['code']}", booking["buyer_name"], booking["buyer_email"], booking["subtotal"], booking["discount"], booking["total"], payment_method, now_iso()),
    )
    return "paid"


def cancel_booking(booking_id, user_id=None, *, admin_override=False):
    conn = get_db()
    conn.execute("BEGIN IMMEDIATE")
    booking = conn.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
    if not booking or (user_id is not None and booking["user_id"] != user_id):
        conn.rollback()
        raise BookingError("Không tìm thấy đơn đặt vé.")
    if booking["status"] == "pending":
        conn.execute("UPDATE bookings SET status='cancelled',cancel_reason='Khách hàng hủy đơn' WHERE id=?", (booking_id,))
        release_booking_holds(conn, booking_id)
        if booking["coupon_code"]:
            conn.execute("UPDATE coupons SET uses=MAX(0,uses-1) WHERE code=? COLLATE NOCASE", (booking["coupon_code"],))
        conn.commit()
        return "cancelled"
    if booking["status"] != "paid":
        conn.rollback()
        raise BookingError("Đơn này không thể hủy ở trạng thái hiện tại.")

    ticket_states = conn.execute("SELECT status FROM tickets WHERE booking_id=?", (booking_id,)).fetchall()
    if not ticket_states or any(ticket["status"] != "valid" for ticket in ticket_states):
        conn.rollback()
        raise BookingError("Không thể hủy toàn bộ đơn khi có vé đã sử dụng hoặc đang ở trạng thái xử lý khác.")

    show = conn.execute("SELECT starts_at FROM showtimes WHERE id=?", (booking["showtime_id"],)).fetchone()
    cutoff = setting_int(conn, "cancel_cutoff_hours", 2)
    if not show or (not admin_override and datetime.fromisoformat(show["starts_at"]) - now() < timedelta(hours=cutoff)):
        conn.rollback()
        raise BookingError(f"Chỉ được yêu cầu hủy vé trước giờ chiếu ít nhất {cutoff} tiếng.")
    refund_percent = setting_int(conn, "refund_percent", 80)
    refund_percent = max(0, min(100, refund_percent))
    refund_amount = round(booking["total"] * refund_percent / 100)
    conn.execute(
        "UPDATE bookings SET status='refund_requested',cancel_reason=?,refund_amount=? WHERE id=?",
        ("Yêu cầu hủy vé; chờ nhân viên xác nhận hoàn tiền", refund_amount, booking_id),
    )
    conn.execute("UPDATE tickets SET status='refund_pending' WHERE booking_id=? AND status='valid'", (booking_id,))
    conn.commit()
    return "refund_requested"


def confirm_refund(booking_id, refund_reference, processed_by=None):
    conn = get_db()
    reference = (refund_reference or "").strip()
    if not reference:
        raise BookingError("Mã tham chiếu hoàn tiền không được để trống.")
    conn.execute("BEGIN IMMEDIATE")
    booking = conn.execute("SELECT * FROM bookings WHERE id=? AND status='refund_requested'", (booking_id,)).fetchone()
    if not booking:
        conn.rollback()
        raise BookingError("Đơn không ở trạng thái chờ hoàn tiền.")
    conn.execute(
        "INSERT INTO refunds(booking_id,amount,reference,processed_by,status,created_at) VALUES(?,?,?,?, 'completed',?)",
        (booking_id, booking["refund_amount"], reference[:120], processed_by, now_iso()),
    )
    conn.execute("UPDATE bookings SET status='refunded',refund_reference=? WHERE id=?", (reference[:120], booking_id))
    conn.execute("UPDATE tickets SET status='cancelled' WHERE booking_id=? AND status='refund_pending'", (booking_id,))
    conn.commit()
    return True
