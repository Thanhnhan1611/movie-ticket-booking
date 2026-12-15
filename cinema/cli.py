from __future__ import annotations

import sqlite3

import click
from werkzeug.security import generate_password_hash

from cinema.db import get_db
from cinema.utils import now_iso


def register_cli(app):
    @app.cli.command("create-admin")
    @click.option("--email", prompt=True, help="Email đăng nhập của quản trị viên.")
    @click.option("--name", prompt=True, default="Quản trị viên", show_default=True, help="Họ tên hiển thị.")
    @click.option(
        "--password",
        prompt=True,
        hide_input=True,
        confirmation_prompt=True,
        help="Mật khẩu (tối thiểu 12 ký tự).",
    )
    def create_admin(email, name, password):
        """Tạo tài khoản quản trị viên đầu tiên (dùng khi không seed dữ liệu demo)."""
        email = email.strip().lower()
        name = name.strip()
        if "@" not in email or len(email) > 160:
            raise click.ClickException("Email không hợp lệ.")
        if not name or len(name) > 120:
            raise click.ClickException("Họ tên không được để trống và tối đa 120 ký tự.")
        if len(password) < 12 or len(password) > 128:
            raise click.ClickException("Mật khẩu cần từ 12 đến 128 ký tự.")
        try:
            get_db().execute(
                "INSERT INTO users(name,email,phone,date_of_birth,password_hash,role,created_at) "
                "VALUES(?,?,NULL,NULL,?,'admin',?)",
                (name, email, generate_password_hash(password, method="scrypt"), now_iso()),
            )
        except sqlite3.IntegrityError:
            raise click.ClickException("Email này đã tồn tại.")
        click.echo(f"Đã tạo quản trị viên {email}.")
