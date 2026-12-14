from __future__ import annotations
from functools import wraps
from flask import abort, flash, g, redirect, request, url_for
from cinema.db import get_db
from cinema.utils import now_iso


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
