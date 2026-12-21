"""A file named "." or ".." is refused as an invalid filename (400).

``os.path.basename`` leaves both names unchanged. On local storage they join
to the agent directory itself or to its parent: the first was opened for
writing (IsADirectoryError), the second failed the containment check inside
the handler's ``try``, whose ``except Exception`` turned that 400 into a 500.
"""

import shutil
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

AGENT = "agent1"


@pytest.fixture()
def client():
    from apowerb.auth.dependencies import get_current_user
    from apowerb.routers.files import router

    app = FastAPI()
    app.include_router(router, prefix="/api")

    async def _user():
        u = MagicMock()
        u.email = "alice@example.com"
        u.user_id = 1
        u.role = "USER"
        return u

    app.dependency_overrides[get_current_user] = _user

    tmp_root = tempfile.mkdtemp(prefix="files_dot_name_")
    settings_mock = MagicMock()
    settings_mock.storage_mode = "local"
    try:
        with (
            patch(
                "apowerb.routers.files._validate_agent_ownership",
                new=AsyncMock(return_value=None),
            ),
            patch("apowerb.routers.files.uploads_dir", return_value=Path(tmp_root)),
            patch("apowerb.routers.files.get_settings", return_value=settings_mock),
        ):
            yield TestClient(app)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


@pytest.mark.parametrize("name", [".", ".."])
def test_upload_refuses_a_dot_filename_with_400(client, name):
    resp = client.post(
        "/api/files/upload",
        data={"agent_id": AGENT},
        files={"file": (name, b"hello", "text/plain")},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Invalid filename"


@pytest.mark.parametrize("name", [".", ".."])
def test_upload_complete_refuses_a_dot_filename_with_400(client, name):
    upload_id = "u1"
    chunk = client.post(
        "/api/files/upload-chunk",
        data={
            "upload_id": upload_id,
            "agent_id": AGENT,
            "chunk_index": "0",
            "total_chunks": "1",
            "filename": "note.txt",
        },
        files={"chunk": ("chunk0", b"hello", "application/octet-stream")},
    )
    assert chunk.status_code == 200, chunk.text

    resp = client.post(
        "/api/files/upload-complete",
        json={
            "upload_id": upload_id,
            "agent_id": AGENT,
            "filename": name,
            "total_chunks": 1,
        },
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Invalid filename"


def test_upload_still_accepts_an_ordinary_filename(client):
    resp = client.post(
        "/api/files/upload",
        data={"agent_id": AGENT},
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["filename"] == "notes.txt"
