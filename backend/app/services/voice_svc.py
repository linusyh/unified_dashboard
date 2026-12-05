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
_TTS_SERVER = Path(__file__).resolve().parents[2] / "voice_server" / "tts_server.py"
_start_lock = asyncio.Lock()
_tts_lock = asyncio.Lock()
_proc: subprocess.Popen | None = None
_tts_proc: subprocess.Popen | None = None

TTS_ENGINES = ("qwen", "kokoro")
MAX_SPEAK_CHARS = 600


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


def _base_env(venv: Path) -> dict[str, str]:
    """A clean environment for a model server that runs in its own virtualenv.

    The backend is itself started through `uv run`, which exports VIRTUAL_ENV. A child that
    inherits it looks like it belongs to the backend's venv, and anything that installs a package
    at run time installs it into the wrong Python: Kokoro's phonemiser does exactly that with
    spaCy's en_core_web_sm, then fails to import what it just installed. Point the variables at
    the venv the child is actually running from, and drop the paths that would shadow it.
    """
    drop = {"PYTHONPATH", "PYTHONHOME", "UV_PROJECT_ENVIRONMENT", "CONDA_PREFIX",
            "CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES"}
    env = {k: v for k, v in os.environ.items() if k not in drop}
    root = venv.parent.parent  # .../bin/python -> .../
    env["VIRTUAL_ENV"] = str(root)
    env["PATH"] = os.pathsep.join([str(root / "bin"), env.get("PATH", "")])
    return env


def _gpu_env() -> dict[str, str]:
    """Only the configured AMD card is visible. The ROCm build cannot drive NVIDIA GPUs at all;
    inherited CUDA/HIP filters are dropped because HIP applies them on top of ROCR's."""
    return {**_base_env(_python()), "ROCR_VISIBLE_DEVICES": settings.voice_rocm_device}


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


# ---- Read aloud -----------------------------------------------------------

_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_INDENTED_CODE = re.compile(r"^(?: {4}|\t)\S.*$", re.M)
_TABLE_ROW = re.compile(r"^\s*\|.*$", re.M)
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_BARE_URL = re.compile(r"<?https?://\S+>?")
_INLINE_CODE = re.compile(r"`([^`]+)`")
_PATHISH = re.compile(r"(?<![\w/])[\w.\-]*(?:/[\w.\-]+){2,}/?")
# Emphasis is only stripped where it really wraps text, so voice_svc.py and __init__.py survive.
_BOLD = re.compile(r"(?<!\w)\*\*(?!\s)(.+?)(?<!\s)\*\*(?!\w)", re.S)
_BOLD_U = re.compile(r"(?<![\w_])__(?!\s)(.+?)(?<!\s)__(?![\w_])", re.S)
_STRIKE = re.compile(r"(?<!~)~~(?!\s)(.+?)(?<!\s)~~(?!~)", re.S)
_STAR = re.compile(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])")
_UNDER = re.compile(r"(?<![\w_])_(?!\s)([^_\n]+?)(?<!\s)_(?![\w_])")
_LEADING = re.compile(r"^\s{0,3}(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s*|>\s*)", re.M)
_SENTENCE_END = re.compile(r"(?<=[.!?;:])\s+|(?<=[。！？；：])|\n{2,}")
_CLAUSE = re.compile(r"(?<=[,，、])\s*")


def _speakable_inline(match: re.Match) -> str:
    """Read short inline code (a flag, a name); drop a long snippet rather than spell it out."""
    body = match.group(1).strip()
    if len(body) > 40 or body.count(" ") > 6:
        return " "
    return _PATHISH.sub(lambda m: m.group().rstrip("/").rsplit("/", 1)[-1], body)


def spoken_text(text: str) -> str:
    """Markdown as it should be read aloud: code, tables and URLs are skipped, not spelled out."""
    out = _FENCE.sub(" ", text or "")
    out = _TABLE_ROW.sub(" ", out)
    out = _INDENTED_CODE.sub(" ", out)
    out = _IMAGE.sub(r"\1", out)
    out = _LINK.sub(r"\1", out)
    out = _BARE_URL.sub(" link ", out)
    out = _INLINE_CODE.sub(_speakable_inline, out)
    out = _PATHISH.sub(lambda m: m.group().rstrip("/").rsplit("/", 1)[-1], out)
    out = _LEADING.sub("", out)
    for _ in range(2):  # nested emphasis, e.g. **bold _and_ italic**
        for pattern in (_BOLD, _BOLD_U, _STRIKE):
            out = pattern.sub(r"\1", out)
    out = _UNDER.sub(r"\1", _STAR.sub(r"\1", out))
    out = re.sub(r"^\s*[-=_*]{3,}\s*$", " ", out, flags=re.M)
    return re.sub(r"[ \t]*\n[ \t]*", "\n", re.sub(r"[ \t]{2,}", " ", out)).strip()


