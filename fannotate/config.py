"""Settings, read from the environment (and a .env file in the project root)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path(os.environ.get("FANNOTATE_DATA_DIR", ROOT / "data"))
    job_server_url: str = os.environ.get("FANNOTATE_JOB_SERVER", "http://127.0.0.1:8001")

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

    max_text_chars: int = int(os.environ.get("FANNOTATE_MAX_TEXT_CHARS", "200000"))


settings = Settings()
