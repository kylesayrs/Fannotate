"""Audio → timed segments with Google Cloud Speech-to-Text v2 (Chirp).

All audio is uploaded to the Cloud Storage bucket first. Two strategies read it from there:

* ``chunked`` (default): cut the audio at pauses into pieces under a minute and run ``Recognize``
  on every piece in parallel. Wall time is roughly one piece's latency.
* ``batch``: one ``BatchRecognize`` long-running operation over the whole file. Simpler, but its
  queueing and processing time grow with the audio.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import re
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from ..config import Settings
from .segment import Segment, Word, segment_timed_transcripts, segment_words

log = logging.getLogger(__name__)

CHUNK_MAX = 55.0  # seconds; Recognize accepts at most 60 s of audio
CHUNK_MIN = 20.0  # don't cut earlier than this into a chunk unless there is no pause at all


# ffmpeg picks a demuxer from a file's content, not its name. Playlist-like formats (HLS, DASH, concat) make it open
# other files and URLs, so an upload may only be one of these audio containers, and may only read itself.
SAFE_INPUT = (
    "-protocol_whitelist", "file",
    "-format_whitelist", "mp3,wav,w64,flac,ogg,aac,mov,matroska,webm,amr,amrnb,amrwb",
)
FFMPEG_TIMEOUT = 300.0


class TranscriptionError(Exception):
    pass


@dataclass
class Piece:
    """Recognition results for one stretch of audio starting at `offset` seconds."""

    offset: float
    results: list


def _seconds(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, timedelta):
        return value.total_seconds()
    if hasattr(value, "seconds"):  # protobuf Duration
        return value.seconds + value.nanos / 1e9
    return float(value)


async def _run(*cmd: str) -> tuple[bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), FFMPEG_TIMEOUT)
    except asyncio.TimeoutError as e:
        raise TranscriptionError("Preparing the audio took too long.") from e
    finally:
        if proc.returncode is None:
            proc.kill()
    if proc.returncode != 0:
        log.warning("%s failed: %s", cmd[0], err.decode(errors="replace")[-400:])
        raise TranscriptionError("Could not read the audio. It may be damaged or in an unsupported format.")
    return out, err


async def probe_duration(path: Path) -> float | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        out, _ = await _run("ffprobe", "-v", "error", *SAFE_INPUT, "-show_entries", "format=duration", "-of", "json", str(path))
        return float(json.loads(out)["format"]["duration"])
    except Exception:  # noqa: BLE001
        return None


async def normalise(path: Path, max_seconds: float) -> Path:
    """Convert to 16 kHz mono FLAC (any input format, smaller upload), stopping just after `max_seconds`.

    A small file can claim to be short and decode to days of audio."""
    if not shutil.which("ffmpeg"):
        raise TranscriptionError("ffmpeg is required to prepare audio for transcription.")
    out = path.with_name("speech.flac")
    await _run("ffmpeg", "-y", "-v", "error", *SAFE_INPUT, "-i", str(path), "-t", f"{max_seconds + 1:.0f}",
               "-vn", "-ac", "1", "-ar", "16000", str(out))
    return out


async def find_cuts(path: Path, duration: float) -> list[float]:
    """Cut points (seconds) at pauses so that every piece is at most CHUNK_MAX long."""
    _, err = await _run("ffmpeg", "-v", "info", "-i", str(path), "-af", "silencedetect=noise=-32dB:d=0.25",
                        "-f", "null", "-")
    text = err.decode(errors="replace")
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", text)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", text)]
    pauses = [((s + e) / 2, e - s) for s, e in zip(starts, ends)]  # (midpoint, length)

    cuts: list[float] = []
    last = 0.0
    while duration - last > CHUNK_MAX:
        window = [p for p in pauses if last + CHUNK_MIN <= p[0] <= last + CHUNK_MAX]
        if not window:
            window = [p for p in pauses if last + 1 <= p[0] <= last + CHUNK_MAX]
        # Prefer the longest pause (most likely a sentence end); hard cut if there is none.
        cut = max(window, key=lambda p: p[1])[0] if window else last + CHUNK_MAX
        cuts.append(round(cut, 3))
        last = cut
    return cuts


async def split(path: Path, cuts: list[float]) -> list[tuple[Path, float]]:
    """Split at `cuts`; returns (file, actual start time) for each piece."""
    out_dir = path.parent / "chunks"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir()
    listing = out_dir / "list.csv"
    args = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-f", "segment",
            "-segment_list", str(listing), "-segment_list_type", "csv", "-reset_timestamps", "1"]
    if cuts:
        args += ["-segment_times", ",".join(f"{c:.3f}" for c in cuts)]
    else:
        args += ["-segment_time", "100000"]
    await _run(*args, str(out_dir / "piece_%04d.flac"))
    with listing.open() as f:
        return [(out_dir / row[0], float(row[1])) for row in csv.reader(f) if row]


class Transcriber:
    def __init__(self, settings: Settings):
        self.settings = settings
        try:
            from google.api_core.client_options import ClientOptions
            from google.cloud import storage
            from google.cloud.speech_v2 import SpeechAsyncClient
            from google.cloud.speech_v2.types import cloud_speech
        except ImportError as e:  # pragma: no cover
            raise TranscriptionError("google-cloud-speech is not installed") from e

        project = settings.gcp_project
        if not project:
            try:
                import google.auth

                _, project = google.auth.default()
            except Exception as e:  # noqa: BLE001
                raise TranscriptionError(
                    "No Google Cloud credentials. Run `gcloud auth application-default login` "
                    "and set GOOGLE_CLOUD_PROJECT."
                ) from e
        if not project:
            raise TranscriptionError("Set GOOGLE_CLOUD_PROJECT to the project with Speech-to-Text enabled.")
        if not settings.gcs_bucket:
            raise TranscriptionError("Set FANNOTATE_GCS_BUCKET: all audio is uploaded to Cloud Storage first.")

        self.cs = cloud_speech
        self.project = project
        location = settings.stt_location
        endpoint = "speech.googleapis.com" if location == "global" else f"{location}-speech.googleapis.com"
        # quota_project_id: user (gcloud) credentials carry no project to bill API usage to.
        self.speech = SpeechAsyncClient(client_options=ClientOptions(api_endpoint=endpoint, quota_project_id=project))
        self.bucket = storage.Client(project=project, client_options={"quota_project_id": project}).bucket(
            settings.gcs_bucket
        )
        self.recognizer = f"projects/{project}/locations/{location}/recognizers/_"

    def config(self, language: str):
        cs = self.cs
        return cs.RecognitionConfig(
            auto_decoding_config=cs.AutoDetectDecodingConfig(),
            language_codes=[language.strip() or "auto"],
            model=self.settings.stt_model,
            features=cs.RecognitionFeatures(enable_automatic_punctuation=True, enable_word_time_offsets=True),
        )

    async def upload(self, path: Path, prefix: str) -> tuple[str, object]:
        blob = self.bucket.blob(f"fannotate/{prefix}/{path.name}")
        await asyncio.to_thread(blob.upload_from_filename, str(path))
        return f"gs://{self.settings.gcs_bucket}/{blob.name}", blob

    async def delete(self, blobs: list) -> None:
        async def rm(blob):
            try:
                await asyncio.to_thread(blob.delete)
            except Exception:  # noqa: BLE001
                log.warning("could not delete %s", blob.name)

        await asyncio.gather(*(rm(b) for b in blobs))

    # --- strategies --------------------------------------------------------
    async def chunked(self, audio: Path, duration: float, language: str, timings: dict) -> list[Piece]:
        t = time.perf_counter()
        cuts = await find_cuts(audio, duration)
        pieces = await split(audio, cuts)
        timings["split"] = time.perf_counter() - t

        prefix = uuid.uuid4().hex
        t = time.perf_counter()
        uploaded = await asyncio.gather(*(self.upload(p, prefix) for p, _ in pieces))
        timings["upload"] = time.perf_counter() - t

        config = self.config(language)
        sem = asyncio.Semaphore(32)

        async def recognize(uri: str):
            async with sem:
                req = self.cs.RecognizeRequest(recognizer=self.recognizer, config=config, uri=uri)
                return await self.speech.recognize(request=req, timeout=120)

        t = time.perf_counter()
        try:
            responses = await asyncio.gather(*(recognize(uri) for uri, _ in uploaded))
        finally:
            await self.delete([blob for _, blob in uploaded])
        timings["recognize"] = time.perf_counter() - t
        timings["pieces"] = len(pieces)
        return [Piece(start, list(r.results)) for (_, start), r in zip(pieces, responses)]

    async def batch(self, audio: Path, duration: float, language: str, timings: dict) -> list[Piece]:
        t = time.perf_counter()
        uri, blob = await self.upload(audio, uuid.uuid4().hex)
        timings["upload"] = time.perf_counter() - t
        t = time.perf_counter()
        try:
            operation = await self.speech.batch_recognize(
                request=self.cs.BatchRecognizeRequest(
                    recognizer=self.recognizer,
                    config=self.config(language),
                    files=[self.cs.BatchRecognizeFileMetadata(uri=uri)],
                    recognition_output_config=self.cs.RecognitionOutputConfig(
                        inline_response_config=self.cs.InlineOutputConfig()
                    ),
                )
            )
            response = await operation.result(timeout=3 * 3600)
        finally:
            await self.delete([blob])
        timings["recognize"] = time.perf_counter() - t
        file_result = response.results[uri]
        if file_result.error and file_result.error.message:
            raise RuntimeError(f"Speech-to-Text: {file_result.error.message}")  # logged by transcribe()
        return [Piece(0.0, list(file_result.transcript.results))]


async def transcribe(
    path: Path, source_language: str, settings: Settings, timings: dict | None = None,
    on_duration: Callable[[float], None] | None = None,
) -> tuple[list[Segment], str | None]:
    """`on_duration` is called with the audio's length in seconds before any billable call; it may raise to stop."""
    timings = {} if timings is None else timings
    max_seconds = settings.max_audio_minutes * 60

    def check(seconds: float | None) -> None:
        if seconds and seconds > max_seconds:
            raise TranscriptionError(f"The audio is too long (limit {settings.max_audio_minutes:g} minutes).")

    duration = await probe_duration(path)
    check(duration)
    if settings.fake_stt:
        return _fake_segments(duration or 60.0), source_language or None

    transcriber = Transcriber(settings)
    t0 = time.perf_counter()
    audio = await normalise(path, max_seconds)
    duration = await probe_duration(audio) or duration
    if duration is None:
        raise TranscriptionError("Could not read the audio's duration.")
    check(duration)
    if on_duration:
        on_duration(duration)
    timings["normalise"] = time.perf_counter() - t0

    strategy = getattr(transcriber, settings.stt_strategy, None)
    if strategy is None:
        raise TranscriptionError(f"Unknown FANNOTATE_STT_STRATEGY {settings.stt_strategy!r} (chunked or batch).")
    try:
        pieces = await strategy(audio, duration, source_language, timings)
    except TranscriptionError:
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("Speech-to-Text failed")
        raise TranscriptionError("The transcription service returned an error. Try again later.") from e
    timings["total"] = time.perf_counter() - t0
    log.info("transcribed %.0fs of audio with %s/%s: %s", duration, settings.stt_strategy, settings.stt_model,
             {k: round(v, 2) if isinstance(v, float) else v for k, v in timings.items()})
    return _to_segments(pieces)


