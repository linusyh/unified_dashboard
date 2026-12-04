"""Voice input: recognition context, the on-demand speech server, and saved test clips."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
import uuid
import wave
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from app.config import settings
from app.services.chat_store import chat_store

# Rare-word accuracy drops as the biasing list grows (arXiv 2608.05759): keep it short.
MAX_TERMS = 30
MAX_CONTEXT_CHARS = 1500
SAMPLE_RATE = 16000
MAX_CLIP_BYTES = 600 * SAMPLE_RATE * 2
CLIP_ID = re.compile(r"[0-9a-f]{12}")

_SERVER = Path(__file__).resolve().parents[2] / "voice_server" / "server.py"
_start_lock = asyncio.Lock()
_proc: subprocess.Popen | None = None


def voice_dir() -> Path:
    path = settings.data_dir / "voice"
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---- Context ---------------------------------------------------------------

_URL = re.compile(r"https?://\S+")
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[._\-/+][A-Za-z0-9]+)*")
_HEXISH = re.compile(r"^[0-9a-f\-]{7,}$", re.I)


def _speakable(token: str) -> str | None:
    """A path becomes its file name; hashes, long paths and noise are dropped."""
    if "/" in token:
        token = token.rsplit("/", 1)[-1]
    if not 2 < len(token) <= 32 or (_HEXISH.match(token) and any(c.isdigit() for c in token)):
        return None
    return token


def _technical(token: str) -> bool:
    return bool(
        re.search(r"[a-z][A-Z]", token)  # camelCase / PascalCase
        or re.search(r"[A-Za-z]\d|\d[A-Za-z]", token)  # Qwen3, v2
        or re.fullmatch(r"[A-Z]{2,}[a-z]?s?", token)  # ASR, APIs
        or re.search(r"\w[._]\w", token)  # foo_bar, main.py
    )


def extract_terms(texts: list[str], limit: int = MAX_TERMS) -> list[str]:
    """Technical terms, newest text first in `texts`; recent and repeated terms rank higher."""
    scores: Counter[str] = Counter()
    spelling: dict[str, str] = {}
    for age, text in enumerate(texts):
        weight = 1.0 / (1 + age * 0.25)
        seen: set[str] = set()
        body = _URL.sub(" ", text)
        for match in _TOKEN.finditer(body):
            token = _speakable(match.group())
            if not token:
                continue
            # A capital right after "word " is a name; one starting a sentence is not evidence.
            mid_sentence = re.search(r"[a-z,] $", body[max(0, match.start() - 2) : match.start()]) is not None
            proper = mid_sentence and token[0].isupper() and len(token) > 3
            if not (_technical(token) or proper):
                continue
            key = token.lower()
            spelling.setdefault(key, token)
            scores[key] += weight * (0.3 if key in seen else 1.0) * (1.0 if _technical(token) else 0.6)
            seen.add(key)
    return [spelling[k] for k, _ in scores.most_common(limit)]


def read_glossary() -> list[str]:
    path = voice_dir() / "glossary.txt"
    if not path.is_file():
        return []
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def write_glossary(terms: list[str]) -> list[str]:
    clean = list(dict.fromkeys(t.strip()[:80] for t in terms if t.strip()))[:200]
    (voice_dir() / "glossary.txt").write_text("\n".join(clean) + "\n", encoding="utf-8")
    return clean


def build_context(thread_id: str | None) -> dict[str, Any]:
    glossary = read_glossary()
    terms: list[str] = []
    summary = ""
    thread = chat_store.get_thread(thread_id) if thread_id else None
    if thread:
        msgs = [m for m in thread.get("messages") or [] if (m.get("content") or "").strip()]
        terms = extract_terms([m["content"][:6000] for m in reversed(msgs[-12:])])
        first = next((m["content"] for m in msgs if m["role"] == "user"), "")
        summary = f"A software developer is dictating to a coding agent. Topic: {thread['title']}."
        if first:
            summary += " Goal: " + " ".join(first.split())[:300]
    merged = list({t.lower(): t for t in [*terms, *glossary]}.values())
    # Glossary terms are the user's own choice: they always fit, thread terms fill the rest.
    chosen = list(dict.fromkeys([*glossary, *merged]))[: max(MAX_TERMS, len(glossary))]
    text = summary
    if chosen:
        text = (text + "\n" if text else "") + "Vocabulary: " + ", ".join(chosen) + "."
    return {"text": text[:MAX_CONTEXT_CHARS], "summary": summary, "terms": chosen}


# ---- Speech server ---------------------------------------------------------


def server_url() -> str:
    return f"http://127.0.0.1:{settings.voice_port}"


def _gpu_env() -> dict[str, str]:
    """Only the configured AMD card is visible. The ROCm build cannot drive NVIDIA GPUs at all;
    inherited CUDA/HIP filters are dropped because HIP applies them on top of ROCR's."""
    env = {k: v for k, v in os.environ.items() if k not in ("CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES")}
    return {**env, "ROCR_VISIBLE_DEVICES": settings.voice_rocm_device}


