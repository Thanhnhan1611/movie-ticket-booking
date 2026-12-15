from __future__ import annotations
from datetime import timedelta
from functools import wraps
from flask import abort, current_app, flash, g, redirect, request, url_for
from cinema.db import get_db
from cinema.utils import now, now_iso


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not getattr(g, "user", None):
            flash("Vui lòng đăng nhập để tiếp tục.", "warning")
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if g.user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


def audit(action, entity_type, entity_id=None, details=""):
    conn = get_db()
    user_id = g.user["id"] if getattr(g, "user", None) else None
    conn.execute(
        "INSERT INTO audit_logs(user_id,action,entity_type,entity_id,details,created_at) VALUES(?,?,?,?,?,?)",
        (user_id, action, entity_type, entity_id, str(details)[:1000], now_iso()),
    )


# --- Giới hạn đăng nhập sai --------------------------------------------------
# Khóa theo cặp (email, IP) để kẻ tấn công không thể khóa tài khoản của người khác
# từ máy khác, kèm một ngưỡng riêng theo IP để chặn việc thử nhiều email.

def client_ip() -> str:
    return (request.remote_addr or "unknown")[:64]


def _window_start() -> str:
    minutes = current_app.config["LOGIN_WINDOW_MINUTES"]
    return (now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")


def login_blocked(conn, email: str) -> bool:
    cfg = current_app.config
    since, ip, email = _window_start(), client_ip(), email[:160]
    pair = conn.execute(
        "SELECT COUNT(*) FROM login_attempts WHERE email=? AND ip=? AND created_at>=?", (email, ip, since)
    ).fetchone()[0]
    if pair >= cfg["LOGIN_MAX_ATTEMPTS"]:
        return True
    per_ip = conn.execute(
        "SELECT COUNT(*) FROM login_attempts WHERE ip=? AND created_at>=?", (ip, since)
    ).fetchone()[0]
    return per_ip >= cfg["LOGIN_IP_MAX_ATTEMPTS"]


def record_failed_login(conn, email: str) -> None:
    conn.execute(
        "INSERT INTO login_attempts(email,ip,created_at) VALUES(?,?,?)", (email[:160], client_ip(), now_iso())
    )
    # Dọn bản ghi cũ để bảng không phình to.
    conn.execute(
        "DELETE FROM login_attempts WHERE created_at<?",
        ((now() - timedelta(days=1)).isoformat(timespec="seconds"),),
    )


def clear_failed_logins(conn, email: str) -> None:
    conn.execute("DELETE FROM login_attempts WHERE email=? AND ip=?", (email[:160], client_ip()))
