"""Local text-to-speech server, run as its own process and venv (see scripts/install-voice.sh).

Two engines, chosen at startup:
  kokoro - Kokoro-82M on the CPU. Non-autoregressive, so it is deterministic and ~15x faster
           than real time, needs no GPU, and reads text in a plain news-reader register. The
           default, and the one to use for an assistant that should sound like one.
  qwen   - Qwen3-TTS 0.6B on an NVIDIA GPU. Autoregressive with nine acted preset speakers: more
           expressive, but it performs the text rather than reading it and at 0.6B it drifts.
           Kept for comparison. Its codec vocoder is convolution-heavy and MIOpen falls back to
           an untuned solver, so on ROCm one sentence costs seconds; CUDA only.

Every request may override the engine's sampling settings, and each engine declares its knobs
so the dashboard's tuning lab can render them without knowing the engine. Synthesis timings come
back in headers (X-Synth-Seconds, X-Audio-Seconds, X-Rtf) so a tuning run can be compared on
speed as well as on how it sounds.

Loopback only, refuses browser requests, and exits once idle so it never holds the GPU.

GET  /health  -> {status, engine, device, voice, voices, notes, recommended, languages,
                  defaults, knobs, error}
POST /speak   {"text", "voice", "opts"} -> audio/wav (16-bit PCM)
POST /shutdown -> stop, so the dashboard can switch engines
"""

from __future__ import annotations

import argparse
import io
import json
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
                "notes": {}, "recommended": [], "languages": [], "defaults": {}, "knobs": [],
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


def _knob(name: str, label: str, default, lo=None, hi=None, step=None, hint="") -> dict:
    """One tunable setting, described well enough for the dashboard to draw a control for it."""
    kind = "bool" if isinstance(default, bool) else ("int" if isinstance(default, int) else "float")
    return {"name": name, "label": label, "default": default, "kind": kind,
            "min": lo, "max": hi, "step": step, "options": [], "hint": hint}


def _choice(name: str, label: str, default: str, options: list[str], hint: str = "") -> dict:
    return {"name": name, "label": label, "default": default, "kind": "choice",
            "min": None, "max": None, "step": None, "options": options, "hint": hint}


def _opts(engine, raw: dict | None) -> dict:
    """Merge a request's overrides onto the engine's defaults, clamped to each knob's range.

    Anything unknown is dropped: a stale dashboard cannot make the model generate for minutes
    or crash the only synthesis thread.
    """
    out = dict(engine.defaults)
    for knob in engine.knobs:
        if raw is None or knob["name"] not in raw:
            continue
        value = raw[knob["name"]]
        if value is None or value == "":
            continue
        try:
            if knob["kind"] == "choice":
                if value not in knob["options"]:
                    raise HTTPException(400, f"unknown {knob['name']} {value!r}")
                out[knob["name"]] = value
            elif knob["kind"] == "bool":
                out[knob["name"]] = bool(value)
            elif knob["kind"] == "int":
                out[knob["name"]] = max(knob["min"], min(knob["max"], int(value)))
            else:
                out[knob["name"]] = max(knob["min"], min(knob["max"], float(value)))
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"bad value for {knob['name']}: {value!r}") from exc
    return out


