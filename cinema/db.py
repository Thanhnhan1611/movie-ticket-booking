from __future__ import annotations

import sqlite3
from pathlib import Path
from datetime import timedelta

from werkzeug.security import generate_password_hash
from flask import current_app, g

from cinema.utils import now, now_iso


def get_db():
    if "db" not in g:
        raw_path = current_app.config["DATABASE_PATH"]
        path = str(raw_path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        if path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        g.db = conn
    return g.db


def close_db(_error=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def _hash_password(value: str) -> str:
    return generate_password_hash(value, method="scrypt")


def init_db():
    conn = get_db()
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    conn.executescript(schema)

    defaults = {
        "hold_minutes": ("10", "Thời gian giữ ghế (phút)"),
        "max_seats_per_booking": ("8", "Số ghế tối đa trong một đơn"),
        "room_buffer_minutes": ("15", "Thời gian vệ sinh tối thiểu giữa hai suất (phút)"),
        "cancel_cutoff_hours": ("2", "Hạn cuối yêu cầu hủy/đổi vé trước giờ chiếu (giờ)"),
        "refund_percent": ("80", "Tỷ lệ hoàn tiền mặc định (%)"),
        "points_per_10000": ("1", "Điểm thành viên cho mỗi 10.000 đồng thanh toán"),
        "silver_threshold": ("500", "Điểm để đạt hạng Bạc"),
        "gold_threshold": ("1500", "Điểm để đạt hạng Vàng"),
        "format_2d_multiplier": ("1.00", "Hệ số định dạng 2D (mặc định minh họa)"),
        "format_3d_multiplier": ("1.20", "Hệ số định dạng 3D (mặc định minh họa)"),
        "format_imax_multiplier": ("1.50", "Hệ số định dạng IMAX (mặc định minh họa)"),
        "evening_multiplier": ("1.10", "Hệ số suất chiếu từ 17:00 (mặc định minh họa)"),
        "weekend_multiplier": ("1.10", "Hệ số cuối tuần/ngày lễ (mặc định minh họa)"),
    }
    for key, (value, description) in defaults.items():
        conn.execute("INSERT OR IGNORE INTO settings(key,value,description) VALUES(?,?,?)", (key, value, description))

    if current_app.config.get("SEED_DEMO_DATA", True):
        _seed_demo_data(conn)
    conn.commit()


def _seed_demo_data(conn):
    """Tài khoản, phim, phòng, suất chiếu và coupon mẫu — chỉ dùng cho local/demo."""
    if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        sample_users = [
            ("Quản trị viên", "admin@cinema.local", None, "1990-01-01", "Admin123!", "admin"),
            ("Quản lý rạp", "manager@cinema.local", None, "1992-06-15", "Manager123!", "manager"),
            ("Nhân viên quầy", "staff@cinema.local", None, "1998-04-12", "Staff123!", "staff"),
            ("Khách hàng mẫu", "user@cinema.local", "0900000001", "1998-05-20", "User123!", "customer"),
        ]
        conn.executemany(
            "INSERT INTO users(name,email,phone,date_of_birth,password_hash,role,created_at) VALUES(?,?,?,?,?,?,?)",
            [(n, e, p, dob, _hash_password(pw), role, now_iso()) for n, e, p, dob, pw, role in sample_users],
        )

    if conn.execute("SELECT COUNT(*) FROM movies").fetchone()[0] == 0:
        movies = [
            ("Hành Trình Ánh Sao", "Phiêu lưu · Khoa học viễn tưởng", 128, "T13", "Phụ đề", "Một chuyến du hành vượt giới hạn để tìm câu trả lời cho tương lai.", "https://images.unsplash.com/photo-1446776811953-b23d57bd21aa?w=900", "showing"),
            ("Thành Phố Trong Mưa", "Tâm lý · Chính kịch", 112, "T16", "Tiếng Việt", "Những cuộc gặp gỡ bất ngờ làm thay đổi cuộc đời của những con người xa lạ.", "https://images.unsplash.com/photo-1519608487953-e999c86e7455?w=900", "showing"),
            ("Biệt Đội Tí Hon", "Hoạt hình · Gia đình", 95, "P", "Lồng tiếng", "Cuộc phiêu lưu vui nhộn dành cho cả gia đình.", "https://images.unsplash.com/photo-1503454537195-1dcabb73ffb9?w=900", "showing"),
            ("Bí Ẩn Thành Phố", "Bí ẩn · Hình sự", 105, "T18", "Phụ đề", "Một vụ án bí ẩn kéo theo nhiều lựa chọn khó khăn.", "https://images.unsplash.com/photo-1519608487953-e999c86e7455?w=900", "coming"),
        ]
        conn.executemany(
            "INSERT INTO movies(title,genre,duration,age_rating,language,synopsis,poster,status,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            [(*m, now_iso()) for m in movies],
        )

    if conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0] == 0:
        for name, fmt, rows, cols in [("Phòng 01", "2D", 8, 8), ("Phòng 02", "3D", 8, 8), ("Phòng IMAX", "IMAX", 8, 8)]:
            room_id = conn.execute(
                "INSERT INTO rooms(name,format,rows_count,cols_count,created_at) VALUES(?,?,?,?,?)",
                (name, fmt, rows, cols, now_iso()),
            ).lastrowid
            seat_rows = []
            for r in range(rows):
                row_label = chr(65 + r)
                for c in range(1, cols + 1):
                    if fmt == "IMAX" and r >= rows - 2:
                        kind, mult = "vip", 1.25
                    elif r in (max(0, rows // 2 - 1), rows // 2):
                        kind, mult = "vip", 1.2
                    else:
                        kind, mult = "standard", 1.0
                    seat_rows.append((room_id, f"{row_label}{c:02d}", row_label, c, kind, mult, 1))
            conn.executemany(
                "INSERT INTO seats(room_id,label,row_label,seat_number,seat_type,price_multiplier,is_active) VALUES(?,?,?,?,?,?,?)",
                seat_rows,
            )

    if conn.execute("SELECT COUNT(*) FROM showtimes").fetchone()[0] == 0:
        movie_ids = [r[0] for r in conn.execute("SELECT id FROM movies WHERE status='showing' ORDER BY id").fetchall()]
        room_rows = conn.execute("SELECT id FROM rooms ORDER BY id").fetchall()
        base = now().replace(hour=9, minute=0)
        sample_shows = []
        # One non-overlapping show per room per day; the date is always in the future.
        for day_offset in range(1, 5):
            for room_idx, room in enumerate(room_rows):
                starts = (base + timedelta(days=day_offset)).replace(hour=10 + room_idx * 2, minute=0)
                sample_shows.append((movie_ids[(day_offset + room_idx - 1) % len(movie_ids)], room["id"], starts.isoformat(timespec="minutes"), 90000 + room_idx * 15000, "open", now_iso()))
        conn.executemany(
            "INSERT INTO showtimes(movie_id,room_id,starts_at,base_price,status,created_at) VALUES(?,?,?,?,?,?)",
            sample_shows,
        )

    if conn.execute("SELECT COUNT(*) FROM coupons").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO coupons(code,discount_type,discount_value,starts_at,ends_at,max_uses,uses,is_active,created_at) VALUES(?,?,?,?,?,?,0,1,?)",
            ("WELCOME10", "percent", 10, now().date().isoformat(), (now() + timedelta(days=365)).date().isoformat(), 500, now_iso()),
        )