def _to_segments(pieces: list[Piece]) -> tuple[list[Segment], str | None]:
    words: list[Word] = []
    chunks: list[tuple[str, float, float]] = []
    language = None
    for piece in pieces:
        prev_end = 0.0
        for result in piece.results:
            if not result.alternatives:
                continue
            alt = result.alternatives[0]
            language = language or (result.language_code or None)
            end = _seconds(result.result_end_offset) or prev_end
            if alt.transcript.strip():
                chunks.append((alt.transcript, piece.offset + prev_end, piece.offset + end))
            for w in alt.words:
                if w.word.strip():
                    words.append(Word(w.word.strip(), piece.offset + _seconds(w.start_offset),
                                      piece.offset + _seconds(w.end_offset)))
            prev_end = end

    # Words from all pieces form one stream, so a sentence that straddles a cut stays one segment.
    has_timings = words and any(w.end > 0 for w in words)
    segments = segment_words(words, language) if has_timings else segment_timed_transcripts(chunks)
    return segments, language


def _fake_segments(duration: float) -> list[Segment]:
    """Offline stand-in: evenly spaced placeholder lines."""
    n = max(1, int(duration // 6))
    step = duration / n
    return [
        Segment(i, f"Placeholder transcript line {i + 1} (set FANNOTATE_FAKE_STT=0 for real transcription).", 1,
                round(i * step, 2), round((i + 1) * step, 2))
        for i in range(n)
    ]