def _split_long(part: str, limit: int) -> list[str]:
    """Break an over-long sentence at clause boundaries, then hard-wrap whatever is still long."""
    out: list[str] = []
    for piece in _CLAUSE.split(part):
        if out and len(out[-1]) + len(piece) + 1 <= limit:
            out[-1] = f"{out[-1]} {piece}".strip()
        elif len(piece) <= limit:
            out.append(piece.strip())
        else:
            words, line = piece.split(), ""
            for word in words:
                if len(line) + len(word) + 1 > limit:
                    out.append(line.strip())
                    line = word
                else:
                    line = f"{line} {word}".strip()
            if line:
                out.append(line.strip())
    return [p for p in out if p]


def _cost(text: str) -> float:
    """Rough speaking length. A Chinese character is one syllable, so it is worth ~2.5 letters."""
    return len(text) + 1.5 * sum("\u4e00" <= c <= "\u9fff" for c in text)


def speech_segments(text: str, limit: int = 300, first: int = 70, rest: int = 200) -> list[str]:
    """Chunks to synthesise one at a time. Sentences are packed up to a target length, with the
    first two kept short so playback starts while the rest is still being generated.

    The lead is the only part the listener actually waits for, so an opening sentence longer than
    `first` is cut at its first clause boundary. Qwen3-TTS synthesises at roughly half of real
    time, which turns a 70-character lead into well under a second of silence; leaving a
    300-character paragraph whole would have cost eight.
    """
    body = spoken_text(text)
    sentences: list[str] = []
    for part in (p.strip() for p in _SENTENCE_END.split(body) if p and p.strip()):
        if not re.search(r"[\w\u4e00-\u9fff]", part):
            continue  # punctuation, symbols or rules only: nothing to read
        sentences.extend([part] if _cost(part) <= limit else _split_long(part, limit))
    if sentences and _cost(sentences[0]) > first:
        lead, *tail = _split_long(sentences[0], first)
        sentences = [lead, *( [" ".join(tail)] if tail else [] ), *sentences[1:]]
    out: list[str] = []
    for sentence in sentences:
        target = first if len(out) <= 1 else rest
        if out and _cost(out[-1]) + _cost(sentence) + 1 <= target:
            out[-1] = f"{out[-1]} {sentence}"
        else:
            out.append(sentence)
    return out[:200]


# ---- Speech (TTS) server --------------------------------------------------


def _tts_settings_path() -> Path:
    return voice_dir() / "tts.json"


