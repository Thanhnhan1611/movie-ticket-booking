from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime

import requests
from flask import current_app, url_for

from cinema.db import get_db
from cinema.services.booking import complete_booking_payment, release_booking_holds
from cinema.utils import now


class PaymentError(RuntimeError):
    """A payment request or provider response could not be trusted/processed."""


def payos_signature(data: dict, checksum_key: str) -> str:
    """PayOS HMAC-SHA256 signature over sorted key=value pairs."""
    fields = []
    for key in sorted(data.keys()):
        value = data[key]
        if value is None or value in ("undefined", "null"):
            value = ""
        elif isinstance(value, bool):
            value = "true" if value else "false"
        elif isinstance(value, (list, dict)):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        else:
            value = str(value)
        fields.append(f"{key}={value}")
    message = "&".join(fields).encode("utf-8")
    return hmac.new(checksum_key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_payos_webhook(payload: dict) -> bool:
    checksum_key = current_app.config.get("PAYOS_CHECKSUM_KEY", "")
    data = payload.get("data")
    signature = payload.get("signature", "")
    if not checksum_key or not isinstance(data, dict) or not signature:
        return False
    expected = payos_signature(data, checksum_key)
    return hmac.compare_digest(expected.lower(), str(signature).lower())


def _next_order_code(conn) -> int:
    for _ in range(50):
        code = int(f"{int(time.time()) % 1_000_000:06d}{secrets.randbelow(1000):03d}")
        if not conn.execute("SELECT 1 FROM payments WHERE provider_order_code=?", (str(code),)).fetchone():
            return code
    raise PaymentError("Không tạo được mã giao dịch. Vui lòng thử lại.")


def create_payment(booking):
    conn = get_db()
    provider = current_app.config["PAYMENT_PROVIDER"].lower()
    if booking["status"] != "pending":
        raise PaymentError("Đơn đặt vé không còn ở trạng thái chờ thanh toán.")

    existing = conn.execute(
        "SELECT * FROM payments WHERE booking_id=? AND provider=? AND status IN ('pending','needs_review') ORDER BY id DESC LIMIT 1",
        (booking["id"], provider),
    ).fetchone()
    if existing:
        if existing["status"] == "needs_review":
            raise PaymentError("Giao dịch trước cần được đối soát; không tạo thêm liên kết để tránh thu tiền hai lần.")
        if provider == "mock":
            return {"mode": "mock", "payment_id": existing["id"]}
        if existing["checkout_url"]:
            return {"mode": "payos", "payment_id": existing["id"], "checkout_url": existing["checkout_url"]}
        raise PaymentError("Yêu cầu thanh toán trước đó đang được xác minh. Vui lòng không tạo giao dịch thứ hai.")

    stamp = datetime.now().isoformat(timespec="seconds")
    if provider == "mock":
        code = f"MOCK-{booking['id']}-{secrets.token_hex(4)}"
        payment_id = conn.execute(
            "INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)",
            (booking["id"], "mock", code, booking["total"], "mock", stamp, stamp),
        ).lastrowid
        return {"mode": "mock", "payment_id": payment_id}

    if provider != "payos":
        raise PaymentError("PAYMENT_PROVIDER chỉ nhận 'mock' hoặc 'payos'.")
    client_id, api_key, checksum_key = (
        current_app.config.get(name, "")
        for name in ("PAYOS_CLIENT_ID", "PAYOS_API_KEY", "PAYOS_CHECKSUM_KEY")
    )
    if not all((client_id, api_key, checksum_key)):
        raise PaymentError("Chưa cấu hình đủ ba khóa PayOS trong file .env.")

    order_code = _next_order_code(conn)
    payment_id = conn.execute(
        "INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)",
        (booking["id"], "payos", str(order_code), booking["total"], "bank_transfer", stamp, stamp),
    ).lastrowid
    base_url = current_app.config["PUBLIC_BASE_URL"].rstrip("/")
    signed_data = {
        "amount": int(booking["total"]),
        "cancelUrl": base_url + url_for("payments.payment_cancel", booking_id=booking["id"]),
        "description": f"CINEMA{booking['id']}"[:25],
        "orderCode": order_code,
        "returnUrl": base_url + url_for("payments.payment_return", booking_id=booking["id"]),
    }
    remaining_seconds = max(60, int((datetime.fromisoformat(booking["hold_until"]) - now()).total_seconds()))
    request_data = {**signed_data, "expiredAt": int(time.time()) + remaining_seconds}
    request_data["signature"] = payos_signature(signed_data, checksum_key)
    try:
        response = requests.post(
            current_app.config["PAYOS_API_URL"].rstrip("/") + "/v2/payment-requests",
            headers={"x-client-id": client_id, "x-api-key": api_key, "Content-Type": "application/json"},
            json=request_data,
            timeout=20,
        )
        response.raise_for_status()
        body = response.json()
        result = body.get("data") or {}
        if str(body.get("code")) != "00" or not result.get("checkoutUrl"):
            raise PaymentError(body.get("desc") or "PayOS không trả về liên kết thanh toán hợp lệ.")
        conn.execute(
            "UPDATE payments SET payment_link_id=?,checkout_url=?,raw_payload=?,updated_at=? WHERE id=?",
            (result.get("paymentLinkId"), result["checkoutUrl"], json.dumps(body, ensure_ascii=False), datetime.now().isoformat(timespec="seconds"), payment_id),
        )
        return {"mode": "payos", "payment_id": payment_id, "checkout_url": result["checkoutUrl"]}
    except PaymentError:
        conn.execute("UPDATE payments SET status='failed',updated_at=? WHERE id=?", (datetime.now().isoformat(timespec="seconds"), payment_id))
        raise
    except requests.RequestException as exc:
        # A timeout can happen after PayOS has accepted the request. Keep the
        # order in manual reconciliation instead of allowing a second charge.
        conn.execute(
            "UPDATE payments SET status='needs_review',raw_payload=?,updated_at=? WHERE id=?",
            (str(exc)[:1000], datetime.now().isoformat(timespec="seconds"), payment_id),
        )
        raise PaymentError("Không rõ PayOS đã nhận yêu cầu hay chưa. Giao dịch được đưa vào đối soát; không tạo yêu cầu thanh toán mới.") from exc
    except (ValueError, KeyError) as exc:
        conn.execute(
            "UPDATE payments SET status='needs_review',raw_payload=?,updated_at=? WHERE id=?",
            (str(exc)[:1000], datetime.now().isoformat(timespec="seconds"), payment_id),
        )
        raise PaymentError("Phản hồi PayOS không đầy đủ; giao dịch cần được đối soát trước khi thử lại.") from exc


def process_payos_webhook(payload: dict):
    if not verify_payos_webhook(payload):
        raise PaymentError("Chữ ký webhook PayOS không hợp lệ.")
    data = payload.get("data") or {}
    conn = get_db()
    conn.execute("BEGIN IMMEDIATE")
    payment = conn.execute(
        "SELECT * FROM payments WHERE provider='payos' AND provider_order_code=?",
        (str(data.get("orderCode", "")),),
    ).fetchone()
    if not payment:
        conn.rollback()
        raise PaymentError("Không tìm thấy giao dịch tương ứng.")
    try:
        received_amount = int(data.get("amount", -1))
    except (TypeError, ValueError):
        conn.rollback()
        raise PaymentError("Số tiền webhook không hợp lệ.")
    if received_amount != payment["amount"]:
        conn.rollback()
        raise PaymentError("Số tiền webhook không khớp giao dịch.")
    if payment["status"] == "success":
        conn.commit()
        return "already_processed"
    booking = conn.execute("SELECT status FROM bookings WHERE id=?", (payment["booking_id"],)).fetchone()
    if booking and booking["status"] in ("paid", "used", "refund_requested", "refunded", "exchanged"):
        conn.execute("UPDATE payments SET status='needs_review',provider_reference=?,raw_payload=?,updated_at=? WHERE id=?",
                     (data.get("reference"), json.dumps(payload, ensure_ascii=False), datetime.now().isoformat(timespec="seconds"), payment["id"]))
        conn.commit()
        return "needs_review"

    now_text = datetime.now().isoformat(timespec="seconds")
    raw = json.dumps(payload, ensure_ascii=False)
    if payload.get("success") is True and str(data.get("code")) == "00":
        result = complete_booking_payment(conn, payment["booking_id"], payment["id"], data.get("reference"))
        conn.execute("UPDATE payments SET raw_payload=?,updated_at=? WHERE id=?", (raw, now_text, payment["id"]))
        conn.commit()
        return result

    conn.execute("UPDATE payments SET status='failed',raw_payload=?,updated_at=? WHERE id=?", (raw, now_text, payment["id"]))
    conn.execute("UPDATE bookings SET status='payment_failed' WHERE id=? AND status='pending'", (payment["booking_id"],))
    release_booking_holds(conn, payment["booking_id"])
    conn.commit()
    return "failed"