def _python() -> Path:
    return settings.data_dir / "voice" / ".venv-rocm" / "bin" / "python"


async def server_status() -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            return (await client.get(server_url() + "/health")).json()
    except (httpx.HTTPError, ValueError):
        pass
    if not _python().is_file():
        return {"status": "not_installed", "error": "Run scripts/install-voice.sh", "model": settings.voice_model}
    starting = _proc is not None and _proc.poll() is None
    return {"status": "loading" if starting else "stopped", "error": None, "model": settings.voice_model}


async def ensure_server() -> dict[str, Any]:
    """Start the speech server if it is not running. Detached: survives backend reloads."""
    global _proc
    async with _start_lock:
        status = await server_status()
        if status["status"] != "stopped":
            return status
        log = open(voice_dir() / "server.log", "ab")  # noqa: SIM115 - handed to the child
        try:
            _proc = subprocess.Popen(
                [
                    str(_python()), str(_SERVER),
                    "--port", str(settings.voice_port),
                    "--model", settings.voice_model,
                    "--idle-minutes", str(settings.voice_idle_minutes),
                ],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                cwd=str(voice_dir()), start_new_session=True, env=_gpu_env(),
            )
        finally:
            log.close()
        return {**status, "status": "loading"}


async def transcribe(pcm_b64: str, contexts: list[str], language: str | None) -> list[str]:
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
            server_url() + "/transcribe", json={"pcm_b64": pcm_b64, "contexts": contexts, "language": language}
        )
        resp.raise_for_status()
        return resp.json()["texts"]


# ---- Test clips ------------------------------------------------------------


def _clips_dir() -> Path:
    path = voice_dir() / "clips"
    path.mkdir(parents=True, exist_ok=True)
    return path


def clip_path(clip_id: str, suffix: str) -> Path:
    if not CLIP_ID.fullmatch(clip_id):
        raise KeyError(clip_id)
    return _clips_dir() / f"{clip_id}{suffix}"


def save_clip(pcm: bytes, meta: dict[str, Any]) -> dict[str, Any]:
    clip_id = uuid.uuid4().hex[:12]
    with wave.open(str(clip_path(clip_id, ".wav")), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        out.writeframes(pcm)
    clip = {**meta, "id": clip_id, "created_at": time.time(), "seconds": round(len(pcm) / 2 / SAMPLE_RATE, 1)}
    clip_path(clip_id, ".json").write_text(json.dumps(clip, ensure_ascii=False, indent=2), encoding="utf-8")
    return clip


def list_clips() -> list[dict[str, Any]]:
    clips = []
    for path in _clips_dir().glob("*.json"):
        try:
            clips.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(clips, key=lambda c: c.get("created_at", 0), reverse=True)


def read_clip(clip_id: str) -> tuple[dict[str, Any], bytes]:
    meta, wav = clip_path(clip_id, ".json"), clip_path(clip_id, ".wav")
    if not (meta.is_file() and wav.is_file()):
        raise KeyError(clip_id)
    with wave.open(str(wav), "rb") as src:
        return json.loads(meta.read_text(encoding="utf-8")), src.readframes(src.getnframes())


def update_clip(clip_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    clip, _ = read_clip(clip_id)
    clip.update(changes)
    clip_path(clip_id, ".json").write_text(json.dumps(clip, ensure_ascii=False, indent=2), encoding="utf-8")
    return clip


def delete_clip(clip_id: str) -> None:
    read_clip(clip_id)
    clip_path(clip_id, ".json").unlink()
    clip_path(clip_id, ".wav").unlink()


def term_hits(reference: str, text: str, terms: list[str]) -> tuple[int, int]:
    """How many context terms present in the reference also appear in the transcript."""
    def has(term: str, body: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(term.lower())}(?!\w)", body.lower()) is not None

    spoken = [t for t in terms if has(t, reference)]
    return sum(has(t, text) for t in spoken), len(spoken)


def word_errors(reference: str, text: str) -> float:
    """Word error rate, ignoring case and punctuation (Chinese counts per character)."""
    def words(s: str) -> list[str]:
        return re.findall(r"[一-鿿]|[^\W一-鿿]+(?:'\w+)?", s.lower())

    ref, hyp = words(reference), words(text)
    row = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        prev, row[0] = row[0], i
        for j, h in enumerate(hyp, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (r != h))
    return row[-1] / max(1, len(ref))