def read_tts_settings() -> dict[str, Any]:
    """The saved engine, voice, and the sampling options tuned for each engine.

    Options are stored per engine because they do not transfer: Qwen3-TTS has a temperature,
    Kokoro has a speed. Their meaning and range are the speech server's business, so nothing here
    inspects them - it only keeps a flat dict of JSON scalars per engine.
    """
    settings_: dict[str, Any] = {"engine": settings.voice_tts_engine,
                                 "voice": settings.voice_tts_voice, "opts": {}}
    try:
        saved = json.loads(_tts_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return settings_
    if saved.get("engine") in TTS_ENGINES:
        settings_["engine"] = saved["engine"]
    if isinstance(saved.get("voice"), str) and saved["voice"]:
        settings_["voice"] = saved["voice"]
    if isinstance(saved.get("opts"), dict):
        settings_["opts"] = {name: _clean_opts(value) for name, value in saved["opts"].items()
                             if name in TTS_ENGINES and isinstance(value, dict)}
    return settings_


def _clean_opts(opts: dict[str, Any]) -> dict[str, Any]:
    """Keep only short names mapped to JSON scalars, so a saved file cannot grow without bound."""
    return {str(k)[:40]: v for k, v in list(opts.items())[:40]
            if isinstance(v, (bool, int, float, str)) and (not isinstance(v, str) or len(v) <= 60)}


def write_tts_settings(engine: str | None, voice: str | None,
                       opts: dict[str, Any] | None = None) -> dict[str, Any]:
    current = read_tts_settings()
    if engine is not None:
        if engine not in TTS_ENGINES:
            raise ValueError(f"unknown engine {engine!r}")
        current["engine"] = engine
    if voice is not None:
        current["voice"] = voice.strip()[:60]
    if opts is not None:
        # Tuning applies to the engine being configured, which may be the one just selected.
        current["opts"] = {**current["opts"], current["engine"]: _clean_opts(opts)}
    _tts_settings_path().write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current


def tuned_opts() -> dict[str, Any]:
    """Saved options for the configured engine: what read-aloud uses when none are supplied."""
    saved = read_tts_settings()
    return dict(saved["opts"].get(saved["engine"], {}))


def tts_url() -> str:
    return f"http://127.0.0.1:{settings.voice_tts_port}"


def _tts_python() -> Path:
    """The CUDA venv for Qwen3-TTS; Kokoro is CPU-only and runs in either."""
    cuda = settings.data_dir / "voice" / ".venv-tts-cuda" / "bin" / "python"
    rocm = settings.data_dir / "voice" / ".venv-tts-rocm" / "bin" / "python"
    return cuda if cuda.is_file() else rocm


def _tts_env() -> dict[str, str]:
    """Expose only the configured NVIDIA GPU. ROCR_VISIBLE_DEVICES is dropped so a CUDA build
    is unaffected by the ASR server's AMD selection."""
    return {**_base_env(_tts_python()), "CUDA_VISIBLE_DEVICES": settings.voice_tts_cuda_device}


async def tts_status() -> dict[str, Any]:
    saved = read_tts_settings()
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            live = (await client.get(tts_url() + "/health")).json()
        # A running server was started with one engine; the saved choice wins after a restart.
        return {**live, "configured_engine": saved["engine"], "configured_voice": saved["voice"],
                "configured_opts": saved["opts"].get(live.get("engine") or saved["engine"], {})}
    except (httpx.HTTPError, ValueError):
        pass
    base = {"engine": saved["engine"], "voice": saved["voice"], "voices": [], "notes": {},
            "recommended": [], "error": None, "device": "", "languages": [], "defaults": {},
            "knobs": [], "configured_engine": saved["engine"], "configured_voice": saved["voice"],
            "configured_opts": saved["opts"].get(saved["engine"], {})}
    if not _tts_python().is_file():
        return {**base, "status": "not_installed", "error": "Run scripts/install-voice.sh"}
    starting = _tts_proc is not None and _tts_proc.poll() is None
    return {**base, "status": "loading" if starting else "stopped"}


async def ensure_tts_server() -> dict[str, Any]:
    """Start the speech server if it is not running. Detached: survives backend reloads."""
    global _tts_proc
    async with _tts_lock:
        status = await tts_status()
        if status["status"] != "stopped":
            return status
        saved = read_tts_settings()
        log = open(voice_dir() / "tts-server.log", "ab")  # noqa: SIM115 - handed to the child
        try:
            _tts_proc = subprocess.Popen(
                [
                    str(_tts_python()), str(_TTS_SERVER),
                    "--port", str(settings.voice_tts_port),
                    "--engine", saved["engine"],
                    "--voice", saved["voice"],
                    "--idle-minutes", str(settings.voice_tts_idle_minutes),
                ],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                cwd=str(voice_dir()), start_new_session=True, env=_tts_env(),
            )
        finally:
            log.close()
        return {**status, "status": "loading"}


async def stop_tts_server() -> None:
    """Used when the engine changes: the next request starts the newly chosen one."""
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            await client.post(tts_url() + "/shutdown")
    except httpx.HTTPError:
        pass
    global _tts_proc
    if _tts_proc is not None and _tts_proc.poll() is None:
        _tts_proc.terminate()
        try:
            await asyncio.to_thread(_tts_proc.wait, 10)
        except subprocess.TimeoutExpired:
            _tts_proc.kill()
    _tts_proc = None


async def speak(text: str, voice: str | None, opts: dict[str, Any] | None = None) -> tuple[bytes, dict[str, str]]:
    """Synthesise one chunk. Returns the WAV and the server's timing headers.

    `opts` of None means "use whatever was tuned for this engine", which is what read-aloud wants;
    the tuning lab passes a dict so a trial is never mixed with the saved settings.
    """
    body = {"text": text, "voice": voice, "opts": tuned_opts() if opts is None else _clean_opts(opts)}
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await client.post(tts_url() + "/speak", json=body)
        if resp.status_code >= 400:
            try:
                raise RuntimeError(resp.json().get("detail") or resp.text)
            except ValueError:
                raise RuntimeError(resp.text) from None
        timing = {k: v for k, v in resp.headers.items() if k.lower().startswith("x-")}
        return resp.content, timing