class Qwen:
    """Qwen3-TTS: 9 acted preset speakers, 10 languages, autoregressive (RTF ~0.44 on an RTX 5090).

    These speakers were trained to act, not to read, and at 0.6B with the package's own defaults
    (temperature 0.9, top_k 50) the sampler wanders off the text: breathy or groaning delivery,
    drawled vowels, short words mangled. The defaults below are much tighter and a fixed seed
    makes a trial repeatable, but no setting turns an acted voice into a neutral one - for an
    assistant that just reads, use the kokoro engine. `instruct`, which would let the register be
    asked for in words, is dropped by the library for the 0b6 checkpoint.
    """

    sample_rate = 24000
    NOTES = {"Ryan": "Male, bright and performed", "Aiden": "Male, youthful",
             "Dylan": "Male, Beijing dialect", "Eric": "Male, Sichuan dialect",
             "Serena": "Female, soft", "Vivian": "Female, lively",
             "Sohee": "Female, Korean", "Ono_anna": "Female, Japanese",
             "Uncle_fu": "Male, older, Cantonese-tinged"}
    RECOMMENDED = ["Ryan", "Serena"]
    knobs = [
        _knob("temperature", "Temperature", 0.7, 0.05, 1.5, 0.05, "Lower is steadier; 0.9 (the model default) drifts."),
        _knob("top_k", "Top-k", 20, 1, 100, 1, "Candidate codes per step."),
        _knob("top_p", "Top-p", 0.9, 0.1, 1.0, 0.05, "Nucleus cutoff."),
        _knob("repetition_penalty", "Repetition penalty", 1.05, 1.0, 1.5, 0.01, "Above ~1.2 clips word endings."),
        _knob("do_sample", "Sample", True, hint="Off is greedy: identical every time, often flatter."),
        _knob("seed", "Seed", 0, 0, 2**31 - 1, 1, "0 means a fresh random seed each time."),
        _knob("max_new_tokens", "Max frames", 2048, 128, 4096, 64, "Safety stop at 12 frames a second."),
    ]
    defaults = {k["name"]: k["default"] for k in knobs}

    @staticmethod
    def _language_knob(languages: list[str]) -> dict:
        """"Detect" keeps the old behaviour: count CJK characters and name English or Chinese.
        "Auto" is the model's own, which conditions on no language token at all - worth trying
        for mixed text, but it can slur English words the English token would have pinned down."""
        return _choice("language", "Language", "Detect", ["Detect", *languages],
                       "Which language token conditions the voice.")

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
        self.torch = torch
        self.model = Qwen3TTSModel.from_pretrained(
            "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice", device_map=device,
            dtype=torch.bfloat16, attn_implementation="sdpa",
        )
        self.device = torch.cuda.get_device_name(0)
        self.voices = [v.capitalize() for v in (self.model.get_supported_speakers() or [])]
        self.languages = [v.capitalize() for v in (self.model.get_supported_languages() or [])]
        self.knobs = [*Qwen.knobs, self._language_knob(self.languages)]
        self.defaults = {k["name"]: k["default"] for k in self.knobs}

    def say(self, text: str, voice: str, opts: dict) -> tuple[np.ndarray, int]:
        seed = int(opts.get("seed") or 0)
        if seed:
            self.torch.manual_seed(seed)
        wav, sr = self.model.generate_custom_voice(
            text=text, speaker=voice, language=self._pick_language(text, opts),
            do_sample=bool(opts["do_sample"]),
            temperature=float(opts["temperature"]),
            top_k=int(opts["top_k"]),
            top_p=float(opts["top_p"]),
            repetition_penalty=float(opts["repetition_penalty"]),
            max_new_tokens=int(opts["max_new_tokens"]),
        )
        return np.asarray(wav[0] if np.ndim(wav) > 1 else wav, dtype=np.float32), sr

    def _pick_language(self, text: str, opts: dict) -> str:
        chosen = opts.get("language") or "Detect"
        if chosen != "Detect":
            return chosen
        cjk = sum("\u4e00" <= c <= "\u9fff" for c in text)
        return "Chinese" if cjk * 4 > len(text.replace(" ", "")) else "English"


