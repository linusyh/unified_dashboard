from pathlib import Path
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_name: str = "Agent Ops Dashboard"
    version: str = "0.3.10"
    host: str = "127.0.0.1"
    port: int = 8420
    default_cwd: str = str(Path.home())
    data_dir: Path = Path.home() / ".local" / "share" / "agent-ops-dashboard"
    brain_dir: Path = Path.home() / ".local" / "share" / "agent-ops-dashboard" / "brain"
    comments_dir: Path = Path(__file__).resolve().parents[2] / ".comments"
    frontend_dist: Path = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    # Speech-to-text server (backend/voice_server), started on demand on loopback.
    voice_port: int = 8430
    voice_model: str = "Qwen/Qwen3-ASR-1.7B"
    # ROCm GPU index for the speech server (see rocminfo); it never sees NVIDIA GPUs.
    voice_rocm_device: str = "0"
    # Read-aloud server. Kokoro is the default: it reads text in a neutral register, is
    # deterministic, and runs on the CPU. Qwen3-TTS is more expressive but its presets are acted
    # voices and it needs CUDA (its vocoder is ~60x slower under ROCm).
    # voice_tts_cuda_device is an index into the NVIDIA GPUs.
    voice_tts_port: int = 8431
    voice_tts_engine: str = "kokoro"
    voice_tts_voice: str = "af_heart"
    voice_tts_cuda_device: str = "0"
    voice_tts_idle_minutes: float = 20
    voice_idle_minutes: float = 20
    telemetry_interval_sec: float = 2.0
    # Install ~/.local/bin/shared-brain and harness skill links at startup. Sandboxed
    # instances (tests, a second dev backend) set AOD_SEED_HOME=0 so they never repoint
    # the user's real CLI at their own data dir.
    seed_home: bool = True

    model_config = {"env_prefix": "AOD_"}


settings = Settings()
