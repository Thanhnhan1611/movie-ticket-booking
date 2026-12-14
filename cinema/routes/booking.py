from __future__ import annotations

import base64
import io
from datetime import datetime

import qrcode
from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, url_for

from cinema.db import get_db
from cinema.security import login_required
from cinema.services.booking import BookingError, cancel_booking, create_booking, expire_holds
from cinema.utils import money, now_iso

bp = Blueprint("booking", __name__)


def _load_booking(booking_id):
    return get_db().execute(
        """SELECT b.*,s.starts_at,s.base_price,m.title movie_title,m.age_rating,r.name room_name,r.format
           FROM bookings b JOIN showtimes s ON s.id=b.showtime_id
           JOIN movies m ON m.id=s.movie_id JOIN rooms r ON r.id=s.room_id WHERE b.id=?""",
        (booking_id,),
    ).fetchone()


def _authorized(booking):
    return bool(booking and (booking["user_id"] == g.user["id"] or g.user["role"] in ("staff", "manager", "admin")))


@bp.route("/book/<int:showtime_id>", methods=["GET", "POST"])
@login_required
def book(showtime_id):
    conn = get_db()
    show = conn.execute(
        """SELECT s.*,m.title movie_title,m.duration,m.age_rating,r.id room_id,r.name room_name,
                  r.rows_count,r.cols_count,r.format
           FROM showtimes s JOIN movies m ON m.id=s.movie_id JOIN rooms r ON r.id=s.room_id
           WHERE s.id=? AND s.status='open'""",
        (showtime_id,),
    ).fetchone()
    if not show:
        abort(404)
    if request.method == "POST":
        try:
            booking_id = create_booking(
                showtime_id,
                request.form.getlist("seats"),
                user_id=g.user["id"],
                guardian_name=request.form.get("guardian_name", "").strip(),
                coupon_code=request.form.get("coupon_code", "").strip() or None,
            )
            flash("Đã giữ ghế trong 10 phút. Vui lòng hoàn tất thanh toán.", "success")
            return redirect(url_for("booking.checkout", booking_id=booking_id))
        except BookingError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("booking.book", showtime_id=showtime_id))
    expire_holds(conn)
    seats = conn.execute("SELECT * FROM seats WHERE room_id=? AND is_active=1 ORDER BY row_label,seat_number", (show["room_id"],)).fetchall()
    return render_template("booking.html", show=show, seats=seats, hold_minutes=10)


@bp.get("/checkout/<int:booking_id>")
@login_required
def checkout(booking_id):
    booking = _load_booking(booking_id)
    if not _authorized(booking):
        abort(404)
    expire_holds()
    booking = _load_booking(booking_id)
    seats = get_db().execute("SELECT * FROM booking_seats WHERE booking_id=? ORDER BY seat_label", (booking_id,)).fetchall()
    payment = get_db().execute("SELECT * FROM payments WHERE booking_id=? ORDER BY id DESC LIMIT 1", (booking_id,)).fetchone()
    return render_template("checkout.html", booking=booking, seats=seats, payment=payment, config_provider=current_app.config["PAYMENT_PROVIDER"])


@bp.post("/checkout/<int:booking_id>/pay")
@login_required
def start_payment(booking_id):
    from cinema.services.payments import PaymentError, create_payment
    booking = _load_booking(booking_id)
    if not _authorized(booking):
        abort(404)
    try:
        result = create_payment(booking)
        if result["mode"] == "mock":
            return redirect(url_for("booking.mock_payment", payment_id=result["payment_id"]))
        return redirect(result["checkout_url"])
    except PaymentError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("booking.checkout", booking_id=booking_id))


@bp.route("/payments/mock/<int:payment_id>", methods=["GET", "POST"])
@login_required
def mock_payment(payment_id):
    if current_app.config["PAYMENT_PROVIDER"] != "mock":
        abort(404)
    conn = get_db()
    payment = conn.execute(
        """SELECT p.*,b.user_id,b.id booking_id,b.status booking_status,b.total,b.hold_until
           FROM payments p JOIN bookings b ON b.id=p.booking_id WHERE p.id=? AND p.provider='mock'""",
        (payment_id,),
    ).fetchone()
    if not payment or (payment["user_id"] != g.user["id"] and g.user["role"] not in ("staff", "manager", "admin")):
        abort(404)
    if request.method == "POST":
        conn.execute("BEGIN IMMEDIATE")
        from cinema.services.booking import complete_booking_payment
        result = complete_booking_payment(conn, payment["booking_id"], payment_id, "LOCAL-MOCK-REFERENCE")
        conn.commit()
        if result in ("paid", "already_paid"):
            flash("Thanh toán mô phỏng thành công. Vé đã được phát hành.", "success")
            return redirect(url_for("booking.ticket", booking_id=payment["booking_id"]))
        flash("Không thể phát hành vé vì giao dịch cần được đối soát hoặc đã hết hạn.", "warning")
        return redirect(url_for("booking.checkout", booking_id=payment["booking_id"]))
    return render_template("mock_payment.html", payment=payment)


@bp.get("/ticket/<int:booking_id>")
@login_required
def ticket(booking_id):
    booking = _load_booking(booking_id)
    if not _authorized(booking) or booking["status"] not in ("paid", "used", "refund_requested"):
        abort(404)
    conn = get_db()
    tickets = conn.execute("SELECT * FROM tickets WHERE booking_id=? ORDER BY seat_label", (booking_id,)).fetchall()
    seats = conn.execute("SELECT * FROM booking_seats WHERE booking_id=? ORDER BY seat_label", (booking_id,)).fetchall()
    qr_codes = {}
    for row in tickets:
        verify_url = url_for("staff.verify", token=row["token"], _external=True)
        image = qrcode.make(verify_url)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        qr_codes[row["seat_label"]] = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    return render_template("ticket.html", booking=booking, seats=seats, tickets=tickets, qr_codes=qr_codes)


@bp.get("/invoice/<int:booking_id>")
@login_required
def invoice(booking_id):
    booking = _load_booking(booking_id)
    if not _authorized(booking):
        abort(404)
    invoice_row = get_db().execute("SELECT * FROM invoices WHERE booking_id=?", (booking_id,)).fetchone()
    if not invoice_row:
        abort(404)
    return render_template("invoice.html", booking=booking, invoice=invoice_row)


@bp.get("/my-bookings")
@login_required
def my_bookings():
    conn = get_db()
    expire_holds(conn)
    bookings = conn.execute(
        """SELECT b.*,m.title movie_title,s.starts_at,
                  (SELECT group_concat(bs.seat_label, ', ') FROM booking_seats bs WHERE bs.booking_id=b.id) seat_labels
           FROM bookings b JOIN showtimes s ON s.id=b.showtime_id JOIN movies m ON m.id=s.movie_id
           WHERE b.user_id=? ORDER BY b.created_at DESC""",
        (g.user["id"],),
    ).fetchall()
    return render_template("my_bookings.html", bookings=bookings)


@bp.post("/bookings/<int:booking_id>/cancel")
@login_required
def cancel(booking_id):
    try:
        result = cancel_booking(booking_id, user_id=g.user["id"])
        flash("Yêu cầu hủy vé đã được ghi nhận. Quản lý sẽ xác nhận hoàn tiền.", "success") if result == "refund_requested" else flash("Đã hủy đơn và giải phóng ghế.", "success")
    except BookingError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("booking.my_bookings"))
