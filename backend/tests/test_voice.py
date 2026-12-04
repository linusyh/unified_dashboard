from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.services import voice_svc

client = TestClient(app)


def test_extract_terms_keeps_technical_and_names_drops_noise():
    terms = voice_svc.extract_terms([
        "The answer is in backend/app/services/chat_store.py, see https://example.com/FooBar and commit baaa6d6.",
        "We use Tailscale with FastAPI and Qwen3 for ASR. However this is plain prose.",
    ])
    assert {"chat_store.py", "Tailscale", "FastAPI", "Qwen3", "ASR"} <= set(terms)
    assert not {"FooBar", "baaa6d6", "However", "The", "prose", "answer"} & set(terms)


def test_extract_terms_is_capped():
    assert len(voice_svc.extract_terms([" ".join(f"termX{i}" for i in range(200))])) == voice_svc.MAX_TERMS


def test_glossary_always_in_context():
    client.put("/api/voice/glossary", json={"terms": ["CachyOS", " CachyOS ", "", "xterm.js"]})
    assert client.get("/api/voice/glossary").json()["terms"] == ["CachyOS", "xterm.js"]
    ctx = client.get("/api/voice/context").json()
    assert ctx["terms"] == ["CachyOS", "xterm.js"] and "CachyOS" in ctx["text"]


def test_scores():
    assert voice_svc.word_errors("Open the file.", "open the file") == 0
    assert voice_svc.word_errors("open the file", "open a file") == pytest.approx(1 / 3)
    assert voice_svc.word_errors("打开 tmux", "打开 tmux") == 0
    assert voice_svc.term_hits("use tmux and xterm.js", "use team ux and xterm.js", ["tmux", "xterm.js", "Vite"]) == (1, 2)


def test_clip_lifecycle(monkeypatch):
    body = {"pcm_b64": base64.b64encode(b"\0\1" * 16000).decode(), "terms": ["tmux"], "summary": "s", "context": "c"}
    clip = client.post("/api/voice/clips", json=body).json()["clip"]
    assert clip["seconds"] == 1.0
    cid = clip["id"]
    client.patch(f"/api/voice/clips/{cid}", json={"reference": "open tmux"})

    async def fake(_pcm, contexts, _lang):
        assert contexts == ["", "Vocabulary: tmux.", "s", "c"]
        return ["open team ux", "open tmux", "open team ux", "open tmux"]

    monkeypatch.setattr(voice_svc, "transcribe", fake)
    results = client.post(f"/api/voice/clips/{cid}/compare").json()["clip"]["results"]
    assert [r["term_hits"] for r in results] == [0, 1, 0, 1]
    assert results[1]["wer"] == 0
    assert client.get(f"/api/voice/clips/{cid}/audio").content[:4] == b"RIFF"
    assert client.delete(f"/api/voice/clips/{cid}").status_code == 200
    assert client.get(f"/api/voice/clips/{cid}/audio").status_code == 404


@pytest.mark.parametrize("bad", ["", "!!", base64.b64encode(b"\0").decode()])
def test_bad_clip_rejected(bad):
    assert client.post("/api/voice/clips", json={"pcm_b64": bad}).status_code == 400


@pytest.mark.parametrize("bad", ["../glossary", "..", "abc", "0" * 12 + "\n", "/etc/passwd"])
def test_clip_ids_cannot_escape(bad):
    with pytest.raises(KeyError):
        voice_svc.clip_path(bad, ".wav")


def test_bad_clip_id_is_404():
    assert client.get("/api/voice/clips/nope/audio").status_code == 404


def test_ws_rejects_foreign_origin():
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/voice", headers={"origin": "https://evil.example"}):
            pass


def test_ws_reports_missing_install():
    with client.websocket_connect("/ws/voice") as ws:
        ws.send_json({"context": ""})
        msg = ws.receive_json()
        assert msg["type"] == "error" and "install-voice" in msg["message"]
