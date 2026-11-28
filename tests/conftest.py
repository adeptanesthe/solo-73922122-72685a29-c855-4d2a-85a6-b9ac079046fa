import os
import tempfile

# Point the app at a throwaway database before any app module is imported.
os.environ["APP_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="fxterm-test-"), "test.db")
os.environ["SEED_DEMO"] = "false"

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app


@pytest.fixture(autouse=True)
def fresh_db():
    db.reset_db()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c
