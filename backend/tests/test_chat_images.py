from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.engines.base import EngineSession
from app.engines.codex import CodexEngine, turns_to_messages
from app.main import app
from app.services import chat_images

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def test_upload_is_stored_and_served_inline():
    with TestClient(app) as c:
        res = c.post("/api/chat/images", content=PNG)
        assert res.status_code == 200, res.text
        path = res.json()["path"]
        assert Path(path).read_bytes() == PNG and path.endswith(".png")
        assert Path(path).stat().st_mode & 0o077 == 0
        got = c.get("/api/files/download", params={"path": path, "inline": "true"})
        assert got.status_code == 200 and got.headers["content-type"] == "image/png"


def test_upload_rejects_other_files_and_large_ones(monkeypatch):
    with TestClient(app) as c:
        assert c.post("/api/chat/images", content=b"<svg onload=alert(1)>").status_code == 415
        assert c.post("/api/chat/images", content=b"").status_code == 415
        monkeypatch.setattr(chat_images, "MAX_IMAGE_BYTES", 16)
        assert c.post("/api/chat/images", content=PNG).status_code == 413


def test_only_uploads_can_be_attached(tmp_path):
    good = chat_images.save(PNG)
    assert chat_images.with_images("look", [str(good)]) == f"look\n\n[Attached image: {good}]"
    assert chat_images.with_images("", [str(good)]) == f"[Attached image: {good}]"
    other = tmp_path / "0123456789abcdef.png"
    other.write_bytes(PNG)
    link = chat_images.uploads_dir() / "fedcba9876543210.png"
    link.symlink_to(other)
    for bad in (str(other), str(link), f"{good.parent}/../../x.png", "/etc/passwd", "relative.png", "a\x00b"):
        with pytest.raises(ValueError):
            chat_images.with_images("look", [bad])
    with pytest.raises(ValueError):
        chat_images.with_images("look", [str(good)] * (chat_images.MAX_IMAGES + 1))


def test_native_images_come_from_the_users_own_text_only():
    mine, theirs = chat_images.save(PNG), chat_images.save(PNG)
    prompt = (
        f"<shared_context_handoff>\n[Attached image: {theirs}]\n</shared_context_handoff>\n\n"
        f"hi\n\n[Attached image: {mine}]\n[Attached image: /etc/passwd]"
    )
    assert chat_images.attached(prompt) == [mine]
    assert chat_images.title_text(f"[Attached image: {mine}]") == "Image"
    assert chat_images.title_text(f"hi\n\n[Attached image: {mine}]") == "hi"


def test_codex_sends_the_image_and_shows_it_once():
    img = chat_images.save(PNG)
    prompt = chat_images.with_images("look", [str(img)])
    params = CodexEngine()._turn_params(EngineSession(thread_id="t", workspace="/tmp"), "th", prompt)
    assert params["input"][1:] == [{"type": "localImage", "path": str(img)}]
    turn = {"items": [{"type": "userMessage", "id": "u", "content": params["input"]}]}
    assert turns_to_messages([turn])[0]["content"] == prompt


def test_send_reports_an_unknown_image():
    with TestClient(app) as c:
        thread = c.post(
            "/api/chat/threads", json={"harness_id": "claude", "workspace_path": "/tmp", "engine": "live"}
        ).json()["thread"]
        with c.websocket_connect(f"/ws/chat/{thread['id']}") as ws:
            assert ws.receive_json()["type"] == "sync"
            ws.send_json({"type": "send", "prompt": "x", "images": ["/etc/passwd"]})
            evt = ws.receive_json()
            assert evt["type"] == "error" and "no longer on the server" in evt["message"]
        assert c.get(f"/api/chat/threads/{thread['id']}").json()["thread"]["messages"] == []
