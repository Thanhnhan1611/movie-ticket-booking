from __future__ import annotations

from datetime import datetime, timedelta

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from cinema.db import get_db
from cinema.security import audit, roles_required
from cinema.services.booking import BookingError, complete_booking_payment, create_booking, setting_int
from cinema.utils import now, now_iso

bp = Blueprint("staff", __name__, url_prefix="/staff")
ALLOWED = ("staff", "manager", "admin")


@bp.get("")
@roles_required(*ALLOWED)
def dashboard():
    conn = get_db()
    today = now().strftime("%Y-%m-%d")
    stats = conn.execute(
        "SELECT COUNT(*) orders,COALESCE(SUM(total),0) revenue FROM bookings WHERE sales_channel='counter' AND substr(created_at,1,10)=? AND status IN ('paid','used')",
        (today,),
    ).fetchone()
    shows = conn.execute(
        """SELECT s.id,s.starts_at,m.title movie_title,r.name room_name,s.base_price,r.format
           FROM showtimes s JOIN movies m ON m.id=s.movie_id JOIN rooms r ON r.id=s.room_id
           WHERE s.status='open' AND s.starts_at>? ORDER BY s.starts_at LIMIT 50""",
        (now_iso(),),
    ).fetchall()
    return render_template("staff/dashboard.html", stats=stats, shows=shows)


@bp.route("/sell/<int:showtime_id>", methods=["GET", "POST"])
@roles_required(*ALLOWED)
def sell(showtime_id):
    conn = get_db()
    show = conn.execute(
        """SELECT s.*,m.title movie_title,m.age_rating,r.id room_id,r.name room_name,r.format
           FROM showtimes s JOIN movies m ON m.id=s.movie_id JOIN rooms r ON r.id=s.room_id
           WHERE s.id=? AND s.status='open'""",
        (showtime_id,),
    ).fetchone()
    if not show:
        abort(404)
    if request.method == "POST":
        try:
            booking_id = create_booking(
                showtime_id, request.form.getlist("seats"), created_by=g.user["id"],
                buyer_name=request.form.get("buyer_name", "").strip(),
                buyer_email=request.form.get("buyer_email", "").strip(),
                buyer_phone=request.form.get("buyer_phone", "").strip(),
                buyer_birth_date=request.form.get("buyer_birth_date", "").strip(),
                guardian_name=request.form.get("guardian_name", "").strip(),
                sales_channel="counter",
            )
            conn.execute("BEGIN IMMEDIATE")
            booking = conn.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
            payment_id = conn.execute(
                """INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at)
                   VALUES(?,?,?,?,?,'success',?,?)""",
                (booking_id, "counter", f"CASH-{booking_id}", booking["total"], "cash", now_iso(), now_iso()),
            ).lastrowid
            result = complete_booking_payment(conn, booking_id, payment_id, f"CASH-{booking_id}")
            conn.commit()
            audit("counter_sale", "booking", booking_id)
            if result in ("paid", "already_paid"):
                flash("Đã ghi nhận thanh toán tiền mặt và phát hành vé.", "success")
                return redirect(url_for("booking.ticket", booking_id=booking_id))
            flash("Đơn cần đối soát, hệ thống chưa phát hành vé.", "warning")
        except BookingError as exc:
            if conn.in_transaction:
                conn.rollback()
            flash(str(exc), "danger")
        return redirect(url_for("staff.sell", showtime_id=showtime_id))
    seats = conn.execute("SELECT * FROM seats WHERE room_id=? AND is_active=1 ORDER BY row_label,seat_number", (show["room_id"],)).fetchall()
    return render_template("staff/sell.html", show=show, seats=seats)


@bp.route("/verify", methods=["GET", "POST"])
@roles_required(*ALLOWED)
def verify():
    query = request.form.get("code", "").strip() if request.method == "POST" else request.args.get("token", "").strip()
    ticket = None
    if query:
        ticket = get_db().execute(
            """SELECT t.*,b.code booking_code,b.buyer_name,b.buyer_phone,m.title movie_title,m.age_rating,
                      s.starts_at,r.name room_name FROM tickets t JOIN bookings b ON b.id=t.booking_id
               JOIN showtimes s ON s.id=t.showtime_id JOIN movies m ON m.id=s.movie_id
               JOIN rooms r ON r.id=s.room_id WHERE t.token=? OR t.id=CAST(? AS INTEGER) LIMIT 1""",
            (query, query),
        ).fetchone()
    return render_template("staff/verify.html", ticket=ticket)


