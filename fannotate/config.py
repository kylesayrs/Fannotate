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


CONDITIONING_MODES = ("off", "translation", "annotation", "both")


def _conditioning(val: str) -> str:
    v = val.strip().lower()
    if v in {"0", "false", "no", "none", ""}:
        return "off"
    if v in {"1", "true", "yes", "on"}:
        return "both"
    if v not in CONDITIONING_MODES:
        raise ValueError(f"FANNOTATE_CONDITIONAL_GENERATION must be one of {', '.join(CONDITIONING_MODES)}; got {val!r}")
    return v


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

    # Conditional generation: which panes see their own previous lines' outputs.
    # off | translation | annotation | both. A conditioned pane runs line by line within each run of
    # `conditioning_run` consecutive lines (runs go in parallel); each line sees up to
    # `conditioning_window` earlier outputs from its run. See PLAN.md → Conditional generation.
    conditional_generation: str = _conditioning(os.environ.get("FANNOTATE_CONDITIONAL_GENERATION", "translation"))
    conditioning_window: int = int(os.environ.get("FANNOTATE_CONDITIONING_WINDOW", "3"))
    conditioning_run: int = int(os.environ.get("FANNOTATE_CONDITIONING_RUN", "8"))  # 0 = whole document

    def conditioned(self, pane: str) -> bool:
        return self.conditioning_window > 0 and self.conditional_generation in (pane, "both")

    # Google Speech-to-Text v2
    gcp_project: str | None = os.environ.get("GOOGLE_CLOUD_PROJECT")
    stt_location: str = os.environ.get("FANNOTATE_STT_LOCATION", "us")
    stt_model: str = os.environ.get("FANNOTATE_STT_MODEL", "chirp_3")
    stt_strategy: str = os.environ.get("FANNOTATE_STT_STRATEGY", "chunked")  # chunked | batch
    gcs_bucket: str | None = os.environ.get("FANNOTATE_GCS_BUCKET")
    fake_stt: bool = _bool("FANNOTATE_FAKE_STT", False)

    max_text_chars: int = int(os.environ.get("FANNOTATE_MAX_TEXT_CHARS", "200000"))


settings = Settings()
