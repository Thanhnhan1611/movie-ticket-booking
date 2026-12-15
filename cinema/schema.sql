PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    phone TEXT UNIQUE,
    date_of_birth TEXT,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'customer' CHECK(role IN ('customer','staff','manager','admin')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
    points INTEGER NOT NULL DEFAULT 0 CHECK(points >= 0),
    member_tier TEXT NOT NULL DEFAULT 'Thường' CHECK(member_tier IN ('Thường','Bạc','Vàng')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS movies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    genre TEXT NOT NULL,
    duration INTEGER NOT NULL CHECK(duration > 0),
    age_rating TEXT NOT NULL DEFAULT 'P' CHECK(age_rating IN ('P','K','T13','T16','T18')),
    language TEXT NOT NULL DEFAULT 'Tiếng Việt',
    synopsis TEXT NOT NULL DEFAULT '',
    poster TEXT NOT NULL DEFAULT '',
    trailer_url TEXT NOT NULL DEFAULT '',
    release_date TEXT,
    status TEXT NOT NULL DEFAULT 'showing' CHECK(status IN ('showing','coming','hidden')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    format TEXT NOT NULL DEFAULT '2D' CHECK(format IN ('2D','3D','IMAX')),
    rows_count INTEGER NOT NULL CHECK(rows_count BETWEEN 1 AND 26),
    cols_count INTEGER NOT NULL CHECK(cols_count BETWEEN 1 AND 20),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    row_label TEXT NOT NULL,
    seat_number INTEGER NOT NULL,
    seat_type TEXT NOT NULL DEFAULT 'standard' CHECK(seat_type IN ('standard','vip','couple')),
    price_multiplier REAL NOT NULL DEFAULT 1.0 CHECK(price_multiplier > 0),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
    UNIQUE(room_id,label),
    UNIQUE(room_id,row_label,seat_number)
);

CREATE TABLE IF NOT EXISTS showtimes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    movie_id INTEGER NOT NULL REFERENCES movies(id),
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    starts_at TEXT NOT NULL,
    base_price INTEGER NOT NULL CHECK(base_price > 0),
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','cancelled','finished')),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_showtimes_movie_start ON showtimes(movie_id,starts_at);
CREATE INDEX IF NOT EXISTS idx_showtimes_room_start ON showtimes(room_id,starts_at,status);

CREATE TABLE IF NOT EXISTS coupons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE COLLATE NOCASE,
    discount_type TEXT NOT NULL CHECK(discount_type IN ('percent','fixed')),
    discount_value INTEGER NOT NULL CHECK(discount_value > 0),
    starts_at TEXT,
    ends_at TEXT,
    max_uses INTEGER,
    uses INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS holidays (
    day TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id),
    created_by INTEGER REFERENCES users(id),
    exchange_source_booking_id INTEGER REFERENCES bookings(id),
    showtime_id INTEGER NOT NULL REFERENCES showtimes(id),
    code TEXT NOT NULL UNIQUE,
    buyer_name TEXT NOT NULL,
    buyer_email TEXT,
    buyer_phone TEXT,
    buyer_birth_date TEXT,
    guardian_name TEXT,
    sales_channel TEXT NOT NULL DEFAULT 'online' CHECK(sales_channel IN ('online','counter')),
    subtotal INTEGER NOT NULL,
    discount INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL CHECK(total >= 0),
    coupon_code TEXT,
    status TEXT NOT NULL CHECK(status IN ('pending','paid','expired','payment_failed','cancelled','payment_review','refund_requested','refunded','used','exchanged')),
    created_at TEXT NOT NULL,
    hold_until TEXT NOT NULL,
    cancel_reason TEXT,
    refund_reference TEXT,
    refund_amount INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bookings_user_created ON bookings(user_id,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_bookings_status ON bookings(status);

CREATE TABLE IF NOT EXISTS booking_seats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    seat_label TEXT NOT NULL,
    unit_price INTEGER NOT NULL,
    UNIQUE(booking_id,seat_label)
);

CREATE TABLE IF NOT EXISTS seat_holds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    showtime_id INTEGER NOT NULL REFERENCES showtimes(id),
    seat_label TEXT NOT NULL,
    booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL,
    UNIQUE(showtime_id,seat_label)
);
CREATE INDEX IF NOT EXISTS idx_holds_expiry ON seat_holds(expires_at);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id INTEGER NOT NULL REFERENCES bookings(id),
    provider TEXT NOT NULL,
    provider_order_code TEXT NOT NULL UNIQUE,
    payment_link_id TEXT,
    checkout_url TEXT,
    amount INTEGER NOT NULL,
    method TEXT NOT NULL DEFAULT 'bank_transfer',
    status TEXT NOT NULL CHECK(status IN ('pending','success','failed','cancelled','needs_review')),
    provider_reference TEXT,
    raw_payload TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payments_booking ON payments(booking_id,created_at DESC);

CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id INTEGER NOT NULL REFERENCES bookings(id),
    showtime_id INTEGER NOT NULL REFERENCES showtimes(id),
    seat_label TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'valid' CHECK(status IN ('valid','used','refund_pending','cancelled')),
    used_at TEXT,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ticket_active_seat
ON tickets(showtime_id,seat_label)
WHERE status IN ('valid','used','refund_pending');
CREATE INDEX IF NOT EXISTS idx_tickets_showtime ON tickets(showtime_id,status);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id INTEGER NOT NULL UNIQUE REFERENCES bookings(id),
    invoice_number TEXT NOT NULL UNIQUE,
    buyer_name TEXT NOT NULL,
    buyer_email TEXT,
    subtotal INTEGER NOT NULL,
    discount INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL,
    payment_method TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT 'Biên nhận điện tử của hệ thống CINEMA'
);
CREATE INDEX IF NOT EXISTS idx_invoices_issued ON invoices(issued_at DESC);

CREATE TABLE IF NOT EXISTS refunds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id INTEGER NOT NULL REFERENCES bookings(id),
    amount INTEGER NOT NULL CHECK(amount >= 0),
    reference TEXT NOT NULL,
    processed_by INTEGER REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'completed',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS password_resets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id),
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER,
    details TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC);


CREATE TABLE IF NOT EXISTS exchanges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    old_booking_id INTEGER NOT NULL UNIQUE REFERENCES bookings(id),
    new_booking_id INTEGER NOT NULL UNIQUE REFERENCES bookings(id),
    amount_difference INTEGER NOT NULL DEFAULT 0,
    settlement_note TEXT NOT NULL DEFAULT '',
    processed_by INTEGER REFERENCES users(id),
    processed_at TEXT NOT NULL
);

-- Ghi nhận lần đăng nhập thất bại để giới hạn dò mật khẩu (xem cinema/security.py).
CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    ip TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_attempts_email_ip ON login_attempts(email, ip, created_at);
CREATE INDEX IF NOT EXISTS idx_login_attempts_ip ON login_attempts(ip, created_at);
