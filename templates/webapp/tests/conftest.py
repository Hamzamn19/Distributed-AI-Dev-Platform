"""Ready test setup of the generated application. Not written by the agents.

Every test gets a fresh database file of its own (never app.db), and the
`client` fixture, so a test may use the `client` of test_app.py directly or ask
for it as a parameter:

    def test_add(client):
        assert client.post("/api/<things>", json={...}).status_code == 201
"""

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the application folder

from backend import db  # noqa: E402

db.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"  # before the app creates its tables

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def tables() -> None:
    """Every test starts from an empty database with the sample data, so a test that
    leaves a table occupied or a book borrowed cannot break the next one."""
    from backend import database

    db.DB_PATH.unlink(missing_ok=True)
    database.init_db()
