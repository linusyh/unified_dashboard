from pathlib import Path
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_name: str = "Agent Ops Dashboard"
    version: str = "0.3.0"
    host: str = "127.0.0.1"
    port: int = 8420
    default_cwd: str = str(Path.home())
    data_dir: Path = Path.home() / ".local" / "share" / "agent-ops-dashboard"
    brain_dir: Path = Path.home() / ".local" / "share" / "agent-ops-dashboard" / "brain"
    comments_dir: Path = Path(__file__).resolve().parents[2] / ".comments"
    frontend_dist: Path = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    telemetry_interval_sec: float = 2.0

    model_config = {"env_prefix": "AOD_"}


settings = Settings()
