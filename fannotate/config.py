"""Settings, read from the environment (and a .env file in the project root)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name) or default)


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name) or default)


LOOPBACK = {"127.0.0.1", "localhost", "::1"}


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path(os.environ.get("FANNOTATE_DATA_DIR", ROOT / "data"))
    job_server_url: str = os.environ.get("FANNOTATE_JOB_SERVER", "http://127.0.0.1:8001")

    # Where browsers reach the web server. The path (e.g. /fannotate) is where the app is mounted; https makes
    # the session cookie Secure. A public http:// address is refused unless allow_insecure_http is set.
    public_url: str = os.environ.get("FANNOTATE_PUBLIC_URL") or "http://127.0.0.1:8000"
    allow_insecure_http: bool = _bool("FANNOTATE_ALLOW_INSECURE_HTTP", False)
    # Header in which the reverse proxy puts the visitor's address, for the login rate limit. Only name one that the
    # proxy always overwrites (Cloudflare: cf-connecting-ip), or visitors can forge it.
    client_ip_header: str = os.environ.get("FANNOTATE_CLIENT_IP_HEADER", "").strip().lower()
    session_days: int = _int("FANNOTATE_SESSION_DAYS", 14)

    # Claude
    model: str = os.environ.get("FANNOTATE_MODEL", "claude-opus-5-5")
    translation_effort: str = os.environ.get("FANNOTATE_TRANSLATION_EFFORT", "low")
    annotation_effort: str = os.environ.get("FANNOTATE_ANNOTATION_EFFORT", "medium")
    fallbacks: bool = _bool("FANNOTATE_FALLBACKS", True)
    concurrency: int = int(os.environ.get("FANNOTATE_CONCURRENCY", "16"))  # parallel calls per pane
    fake_llm: bool = _bool("FANNOTATE_FAKE_LLM", False)

    # Google Speech-to-Text v2
    gcp_project: str | None = os.environ.get("GOOGLE_CLOUD_PROJECT")
    stt_location: str = os.environ.get("FANNOTATE_STT_LOCATION", "us")
    stt_model: str = os.environ.get("FANNOTATE_STT_MODEL", "chirp_3")
    stt_strategy: str = os.environ.get("FANNOTATE_STT_STRATEGY", "chunked")  # chunked | batch
    gcs_bucket: str | None = os.environ.get("FANNOTATE_GCS_BUCKET")
    fake_stt: bool = _bool("FANNOTATE_FAKE_STT", False)

    # Gemini Notebook (NotebookLM) source generation, through notebooklm-py.
    # Credentials: `uv run notebooklm login` (browser sign-in, saved under ~/.notebooklm).
    notebook_profile: str | None = os.environ.get("FANNOTATE_NOTEBOOK_PROFILE") or None
    notebook_keep: bool = _bool("FANNOTATE_NOTEBOOK_KEEP", False)  # keep the scratch notebook afterwards
    notebook_max_sources: int = int(os.environ.get("FANNOTATE_NOTEBOOK_MAX_SOURCES", "10"))
    fake_notebook: bool = _bool("FANNOTATE_FAKE_NOTEBOOK", False)

    # Limits on one job
    max_upload_mb: int = _int("FANNOTATE_MAX_UPLOAD_MB", 95)  # Cloudflare rejects request bodies over 100 MB
    max_audio_minutes: float = _float("FANNOTATE_MAX_AUDIO_MINUTES", 40)
    max_text_chars: int = _int("FANNOTATE_MAX_TEXT_CHARS", 50_000)
    max_lines: int = _int("FANNOTATE_MAX_LINES", 1000)
    job_usd: float = _float("FANNOTATE_JOB_USD", 6)

    # Limits on spending (Claude + Speech-to-Text) and use. Days and months are UTC. The per-user budget can be
    # overridden per user with scripts/users.py.
    user_monthly_usd: float = _float("FANNOTATE_USER_MONTHLY_USD", 20)
    total_daily_usd: float = _float("FANNOTATE_TOTAL_DAILY_USD", 15)
    total_monthly_usd: float = _float("FANNOTATE_TOTAL_MONTHLY_USD", 60)
    user_daily_jobs: int = _int("FANNOTATE_USER_DAILY_JOBS", 20)
    user_active_jobs: int = _int("FANNOTATE_USER_ACTIVE_JOBS", 2)
    max_running_jobs: int = _int("FANNOTATE_MAX_RUNNING_JOBS", 4)  # everyone's; more wait their turn
    user_daily_generations: int = _int("FANNOTATE_USER_DAILY_GENERATIONS", 3)
    total_daily_generations: int = _int("FANNOTATE_TOTAL_DAILY_GENERATIONS", 6)
    min_free_disk_mb: int = _int("FANNOTATE_MIN_FREE_DISK_MB", 2048)
    stt_usd_per_minute: float = _float("FANNOTATE_STT_USD_PER_MINUTE", 0.016)

    @property
    def base_path(self) -> str:
        """The path the app is mounted at: "" or "/fannotate"."""
        return urlsplit(self.public_url).path.rstrip("/")

    @property
    def public_origin(self) -> str:
        u = urlsplit(self.public_url)
        return f"{u.scheme}://{u.netloc}".lower()

    @property
    def public_host(self) -> str:
        return urlsplit(self.public_url).hostname or ""

    @property
    def is_https(self) -> bool:
        return urlsplit(self.public_url).scheme == "https"

    @property
    def is_local(self) -> bool:
        return self.public_host in LOOPBACK


settings = Settings()
