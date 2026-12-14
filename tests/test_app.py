from __future__ import annotations

import json
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor

import pytest
from werkzeug.security import check_password_hash

from cinema.db import get_db
from cinema.services import booking as booking_service
from cinema.services.booking import BookingError, cancel_booking, create_booking, expire_holds, complete_booking_payment
from cinema.services.payments import PaymentError, payos_signature, process_payos_webhook
from cinema.utils import now, now_iso


def login(client, email="user@cinema.local", password="User123!"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=True)


def first_show(conn):
    return conn.execute("SELECT * FROM showtimes WHERE status='open' ORDER BY starts_at LIMIT 1").fetchone()


def test_homepage_loads(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Phim đang chiếu" in response.get_data(as_text=True)


def test_health_endpoint(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json["status"] == "ok"


def test_openapi_endpoint(client):
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert response.json["openapi"] == "3.0.3"


def test_demo_accounts_are_seeded(conn):
    users = conn.execute("SELECT email,password_hash FROM users").fetchall()
    assert len(users) >= 4
    assert check_password_hash(next(u["password_hash"] for u in users if u["email"] == "user@cinema.local"), "User123!")


def test_register_and_login(client):
    response = client.post("/register", data={"name": "Test User", "email": "new@example.com", "password": "Password123", "date_of_birth": "2000-01-01"}, follow_redirects=True)
    assert response.status_code == 200
    response = client.post("/login", data={"email": "new@example.com", "password": "Password123"}, follow_redirects=True)
    assert response.status_code == 200
    assert "Test User" in response.get_data(as_text=True)


def test_register_rejects_short_password(client):
    response = client.post("/register", data={"name": "Test", "email": "short@example.com", "password": "123"}, follow_redirects=True)
    assert "Mật khẩu cần ít nhất 8 ký tự" in response.get_data(as_text=True)


def test_login_rejects_wrong_password(client):
    response = client.post("/login", data={"email": "user@cinema.local", "password": "wrong"}, follow_redirects=True)
    assert "không chính xác" in response.get_data(as_text=True)


def test_logout_requires_login(client):
    assert client.post("/logout").status_code in (302, 401)


def test_account_requires_login(client):
    assert client.get("/account").status_code == 302


def test_catalog_search(client):
    response = client.get("/?q=Ánh Sao")
    assert response.status_code == 200
    assert "Hành Trình Ánh Sao" in response.get_data(as_text=True)


def test_movie_detail_has_showtimes(client, conn):
    show = first_show(conn)
    movie_id = show["movie_id"]
    response = client.get(f"/movies/{movie_id}")
    assert response.status_code == 200
    assert "Lịch chiếu" in response.get_data(as_text=True)


def test_admin_requires_role(client):
    login(client)
    assert client.get("/admin").status_code == 403


def test_staff_requires_role(client):
    login(client)
    assert client.get("/staff").status_code == 403


def test_customer_cannot_view_another_booking(client, conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    login(client)
    # Another customer's booking is not accessible even if its ID is guessed.
    conn.execute("UPDATE bookings SET user_id=NULL WHERE id=?", (booking_id,))
    assert client.get(f"/checkout/{booking_id}").status_code == 404


def test_seat_state_api_lists_seats(client, conn):
    show = first_show(conn)
    response = client.get(f"/api/showtimes/{show['id']}/seats")
    assert response.status_code == 200
    assert len(response.json["seats"]) > 0
    assert {seat["state"] for seat in response.json["seats"]} <= {"available", "held", "sold"}


def test_create_booking_holds_seat_for_ten_minutes(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    booking = conn.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
    assert booking["status"] == "pending"
    assert booking["hold_until"] > booking["created_at"]
    hold = conn.execute("SELECT * FROM seat_holds WHERE booking_id=?", (booking_id,)).fetchone()
    assert hold and hold["seat_label"] == "A01"
    remaining = ( __import__("datetime").datetime.fromisoformat(booking["hold_until"]) - __import__("datetime").datetime.fromisoformat(booking["created_at"]) ).total_seconds()
    assert 599 <= remaining <= 601


def test_booking_rejects_more_than_eight_seats(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    with pytest.raises(BookingError, match="tối đa 8"):
        create_booking(show["id"], [f"A{i:02}" for i in range(1, 10)], user_id=customer)


def test_booking_rejects_empty_seat_list(conn):
    show = first_show(conn)
    with pytest.raises(BookingError, match="ít nhất một ghế"):
        create_booking(show["id"], [], user_id=1)


def test_booking_rejects_duplicate_or_busy_seat(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    create_booking(show["id"], ["A01"], user_id=customer)
    with pytest.raises(BookingError, match="được người khác giữ"):
        create_booking(show["id"], ["A01"], user_id=customer)


def test_booking_rejects_invalid_seat(conn):
    show = first_show(conn)
    with pytest.raises(BookingError, match="không hợp lệ"):
        create_booking(show["id"], ["Z99"], user_id=1)


def test_booking_rejects_nine_seat_limit_from_setting(conn):
    show = first_show(conn)
    conn.execute("UPDATE settings SET value='2' WHERE key='max_seats_per_booking'")
    with pytest.raises(BookingError, match="tối đa 2"):
        create_booking(show["id"], ["A01", "A02", "A03"], user_id=1)


def test_expired_hold_releases_seat(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    conn.execute("UPDATE bookings SET hold_until=? WHERE id=?", ((now() - timedelta(minutes=1)).isoformat(timespec="seconds"), booking_id))
    assert expire_holds(conn) == 1
    booking = conn.execute("SELECT status FROM bookings WHERE id=?", (booking_id,)).fetchone()
    assert booking["status"] == "expired"
    assert conn.execute("SELECT COUNT(*) FROM seat_holds WHERE booking_id=?", (booking_id,)).fetchone()[0] == 0


def test_cancel_pending_booking_releases_hold(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    assert cancel_booking(booking_id, user_id=customer) == "cancelled"
    assert conn.execute("SELECT COUNT(*) FROM seat_holds WHERE booking_id=?", (booking_id,)).fetchone()[0] == 0


def test_cancel_rejects_other_users_booking(conn):
    show = first_show(conn)
    booking_id = create_booking(show["id"], ["A01"], user_id=1)
    with pytest.raises(BookingError, match="Không tìm thấy"):
        cancel_booking(booking_id, user_id=2)


def test_paid_booking_issues_ticket_once(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01", "A02"], user_id=customer)
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    payment_id = conn.execute("INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (booking_id, "mock", "TEST-1", booking["total"], "mock", now_iso(), now_iso())).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    assert complete_booking_payment(conn, booking_id, payment_id, "MOCK-1") == "paid"
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()[0] == 2
    assert conn.execute("SELECT status FROM payments WHERE id=?", (payment_id,)).fetchone()[0] == "success"
    conn.execute("BEGIN IMMEDIATE")
    assert complete_booking_payment(conn, booking_id, payment_id, "MOCK-1") == "already_paid"
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()[0] == 2


def test_payment_failure_does_not_issue_ticket(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    conn.execute("UPDATE bookings SET status='payment_failed' WHERE id=?", (booking_id,))
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()[0] == 0


def test_hold_expired_payment_goes_to_review(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    payment_id = conn.execute("INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (booking_id, "mock", "TEST-2", booking["total"], "mock", now_iso(), now_iso())).lastrowid
    conn.execute("UPDATE seat_holds SET expires_at=? WHERE booking_id=?", ((now() - timedelta(seconds=1)).isoformat(timespec="seconds"), booking_id))
    conn.execute("BEGIN IMMEDIATE")
    assert complete_booking_payment(conn, booking_id, payment_id, "late") == "needs_review"
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()[0] == 0


def test_coupon_discount_applied(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer, coupon_code="WELCOME10")
    booking = conn.execute("SELECT subtotal,discount,total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    assert booking["discount"] > 0
    assert booking["total"] == booking["subtotal"] - booking["discount"]


def test_coupon_rejects_unknown_code(conn):
    show = first_show(conn)
    with pytest.raises(BookingError, match="không tồn tại"):
        create_booking(show["id"], ["A01"], user_id=1, coupon_code="UNKNOWN")


def test_price_multiplier_increases_vip_price(conn):
    show = first_show(conn)
    room = conn.execute("SELECT * FROM rooms WHERE id=?", (show["room_id"],)).fetchone()
    standard = conn.execute("SELECT * FROM seats WHERE room_id=? AND seat_type='standard' LIMIT 1", (show["room_id"],)).fetchone()
    vip = conn.execute("SELECT * FROM seats WHERE room_id=? AND seat_type='vip' LIMIT 1", (show["room_id"],)).fetchone()
    if standard and vip:
        assert booking_service.calculate_seat_price(conn, show, room, vip) >= booking_service.calculate_seat_price(conn, show, room, standard)


def test_account_update_profile(client):
    login(client)
    response = client.post("/account", data={"name": "Customer Updated", "date_of_birth": "1999-01-01"}, follow_redirects=True)
    assert response.status_code == 200
    assert "Customer Updated" in response.get_data(as_text=True)


def test_booking_end_to_end_mock_payment(client, conn):
    show = first_show(conn)
    login(client)
    response = client.post(f"/book/{show['id']}", data={"seats": ["A01"]}, follow_redirects=False)
    assert response.status_code == 302
    checkout_path = response.headers["Location"]
    checkout = client.get(checkout_path)
    assert checkout.status_code == 200
    booking_id = int(checkout_path.rsplit("/", 1)[1])
    pay = client.post(f"/checkout/{booking_id}/pay", follow_redirects=False)
    assert pay.status_code == 302
    mock_path = pay.headers["Location"]
    success = client.post(mock_path, follow_redirects=False)
    assert success.status_code == 302
    ticket_response = client.get(f"/ticket/{booking_id}")
    assert ticket_response.status_code == 200
    assert "QR" in ticket_response.get_data(as_text=True)
    assert conn.execute("SELECT status FROM bookings WHERE id=?", (booking_id,)).fetchone()[0] == "paid"


def test_booking_limit_on_web_form(client, conn):
    show = first_show(conn)
    login(client)
    response = client.post(f"/book/{show['id']}", data={"seats": [f"A{i:02}" for i in range(1, 10)]}, follow_redirects=True)
    assert "tối đa 8" in response.get_data(as_text=True)


def test_my_bookings_requires_login(client):
    assert client.get("/my-bookings").status_code == 302


def test_payment_status_api_requires_login(client, conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    assert client.get(f"/api/bookings/{booking_id}/status").status_code == 302


def test_payment_status_api_for_owner(client, conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    login(client)
    response = client.get(f"/api/bookings/{booking_id}/status")
    assert response.status_code == 200
    assert response.json["status"] == "pending"


def test_admin_dashboard_for_admin(client):
    login(client, "admin@cinema.local", "Admin123!")
    response = client.get("/admin")
    assert response.status_code == 200
    assert "Quản trị rạp" in response.get_data(as_text=True)


def test_staff_dashboard_for_staff(client):
    login(client, "staff@cinema.local", "Staff123!")
    assert client.get("/staff").status_code == 200


def test_staff_can_verify_unknown_ticket(client):
    login(client, "staff@cinema.local", "Staff123!")
    response = client.post("/staff/verify", data={"code": "UNKNOWN"})
    assert response.status_code == 200
    assert "Không tìm thấy vé" in response.get_data(as_text=True)


def test_payos_signature_is_deterministic():
    first = payos_signature({"amount": 1000, "orderCode": 123, "description": "TEST"}, "secret")
    second = payos_signature({"description": "TEST", "orderCode": 123, "amount": 1000}, "secret")
    assert first == second


def test_payos_webhook_invalid_signature_rejected(app):
    with app.app_context():
        app.config["PAYOS_CHECKSUM_KEY"] = "checksum"
        with pytest.raises(PaymentError, match="Chữ ký"):
            process_payos_webhook({"data": {"orderCode": "111", "amount": 1000}, "signature": "bad", "success": True})


def test_payos_webhook_confirms_transaction_once(app, conn):
    app.config["PAYOS_CHECKSUM_KEY"] = "checksum"
    app.config["PAYMENT_PROVIDER"] = "payos"
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    order_code = "99112233"
    conn.execute("INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (booking_id, "payos", order_code, booking["total"], "bank_transfer", now_iso(), now_iso()))
    payload = {"code": "00", "desc": "success", "success": True, "data": {"orderCode": int(order_code), "amount": booking["total"], "code": "00", "reference": "PAYOS-REF"}}
    payload["signature"] = payos_signature(payload["data"], "checksum")
    assert process_payos_webhook(payload) == "paid"
    assert process_payos_webhook(payload) == "already_processed"
    assert conn.execute("SELECT status FROM bookings WHERE id=?", (booking_id,)).fetchone()[0] == "paid"
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()[0] == 1


def test_payos_webhook_amount_mismatch_rejected(app, conn):
    app.config["PAYOS_CHECKSUM_KEY"] = "checksum"
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    order_code = "88112233"
    conn.execute("INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (booking_id, "payos", order_code, booking["total"], "bank_transfer", now_iso(), now_iso()))
    data = {"orderCode": int(order_code), "amount": booking["total"] + 1000, "code": "00"}
    payload = {"success": True, "data": data, "signature": payos_signature(data, "checksum")}
    with pytest.raises(PaymentError, match="Số tiền"):
        process_payos_webhook(payload)


def test_room_schedule_conflict_rejects_under_fifteen_minutes(conn):
    from cinema.routes.admin import _schedule_conflict
    show = first_show(conn)
    movie = conn.execute("SELECT duration FROM movies WHERE id=?", (show["movie_id"],)).fetchone()
    old_start = __import__("datetime").datetime.fromisoformat(show["starts_at"])
    attempted = old_start + timedelta(minutes=movie["duration"] + 14)
    assert _schedule_conflict(conn, show["room_id"], attempted, 100) is True


def test_room_schedule_allows_exact_fifteen_minute_gap(conn):
    from cinema.routes.admin import _schedule_conflict
    show = first_show(conn)
    movie = conn.execute("SELECT duration FROM movies WHERE id=?", (show["movie_id"],)).fetchone()
    old_start = __import__("datetime").datetime.fromisoformat(show["starts_at"])
    attempted = old_start + timedelta(minutes=movie["duration"] + 15)
    assert _schedule_conflict(conn, show["room_id"], attempted, 100) is False


def test_account_recovery_page(client):
    assert client.get("/forgot-password").status_code == 200


def test_ticket_lookup_route_requires_staff(client):
    login(client)
    assert client.get("/staff/verify").status_code == 403


def test_no_secret_headers_missing(client):
    response = client.get("/")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"


def test_concurrent_attempts_only_one_can_hold_same_seat(app, conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    showtime_id = show["id"]

    def attempt():
        with app.app_context():
            try:
                return create_booking(showtime_id, ["B01"], user_id=customer)
            except BookingError:
                return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: attempt(), range(2)))
    assert sum(value is not None for value in outcomes) == 1
    assert conn.execute("SELECT COUNT(*) FROM seat_holds WHERE showtime_id=? AND seat_label='B01'", (showtime_id,)).fetchone()[0] == 1


def test_cancel_paid_booking_inside_two_hours_rejected(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["C01"], user_id=customer)
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    payment_id = conn.execute("INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (booking_id, "mock", "TEST-CANCEL", booking["total"], "mock", now_iso(), now_iso())).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    complete_booking_payment(conn, booking_id, payment_id, "MOCK-CANCEL")
    conn.commit()
    conn.execute("UPDATE showtimes SET starts_at=? WHERE id=?", ((now() + timedelta(hours=1)).isoformat(timespec="minutes"), show["id"]))
    with pytest.raises(BookingError, match="ít nhất 2 tiếng"):
        cancel_booking(booking_id, user_id=customer)


def test_cancel_paid_booking_requests_refund_before_cutoff(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["D01"], user_id=customer)
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    payment_id = conn.execute("INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (booking_id, "mock", "TEST-REFUND", booking["total"], "mock", now_iso(), now_iso())).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    complete_booking_payment(conn, booking_id, payment_id, "MOCK-REFUND")
    conn.commit()
    conn.execute("UPDATE showtimes SET starts_at=? WHERE id=?", ((now() + timedelta(hours=3)).isoformat(timespec="minutes"), show["id"]))
    assert cancel_booking(booking_id, user_id=customer) == "refund_requested"
    status = conn.execute("SELECT status FROM bookings WHERE id=?", (booking_id,)).fetchone()[0]
    assert status == "refund_requested"
    assert conn.execute("SELECT status FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()[0] == "refund_pending"


def test_confirm_refund_completes_and_invalidates_ticket(conn):
    from cinema.services.booking import confirm_refund
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["E01"], user_id=customer)
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    payment_id = conn.execute("INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (booking_id, "mock", "TEST-REFUND2", booking["total"], "mock", now_iso(), now_iso())).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    complete_booking_payment(conn, booking_id, payment_id, "MOCK-REFUND2")
    conn.commit()
    conn.execute("UPDATE showtimes SET starts_at=? WHERE id=?", ((now() + timedelta(hours=3)).isoformat(timespec="minutes"), show["id"]))
    cancel_booking(booking_id, user_id=customer)
    assert confirm_refund(booking_id, "BANK-REF-001", processed_by=2) is True
    assert conn.execute("SELECT status FROM bookings WHERE id=?", (booking_id,)).fetchone()[0] == "refunded"
    assert conn.execute("SELECT status FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()[0] == "cancelled"


def test_age_gate_blocks_underage_t18(conn):
    show = first_show(conn)
    conn.execute("UPDATE movies SET age_rating='T18' WHERE id=?", (show["movie_id"],))
    conn.execute("UPDATE users SET date_of_birth='2015-01-01' WHERE email='user@cinema.local'")
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    with pytest.raises(BookingError, match="T18"):
        create_booking(show["id"], ["F01"], user_id=customer)


def test_age_rating_k_requires_guardian_for_under_thirteen(conn):
    show = first_show(conn)
    conn.execute("UPDATE movies SET age_rating='K' WHERE id=?", (show["movie_id"],))
    conn.execute("UPDATE users SET date_of_birth='2015-01-01' WHERE email='user@cinema.local'")
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    with pytest.raises(BookingError, match="người giám hộ"):
        create_booking(show["id"], ["F02"], user_id=customer)
    booking_id = create_booking(show["id"], ["F03"], user_id=customer, guardian_name="Người giám hộ")
    assert booking_id > 0


def test_coupon_expired_is_rejected(conn):
    show = first_show(conn)
    conn.execute("UPDATE coupons SET ends_at=? WHERE code='WELCOME10'", ((now() - timedelta(days=1)).date().isoformat(),))
    with pytest.raises(BookingError, match="hết hạn"):
        create_booking(show["id"], ["G01"], user_id=1, coupon_code="WELCOME10")


def test_membership_points_awarded_after_successful_payment(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id,points FROM users WHERE email='user@cinema.local'").fetchone()
    booking_id = create_booking(show["id"], ["G02", "G03"], user_id=customer["id"])
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    payment_id = conn.execute("INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (booking_id, "mock", "TEST-POINTS", booking["total"], "mock", now_iso(), now_iso())).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    complete_booking_payment(conn, booking_id, payment_id, "MOCK-POINTS")
    conn.commit()
    after = conn.execute("SELECT points FROM users WHERE id=?", (customer["id"],)).fetchone()["points"]
    assert after >= customer["points"]


def test_login_redirect_rejects_external_next(client):
    response = client.post("/login?next=https://evil.example", data={"email": "user@cinema.local", "password": "User123!"})
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/")


def test_public_status_does_not_leak_booking(client, conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["H01"], user_id=customer)
    response = client.get(f"/payment/status/{booking_id}")
    assert response.status_code == 302


def test_payment_webhook_is_exempt_from_browser_csrf(app, client):
    response = client.post("/webhooks/payos", json={"data": {}, "signature": "bad"})
    assert response.status_code == 400


def test_cancel_endpoint_requires_login(client):
    assert client.post("/bookings/1/cancel").status_code == 302


def test_movie_not_found(client):
    assert client.get("/movies/999999").status_code == 404


def test_admin_can_create_coupon(client):
    login(client, "manager@cinema.local", "Manager123!")
    response = client.post("/admin/coupons", data={"code": "SUMMER20", "discount_type": "percent", "discount_value": "20", "max_uses": "30"}, follow_redirects=True)
    assert response.status_code == 200
    assert "SUMMER20" in response.get_data(as_text=True)


def test_customer_cannot_change_admin_role(client):
    login(client)
    assert client.post("/admin/users/2/role", data={"role": "admin"}).status_code == 403


def test_admin_can_create_movie(client, conn):
    login(client, "admin@cinema.local", "Admin123!")
    response = client.post("/admin/movies", data={"title": "Phim kiểm thử", "genre": "Drama", "duration": "100", "age_rating": "P", "language": "Tiếng Việt", "status": "showing"}, follow_redirects=True)
    assert response.status_code == 200
    assert conn.execute("SELECT 1 FROM movies WHERE title='Phim kiểm thử'").fetchone()


def test_admin_can_create_room_and_seats(client, conn):
    login(client, "manager@cinema.local", "Manager123!")
    response = client.post("/admin/rooms", data={"name": "Phòng kiểm thử", "format": "2D", "rows_count": "3", "cols_count": "4"}, follow_redirects=True)
    assert response.status_code == 200
    room = conn.execute("SELECT id FROM rooms WHERE name='Phòng kiểm thử'").fetchone()
    assert room
    assert conn.execute("SELECT COUNT(*) FROM seats WHERE room_id=?", (room["id"],)).fetchone()[0] == 12


def test_admin_can_update_settings(client, conn):
    login(client, "admin@cinema.local", "Admin123!")
    response = client.post("/admin/settings", data={"hold_minutes": "12", "room_buffer_minutes": "15", "max_seats_per_booking": "8"}, follow_redirects=True)
    assert response.status_code == 200
    assert conn.execute("SELECT value FROM settings WHERE key='hold_minutes'").fetchone()[0] == "12"


def test_admin_can_manage_seat_type(client, conn):
    login(client, "manager@cinema.local", "Manager123!")
    room = conn.execute("SELECT id FROM rooms ORDER BY id LIMIT 1").fetchone()
    response = client.post(f"/admin/rooms/{room['id']}/seats/A01", data={"seat_type": "vip"}, follow_redirects=True)
    assert response.status_code == 200
    assert conn.execute("SELECT seat_type FROM seats WHERE room_id=? AND label='A01'", (room["id"],)).fetchone()[0] == "vip"


def test_admin_cancel_showtime_when_no_tickets(client, conn):
    login(client, "manager@cinema.local", "Manager123!")
    show = first_show(conn)
    response = client.post(f"/admin/showtimes/{show['id']}/cancel", follow_redirects=True)
    assert response.status_code == 200
    assert conn.execute("SELECT status FROM showtimes WHERE id=?", (show["id"],)).fetchone()[0] == "cancelled"


def test_showtime_creation_rejects_conflicting_schedule(client, conn):
    login(client, "manager@cinema.local", "Manager123!")
    show = first_show(conn)
    movie = conn.execute("SELECT duration FROM movies WHERE id=?", (show["movie_id"],)).fetchone()
    starts = __import__("datetime").datetime.fromisoformat(show["starts_at"]) + timedelta(minutes=movie["duration"] + 5)
    count_before = conn.execute("SELECT COUNT(*) FROM showtimes WHERE room_id=?", (show["room_id"],)).fetchone()[0]
    response = client.post("/admin/showtimes", data={"movie_id": str(show["movie_id"]), "room_id": str(show["room_id"]), "starts_at": starts.isoformat(timespec="minutes"), "base_price": "90000"}, follow_redirects=True)
    assert response.status_code == 200
    count_after = conn.execute("SELECT COUNT(*) FROM showtimes WHERE room_id=?", (show["room_id"],)).fetchone()[0]
    assert count_after == count_before


def test_admin_can_add_holiday(client, conn):
    login(client, "manager@cinema.local", "Manager123!")
    day = (now() + timedelta(days=90)).date().isoformat()
    response = client.post("/admin/holidays", data={"day": day, "name": "Ngày lễ thử"}, follow_redirects=True)
    assert response.status_code == 200
    assert conn.execute("SELECT 1 FROM holidays WHERE day=?", (day,)).fetchone()


def test_staff_can_sell_cash_and_generate_ticket(client, conn):
    show = first_show(conn)
    login(client, "staff@cinema.local", "Staff123!")
    response = client.post(f"/staff/sell/{show['id']}", data={"buyer_name": "Walk-in guest", "buyer_birth_date": "1990-01-01", "seats": ["A01"]}, follow_redirects=False)
    assert response.status_code == 302
    booking_id = int(response.headers["Location"].rsplit("/", 1)[1])
    assert conn.execute("SELECT status FROM bookings WHERE id=?", (booking_id,)).fetchone()[0] == "paid"
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()[0] == 1


def test_staff_can_mark_ticket_used(client, conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    payment_id = conn.execute("INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (booking_id, "mock", "TEST-USED", booking["total"], "mock", now_iso(), now_iso())).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    complete_booking_payment(conn, booking_id, payment_id, "MOCK-USED")
    conn.commit()
    ticket = conn.execute("SELECT * FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()
    conn.execute("UPDATE showtimes SET starts_at=? WHERE id=?", ((now() - timedelta(minutes=10)).isoformat(timespec="minutes"), show["id"]))
    login(client, "staff@cinema.local", "Staff123!")
    response = client.post(f"/staff/verify/{ticket['id']}/use", follow_redirects=True)
    assert response.status_code == 200
    assert conn.execute("SELECT status FROM tickets WHERE id=?", (ticket["id"],)).fetchone()[0] == "used"


def test_qr_ticket_html_contains_image(client, conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A01"], user_id=customer)
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    payment_id = conn.execute("INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)", (booking_id, "mock", "TEST-QR", booking["total"], "mock", now_iso(), now_iso())).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    complete_booking_payment(conn, booking_id, payment_id, "MOCK-QR")
    conn.commit()
    login(client)
    response = client.get(f"/ticket/{booking_id}")
    assert response.status_code == 200
    assert "data:image/png;base64" in response.get_data(as_text=True)


def test_service_worker_is_available_at_root_scope(client):
    response = client.get("/service-worker.js")
    assert response.status_code == 200
    assert response.headers["Service-Worker-Allowed"] == "/"
    assert "cinema-static-v2" in response.get_data(as_text=True)


def test_staff_can_exchange_ticket_and_old_ticket_is_invalidated(client, conn):
    source_show = first_show(conn)
    future_shows = conn.execute(
        "SELECT * FROM showtimes WHERE id!=? AND starts_at>? ORDER BY starts_at",
        (source_show["id"], now_iso()),
    ).fetchall()
    assert future_shows
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    old_id = create_booking(source_show["id"], ["A01"], user_id=customer)
    old_total = conn.execute("SELECT total FROM bookings WHERE id=?", (old_id,)).fetchone()[0]
    pay_id = conn.execute(
        "INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)",
        (old_id, "mock", "TEST-EXCHANGE-OLD", old_total, "mock", now_iso(), now_iso()),
    ).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    complete_booking_payment(conn, old_id, pay_id, "OLD-PAID")
    conn.commit()

    login(client, "staff@cinema.local", "Staff123!")
    response = client.post(
        f"/staff/exchange/{old_id}",
        data={"showtime_id": future_shows[0]["id"], "seats": ["A01"]},
    )
    assert response.status_code == 302
    location = response.headers["Location"]
    import re
    match = re.search(r"new_booking_id=(\d+)", location)
    assert match
    new_id = int(match.group(1))
    response = client.post(
        f"/staff/exchange/{old_id}/{new_id}/confirm",
        data={"settlement_confirmed": "yes"},
        follow_redirects=True,
    )
    assert "Đổi vé thành công" in response.get_data(as_text=True)
    assert conn.execute("SELECT status FROM bookings WHERE id=?", (old_id,)).fetchone()[0] == "exchanged"
    assert conn.execute("SELECT status FROM bookings WHERE id=?", (new_id,)).fetchone()[0] == "paid"
    assert conn.execute("SELECT status FROM tickets WHERE booking_id=?", (old_id,)).fetchone()[0] == "cancelled"
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE booking_id=? AND status='valid'", (new_id,)).fetchone()[0] == 1


def test_late_payment_after_expiry_goes_to_manual_review(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["H02"], user_id=customer)
    booking = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()
    payment_id = conn.execute(
        "INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)",
        (booking_id, "payos", "LATE-PAY-001", booking["total"], "bank_transfer", now_iso(), now_iso()),
    ).lastrowid
    conn.execute("UPDATE bookings SET status='expired' WHERE id=?", (booking_id,))
    conn.execute("DELETE FROM seat_holds WHERE booking_id=?", (booking_id,))
    conn.execute("BEGIN IMMEDIATE")
    result = complete_booking_payment(conn, booking_id, payment_id, "LATE-REFERENCE")
    conn.commit()
    assert result == "needs_review"
    assert conn.execute("SELECT status FROM bookings WHERE id=?", (booking_id,)).fetchone()[0] == "payment_review"
    assert conn.execute("SELECT status FROM payments WHERE id=?", (payment_id,)).fetchone()[0] == "needs_review"
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()[0] == 0


def test_cancel_booking_rejects_when_any_ticket_already_used(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["H03", "H04"], user_id=customer)
    total = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()[0]
    payment_id = conn.execute(
        "INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)",
        (booking_id, "mock", "PARTIAL-USE-001", total, "mock", now_iso(), now_iso()),
    ).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    complete_booking_payment(conn, booking_id, payment_id, "PARTIAL-USE")
    conn.commit()
    conn.execute("UPDATE tickets SET status='used' WHERE booking_id=? AND seat_label='H03'", (booking_id,))
    with pytest.raises(BookingError, match="đã sử dụng"):
        cancel_booking(booking_id, user_id=customer)


def test_ticket_issue_conflict_releases_remaining_seat_holds(conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["H05"], user_id=customer)
    total = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()[0]
    payment_id = conn.execute(
        "INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)",
        (booking_id, "mock", "ISSUE-CONFLICT-001", total, "mock", now_iso(), now_iso()),
    ).lastrowid
    # Simulate a concurrent/legacy active ticket winning before ticket issuance.
    external_booking_id = create_booking(show["id"], ["H06"], user_id=customer)
    conn.execute("INSERT INTO tickets(booking_id,showtime_id,seat_label,token,status,created_at) VALUES(?,?,?,?, 'valid',?)",
                 (external_booking_id, show["id"], "H05", "EXTERNAL-CONFLICT-TOKEN", now_iso()))
    conn.execute("BEGIN IMMEDIATE")
    result = complete_booking_payment(conn, booking_id, payment_id, "MOCK-CONFLICT")
    conn.commit()
    assert result == "needs_review"
    assert conn.execute("SELECT status FROM bookings WHERE id=?", (booking_id,)).fetchone()[0] == "payment_review"
    assert conn.execute("SELECT COUNT(*) FROM seat_holds WHERE booking_id=?", (booking_id,)).fetchone()[0] == 0


def test_demo_room_seed_includes_eight_rows(conn):
    room_ids = [row["id"] for row in conn.execute("SELECT id FROM rooms").fetchall()]
    for room_id in room_ids:
        assert conn.execute("SELECT COUNT(*) FROM seats WHERE room_id=?", (room_id,)).fetchone()[0] == 64
        assert conn.execute("SELECT COUNT(*) FROM seats WHERE room_id=? AND label='H08'", (room_id,)).fetchone()[0] == 1


def test_staff_can_request_cancel_for_paid_order_at_counter(client, conn):
    show = first_show(conn)
    customer = conn.execute("SELECT id FROM users WHERE email='user@cinema.local'").fetchone()["id"]
    booking_id = create_booking(show["id"], ["A02"], user_id=customer)
    total = conn.execute("SELECT total FROM bookings WHERE id=?", (booking_id,)).fetchone()[0]
    payment_id = conn.execute(
        "INSERT INTO payments(booking_id,provider,provider_order_code,amount,method,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)",
        (booking_id, "mock", "STAFF-CANCEL-001", total, "mock", now_iso(), now_iso()),
    ).lastrowid
    conn.execute("BEGIN IMMEDIATE")
    complete_booking_payment(conn, booking_id, payment_id, "STAFF-CANCEL")
    conn.commit()
    login(client, "staff@cinema.local", "Staff123!")
    response = client.post(f"/staff/cancel/{booking_id}", follow_redirects=True)
    assert response.status_code == 200
    assert conn.execute("SELECT status FROM bookings WHERE id=?", (booking_id,)).fetchone()[0] == "refund_requested"
    assert conn.execute("SELECT status FROM tickets WHERE booking_id=?", (booking_id,)).fetchone()[0] == "refund_pending"
