"""Regression tests cho các lỗi đã sửa và các tính năng bảo vệ bổ sung."""
from __future__ import annotations

import secrets
import sqlite3

import pytest
from werkzeug.security import check_password_hash

from cinema import create_app
from cinema.db import get_db


def make_app(tmp_path, **overrides):
    config = {
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "SECRET_KEY": "test-only-secret-key",
        "DATABASE_PATH": str(tmp_path / "hardening.sqlite3"),
        "PAYMENT_PROVIDER": "mock",
        "PUBLIC_BASE_URL": "http://localhost",
        "ENV": "testing",
    }
    config.update(overrides)
    return create_app(config)


def open_showtime_id(app):
    with app.app_context():
        return get_db().execute(
            "SELECT id FROM showtimes WHERE status='open' ORDER BY starts_at LIMIT 1"
        ).fetchone()["id"]


def attempt_login(client, email="user@cinema.local", password="User123!", ip=None):
    kwargs = {"environ_base": {"REMOTE_ADDR": ip}} if ip else {}
    return client.post("/login", data={"email": email, "password": password}, **kwargs)


# --- Lỗi 1: đường dẫn templates/static ------------------------------------------

def test_templates_and_static_are_found_from_project_root(client):
    assert client.get("/").status_code == 200
    css = client.get("/static/style.css")
    assert css.status_code == 200
    css.close()
    assert client.get("/service-worker.js").status_code == 200
    assert client.get("/login").status_code == 200


# --- Lỗi 2: khách không nhập số điện thoại vẫn đặt vé được ----------------------

def test_customer_without_phone_can_hold_seats(app, client):
    response = client.post(
        "/register",
        data={"name": "Khách Không SĐT", "email": "nophone@example.com", "password": "Password123", "date_of_birth": "1995-05-05"},
    )
    assert response.status_code == 302
    assert attempt_login(client, "nophone@example.com", "Password123").status_code == 302
    response = client.post(f"/book/{open_showtime_id(app)}", data={"seats": "A01"})
    assert response.status_code == 302
    assert "/checkout/" in response.headers["Location"]
    with app.app_context():
        row = get_db().execute("SELECT buyer_phone FROM bookings ORDER BY id DESC LIMIT 1").fetchone()
        assert row["buyer_phone"] == ""


# --- Đăng ký ---------------------------------------------------------------------

def test_register_duplicate_email_shows_clear_message(client):
    data = {"name": "A", "email": "dup@example.com", "password": "Password123"}
    assert client.post("/register", data=data).status_code == 302
    response = client.post("/register", data=data, follow_redirects=True)
    assert "Email hoặc số điện thoại đã được sử dụng" in response.get_data(as_text=True)


@pytest.mark.parametrize("phone", ["abc", "12345", "0900-xyz-123", "1" * 20])
def test_register_rejects_invalid_phone(client, phone):
    response = client.post(
        "/register",
        data={"name": "A", "email": "badphone@example.com", "password": "Password123", "phone": phone},
        follow_redirects=True,
    )
    assert "Thông tin chưa hợp lệ" in response.get_data(as_text=True)


def test_register_normalizes_phone(app, client):
    client.post(
        "/register",
        data={"name": "A", "email": "phone@example.com", "password": "Password123", "phone": "0988 123-456"},
    )
    with app.app_context():
        row = get_db().execute("SELECT phone FROM users WHERE email='phone@example.com'").fetchone()
        assert row["phone"] == "0988123456"


def test_register_rejects_overlong_password(client):
    response = client.post(
        "/register",
        data={"name": "A", "email": "long@example.com", "password": "x" * 129},
        follow_redirects=True,
    )
    assert "Thông tin chưa hợp lệ" in response.get_data(as_text=True)


# --- Giới hạn đăng nhập sai ------------------------------------------------------

def test_login_is_blocked_after_repeated_failures(client):
    for _ in range(5):
        assert attempt_login(client, password="wrong-password").status_code == 200
    # Ngay cả mật khẩu đúng cũng bị từ chối trong thời gian khóa.
    blocked = attempt_login(client)
    assert blocked.status_code == 429
    assert "quá nhiều lần" in blocked.get_data(as_text=True)


def test_login_block_is_per_ip_and_email(client):
    for _ in range(5):
        attempt_login(client, password="wrong-password", ip="10.0.0.1")
    assert attempt_login(client, ip="10.0.0.1").status_code == 429
    # Máy khác không bị ảnh hưởng, kẻ tấn công không khóa được tài khoản của người khác.
    assert attempt_login(client, ip="10.0.0.2").status_code == 302
    # Cùng IP nhưng email khác vẫn đăng nhập được.
    assert attempt_login(client, "staff@cinema.local", "Staff123!", ip="10.0.0.1").status_code == 302