@bp.post("/verify/<int:ticket_id>/use")
@roles_required(*ALLOWED)
def mark_used(ticket_id):
    conn = get_db()
    conn.execute("BEGIN IMMEDIATE")
    ticket = conn.execute(
        "SELECT t.*,s.starts_at,m.duration FROM tickets t JOIN showtimes s ON s.id=t.showtime_id JOIN movies m ON m.id=s.movie_id WHERE t.id=?",
        (ticket_id,),
    ).fetchone()
    if not ticket or ticket["status"] != "valid":
        conn.rollback()
        flash("Vé không hợp lệ hoặc đã được sử dụng.", "danger")
        return redirect(url_for("staff.verify"))
    starts = datetime.fromisoformat(ticket["starts_at"])
    now_value = now()
    if now_value < starts - timedelta(hours=2) or now_value > starts + timedelta(minutes=ticket["duration"] + 120):
        conn.rollback()
        flash("Vé chưa đến thời gian soát hoặc đã quá thời gian tiếp nhận.", "warning")
        return redirect(url_for("staff.verify", token=ticket["token"]))
    conn.execute("UPDATE tickets SET status='used',used_at=? WHERE id=? AND status='valid'", (now_iso(), ticket_id))
    remaining = conn.execute("SELECT COUNT(*) FROM tickets WHERE booking_id=? AND status='valid'", (ticket["booking_id"],)).fetchone()[0]
    if remaining == 0:
        conn.execute("UPDATE bookings SET status='used' WHERE id=? AND status='paid'", (ticket["booking_id"],))
    conn.commit()
    audit("ticket_used", "ticket", ticket_id)
    flash("Vé đã được xác thực thành công.", "success")
    return redirect(url_for("staff.verify"))


@bp.route("/exchange/<int:old_booking_id>", methods=["GET", "POST"])
@roles_required(*ALLOWED)
def exchange(old_booking_id):
    conn = get_db()
    old_booking = conn.execute(
        """SELECT b.*,s.starts_at,m.title movie_title,m.duration,m.age_rating
           FROM bookings b JOIN showtimes s ON s.id=b.showtime_id
           JOIN movies m ON m.id=s.movie_id WHERE b.id=?""",
        (old_booking_id,),
    ).fetchone()
    if not old_booking or old_booking["status"] != "paid":
        abort(404)

    old_tickets = conn.execute(
        "SELECT * FROM tickets WHERE booking_id=? ORDER BY seat_label", (old_booking_id,)
    ).fetchall()
    cutoff = setting_int(conn, "cancel_cutoff_hours", 2)
    if not old_tickets or any(ticket["status"] != "valid" for ticket in old_tickets):
        flash("Chỉ đổi được đơn có toàn bộ vé còn hiệu lực và chưa sử dụng.", "danger")
        return redirect(url_for("staff.verify"))
    if datetime.fromisoformat(old_booking["starts_at"]) - now() < timedelta(hours=cutoff):
        flash(f"Chỉ được đổi vé trước giờ chiếu ít nhất {cutoff} tiếng.", "danger")
        return redirect(url_for("staff.verify"))

    new_booking_id = request.args.get("new_booking_id", type=int)
    draft = None
    target = None
    shows = conn.execute(
        """SELECT s.id,s.starts_at,s.base_price,m.title movie_title,m.duration,m.age_rating,
                  r.name room_name,r.format,r.id room_id
           FROM showtimes s JOIN movies m ON m.id=s.movie_id JOIN rooms r ON r.id=s.room_id
           WHERE s.status='open' AND r.is_active=1 AND m.status='showing' AND s.starts_at>? AND s.id!=?
           ORDER BY s.starts_at LIMIT 100""",
        (now_iso(), old_booking["showtime_id"]),
    ).fetchall()

    if new_booking_id:
        draft = conn.execute(
            "SELECT * FROM bookings WHERE id=? AND created_by=? AND sales_channel='counter' AND exchange_source_booking_id=?",
            (new_booking_id, g.user["id"], old_booking_id),
        ).fetchone()
        if not draft or draft["status"] != "pending":
            abort(404)
        target = conn.execute(
            """SELECT s.*,m.title movie_title,r.name room_name,r.format FROM showtimes s
               JOIN movies m ON m.id=s.movie_id JOIN rooms r ON r.id=s.room_id WHERE s.id=?""",
            (draft["showtime_id"],),
        ).fetchone()
        if not target:
            abort(404)
        draft_seats = conn.execute(
            "SELECT seat_label FROM booking_seats WHERE booking_id=? ORDER BY seat_label", (new_booking_id,)
        ).fetchall()
        return render_template(
            "staff/exchange.html", old_booking=old_booking, old_tickets=old_tickets,
            shows=shows, draft=draft, target=target, draft_seats=draft_seats,
        )

    if request.method == "POST":
        target_showtime_id = request.form.get("showtime_id", type=int)
        seats = request.form.getlist("seats")
        if len(seats) != len(old_tickets):
            flash(f"Vui lòng chọn đúng {len(old_tickets)} ghế để đổi vé.", "danger")
            return redirect(url_for("staff.exchange", old_booking_id=old_booking_id))
        try:
            draft_id = create_booking(
                target_showtime_id, seats, user_id=old_booking["user_id"],
                created_by=g.user["id"], buyer_name=old_booking["buyer_name"],
                buyer_email=old_booking["buyer_email"] or "",
                buyer_phone=old_booking["buyer_phone"] or "",
                buyer_birth_date=old_booking["buyer_birth_date"] or "",
                guardian_name=old_booking["guardian_name"] or "", sales_channel="counter",
            )
            conn.execute("UPDATE bookings SET exchange_source_booking_id=? WHERE id=?", (old_booking_id, draft_id))
            return redirect(url_for("staff.exchange", old_booking_id=old_booking_id, new_booking_id=draft_id))
        except BookingError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("staff.exchange", old_booking_id=old_booking_id))

    return render_template(
        "staff/exchange.html", old_booking=old_booking, old_tickets=old_tickets,
        shows=shows, draft=None, target=None, draft_seats=[],
    )


