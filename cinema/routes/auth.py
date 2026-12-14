from __future__ import annotations

import hashlib
import secrets
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib.parse import urlparse

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from cinema.db import get_db
from cinema.security import audit, login_required
from cinema.utils import now, now_iso

bp = Blueprint("auth", __name__)


def _safe_next(target):
    if not target:
        return None
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or not target.startswith("/") or target.startswith("//"):
        return None
    return target


def _send_reset_email(email: str, reset_url: str):
    host = current_app.config.get("SMTP_HOST")
    if not host:
        if current_app.config.get("ENV") == "development":
            current_app.logger.warning("Password reset link for %s: %s", email, reset_url)
        return
    message = EmailMessage()
    message["Subject"] = "Đặt lại mật khẩu CINEMA"
    message["From"] = current_app.config.get("SMTP_FROM") or current_app.config.get("SMTP_USER")
    message["To"] = email
    message.set_content(f"Bạn vừa yêu cầu đặt lại mật khẩu CINEMA. Liên kết có hiệu lực trong 30 phút: {reset_url}\nNếu không phải bạn, hãy bỏ qua email này.")
    with smtplib.SMTP(host, current_app.config["SMTP_PORT"], timeout=15) as smtp:
        if current_app.config.get("SMTP_USE_TLS"):
            smtp.starttls()
        if current_app.config.get("SMTP_USER"):
            smtp.login(current_app.config["SMTP_USER"], current_app.config.get("SMTP_PASSWORD", ""))
        smtp.send_message(message)


@bp.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        phone = request.form.get("phone", "").strip() or None
        birth_date = request.form.get("date_of_birth", "").strip() or None
        try:
            if not name or len(name) > 120 or "@" not in email or len(email) > 160 or len(password) < 8:
                raise ValueError
            if birth_date:
                datetime.strptime(birth_date, "%Y-%m-%d")
                if datetime.fromisoformat(birth_date) > now():
                    raise ValueError
            get_db().execute(
                "INSERT INTO users(name,email,phone,date_of_birth,password_hash,role,created_at) VALUES(?,?,?,?,?,'customer',?)",
                (name, email, phone, birth_date, generate_password_hash(password, method="scrypt"), now_iso()),
            )
            flash("Tạo tài khoản thành công. Hãy đăng nhập.", "success")
            return redirect(url_for("auth.login"))
        except ValueError:
            flash("Thông tin chưa hợp lệ. Mật khẩu cần ít nhất 8 ký tự.", "danger")
        except Exception:
            flash("Email hoặc số điện thoại đã được sử dụng.", "danger")
    return render_template("auth.html", mode="register")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = get_db().execute("SELECT * FROM users WHERE email=? COLLATE NOCASE AND is_active=1", (email,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            audit("login", "user", user["id"])
            flash(f"Xin chào {user['name']}!", "success")
            return redirect(_safe_next(request.args.get("next")) or url_for("catalog.index"))
        flash("Email hoặc mật khẩu không chính xác.", "danger")
    return render_template("auth.html", mode="login")


@bp.post("/logout")
@login_required
def logout():
    audit("logout", "user", g.user["id"])
    session.clear()
    flash("Bạn đã đăng xuất.", "success")
    return redirect(url_for("catalog.index"))


@bp.route("/account", methods=["GET", "POST"])
@login_required
def account():
    conn = get_db()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        birth_date = request.form.get("date_of_birth", "").strip() or None
        if not name or len(name) > 120:
            flash("Họ tên không được để trống và tối đa 120 ký tự.", "danger")
        else:
            try:
                if birth_date:
                    datetime.strptime(birth_date, "%Y-%m-%d")
                    if datetime.fromisoformat(birth_date) > now():
                        raise ValueError
                conn.execute("UPDATE users SET name=?,date_of_birth=? WHERE id=?", (name, birth_date, g.user["id"]))
                audit("profile_updated", "user", g.user["id"])
                flash("Đã cập nhật hồ sơ.", "success")
                return redirect(url_for("auth.account"))
            except ValueError:
                flash("Ngày sinh không hợp lệ.", "danger")
    user = conn.execute("SELECT * FROM users WHERE id=?", (g.user["id"],)).fetchone()
    return render_template("account.html", user=user)


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        user = get_db().execute("SELECT id,email FROM users WHERE email=? COLLATE NOCASE AND is_active=1", (email,)).fetchone()
        # Same response whether an account exists or not, to reduce account enumeration.
        flash("Nếu email tồn tại, hướng dẫn đặt lại mật khẩu đã được gửi.", "success")
        if user:
            token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(token.encode()).hexdigest()
            expires = (now() + timedelta(minutes=30)).isoformat(timespec="seconds")
            get_db().execute("INSERT INTO password_resets(user_id,token_hash,expires_at,created_at) VALUES(?,?,?,?)", (user["id"], token_hash, expires, now_iso()))
            reset_url = url_for("auth.reset_password", token=token, _external=True)
            try:
                _send_reset_email(user["email"], reset_url)
            except Exception:
                current_app.logger.exception("Could not send password reset message")
        return redirect(url_for("auth.login"))
    return render_template("forgot_password.html")


@bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    reset = get_db().execute(
        "SELECT * FROM password_resets WHERE token_hash=? AND used_at IS NULL AND expires_at>=? ORDER BY id DESC LIMIT 1",
        (token_hash, now_iso()),
    ).fetchone()
    if not reset:
        flash("Liên kết đặt lại mật khẩu không hợp lệ hoặc đã hết hạn.", "danger")
        return redirect(url_for("auth.forgot_password"))
    if request.method == "POST":
        password = request.form.get("password", "")
        if len(password) < 8:
            flash("Mật khẩu cần tối thiểu 8 ký tự.", "danger")
        else:
            conn = get_db()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(password, method="scrypt"), reset["user_id"]))
            conn.execute("UPDATE password_resets SET used_at=? WHERE id=?", (now_iso(), reset["id"]))
            conn.execute("UPDATE password_resets SET used_at=? WHERE user_id=? AND used_at IS NULL", (now_iso(), reset["user_id"]))
            conn.commit()
            flash("Đã đặt lại mật khẩu. Hãy đăng nhập lại.", "success")
            return redirect(url_for("auth.login"))
    return render_template("reset_password.html")
