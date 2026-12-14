from __future__ import annotations

from datetime import datetime, timedelta

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from cinema.db import get_db
from cinema.security import audit, roles_required
from cinema.services.booking import BookingError, confirm_refund, setting_int
from cinema.utils import now, now_iso

bp = Blueprint("admin", __name__, url_prefix="/admin")
MANAGERS = ("manager", "admin")
AGE_RATINGS = ("P", "K", "T13", "T16", "T18")


def _schedule_conflict(conn, room_id: int, starts: datetime, duration: int, skip_id=None):
    buffer_minutes = setting_int(conn, "room_buffer_minutes", 15)
    new_start = starts
    new_end = starts + timedelta(minutes=duration)
    rows = conn.execute(
        """SELECT s.id,s.starts_at,m.duration FROM showtimes s JOIN movies m ON m.id=s.movie_id
           WHERE s.room_id=? AND s.status='open'""",
        (room_id,),
    ).fetchall()
    for row in rows:
        if skip_id and row["id"] == skip_id:
            continue
        old_start = datetime.fromisoformat(row["starts_at"])
        old_end = old_start + timedelta(minutes=row["duration"])
        if new_start < old_end + timedelta(minutes=buffer_minutes) and old_start < new_end + timedelta(minutes=buffer_minutes):
            return True
    return False


@bp.get("")
@roles_required(*MANAGERS)
def dashboard():
    conn = get_db()
    today = now().date().isoformat()
    start = request.args.get("from", today[:8] + "01")
    end = request.args.get("to", today)
    if len(start) != 10 or len(end) != 10 or start > end:
        start, end = today[:8] + "01", today
        flash("Khoảng ngày báo cáo không hợp lệ; đã dùng tháng hiện tại.", "warning")
    params = (start + " 00:00:00", end + " 23:59:59")
    paid_status = ("paid", "used", "refund_requested", "refunded")
    status_sql = "'paid','used','refund_requested'"
    stats = {
        "movies": conn.execute("SELECT COUNT(*) FROM movies WHERE status!='hidden'").fetchone()[0],
        "shows": conn.execute("SELECT COUNT(*) FROM showtimes WHERE status='open'").fetchone()[0],
        "tickets": conn.execute("SELECT COUNT(*) FROM tickets WHERE status IN ('valid','used')").fetchone()[0],
        "revenue": conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN status='refund_requested' THEN total-refund_amount ELSE total END),0) FROM bookings WHERE status IN ('paid','used','refund_requested') AND created_at BETWEEN ? AND ?",
            params,
        ).fetchone()[0],
        "pending": conn.execute("SELECT COUNT(*) FROM bookings WHERE status IN ('pending','payment_review')").fetchone()[0],
    }
    movies = conn.execute("SELECT * FROM movies ORDER BY id DESC").fetchall()
    rooms = conn.execute("SELECT * FROM rooms ORDER BY name").fetchall()
    room_seats = {room["id"]: conn.execute("SELECT * FROM seats WHERE room_id=? ORDER BY row_label,seat_number", (room["id"],)).fetchall() for room in rooms}
    shows = conn.execute(
        """SELECT s.*,m.title movie_title,m.duration,r.name room_name,r.format FROM showtimes s
           JOIN movies m ON m.id=s.movie_id JOIN rooms r ON r.id=s.room_id
           ORDER BY s.starts_at DESC LIMIT 25"""
    ).fetchall()
    refunds = conn.execute(
        """SELECT b.*,m.title movie_title,s.starts_at FROM bookings b JOIN showtimes s ON s.id=b.showtime_id
           JOIN movies m ON m.id=s.movie_id WHERE b.status='refund_requested' ORDER BY b.created_at"""
    ).fetchall()
    review_payments = conn.execute(
        """SELECT b.id booking_id,b.code,b.buyer_name,b.total,b.status booking_status,
                  p.provider,p.provider_order_code,p.amount,p.status payment_status,p.provider_reference,p.updated_at
           FROM bookings b JOIN payments p ON p.booking_id=b.id
           WHERE p.status='needs_review' OR b.status='payment_review'
           ORDER BY p.updated_at DESC LIMIT 30"""
    ).fetchall()
    audits = conn.execute("SELECT a.*,u.name user_name FROM audit_logs a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT 15").fetchall()
    users = conn.execute("SELECT id,name,email,role,is_active,points,member_tier FROM users ORDER BY id DESC LIMIT 40").fetchall() if g.user["role"] == "admin" else []
    report_days = conn.execute(
        f"""SELECT substr(created_at,1,10) day,SUM(total) revenue,COUNT(*) orders FROM bookings
             WHERE status IN ({status_sql}) AND created_at BETWEEN ? AND ? GROUP BY substr(created_at,1,10) ORDER BY day DESC""",
        params,
    ).fetchall()
    report_movies = conn.execute(
        f"""SELECT m.title,SUM(b.total) revenue,COUNT(DISTINCT b.id) orders FROM bookings b
            JOIN showtimes s ON s.id=b.showtime_id JOIN movies m ON m.id=s.movie_id
            WHERE b.status IN ({status_sql}) AND b.created_at BETWEEN ? AND ? GROUP BY m.id ORDER BY revenue DESC""",
        params,
    ).fetchall()
    occupancy = conn.execute(
        """SELECT s.id,m.title movie_title,s.starts_at,r.name room_name,COUNT(DISTINCT se.id) capacity,
                  COUNT(DISTINCT CASE WHEN t.status IN ('valid','used','refund_pending') THEN t.id END) sold
           FROM showtimes s JOIN movies m ON m.id=s.movie_id JOIN rooms r ON r.id=s.room_id
           JOIN seats se ON se.room_id=r.id AND se.is_active=1
           LEFT JOIN tickets t ON t.showtime_id=s.id AND t.seat_label=se.label
           WHERE s.starts_at BETWEEN ? AND ? GROUP BY s.id ORDER BY s.starts_at DESC LIMIT 30""",
        params,
    ).fetchall()
    coupons = conn.execute("SELECT * FROM coupons ORDER BY id DESC LIMIT 30").fetchall()
    settings = conn.execute("SELECT * FROM settings ORDER BY key").fetchall()
    return render_template(
        "admin/dashboard.html", stats=stats, movies=movies, rooms=rooms, shows=shows,
        refunds=refunds, review_payments=review_payments, audits=audits, users=users, report_days=report_days,
        report_movies=report_movies, occupancy=occupancy, coupons=coupons,
        settings=settings, report_start=start, report_end=end, room_seats=room_seats,
    )