@bp.post("/exchange/<int:old_booking_id>/<int:new_booking_id>/confirm")
@roles_required(*ALLOWED)
def confirm_exchange(old_booking_id, new_booking_id):
    conn = get_db()
    if request.form.get("settlement_confirmed") != "yes":
        flash("Cần xác nhận đã thu/hoàn khoản chênh lệch tại quầy trước khi hoàn tất.", "danger")
        return redirect(url_for("staff.exchange", old_booking_id=old_booking_id, new_booking_id=new_booking_id))

    conn.execute("BEGIN IMMEDIATE")
    old_booking = conn.execute(
        "SELECT * FROM bookings WHERE id=? AND status='paid'", (old_booking_id,)
    ).fetchone()
    new_booking = conn.execute(
        "SELECT * FROM bookings WHERE id=? AND created_by=? AND sales_channel='counter' AND exchange_source_booking_id=? AND status='pending'",
        (new_booking_id, g.user["id"], old_booking_id),
    ).fetchone()
    cutoff = setting_int(conn, "cancel_cutoff_hours", 2)
    if not old_booking or not new_booking:
        conn.rollback()
        abort(404)
    old_show = conn.execute("SELECT starts_at FROM showtimes WHERE id=?", (old_booking["showtime_id"],)).fetchone()
    old_tickets = conn.execute("SELECT * FROM tickets WHERE booking_id=? ORDER BY seat_label", (old_booking_id,)).fetchall()
    new_seat_count = conn.execute("SELECT COUNT(*) FROM booking_seats WHERE booking_id=?", (new_booking_id,)).fetchone()[0]
    if (not old_show or datetime.fromisoformat(old_show["starts_at"]) - now() < timedelta(hours=cutoff)
            or not old_tickets or any(t["status"] != "valid" for t in old_tickets)
            or new_seat_count != len(old_tickets)):
        conn.rollback()
        flash("Đơn gốc không còn đủ điều kiện đổi hoặc số ghế không khớp.", "danger")
        return redirect(url_for("staff.verify"))

    difference = new_booking["total"] - old_booking["total"]
    reference = f"EXC-{old_booking_id}-{new_booking_id}"
    payment_id = conn.execute(
        """INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at)
           VALUES(?,'counter_exchange',?,?,'cash_difference','pending',?,?)""",
        (new_booking_id, reference, new_booking["total"], now_iso(), now_iso()),
    ).lastrowid
    result = complete_booking_payment(conn, new_booking_id, payment_id, reference)
    if result not in ("paid", "already_paid"):
        conn.commit()
        flash("Đơn vé mới chưa thể phát hành (có thể ghế giữ đã hết hạn). Vé cũ vẫn còn hiệu lực; hãy đối soát trước khi làm lại.", "warning")
        return redirect(url_for("staff.verify"))

    conn.execute("UPDATE tickets SET status='cancelled' WHERE booking_id=? AND status='valid'", (old_booking_id,))
    conn.execute("UPDATE bookings SET status='exchanged',cancel_reason='Đã đổi sang đơn ' || ? WHERE id=?", (new_booking["code"], old_booking_id))
    conn.execute(
        "INSERT INTO exchanges(old_booking_id,new_booking_id,amount_difference,settlement_note,processed_by,processed_at) VALUES(?,?,?,?,?,?)",
        (old_booking_id, new_booking_id, difference, "Đã thu/hoàn chênh lệch tại quầy theo xác nhận nhân viên", g.user["id"], now_iso()),
    )
    conn.commit()
    audit("ticket_exchanged", "booking", old_booking_id, f"new_booking={new_booking_id}; difference={difference}")
    flash(f"Đổi vé thành công. Chênh lệch: {difference:+,} đ. Vé mới đã được phát hành.", "success")
    return redirect(url_for("booking.ticket", booking_id=new_booking_id))


@bp.post("/cancel/<int:booking_id>")
@roles_required(*ALLOWED)
def cancel_counter_booking(booking_id):
    from cinema.services.booking import cancel_booking
    try:
        result = cancel_booking(booking_id)
        audit("counter_cancel_requested", "booking", booking_id)
        if result == "refund_requested":
            flash("Đã tiếp nhận yêu cầu hủy vé tại quầy. Quản lý cần hoàn tiền thực tế và xác nhận mã tham chiếu.", "success")
        else:
            flash("Đã hủy đơn chờ và giải phóng ghế.", "success")
    except BookingError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("staff.verify"))
