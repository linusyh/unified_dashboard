"""Local speech-to-text server (Qwen3-ASR on ROCm PyTorch), run as its own process and venv.

Kept apart from the dashboard backend because that one auto-reloads in dev and must not carry
torch. Started on demand by app.services.voice_svc; exits when idle to free the GPU.

WebSocket /stream:
  client -> {"type": "start", "context": str, "language": str | null}, then binary PCM
            (16 kHz mono s16le), then {"type": "stop"}
  server -> {"type": "ready"}, {"type": "partial", "text"}, {"type": "final", "text", "partial"}
POST /transcribe  {"pcm_b64", "contexts": [str], "language"} -> {"texts": [str]}
GET  /health
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

SR = 16000
MAX_SECONDS = 600
# Live decoding re-feeds all audio of the current segment every step, so segments are closed at
# a pause (or a hard cap) to keep each step cheap. The final pass decodes everything at once.
STEP_SECONDS = 0.8
SEGMENT_MIN_SECONDS = 8.0
SEGMENT_MAX_SECONDS = 25.0
PAUSE_SECONDS = 0.5
SILENCE_RMS = 0.006
UNFIXED_STEPS, UNFIXED_TOKENS = 2, 5
# ROCm compiles kernels for every new audio length (1-4 s each): pad to a few lengths instead.
BUCKETS = [2, 4, 6, 8, 10, 12, 15, 18, 22, 26, 30, 40, 50, 60]


def _pad(audio: np.ndarray) -> np.ndarray:
    secs = len(audio) / SR
    target = next((b for b in BUCKETS if secs <= b), None) or int(np.ceil(secs / 30) * 30)
    return np.pad(audio, (0, int(target * SR) - len(audio)))

app = FastAPI()
_state: dict = {"status": "loading", "error": None, "model": "", "device": "", "last_used": time.monotonic(), "streams": 0}
_asr = None
_gpu = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr")  # one decode at a time


@app.middleware("http")
async def _no_browsers(request: Request, call_next):
    # Only the dashboard backend talks to this server; any Origin means a web page is trying to.
    if request.headers.get("origin"):
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    return await call_next(request)


def _load(model: str) -> None:
    global _asr
    try:
        import torch
        from qwen_asr import Qwen3ASRModel

        # The launcher hides every other GPU; refuse to run anywhere but the AMD card.
        if not torch.version.hip or torch.cuda.device_count() != 1:
            raise RuntimeError("expected exactly one visible AMD GPU (ROCm PyTorch)")
        _state["device"] = torch.cuda.get_device_name(0)
        _asr = Qwen3ASRModel.from_pretrained(
            model, dtype=torch.bfloat16, device_map="cuda:0", attn_implementation="sdpa", max_new_tokens=2048
        )
        # Kernels compile on first use; do it now rather than during the first dictation.
        for secs in BUCKETS:
            _generate(np.random.default_rng(0).normal(0, 0.01, SR * secs).astype(np.float32), "", None, "", 2)
        _state["status"] = "ready"
    except BaseException as exc:  # noqa: BLE001 - reported through /health
        _state.update(status="error", error=f"{type(exc).__name__}: {exc}")
        # Long enough for waiting clients to read the error; then the next recording retries.
        threading.Timer(20, os._exit, (1,)).start()
        raise
    finally:
        _touch()


def _generate(audio: np.ndarray, context: str, language: str | None, prefix: str, max_new: int) -> str:
    """Decode `audio`, continuing from the raw text `prefix`. Returns prefix + new text."""
    import torch

    prompt = _asr._build_text_prompt(context=context, force_language=language) + prefix
    inputs = _asr.processor(text=[prompt], audio=[_pad(audio)], return_tensors="pt", padding=True)
    inputs = inputs.to(_asr.model.device).to(_asr.model.dtype)
    with torch.inference_mode():
        out = _asr.model.generate(**inputs, max_new_tokens=max_new)
    ids = out.sequences if hasattr(out, "sequences") else out
    new = _asr.processor.batch_decode(
        ids[:, inputs["input_ids"].shape[1] :], skip_special_tokens=True, clean_up_tokenization_spaces=False
    )[0]
    return prefix + new


def _touch() -> None:
    _state["last_used"] = time.monotonic()


def _pcm(raw: bytes) -> np.ndarray:
    return np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(x * x))) if x.size else 0.0


def _is_speech(x: np.ndarray) -> bool:
    n = SR // 10
    return any(_rms(x[i : i + n]) > SILENCE_RMS for i in range(0, len(x), n))


def _decode(audio: np.ndarray, context: str, language: str | None) -> str:
    # ASR models echo the context when given silence: never send it to the model.
    if not _is_speech(audio):
        return ""
    return parse(_generate(audio, context, language, "", 4096), language)


def parse(raw: str, language: str | None) -> str:
    from qwen_asr.inference.utils import parse_asr_output

    return parse_asr_output(raw, user_language=language)[1].strip()


def join_text(a: str, b: str) -> str:
    if not a or not b:
        return a or b
    cjk = lambda c: "　" <= c <= "鿿" or "＀" <= c <= "￯"  # noqa: E731
    return a + b if cjk(a[-1]) and cjk(b[0]) else f"{a} {b}"


class Live:
    """Incremental transcription of one dictation."""

    def __init__(self, context: str, language: str | None) -> None:
        self.context, self.language = context, language
        self.all: list[np.ndarray] = []
        self.samples = 0
        self.committed = ""
        self.segment = np.zeros(0, dtype=np.float32)
        self.raw, self.steps = "", 0

    def add(self, x: np.ndarray) -> None:
        self.all.append(x)
        self.samples += len(x)

    def step(self, x: np.ndarray) -> str:
        if not len(self.segment) and not _is_speech(x):
            return self.committed
        self.segment = np.concatenate([self.segment, x])
        self.steps += 1
        # Early output is unstable, so it is redone; later steps keep all but the last few tokens.
        # This is Qwen's own streaming scheme, which their package offers on vLLM (CUDA) only.
        tok = _asr.processor.tokenizer
        prefix = ""
        if self.steps > UNFIXED_STEPS:
            ids = tok.encode(self.raw)[:-UNFIXED_TOKENS]
            prefix = tok.decode(ids)
            while ids and "\ufffd" in prefix:  # cut inside a multi-byte character
                ids = ids[:-1]
                prefix = tok.decode(ids)
        self.raw = _generate(self.segment, self.context, self.language, prefix, 256)
        text = join_text(self.committed, parse(self.raw, self.language))
        secs = len(self.segment) / SR
        pause = _rms(self.segment[-int(PAUSE_SECONDS * SR) :]) < SILENCE_RMS
        if (secs >= SEGMENT_MIN_SECONDS and pause) or secs >= SEGMENT_MAX_SECONDS:
            self.committed = text
            self.segment, self.raw, self.steps = np.zeros(0, dtype=np.float32), "", 0
        return text

    def final(self) -> str:
        audio = np.concatenate(self.all) if self.all else np.zeros(0, dtype=np.float32)
        return _decode(audio, self.context, self.language)


async def _run(fn, *args):
    _touch()
    try:
        return await asyncio.get_running_loop().run_in_executor(_gpu, fn, *args)
    finally:
        _touch()


@app.get("/health")
async def health() -> dict:
    return {k: _state[k] for k in ("status", "error", "model", "device")}


@app.post("/transcribe")
async def transcribe(payload: dict) -> dict:
    if _state["status"] != "ready":
        raise HTTPException(503, f"model is {_state['status']}")
    audio = _pcm(base64.b64decode(payload["pcm_b64"]))
    if len(audio) > MAX_SECONDS * SR:
        raise HTTPException(413, "recording too long")
    texts = [await _run(_decode, audio, c, payload.get("language")) for c in payload.get("contexts") or [""]]
    return {"texts": texts}


@app.websocket("/stream")
async def stream(ws: WebSocket) -> None:
    if ws.headers.get("origin"):
        await ws.close(code=1008)
        return
    await ws.accept()
    _state["streams"] += 1
    worker: asyncio.Task | None = None
    try:
        start = json.loads(await ws.receive_text())
        while _state["status"] == "loading":
            await asyncio.sleep(0.2)
        if _state["status"] != "ready":
            await ws.send_json({"type": "error", "message": _state["error"] or "speech model unavailable"})
            return
        live = Live(start.get("context") or "", start.get("language") or None)
        await ws.send_json({"type": "ready"})

        pending: list[np.ndarray] = []
        wake = asyncio.Event()
        last_partial = ""

        async def decode_loop() -> None:
            nonlocal last_partial
            while True:
                await wake.wait()
                wake.clear()
                if sum(map(len, pending)) < STEP_SECONDS * SR:
                    continue
                # Take everything queued: if the GPU falls behind, steps get larger, not later.
                chunk = np.concatenate(pending)
                pending.clear()
                text = await _run(live.step, chunk)
                if text != last_partial:
                    last_partial = text
                    await ws.send_json({"type": "partial", "text": text})

        worker = asyncio.create_task(decode_loop())
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("bytes"):
                _touch()
                x = _pcm(msg["bytes"])
                live.add(x)
                pending.append(x)
                wake.set()
                if live.samples < MAX_SECONDS * SR:
                    continue
            elif json.loads(msg.get("text") or "{}").get("type") != "stop":
                continue
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
            text = await _run(live.final)
            await ws.send_json({"type": "final", "text": text, "partial": last_partial})
            return
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001 - tell the client instead of a bare close
        with contextlib.suppress(Exception):
            await ws.send_json({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
    finally:
        _state["streams"] -= 1
        if worker:
            worker.cancel()
        with contextlib.suppress(Exception):
            await ws.close()


def _idle_watch(minutes: float) -> None:
    while True:
        time.sleep(15)
        if _state["streams"] == 0 and time.monotonic() - _state["last_used"] > minutes * 60:
            os.kill(os.getpid(), signal.SIGTERM)
            return


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8430)
    ap.add_argument("--model", default="Qwen/Qwen3-ASR-1.7B")
    ap.add_argument("--idle-minutes", type=float, default=20)
    args = ap.parse_args()
    _state["model"] = args.model
    # Bind before loading: a second copy must fail here, not after taking GPU memory.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", args.port))
    _gpu.submit(_load, args.model)
    threading.Thread(target=_idle_watch, args=(args.idle_minutes,), daemon=True).start()
    uvicorn.Server(uvicorn.Config(app, log_level="warning", ws_max_size=4 << 20)).run(sockets=[sock])
    os._exit(0)


if __name__ == "__main__":
    main()
