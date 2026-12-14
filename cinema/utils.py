from __future__ import annotations

from datetime import datetime, date
from zoneinfo import ZoneInfo
from functools import wraps
from flask import abort, g


def now():
    """Return local server time as a naive datetime, consistently used by SQLite records."""
    return datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).replace(tzinfo=None, microsecond=0)


def now_iso():
    return now().isoformat(timespec="seconds")


def money(value):
    return f"{int(value or 0):,}".replace(",", ".") + " đ"


def human_status(status):
    labels = {
        "pending": "Chờ thanh toán", "paid": "Đã thanh toán", "expired": "Hết hạn",
        "payment_failed": "Thanh toán thất bại", "cancelled": "Đã hủy",
        "payment_review": "Cần đối soát", "refund_requested": "Chờ hoàn tiền",
        "refunded": "Đã hoàn tiền", "used": "Đã sử dụng", "exchanged": "Đã đổi vé",
    }
    return labels.get(status, status or "—")


def age_on(birth_date: str | None, at: datetime) -> int | None:
    if not birth_date:
        return None
    try:
        born = date.fromisoformat(birth_date)
        day = at.date()
        return day.year - born.year - ((day.month, day.day) < (born.month, born.day))
    except (TypeError, ValueError):
        return None


def role_home(role: str) -> str:
    if role in ("admin", "manager"):
        return "/admin"
    if role == "staff":
        return "/staff"
    return "/"
