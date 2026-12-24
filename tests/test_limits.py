import asyncio
import dataclasses
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from fannotate.config import Settings
from fannotate.db import Database
from fannotate.jobserver.budget import Budget, LimitReached, claude_cost, estimate_job
from fannotate.jobserver.jobs import JobStore
from fannotate.jobserver.llm import GenerationError, Result, _cost
from fannotate.jobserver.pipeline import run_job
from fannotate.jobserver.segment import segment_text
from fannotate.jobserver.transcribe import TranscriptionError, normalise, probe_duration, transcribe


class PaidLLM:
    """Every call costs the same, and some are refused after being billed."""

    def __init__(self, settings, usd, refuse=False):
        self.settings, self.usd, self.refuse, self.calls = settings, usd, refuse, 0

    async def generate(self, system, user, *, effort):
        self.calls += 1
        await asyncio.sleep(0.001)
        result = Result(text="x", output_tokens=1, cost_usd=self.usd)
        if self.refuse:
            raise GenerationError("declined", result=result)
        return result


async def run(tmp_path, lines, usd, refuse=False, **changes):
    settings = dataclasses.replace(Settings(), data_dir=tmp_path, fake_llm=False, concurrency=4, **changes)
    db, store = Database(tmp_path), JobStore(tmp_path)
    user = db.user_named("alice") or db.add_user("alice", "x")
    llm, budget = PaidLLM(settings, usd, refuse), Budget(db, settings)
    job = store.create(owner=user.id, kind="text", filename="t", panes=["translation"], target_language="French",
                       source_language="", context="")
    (store.dir(job) / "source.txt").write_text("\n".join(f"Line {i}." for i in range(lines)))
    await run_job(job, store, llm, settings, budget)
    assert not budget._held
    return job, llm, db


async def test_spending_stops_at_the_limit(tmp_path):
    job, llm, db = await run(tmp_path, 200, 0.05, user_monthly_usd=1)
    assert job.status == "error" and "monthly usage limit" in job.message
    assert 20 <= llm.calls <= 24  # $1 at $0.05 a call, plus what was already in flight
    assert db.spent(time.strftime("%Y-%m", time.gmtime())) == pytest.approx(llm.calls * 0.05) == pytest.approx(job.cost_usd)
    # The next job doesn't start.
    job, llm, _ = await run(tmp_path, 1, 0.05, user_monthly_usd=1)
    assert job.status == "error" and llm.calls == 0


async def test_total_and_job_limits(tmp_path):
    job, _, _ = await run(tmp_path / "a", 200, 0.05, total_daily_usd=1)
    assert "daily usage limit" in job.message
    job, llm, _ = await run(tmp_path / "b", 200, 0.05, job_usd=0.01)
    assert "too large" in job.message and llm.calls == 0


async def test_billed_refusals_are_counted(tmp_path):
    job, llm, db = await run(tmp_path, 5, 0.05, refuse=True)
    assert job.cost_usd == pytest.approx(0.25)


def test_admission(tmp_path):
    settings = dataclasses.replace(Settings(), data_dir=tmp_path, min_free_disk_mb=0, user_active_jobs=1)
    db = Database(tmp_path)
    user, budget = db.add_user("alice", "x", monthly_usd=0), Budget(db, settings)
    with pytest.raises(LimitReached, match="monthly"):
        budget.admit(user, 0, False)
    db.set_budget(user.id, None)
    budget.admit(user, 0, False)
    with pytest.raises(LimitReached, match="running"):
        budget.admit(user, 1, False)
    db.set_enabled(user.id, False)
    with pytest.raises(LimitReached, match="disabled"):
        budget.admit(user, 0, False)


def test_costs():
    # A real job: 277 lines, 22 minutes of Mandarin.
    assert claude_cost("claude-opus-5-5", 31816, 110599, 5102964, 19659) == pytest.approx(3.46, abs=0.01)
    lines = segment_text("\n".join("最近房价又涨了很多你觉得我们应该现在买房还是再等一等看" for _ in range(277)))
    assert estimate_job("claude-opus-5-5", ["translation", "annotation"], lines) == pytest.approx(3.8, abs=0.6)
    assert claude_cost("claude-something-new", 1_000_000) == 10  # unknown: assume the dearest
    use = dict(input_tokens=0, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=1_000_000)
    attempts = [SimpleNamespace(model=m, **use) for m in ("claude-opus-5-5", "claude-opus-4-8")]
    usage = SimpleNamespace(iterations=attempts, **use)
    assert _cost(SimpleNamespace(model="claude-opus-4-8", usage=usage)) == 45


def test_splitting_is_fast_on_hostile_text():
    t = time.perf_counter()
    segment_text("." * 50_000 + "x")
    segment_text("A. " * 16_000)
    assert time.perf_counter() - t < 2


needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


@needs_ffmpeg
async def test_playlists_disguised_as_audio_are_refused(tmp_path):
    secret = tmp_path / "other.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", str(secret)], check=True)
    for name, text in (("hls.mp3", f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n{secret}\n#EXT-X-ENDLIST\n"),
                       ("concat.mp3", "ffconcat version 1.0\nfile other.wav\n")):
        path = tmp_path / name
        path.write_text(text)
        assert await probe_duration(path) is None
        with pytest.raises(TranscriptionError) as e:
            await normalise(path, 60)
        assert str(tmp_path) not in str(e.value)


@needs_ffmpeg
async def test_real_formats_and_the_length_limit(tmp_path):
    settings = dataclasses.replace(Settings(), fake_stt=True, max_audio_minutes=0.05)
    for ext in ("mp3", "wav", "flac", "ogg", "opus", "m4a", "aac", "mp4", "webm"):
        path = tmp_path / f"a.{ext}"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=5:sample_rate=48000", str(path)], check=True)
        assert await probe_duration(path) == pytest.approx(5, abs=0.5), ext
        assert await probe_duration(await normalise(path, 2)) == pytest.approx(3, abs=0.1), ext
        with pytest.raises(TranscriptionError, match="too long"):
            await transcribe(path, "", settings)
