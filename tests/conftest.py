from __future__ import annotations

import pytest

from cinema import create_app
from cinema.db import get_db


@pytest.fixture()
def app(tmp_path):
    database = tmp_path / "test-cinema.sqlite3"
    app = create_app({
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "SECRET_KEY": "test-only-secret-key",
        "DATABASE_PATH": str(database),
        "PAYMENT_PROVIDER": "mock",
        "PUBLIC_BASE_URL": "http://localhost",
        "ENV": "testing",
    })
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def conn(app):
    with app.app_context():
        yield get_db()
