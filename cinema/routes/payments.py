from flask import Blueprint, abort, current_app, flash, jsonify, redirect, url_for, request, render_template, g
from cinema import csrf
from cinema.db import get_db
from cinema.security import login_required
from cinema.services.payments import process_payos_webhook, PaymentError

bp = Blueprint("payments", __name__)


@bp.post("/webhooks/payos")
@csrf.exempt
def payos_webhook():
    payload = request.get_json(silent=True) or {}
    try:
        result = process_payos_webhook(payload)
        return jsonify({"code": "00", "desc": result, "success": True}), 200
    except PaymentError as exc:
        return jsonify({"code": "97", "desc": str(exc), "success": False}), 400


@bp.get("/payment/return/<int:booking_id>")
@login_required
def payment_return(booking_id):
    booking = get_db().execute("SELECT user_id FROM bookings WHERE id=?", (booking_id,)).fetchone()
    if not booking or (booking["user_id"] != g.user["id"] and g.user["role"] not in ("staff", "manager", "admin")):
        abort(404)
    flash("PayOS đã chuyển hướng về hệ thống. Vé chỉ được phát hành sau khi webhook hợp lệ được xác minh.", "info")
    return redirect(url_for("payments.payment_status", booking_id=booking_id))


@bp.get("/payment/cancel/<int:booking_id>")
@login_required
def payment_cancel(booking_id):
    booking = get_db().execute("SELECT user_id FROM bookings WHERE id=?", (booking_id,)).fetchone()
    if not booking or (booking["user_id"] != g.user["id"] and g.user["role"] not in ("staff", "manager", "admin")):
        abort(404)
    flash("Bạn đã quay lại từ trang thanh toán. Trạng thái giao dịch cần được xác nhận từ nhà cung cấp.", "warning")
    return redirect(url_for("booking.checkout", booking_id=booking_id))


@bp.get("/payment/status/<int:booking_id>")
@login_required
def payment_status(booking_id):
    booking = get_db().execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
    if not booking or (booking["user_id"] != g.user["id"] and g.user["role"] not in ("staff", "manager", "admin")):
        abort(404)
    return render_template("payment_status.html", booking=booking)


@bp.get("/api/bookings/<int:booking_id>/status")
@login_required
def booking_status_api(booking_id):
    booking = get_db().execute("SELECT id,user_id,status,code FROM bookings WHERE id=?", (booking_id,)).fetchone()
    if not booking or (booking["user_id"] != g.user["id"] and g.user["role"] not in ("staff", "manager", "admin")):
        return jsonify({"error": "not_found"}), 404
    return jsonify({"id": booking["id"], "status": booking["status"], "code": booking["code"]})
