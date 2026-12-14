
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from flask import Flask, g, jsonify, render_template, session, send_from_directory
from flask_wtf.csrf import CSRFProtect, CSRFError
from dotenv import load_dotenv

from cinema.db import close_db, get_db, init_db
from cinema.utils import money, human_status

csrf = CSRFProtect()


def create_app(test_config=None):
    load_dotenv()

    BASE_DIR = Path(__file__).resolve().parent.parent

    app = Flask(
        __name__,
        instance_relative_config=True,
        template_folder=str(BASE_DIR / "templates"),
        static_folder=str(BASE_DIR / "static"),
    )

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)

    app.config.from_mapping(
        SECRET_KEY=os.getenv("SECRET_KEY", "local-development-key-change-before-deploy"),
        DATABASE_PATH=os.getenv("DATABASE_PATH", os.path.join(app.instance_path, "cinema.sqlite3")),
        PAYMENT_PROVIDER=os.getenv("PAYMENT_PROVIDER", "mock").lower(),
        PAYOS_API_URL=os.getenv("PAYOS_API_URL", "https://api-merchant.payos.vn"),
        PAYOS_CLIENT_ID=os.getenv("PAYOS_CLIENT_ID", ""),
        PAYOS_API_KEY=os.getenv("PAYOS_API_KEY", ""),
        PAYOS_CHECKSUM_KEY=os.getenv("PAYOS_CHECKSUM_KEY", ""),
        PUBLIC_BASE_URL=os.getenv("PUBLIC_BASE_URL", "http://127.0.0.1:5000"),
        COOKIE_SECURE=os.getenv("COOKIE_SECURE", "0") == "1",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "0") == "1",
        PERMANENT_SESSION_LIFETIME=60 * 60 * 8,
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
        WTF_CSRF_TIME_LIMIT=60 * 60 * 4,
        SMTP_HOST=os.getenv("SMTP_HOST", ""),
        SMTP_PORT=int(os.getenv("SMTP_PORT", "587")),
        SMTP_USER=os.getenv("SMTP_USER", ""),
        SMTP_PASSWORD=os.getenv("SMTP_PASSWORD", ""),
        SMTP_FROM=os.getenv("SMTP_FROM", ""),
        SMTP_USE_TLS=os.getenv("SMTP_USE_TLS", "1") == "1",
        ENV=os.getenv("FLASK_ENV", "development"),
    )

    if test_config:
        app.config.update(test_config)

    if not app.config.get("SECRET_KEY"):
        raise RuntimeError("SECRET_KEY chưa được cấu hình.")

    if app.config.get("ENV") == "production" and str(app.config["SECRET_KEY"]).startswith("local-development"):
        raise RuntimeError("Hãy đặt SECRET_KEY mạnh trong .env trước khi chạy production.")

    csrf.init_app(app)

    from cinema.routes.auth import bp as auth_bp
    from cinema.routes.catalog import bp as catalog_bp
    from cinema.routes.booking import bp as booking_bp
    from cinema.routes.payments import bp as payments_bp
    from cinema.routes.admin import bp as admin_bp
    from cinema.routes.staff import bp as staff_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(catalog_bp)
    app.register_blueprint(booking_bp)
    app.register_blueprint(payments_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(staff_bp)

    @app.teardown_appcontext
    def _close_db(error=None):
        close_db(error)

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        return response

    @app.before_request
    def _load_user():
        if session.get("user_id"):
            g.user = get_db().execute(
                "SELECT id,name,email,phone,date_of_birth,role,is_active,points,member_tier FROM users WHERE id=? AND is_active=1",
                (session["user_id"],),
            ).fetchone()

            if g.user is None:
                session.clear()
        else:
            g.user = None

    @app.context_processor
    def _helpers():
        return {
            "money": money,
            "human_status": human_status,
            "current_year": datetime.now().year,
            "config_provider": app.config["PAYMENT_PROVIDER"],
        }

    @app.errorhandler(CSRFError)
    def _csrf_error(error):
        return render_template(
            "error.html",
            code=400,
            message="Phiên biểu mẫu đã hết hạn. Vui lòng tải lại trang và thử lại."
        ), 400

    @app.errorhandler(403)
    def _forbidden(_error):
        return render_template(
            "error.html",
            code=403,
            message="Bạn không có quyền truy cập chức năng này."
        ), 403

    @app.errorhandler(404)
    def _not_found(_error):
        return render_template(
            "error.html",
            code=404,
            message="Không tìm thấy nội dung bạn yêu cầu."
        ), 404

    @app.errorhandler(500)
    def _server_error(_error):
        return render_template(
            "error.html",
            code=500,
            message="Hệ thống gặp lỗi. Vui lòng thử lại sau."
        ), 500

    @app.get("/service-worker.js")
    def service_worker():
        response = send_from_directory(
            app.static_folder,
            "sw.js",
            mimetype="application/javascript"
        )
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/health")
    def health():
        return jsonify({
            "status": "ok",
            "app": "CINEMA",
            "payment_provider": app.config["PAYMENT_PROVIDER"]
        })

    @app.get("/openapi.json")
    def openapi():
        return jsonify({
            "openapi": "3.0.3",
            "info": {
                "title": "CINEMA Ticketing API",
                "version": "1.0.0"
            },
            "paths": {
                "/health": {
                    "get": {
                        "summary": "Health check",
                        "responses": {
                            "200": {"description": "Service is available"}
                        }
                    }
                },
                "/api/showtimes/{showtime_id}/seats": {
                    "get": {
                        "summary": "Get seat availability and current price",
                        "parameters": [{
                            "name": "showtime_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"}
                        }],
                        "responses": {
                            "200": {"description": "Seat states"}
                        }
                    }
                },
                "/api/bookings/{booking_id}/status": {
                    "get": {
                        "summary": "Get booking status (owner/staff only)",
                        "parameters": [{
                            "name": "booking_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"}
                        }],
                        "responses": {
                            "200": {"description": "Booking status"},
                            "404": {"description": "Not found"}
                        }
                    }
                },
                "/webhooks/payos": {
                    "post": {
                        "summary": "PayOS signed payment webhook",
                        "responses": {
                            "200": {"description": "Webhook accepted"},
                            "400": {"description": "Invalid signature or transaction"}
                        }
                    }
                }
            }
        })

    with app.app_context():
        init_db()

    return app