@bp.post("/movies")
@roles_required(*MANAGERS)
def create_movie():
    f = request.form
    try:
        duration = int(f.get("duration", "0"))
        rating = f.get("age_rating", "P")
        status = f.get("status", "showing")
        title = f.get("title", "").strip()
        if not title or len(title) > 180 or duration < 1 or rating not in AGE_RATINGS or status not in ("showing", "coming", "hidden"):
            raise ValueError
        conn = get_db()
        cur = conn.execute(
            """INSERT INTO movies(title,genre,duration,age_rating,language,synopsis,poster,trailer_url,release_date,status,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (title, f.get("genre", "").strip(), duration, rating, f.get("language", "Tiếng Việt").strip(),
             f.get("synopsis", "").strip(), f.get("poster", "").strip(), f.get("trailer_url", "").strip(),
             f.get("release_date") or None, status, now_iso()),
        )
        audit("movie_created", "movie", cur.lastrowid, title)
        flash("Đã thêm phim.", "success")
    except (KeyError, ValueError):
        flash("Thông tin phim không hợp lệ.", "danger")
    return redirect(url_for("admin.dashboard") + "#movies")


@bp.post("/movies/<int:movie_id>/edit")
@roles_required(*MANAGERS)
def edit_movie(movie_id):
    f = request.form
    try:
        duration = int(f["duration"])
        if duration < 1 or f["age_rating"] not in AGE_RATINGS or f["status"] not in ("showing", "coming", "hidden"):
            raise ValueError
        conn = get_db()
        conn.execute(
            "UPDATE movies SET title=?,genre=?,duration=?,age_rating=?,language=?,synopsis=?,poster=?,trailer_url=?,status=? WHERE id=?",
            (f["title"].strip(), f.get("genre", ""), duration, f["age_rating"], f.get("language", "Tiếng Việt"),
             f.get("synopsis", ""), f.get("poster", ""), f.get("trailer_url", ""), f["status"], movie_id),
        )
        audit("movie_updated", "movie", movie_id)
        flash("Đã cập nhật phim.", "success")
    except (KeyError, ValueError):
        flash("Dữ liệu phim không hợp lệ.", "danger")
    return redirect(url_for("admin.dashboard") + "#movies")


@bp.post("/rooms")
@roles_required(*MANAGERS)
def create_room():
    f = request.form
    conn = get_db()
    try:
        name, rows, cols = f["name"].strip(), int(f["rows_count"]), int(f["cols_count"])
        fmt = f.get("format", "2D")
        if not name or not (1 <= rows <= 15 and 1 <= cols <= 20) or fmt not in ("2D", "3D", "IMAX"):
            raise ValueError
        conn.execute("BEGIN IMMEDIATE")
        room_id = conn.execute(
            "INSERT INTO rooms(name,format,rows_count,cols_count,created_at) VALUES(?,?,?,?,?)",
            (name, fmt, rows, cols, now_iso()),
        ).lastrowid
        seats = []
        for r in range(rows):
            row_label = chr(65 + r)
            for c in range(1, cols + 1):
                kind = "vip" if r in (max(0, rows // 2 - 1), rows // 2) else "standard"
                seats.append((room_id, f"{row_label}{c:02d}", row_label, c, kind, 1.2 if kind == "vip" else 1.0, 1))
        conn.executemany(
            "INSERT INTO seats(room_id,label,row_label,seat_number,seat_type,price_multiplier,is_active) VALUES(?,?,?,?,?,?,?)", seats
        )
        conn.commit()
        audit("room_created", "room", room_id, name)
        flash("Đã tạo phòng và sơ đồ ghế.", "success")
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        flash("Không thể tạo phòng. Tên phòng phải duy nhất và kích thước sơ đồ hợp lệ.", "danger")
    return redirect(url_for("admin.dashboard") + "#rooms")


@bp.post("/rooms/<int:room_id>/edit")
@roles_required(*MANAGERS)
def edit_room(room_id):
    f, conn = request.form, get_db()
    name, fmt = f.get("name", "").strip(), f.get("format", "2D")
    if not name or fmt not in ("2D", "3D", "IMAX"):
        flash("Tên phòng hoặc định dạng không hợp lệ.", "danger")
        return redirect(url_for("admin.dashboard") + "#rooms")
    try:
        conn.execute("UPDATE rooms SET name=?,format=? WHERE id=?", (name, fmt, room_id))
        audit("room_updated", "room", room_id, name)
        flash("Đã cập nhật phòng chiếu.", "success")
    except Exception:
        flash("Không thể cập nhật tên phòng (có thể tên đã được sử dụng).", "danger")
    return redirect(url_for("admin.dashboard") + "#rooms")


@bp.post("/rooms/<int:room_id>/toggle")
@roles_required(*MANAGERS)
def toggle_room(room_id):
    conn = get_db()
    room = conn.execute("SELECT is_active FROM rooms WHERE id=?", (room_id,)).fetchone()
    if not room:
        flash("Không tìm thấy phòng chiếu.", "danger")
    elif room["is_active"]:
        has_future_show = conn.execute("SELECT COUNT(*) FROM showtimes WHERE room_id=? AND status='open' AND starts_at>?", (room_id, now_iso())).fetchone()[0]
        if has_future_show:
            flash("Không thể ngừng hoạt động phòng còn suất chiếu mở trong tương lai.", "danger")
        else:
            conn.execute("UPDATE rooms SET is_active=0 WHERE id=?", (room_id,))
            flash("Đã ngừng hoạt động phòng.", "success")
    else:
        conn.execute("UPDATE rooms SET is_active=1 WHERE id=?", (room_id,))
        flash("Đã kích hoạt phòng.", "success")
    audit("room_status_toggled", "room", room_id)
    return redirect(url_for("admin.dashboard") + "#rooms")


@bp.post("/rooms/<int:room_id>/seats/<seat_label>/toggle")
@roles_required(*MANAGERS)
def toggle_seat(room_id, seat_label):
    conn = get_db()
    seat = conn.execute("SELECT * FROM seats WHERE room_id=? AND label=?", (room_id, seat_label)).fetchone()
    if not seat:
        flash("Không tìm thấy ghế.", "danger")
    elif seat["is_active"]:
        busy = conn.execute(
            """SELECT (SELECT COUNT(*) FROM seat_holds h JOIN showtimes s ON s.id=h.showtime_id
                        WHERE s.room_id=? AND h.seat_label=? AND h.expires_at>=?) +
                      (SELECT COUNT(*) FROM tickets t JOIN showtimes s ON s.id=t.showtime_id
                        WHERE s.room_id=? AND t.seat_label=? AND t.status IN ('valid','used','refund_pending'))""",
            (room_id, seat_label, now_iso(), room_id, seat_label),
        ).fetchone()[0]
        if busy:
            flash("Không thể khóa ghế đang được giữ hoặc có vé đã phát hành.", "danger")
        else:
            conn.execute("UPDATE seats SET is_active=0 WHERE id=?", (seat["id"],))
            flash("Đã khóa ghế.", "success")
    else:
        conn.execute("UPDATE seats SET is_active=1 WHERE id=?", (seat["id"],))
        flash("Đã mở lại ghế.", "success")
    audit("seat_status_toggled", "seat", seat["id"] if seat else None, seat_label)
    return redirect(url_for("admin.dashboard") + "#rooms")


@bp.post("/rooms/<int:room_id>/seats/<seat_label>")
@roles_required(*MANAGERS)
def update_seat_type(room_id, seat_label):
    kind = request.form.get("seat_type", "standard")
    multipliers = {"standard": 1.0, "vip": 1.2, "couple": 1.6}
    conn = get_db()
    seat = conn.execute("SELECT id FROM seats WHERE room_id=? AND label=?", (room_id, seat_label)).fetchone()
    if not seat or kind not in multipliers:
        flash("Ghế hoặc loại ghế không hợp lệ.", "danger")
    else:
        conn.execute("UPDATE seats SET seat_type=?,price_multiplier=? WHERE id=?", (kind, multipliers[kind], seat["id"]))
        audit("seat_type_updated", "seat", seat["id"], kind)
        flash(f"Đã cập nhật ghế {seat_label}.", "success")
    return redirect(url_for("admin.dashboard") + "#rooms")


@bp.post("/showtimes")
@roles_required(*MANAGERS)
def create_showtime():
    f, conn = request.form, get_db()
    try:
        movie_id, room_id = int(f["movie_id"]), int(f["room_id"])
        starts = datetime.fromisoformat(f["starts_at"])
        base_price = int(f["base_price"])
        movie = conn.execute("SELECT duration FROM movies WHERE id=? AND status='showing'", (movie_id,)).fetchone()
        room = conn.execute("SELECT id FROM rooms WHERE id=? AND is_active=1", (room_id,)).fetchone()
        if not movie or not room or starts <= now() or base_price < 1000:
            raise ValueError
        conn.execute("BEGIN IMMEDIATE")
        if _schedule_conflict(conn, room_id, starts, movie["duration"]):
            conn.rollback()
            flash("Lịch chiếu trùng hoặc chưa đủ 15 phút vệ sinh phòng.", "danger")
            return redirect(url_for("admin.dashboard") + "#showtimes")
        showtime_id = conn.execute(
            "INSERT INTO showtimes(movie_id,room_id,starts_at,base_price,status,created_at) VALUES(?,?,?,?,'open',?)",
            (movie_id, room_id, starts.isoformat(timespec="minutes"), base_price, now_iso()),
        ).lastrowid
        conn.commit()
        audit("showtime_created", "showtime", showtime_id)
        flash("Đã tạo suất chiếu.", "success")
    except (KeyError, ValueError):
        if conn.in_transaction:
            conn.rollback()
        flash("Dữ liệu suất chiếu không hợp lệ.", "danger")
    return redirect(url_for("admin.dashboard") + "#showtimes")


@bp.post("/showtimes/<int:showtime_id>/edit")
@roles_required(*MANAGERS)
def edit_showtime(showtime_id):
    f, conn = request.form, get_db()
    try:
        movie_id, room_id = int(f["movie_id"]), int(f["room_id"])
        starts = datetime.fromisoformat(f["starts_at"])
        base_price = int(f["base_price"])
        existing = conn.execute("SELECT id FROM showtimes WHERE id=? AND status='open'", (showtime_id,)).fetchone()
        movie = conn.execute("SELECT duration FROM movies WHERE id=? AND status='showing'", (movie_id,)).fetchone()
        room = conn.execute("SELECT id FROM rooms WHERE id=? AND is_active=1", (room_id,)).fetchone()
        sold = conn.execute("SELECT COUNT(*) FROM tickets WHERE showtime_id=? AND status IN ('valid','used','refund_pending')", (showtime_id,)).fetchone()[0]
        held = conn.execute("SELECT COUNT(*) FROM seat_holds WHERE showtime_id=? AND expires_at>=?", (showtime_id, now_iso())).fetchone()[0]
        if not existing or not movie or not room or starts <= now() or base_price < 1000 or sold or held:
            raise ValueError
        conn.execute("BEGIN IMMEDIATE")
        if _schedule_conflict(conn, room_id, starts, movie["duration"], skip_id=showtime_id):
            conn.rollback()
            flash("Lịch mới trùng hoặc chưa đủ 15 phút vệ sinh phòng.", "danger")
            return redirect(url_for("admin.dashboard") + "#showtimes")
        conn.execute("UPDATE showtimes SET movie_id=?,room_id=?,starts_at=?,base_price=? WHERE id=?", (movie_id, room_id, starts.isoformat(timespec="minutes"), base_price, showtime_id))
        conn.commit()
        audit("showtime_updated", "showtime", showtime_id)
        flash("Đã cập nhật suất chiếu.", "success")
    except (KeyError, ValueError):
        if conn.in_transaction:
            conn.rollback()
        flash("Không thể sửa suất chiếu đã có vé/ghế giữ hoặc dữ liệu không hợp lệ.", "danger")
    return redirect(url_for("admin.dashboard") + "#showtimes")


@bp.post("/showtimes/<int:showtime_id>/cancel")
@roles_required(*MANAGERS)
def cancel_showtime(showtime_id):
    conn = get_db()
    sold = conn.execute("SELECT COUNT(*) FROM tickets WHERE showtime_id=? AND status IN ('valid','used','refund_pending')", (showtime_id,)).fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM seat_holds WHERE showtime_id=?", (showtime_id,)).fetchone()[0]
    if sold or pending:
        flash("Không thể hủy suất đã có vé phát hành hoặc ghế đang được giữ. Hãy xử lý các đơn trước.", "danger")
    else:
        conn.execute("UPDATE showtimes SET status='cancelled' WHERE id=? AND status='open'", (showtime_id,))
        audit("showtime_cancelled", "showtime", showtime_id)
        flash("Đã hủy suất chiếu.", "success")
    return redirect(url_for("admin.dashboard") + "#showtimes")


@bp.post("/users/<int:user_id>/role")
@roles_required("admin")
def change_role(user_id):
    role = request.form.get("role")
    if role not in ("customer", "staff", "manager", "admin") or user_id == g.user["id"]:
        flash("Vai trò không hợp lệ hoặc không thể tự thay đổi vai trò của mình.", "danger")
    else:
        get_db().execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
        audit("role_changed", "user", user_id, role)
        flash("Đã cập nhật vai trò.", "success")
    return redirect(url_for("admin.dashboard") + "#users")


@bp.post("/users/<int:user_id>/toggle")
@roles_required("admin")
def toggle_user(user_id):
    if user_id == g.user["id"]:
        flash("Không thể tự khóa tài khoản đang sử dụng.", "danger")
    else:
        get_db().execute("UPDATE users SET is_active=1-is_active WHERE id=?", (user_id,))
        audit("user_status_toggled", "user", user_id)
        flash("Đã cập nhật trạng thái tài khoản.", "success")
    return redirect(url_for("admin.dashboard") + "#users")


@bp.post("/coupons")
@roles_required(*MANAGERS)
def create_coupon():
    f = request.form
    try:
        code = f["code"].strip().upper()
        kind = f["discount_type"]
        value = int(f["discount_value"])
        max_uses = int(f["max_uses"]) if f.get("max_uses") else None
        start, end = f.get("starts_at") or None, f.get("ends_at") or None
        if not code or len(code) > 32 or kind not in ("percent", "fixed") or value < 1 or (kind == "percent" and value > 100) or (start and end and start > end):
            raise ValueError
        get_db().execute(
            "INSERT INTO coupons(code,discount_type,discount_value,starts_at,ends_at,max_uses,created_at) VALUES(?,?,?,?,?,?,?)",
            (code, kind, value, start, end, max_uses, now_iso()),
        )
        audit("coupon_created", "coupon", None, code)
        flash("Đã tạo mã ưu đãi.", "success")
    except Exception:
        flash("Mã ưu đãi không hợp lệ hoặc đã tồn tại.", "danger")
    return redirect(url_for("admin.dashboard") + "#coupons")


@bp.post("/coupons/<int:coupon_id>/toggle")
@roles_required(*MANAGERS)
def toggle_coupon(coupon_id):
    get_db().execute("UPDATE coupons SET is_active=1-is_active WHERE id=?", (coupon_id,))
    audit("coupon_toggled", "coupon", coupon_id)
    flash("Đã cập nhật mã ưu đãi.", "success")
    return redirect(url_for("admin.dashboard") + "#coupons")


@bp.post("/holidays")
@roles_required(*MANAGERS)
def add_holiday():
    day, name = request.form.get("day", ""), request.form.get("name", "").strip()
    try:
        datetime.strptime(day, "%Y-%m-%d")
        if not name:
            raise ValueError
        get_db().execute("INSERT OR REPLACE INTO holidays(day,name) VALUES(?,?)", (day, name[:100]))
        flash("Đã lưu ngày lễ.", "success")
    except ValueError:
        flash("Ngày lễ hoặc tên ngày lễ không hợp lệ.", "danger")
    return redirect(url_for("admin.dashboard") + "#settings")


@bp.post("/settings")
@roles_required(*MANAGERS)
def update_settings():
    allowed = {
        "hold_minutes": (1, 30), "max_seats_per_booking": (1, 8), "room_buffer_minutes": (15, 120),
        "cancel_cutoff_hours": (1, 72), "refund_percent": (0, 100), "points_per_10000": (0, 100),
        "silver_threshold": (1, 1000000), "gold_threshold": (1, 1000000),
        "format_2d_multiplier": (0.1, 5), "format_3d_multiplier": (0.1, 5),
        "format_imax_multiplier": (0.1, 5), "evening_multiplier": (0.1, 5), "weekend_multiplier": (0.1, 5),
    }
    conn = get_db()
    for key, (minimum, maximum) in allowed.items():
        if key not in request.form:
            continue
        try:
            value = float(request.form[key])
            if not minimum <= value <= maximum:
                raise ValueError
            if key.endswith("multiplier"):
                conn.execute("UPDATE settings SET value=? WHERE key=?", (f"{value:.2f}", key))
            else:
                if not value.is_integer():
                    raise ValueError
                conn.execute("UPDATE settings SET value=? WHERE key=?", (str(int(value)), key))
        except ValueError:
            flash(f"Giá trị cấu hình {key} không hợp lệ.", "danger")
            return redirect(url_for("admin.dashboard") + "#settings")
    audit("settings_updated", "settings", None, "Cinema business rules")
    flash("Đã lưu cấu hình nghiệp vụ.", "success")
    return redirect(url_for("admin.dashboard") + "#settings")


@bp.post("/refunds/<int:booking_id>/confirm")
@roles_required(*MANAGERS)
def refund_confirm(booking_id):
    reference = request.form.get("refund_reference", "").strip()
    if not reference:
        flash("Nhập mã tham chiếu hoàn tiền đã thực hiện tại ngân hàng/nhà cung cấp.", "danger")
    else:
        try:
            confirm_refund(booking_id, reference, processed_by=g.user["id"])
            audit("refund_confirmed", "booking", booking_id, reference)
            flash("Đã ghi nhận hoàn tiền và hủy hiệu lực vé.", "success")
        except BookingError as exc:
            flash(str(exc), "danger")
    return redirect(url_for("admin.dashboard") + "#refunds")