def test_successful_login_resets_failure_counter(client):
    for _ in range(4):
        attempt_login(client, password="wrong-password")
    assert attempt_login(client).status_code == 302
    client.post("/logout")
    for _ in range(4):
        assert attempt_login(client, password="wrong-password").status_code == 200
    assert attempt_login(client).status_code == 302


def test_unknown_email_is_throttled_too(client):
    for _ in range(5):
        attempt_login(client, "ghost@example.com", "whatever")
    assert attempt_login(client, "ghost@example.com", "whatever").status_code == 429


def test_login_ip_wide_limit(tmp_path):
    app = make_app(tmp_path, LOGIN_MAX_ATTEMPTS=100, LOGIN_IP_MAX_ATTEMPTS=3)
    client = app.test_client()
    for i in range(3):
        attempt_login(client, f"user{i}@example.com", "x")
    assert attempt_login(client, "another@example.com", "x").status_code == 429


def test_old_failures_expire(app, client):
    for _ in range(5):
        attempt_login(client, password="wrong-password")
    with app.app_context():
        get_db().execute("UPDATE login_attempts SET created_at='2000-01-01T00:00:00'")
    assert attempt_login(client).status_code == 302


def test_proxy_headers_ignored_unless_trusted(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    client.post("/login", data={"email": "x@example.com", "password": "x"}, headers={"X-Forwarded-For": "9.9.9.9"})
    with app.app_context():
        assert get_db().execute("SELECT ip FROM login_attempts").fetchone()["ip"] == "127.0.0.1"


def test_proxy_headers_used_when_trusted(tmp_path):
    app = make_app(tmp_path, TRUSTED_PROXY_COUNT=1)
    client = app.test_client()
    client.post("/login", data={"email": "x@example.com", "password": "x"}, headers={"X-Forwarded-For": "9.9.9.9"})
    with app.app_context():
        assert get_db().execute("SELECT ip FROM login_attempts").fetchone()["ip"] == "9.9.9.9"


# --- Cấu hình production -----------------------------------------------------------

@pytest.mark.parametrize("secret", ["replace-with-a-long-random-secret", "local-development-key-change-before-deploy", "short"])
def test_production_rejects_weak_secret(tmp_path, secret):
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        make_app(tmp_path, ENV="production", SECRET_KEY=secret)


def test_staging_also_requires_strong_secret(tmp_path):
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        make_app(tmp_path, ENV="staging", SECRET_KEY="replace-with-a-long-random-secret")


def test_production_does_not_seed_demo_accounts(tmp_path):
    app = make_app(tmp_path, ENV="production", SECRET_KEY=secrets.token_hex(32))
    with app.app_context():
        conn = get_db()
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM showtimes").fetchone()[0] == 0
        # Cấu hình nghiệp vụ mặc định vẫn được tạo.
        assert conn.execute("SELECT COUNT(*) FROM settings WHERE key='hold_minutes'").fetchone()[0] == 1


def test_local_environment_still_seeds_demo_data(app, conn):
    assert conn.execute("SELECT COUNT(*) FROM users WHERE email='admin@cinema.local'").fetchone()[0] == 1


def test_demo_seed_can_be_forced_off_or_on(tmp_path):
    off = make_app(tmp_path, SEED_DEMO_DATA=False, DATABASE_PATH=str(tmp_path / "off.sqlite3"))
    with off.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    on = make_app(
        tmp_path, ENV="production", SECRET_KEY=secrets.token_hex(32), SEED_DEMO_DATA=True,
        DATABASE_PATH=str(tmp_path / "on.sqlite3"),
    )
    with on.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM users").fetchone()[0] == 4


def test_payos_in_production_requires_credentials_and_https(tmp_path):
    base = {"ENV": "production", "SECRET_KEY": secrets.token_hex(32), "PAYMENT_PROVIDER": "payos"}
    with pytest.raises(RuntimeError, match="PayOS"):
        make_app(tmp_path, **base, PUBLIC_BASE_URL="https://shop.example")
    creds = {"PAYOS_CLIENT_ID": "id", "PAYOS_API_KEY": "key", "PAYOS_CHECKSUM_KEY": "sum"}
    with pytest.raises(RuntimeError, match="HTTPS"):
        make_app(tmp_path, **base, **creds, PUBLIC_BASE_URL="http://shop.example")
    assert make_app(tmp_path, **base, **creds, PUBLIC_BASE_URL="https://shop.example") is not None


def test_unknown_payment_provider_rejected(tmp_path):
    with pytest.raises(RuntimeError, match="PAYMENT_PROVIDER"):
        make_app(tmp_path, PAYMENT_PROVIDER="stripe")


# --- Lệnh tạo admin ----------------------------------------------------------------

def test_create_admin_command(tmp_path):
    app = make_app(tmp_path, ENV="production", SECRET_KEY=secrets.token_hex(32))
    runner = app.test_cli_runner()
    result = runner.invoke(args=["create-admin", "--email", "Boss@Example.com", "--name", "Boss", "--password", "S3cure-Passw0rd!"])
    assert result.exit_code == 0, result.output
    with app.app_context():
        user = get_db().execute("SELECT * FROM users WHERE email='boss@example.com'").fetchone()
        assert user["role"] == "admin" and user["is_active"] == 1
        assert check_password_hash(user["password_hash"], "S3cure-Passw0rd!")
    # Admin mới đăng nhập được.
    client = app.test_client()
    assert attempt_login(client, "boss@example.com", "S3cure-Passw0rd!").status_code == 302


def test_create_admin_rejects_weak_password_and_duplicates(tmp_path):
    app = make_app(tmp_path, ENV="production", SECRET_KEY=secrets.token_hex(32))
    runner = app.test_cli_runner()
    weak = runner.invoke(args=["create-admin", "--email", "a@example.com", "--name", "A", "--password", "short"])
    assert weak.exit_code != 0 and "Mật khẩu" in weak.output
    ok = ["create-admin", "--email", "a@example.com", "--name", "A", "--password", "S3cure-Passw0rd!"]
    assert runner.invoke(args=ok).exit_code == 0
    duplicate = runner.invoke(args=ok)
    assert duplicate.exit_code != 0 and "đã tồn tại" in duplicate.output


def test_existing_database_gets_login_attempts_table(tmp_path):
    """Nâng cấp từ DB cũ (chưa có bảng login_attempts) phải tự tạo bảng mới."""
    path = tmp_path / "old.sqlite3"
    make_app(tmp_path, DATABASE_PATH=str(path))
    raw = sqlite3.connect(path)
    raw.execute("DROP TABLE login_attempts")
    raw.commit()
    raw.close()
    app = make_app(tmp_path, DATABASE_PATH=str(path))
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM login_attempts").fetchone()[0] == 0


# --- Quên mật khẩu -------------------------------------------------------------------

def test_reset_link_ignores_forged_host_header(client, monkeypatch):
    sent = []
    monkeypatch.setattr("cinema.routes.auth._send_reset_email", lambda to, url: sent.append((to, url)))
    client.post("/forgot-password", data={"email": "user@cinema.local"}, headers={"Host": "evil.example"})
    assert len(sent) == 1
    assert sent[0][1].startswith("http://localhost/reset-password/")
    assert "evil.example" not in sent[0][1]


def test_password_reset_requests_are_limited(app, client, monkeypatch):
    sent = []
    monkeypatch.setattr("cinema.routes.auth._send_reset_email", lambda to, url: sent.append(url))
    for _ in range(5):
        response = client.post("/forgot-password", data={"email": "user@cinema.local"})
        assert response.status_code == 302  # phản hồi giống nhau dù bị giới hạn
    assert len(sent) == 3
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM password_resets").fetchone()[0] == 3


def test_reset_password_rejects_overlong_password(client, monkeypatch):
    sent = []
    monkeypatch.setattr("cinema.routes.auth._send_reset_email", lambda to, url: sent.append(url))
    client.post("/forgot-password", data={"email": "user@cinema.local"})
    path = sent[0].replace("http://localhost", "")
    response = client.post(path, data={"password": "x" * 129}, follow_redirects=True)
    assert "từ 8 đến 128 ký tự" in response.get_data(as_text=True)
    assert attempt_login(client, password="User123!").status_code == 302  # mật khẩu cũ còn nguyên


def test_demo_credentials_hidden_outside_local(tmp_path, client):
    assert "admin@cinema.local" in client.get("/login").get_data(as_text=True)
    prod = make_app(tmp_path, ENV="production", SECRET_KEY=secrets.token_hex(32), SEED_DEMO_DATA=True)
    page = prod.test_client().get("/login").get_data(as_text=True)
    assert "admin@cinema.local" not in page and "Admin123" not in page
