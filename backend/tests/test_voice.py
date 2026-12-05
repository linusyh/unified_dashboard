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


@pytest.fixture
def speech_uninstalled(monkeypatch):
    """Make both speech servers look uninstalled and unreachable.

    Without this these tests only pass on a machine that has never run install-voice.sh. On one
    that has, they reach whichever server the live dashboard happens to be running - or start
    one, which loads a model onto a GPU from a unit test.
    """
    missing = voice_svc.voice_dir() / "no-such-venv" / "bin" / "python"
    monkeypatch.setattr(voice_svc, "_python", lambda: missing)
    monkeypatch.setattr(voice_svc, "_tts_python", lambda: missing)
    # Nothing ever listens on port 1, so the health probes refuse at once.
    monkeypatch.setattr(voice_svc, "server_url", lambda: "http://127.0.0.1:1")
    monkeypatch.setattr(voice_svc, "tts_url", lambda: "http://127.0.0.1:1")


def test_ws_reports_missing_install(speech_uninstalled):
    with client.websocket_connect("/ws/voice") as ws:
        ws.send_json({"context": ""})
        msg = ws.receive_json()
        assert msg["type"] == "error" and "install-voice" in msg["message"]


# ---- Read aloud ----------------------------------------------------------


def test_spoken_text_skips_what_should_not_be_read():
    said = voice_svc.spoken_text(
        "## Done\n"
        "Run `pytest -q` in `backend/app/services/voice_svc.py`.\n"
        "```python\nprint('do not read me')\n```\n"
        "| col | col |\n| --- | --- |\n"
        "See [the docs](https://example.com/a/b) and https://example.com/raw\n"
        "- **bold** item\n"
    )
    assert "do not read me" not in said and "```" not in said
    assert "| col |" not in said
    assert "pytest -q" in said and "voice_svc.py" in said  # short code kept, path shortened
    assert "backend/app" not in said
    assert "the docs" in said and "example.com" not in said and "link" in said
    assert "Done" in said and "**" not in said and "bold item" in said
    # Underscores inside a name are not emphasis, so voice_svc.py survives intact. A dunder
    # does lose its markers, which is what you want read aloud: "init.py", not "underscore init".
    assert voice_svc.spoken_text("see `voice_svc.py` and __init__.py") == "see voice_svc.py and init.py"
    assert voice_svc.spoken_text("a _stressed_ word") == "a stressed word"


def test_speech_segments_short_text_is_one_chunk():
    assert voice_svc.speech_segments("The build passed. Nothing is committed.") == [
        "The build passed. Nothing is committed."
    ]
    assert voice_svc.speech_segments("```\ncode only\n```") == []
    assert voice_svc.speech_segments("---") == []


def test_speech_segments_starts_small_then_packs():
    body = " ".join(f"This is sentence number {i} of the reply." for i in range(20))
    segs = voice_svc.speech_segments(body)
    assert len(segs) > 3
    assert voice_svc._cost(segs[0]) <= 80, "first chunk stays short so playback starts quickly"
    assert all(voice_svc._cost(s) <= 300 for s in segs)
    assert max(voice_svc._cost(s) for s in segs[1:]) > 80, "later chunks are packed larger"
    # Nothing is dropped or duplicated.
    assert " ".join(segs) == voice_svc.spoken_text(body)


def test_speech_segments_splits_an_overlong_sentence():
    segs = voice_svc.speech_segments("word " * 400)
    assert len(segs) > 1 and all(voice_svc._cost(s) <= 300 for s in segs)


def test_speech_segments_chinese_counts_characters_as_speech():
    segs = voice_svc.speech_segments("我已经重启了后端。" * 12)
    assert len(segs) > 1 and all(voice_svc._cost(s) <= 300 for s in segs)
    assert "".join(segs).replace(" ", "") == "我已经重启了后端。" * 12


def test_tts_settings_roundtrip_and_validation():
    assert client.put("/api/voice/tts/settings", json={"engine": "nope"}).status_code == 400
    body = client.put("/api/voice/tts/settings", json={"engine": "kokoro", "voice": "af_heart"}).json()
    assert body["engine"] == "kokoro" and body["voice"] == "af_heart"
    assert client.get("/api/voice/tts/status").json()["configured_engine"] == "kokoro"
    client.put("/api/voice/tts/settings", json={"engine": "qwen", "voice": "Ryan"})


def test_tts_plan_endpoint():
    segs = client.post("/api/voice/tts/plan", json={"text": "One. Two things here."}).json()["segments"]
    assert segs == ["One. Two things here."]


def test_tts_speak_validates_before_touching_the_gpu():
    assert client.post("/api/voice/tts/speak", json={"text": "   "}).status_code == 400
    assert client.post("/api/voice/tts/speak", json={"text": "x" * 601}).status_code == 413


def test_tts_speak_reports_missing_install(speech_uninstalled):
    resp = client.post("/api/voice/tts/speak", json={"text": "hello"})
    assert resp.status_code == 503 and "install-voice" in resp.json()["detail"]


def test_tts_settings_keep_tuning_per_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(voice_svc.settings, "data_dir", tmp_path)
    (tmp_path / "voice").mkdir()
    voice_svc.write_tts_settings("qwen", "Ryan", {"temperature": 0.55})
    voice_svc.write_tts_settings("kokoro", "bm_george", {"speed": 1.15})
    saved = voice_svc.read_tts_settings()
    assert saved == {"engine": "kokoro", "voice": "bm_george",
                     "opts": {"qwen": {"temperature": 0.55}, "kokoro": {"speed": 1.15}}}
    # Switching back must find the Qwen tuning again, not Kokoro's speed.
    voice_svc.write_tts_settings("qwen", None, None)
    assert voice_svc.tuned_opts() == {"temperature": 0.55}


def test_tts_settings_drop_junk_options(tmp_path, monkeypatch):
    monkeypatch.setattr(voice_svc.settings, "data_dir", tmp_path)
    (tmp_path / "voice").mkdir()
    saved = voice_svc.write_tts_settings("qwen", "Ryan", {"temperature": 0.5, "evil": {"a": 1}, "note": "x" * 200})
    assert saved["opts"]["qwen"] == {"temperature": 0.5}


def test_speech_segments_cut_a_long_opening_sentence_early():
    long_open = ("The dashboard reads the message aloud in order, which means the very first "
                 "chunk is the only one you ever wait for, so it is kept short. Then the rest.")
    segs = voice_svc.speech_segments(long_open)
    # The opening clause stands alone; everything after it is one chunk synthesised while it plays.
    assert len(segs) == 2
    assert segs[0] == "The dashboard reads the message aloud in order,"
    assert voice_svc._cost(segs[0]) <= 70
    assert " ".join(segs) == long_open.replace("  ", " ")
