"""Local text-to-speech server, run as its own process and venv (see scripts/install-voice.sh).

Two engines, chosen at startup:
  qwen   - Qwen3-TTS 0.6B on an NVIDIA GPU. Its codec vocoder is convolution-heavy and MIOpen
           falls back to an untuned solver, so on ROCm one sentence costs seconds; CUDA only.
  kokoro - Kokoro-82M on the CPU. Non-autoregressive, ~15x faster than real time, no GPU.

Loopback only, refuses browser requests, and exits once idle so it never holds the GPU.

GET  /health  -> {status, engine, device, voice, voices, error}
POST /speak   {"text", "voice"} -> audio/wav (16-bit PCM)
POST /shutdown -> stop, so the dashboard can switch engines
"""

from __future__ import annotations

import argparse
import io
import os
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import soundfile as sf
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

MAX_CHARS = 600
# Qwen3-TTS needs ~2.1 GB of weights plus activations. The user's own llama-server shares this
# card, so refuse to load rather than risk making their container fail an allocation.
NEED_FREE_MB = 3600

app = FastAPI()
_state: dict = {"status": "loading", "error": None, "engine": "", "device": "", "voice": "", "voices": [],
                "last_used": time.monotonic(), "busy": 0}
_engine = None
_gpu = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tts")  # one synthesis at a time


@app.middleware("http")
async def _no_browsers(request: Request, call_next):
    if request.headers.get("origin"):
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    return await call_next(request)


def _touch() -> None:
    _state["last_used"] = time.monotonic()


class Qwen:
    """Qwen3-TTS: 9 preset speakers, 10 languages, autoregressive (RTF ~0.44 on an RTX 5090)."""

    sample_rate = 24000

    def __init__(self, device: str) -> None:
        import torch
        from qwen_tts import Qwen3TTSModel

        if torch.version.hip or not torch.cuda.is_available():
            raise RuntimeError("the qwen engine needs CUDA; use --engine kokoro on this machine")
        free, _ = torch.cuda.mem_get_info()
        if free >> 20 < NEED_FREE_MB:
            raise RuntimeError(
                f"only {free >> 20} MB free on {torch.cuda.get_device_name(0)}; "
                f"{NEED_FREE_MB} MB needed. Free some GPU memory or use the kokoro engine."
            )
        self.model = Qwen3TTSModel.from_pretrained(
            "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice", device_map=device,
            dtype=torch.bfloat16, attn_implementation="sdpa",
        )
        self.device = torch.cuda.get_device_name(0)
        self.voices = [v.capitalize() for v in (self.model.get_supported_speakers() or [])]

    def say(self, text: str, voice: str) -> tuple[np.ndarray, int]:
        wav, sr = self.model.generate_custom_voice(text=text, speaker=voice, language=_language(text))
        return np.asarray(wav[0] if np.ndim(wav) > 1 else wav, dtype=np.float32), sr


class Kokoro:
    """Kokoro-82M on the CPU: one forward pass per sentence, so a GPU buys nothing."""

    def __init__(self, _device: str) -> None:
        from kokoro import KPipeline

        self.pipelines: dict[str, object] = {}
        self.KPipeline = KPipeline
        self.device = "CPU"
        self.voices = ["af_heart", "af_bella", "af_nicole", "am_michael", "am_puck", "bf_emma", "bm_george"]
        self.say("Ready.", "af_heart")  # load weights now, not on the first click

    def _pipeline(self, lang: str):
        if lang not in self.pipelines:
            self.pipelines[lang] = self.KPipeline(lang_code=lang, repo_id="hexgrad/Kokoro-82M", device="cpu")
        return self.pipelines[lang]

    def say(self, text: str, voice: str) -> tuple[np.ndarray, int]:
        # Kokoro picks its phonemiser by language code; 'z' is its Mandarin voice set.
        lang = "z" if _language(text) == "Chinese" else ("b" if voice.startswith(("bf_", "bm_")) else "a")
        chunks = [np.asarray(audio, dtype=np.float32) for _, _, audio in self._pipeline(lang)(text, voice=voice)]
        return (np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)), 24000


ENGINES = {"qwen": Qwen, "kokoro": Kokoro}


def _language(text: str) -> str:
    cjk = sum("一" <= c <= "鿿" for c in text)
    return "Chinese" if cjk * 4 > len(text.replace(" ", "")) else "English"


def _load(engine: str, device: str, voice: str) -> None:
    global _engine
    try:
        _engine = ENGINES[engine](device)
        _state.update(status="ready", device=_engine.device, voices=_engine.voices,
                      voice=voice if voice in _engine.voices else (_engine.voices[0] if _engine.voices else ""))
    except BaseException as exc:  # noqa: BLE001 - reported through /health
        _state.update(status="error", error=f"{type(exc).__name__}: {exc}")
        # Long enough for a waiting client to read the error, then let the next click retry.
        threading.Timer(20, os._exit, (1,)).start()
        raise
    finally:
        _touch()


@app.get("/health")
async def health() -> dict:
    return {k: _state[k] for k in ("status", "error", "engine", "device", "voice", "voices")}


@app.post("/speak")
async def speak(payload: dict) -> Response:
    if _state["status"] != "ready":
        raise HTTPException(503, _state["error"] or f"speech model is {_state['status']}")
    text = (payload.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "nothing to say")
    if len(text) > MAX_CHARS:
        raise HTTPException(413, f"text longer than {MAX_CHARS} characters; split it first")
    voice = payload.get("voice") or _state["voice"]
    if _engine.voices and voice not in _engine.voices:
        raise HTTPException(400, f"unknown voice {voice!r}")
    _state["busy"] += 1
    try:
        import asyncio

        wav, sr = await asyncio.get_running_loop().run_in_executor(_gpu, _engine.say, text, voice)
    finally:
        _state["busy"] -= 1
        _touch()
    buf = io.BytesIO()
    sf.write(buf, wav, sr, format="WAV", subtype="PCM_16")
    return Response(buf.getvalue(), media_type="audio/wav")


@app.post("/shutdown")
async def shutdown() -> dict:
    """Let the dashboard stop a server it did not start (engine switch after a backend reload)."""
    threading.Timer(0.2, os._exit, (0,)).start()
    return {"stopping": True}


def _idle_watch(minutes: float) -> None:
    while True:
        time.sleep(15)
        if _state["busy"] == 0 and time.monotonic() - _state["last_used"] > minutes * 60:
            os.kill(os.getpid(), signal.SIGTERM)
            return


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8431)
    ap.add_argument("--engine", default="qwen", choices=sorted(ENGINES))
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--voice", default="")
    ap.add_argument("--idle-minutes", type=float, default=20)
    args = ap.parse_args()
    _state.update(engine=args.engine, voice=args.voice)
    # Bind before loading: a second copy must fail here, not after taking GPU memory.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", args.port))
    _gpu.submit(_load, args.engine, args.device, args.voice)
    threading.Thread(target=_idle_watch, args=(args.idle_minutes,), daemon=True).start()
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])
    os._exit(0)


if __name__ == "__main__":
    main()
