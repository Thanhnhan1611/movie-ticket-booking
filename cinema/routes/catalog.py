from flask import Blueprint, render_template, request, abort, jsonify
from cinema.db import get_db
from cinema.services.booking import expire_holds
from datetime import datetime
from cinema.utils import now

bp = Blueprint("catalog", __name__)


@bp.get("/")
def index():
    conn = get_db()
    search = request.args.get("q", "").strip()
    genre = request.args.get("genre", "").strip()
    sql = "SELECT * FROM movies WHERE status='showing'"
    args = []
    if search:
        sql += " AND (title LIKE ? OR genre LIKE ?)"
        args.extend([f"%{search}%", f"%{search}%"])
    if genre:
        sql += " AND genre LIKE ?"
        args.append(f"%{genre}%")
    sql += " ORDER BY id DESC"
    movies = conn.execute(sql, args).fetchall()
    genres = conn.execute("SELECT DISTINCT genre FROM movies WHERE status='showing' ORDER BY genre").fetchall()
    return render_template("index.html", movies=movies, search=search, genre=genre, genres=genres)


@bp.get("/movies/<int:movie_id>")
def movie_detail(movie_id):
    conn = get_db()
    movie = conn.execute("SELECT * FROM movies WHERE id=? AND status!='hidden'", (movie_id,)).fetchone()
    if not movie:
        abort(404)
    shows = conn.execute("""SELECT s.*,r.name room_name,r.format FROM showtimes s JOIN rooms r ON r.id=s.room_id
                            WHERE s.movie_id=? AND s.status='open' AND s.starts_at>? ORDER BY s.starts_at""",
                         (movie_id, now().isoformat(timespec="minutes"))).fetchall()
    return render_template("movie.html", movie=movie, shows=shows)


@bp.get("/api/showtimes/<int:showtime_id>/seats")
def seat_state(showtime_id):
    conn = get_db()
    expire_holds(conn)
    show = conn.execute("SELECT room_id FROM showtimes WHERE id=? AND status='open'", (showtime_id,)).fetchone()
    if not show:
        abort(404)
    now_text = now().isoformat(timespec="seconds")
    rows = conn.execute("""SELECT s.label,s.seat_type,s.price_multiplier,
            CASE WHEN h.id IS NOT NULL THEN 'held' WHEN t.id IS NOT NULL THEN 'sold' ELSE 'available' END state
            FROM seats s
            LEFT JOIN seat_holds h ON h.showtime_id=? AND h.seat_label=s.label AND h.expires_at>=?
            LEFT JOIN tickets t ON t.showtime_id=? AND t.seat_label=s.label AND t.status IN ('valid','used','refund_pending')
            WHERE s.room_id=? AND s.is_active=1 ORDER BY s.row_label,s.seat_number""",
                         (showtime_id, now_text, showtime_id, show["room_id"])).fetchall()
    return jsonify({"seats": [dict(row) for row in rows], "checked_at": now_text})
