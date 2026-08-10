import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

TEST_DB = Path(tempfile.gettempdir()) / f"smartreco-test-{os.getpid()}.db"
TEST_CHROMA = Path(tempfile.gettempdir()) / f"smartreco-chroma-test-{os.getpid()}"
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"
os.environ["CHROMA_PATH"] = str(TEST_CHROMA)
os.environ["MESH_API_KEY"] = ""

from app.main import app  # noqa: E402


@pytest.fixture()
def client():
    with TestClient(app) as test_client:
        yield test_client