class Kokoro:
    """Kokoro-82M on the CPU: one forward pass per sentence, so a GPU buys nothing.

    Deterministic, so the only thing worth tuning is the pace. The voice name's first letter is
    the language it was trained on (a/b English, z Mandarin, and so on), and that - not a guess
    from the text - is what picks the phonemiser.
    """

    # The ones worth auditioning. A voice from any other language pack still works if typed in.
    # Letters are the training language (a US English, b British, z Mandarin); the grades are the
    # model card's own, and how much speech each voice was trained on shows in them.
    NOTES = {
        "af_heart": "US woman, neutral - best trained (grade A)",
        "af_bella": "US woman, warm (A-)",
        "af_nicole": "US woman, quiet, close-mic (B-)",
        "af_aoede": "US woman, even (C+)",
        "af_kore": "US woman, firm (C+)",
        "af_sarah": "US woman, light (C+)",
        "am_michael": "US man, steady (C+)",
        "am_fenrir": "US man, deeper (C+)",
        "am_puck": "US man, brisk (C+)",
        "am_onyx": "US man, low (D)",
        "bf_emma": "British woman, measured (B-)",
        "bf_alice": "British woman, clipped (D)",
        "bm_george": "British man, news-reader (C)",
        "bm_fable": "British man, storybook (C)",
        "bm_daniel": "British man, dry (D)",
        "zf_xiaoxiao": "Mandarin woman, standard",
        "zf_xiaoni": "Mandarin woman, softer",
        "zm_yunxi": "Mandarin man, standard",
        "zm_yunyang": "Mandarin man, news-reader",
    }
    # Neutral readers rather than characters: start here for an assistant voice.
    RECOMMENDED = ["af_heart", "bf_emma", "af_bella", "am_michael", "bm_george"]
    VOICES = list(NOTES)
    knobs = [_knob("speed", "Speed", 1.0, 0.5, 2.0, 0.05, "1.0 is the trained pace.")]
    defaults = {k["name"]: k["default"] for k in knobs}

    def __init__(self, _device: str) -> None:
        from kokoro import KPipeline

        self.pipelines: dict[str, object] = {}
        self.KPipeline = KPipeline
        self.device = "CPU"
        self.voices = list(self.VOICES)
        self.languages = ["From the voice name"]
        self.say("Ready.", "af_heart", self.defaults)  # load weights now, not on the first click

    def _pipeline(self, lang: str):
        if lang not in self.pipelines:
            self.pipelines[lang] = self.KPipeline(lang_code=lang, repo_id="hexgrad/Kokoro-82M", device="cpu")
        return self.pipelines[lang]

    def say(self, text: str, voice: str, opts: dict) -> tuple[np.ndarray, int]:
        pipeline = self._pipeline(voice[0] if voice[:1].isalpha() else "a")
        chunks = [np.asarray(audio, dtype=np.float32)
                  for _, _, audio in pipeline(text, voice=voice, speed=float(opts["speed"]))]
        return (np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)), 24000


ENGINES = {"qwen": Qwen, "kokoro": Kokoro}


def _load(engine: str, device: str, voice: str) -> None:
    global _engine
    try:
        _engine = ENGINES[engine](device)
        _state.update(status="ready", device=_engine.device, voices=_engine.voices,
                      notes=_engine.NOTES, recommended=_engine.RECOMMENDED,
                      languages=_engine.languages, defaults=_engine.defaults, knobs=_engine.knobs,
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
    keys = ("status", "error", "engine", "device", "voice", "voices", "notes", "recommended",
            "languages", "defaults", "knobs")
    return {k: _state[k] for k in keys}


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
    opts = _opts(_engine, payload.get("opts"))
    _state["busy"] += 1
    started = time.monotonic()
    try:
        import asyncio

        wav, sr = await asyncio.get_running_loop().run_in_executor(_gpu, _engine.say, text, voice, opts)
    finally:
        _state["busy"] -= 1
        _touch()
    synth = time.monotonic() - started
    seconds = len(wav) / sr if sr else 0.0
    buf = io.BytesIO()
    sf.write(buf, wav, sr, format="WAV", subtype="PCM_16")
    return Response(buf.getvalue(), media_type="audio/wav", headers={
        "X-Synth-Seconds": f"{synth:.3f}",
        "X-Audio-Seconds": f"{seconds:.3f}",
        "X-Rtf": f"{(synth / seconds if seconds else 0):.3f}",
        "X-Opts": json.dumps(opts),
    })


@app.post("/shutdown")
async def shutdown() -> dict:
    """Let the dashboard stop a server it did not start (engine switch after a backend reload)."""
    threading.Timer(0.2, os._exit, (0,)).start()
    return {"stopping": True}


class _Server(uvicorn.Server):
    """Uvicorn, but a signal always ends the process.

    Graceful shutdown waits for the synthesis thread and has been seen to hang instead, which
    matters here because the process is holding GPU memory: a SIGTERM from the idle watcher, or
    from whoever is reclaiming the card, has to be the end of it.
    """

    def install_signal_handlers(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: os._exit(0))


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
    _state.update(engine=args.engine, voice=args.voice, notes=ENGINES[args.engine].NOTES,
                  recommended=ENGINES[args.engine].RECOMMENDED,
                  defaults=ENGINES[args.engine].defaults, knobs=ENGINES[args.engine].knobs)
    # Bind before loading: a second copy must fail here, not after taking GPU memory.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", args.port))
    _gpu.submit(_load, args.engine, args.device, args.voice)
    threading.Thread(target=_idle_watch, args=(args.idle_minutes,), daemon=True).start()
    _Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])
    os._exit(0)


if __name__ == "__main__":
    main()
