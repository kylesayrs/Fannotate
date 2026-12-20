import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from fannotate.config import Settings
from fannotate.jobserver import app as jobapp
from fannotate.jobserver import pricing
from fannotate.jobserver.jobs import Job, JobStore
from fannotate.jobserver.llm import LLM, Result
from fannotate.jobserver.pipeline import run_job


def _job(store: JobStore) -> Job:
    return store.create(kind="text", filename="t", panes=["translation"], target_language="French",
                        source_language="", context="")


def test_claude_cost_per_token_type(tmp_path):
    job = _job(JobStore(tmp_path))
    job.record_claude(Result("x", input_tokens=1_000_000, output_tokens=1_000_000, cache_read=1_000_000,
                             cache_write=1_000_000, cache_write_1h=250_000, model="claude-opus-5-5"))
    cost = pricing.compute_cost(job.billing)
    p = pricing.CLAUDE_PRICES["claude-opus-5-5"]
    expected = p["input"] + p["output"] + p["cache_read"] + 0.75 * p["cache_write_5m"] + 0.25 * p["cache_write_1h"]
    assert cost["total"] == pytest.approx(expected)
    by_item = {line["item"]: line for line in cost["lines"]}
    assert by_item["Cache write tokens (5 min)"]["quantity"] == 750_000
    assert by_item["Cache write tokens (1 h)"]["quantity"] == 250_000
    assert cost["services"] == {"Claude": pytest.approx(expected)}
    assert not cost["simulated"]


def test_usage_is_kept_per_model(tmp_path):
    job = _job(JobStore(tmp_path))
    job.record_claude(Result("x", input_tokens=10, output_tokens=20, model="claude-opus-5-5"))
    job.record_claude(Result("x", input_tokens=10, output_tokens=20, model="claude-opus-5-5"))
    job.record_claude(Result("x", input_tokens=5, output_tokens=5, model="claude-sonnet-5-5"))
    assert job.billing["claude"]["claude-opus-5-5"]["requests"] == 2
    assert job.billing["claude"]["claude-opus-5-5"]["output"] == 40
    assert job.billing["claude"]["claude-sonnet-5-5"]["input"] == 5


def test_haiku_long_prompts_use_higher_prices(tmp_path):
    job = _job(JobStore(tmp_path))
    job.record_claude(Result("x", input_tokens=50_000, cache_read=60_000, model="claude-haiku-5-5"))
    job.record_claude(Result("x", input_tokens=50_000, model="claude-haiku-5-5"))
    assert set(job.billing["claude"]) == {"claude-haiku-5-5", "claude-haiku-5-5 (prompt > 100k)"}


def test_unknown_model_is_reported_not_priced(tmp_path):
    job = _job(JobStore(tmp_path))
    job.record_claude(Result("x", input_tokens=100, model="claude-future-9"))
    cost = pricing.compute_cost(job.billing)
    assert cost["unpriced_models"] == ["claude-future-9"]
    assert cost["total"] == 0
    assert cost["lines"][0]["cost"] is None


def test_stt_cost(tmp_path):
    job = _job(JobStore(tmp_path))
    job.record_stt("chunked", "chirp_3", 600, 11)
    cost = pricing.compute_cost(job.billing)
    assert cost["total"] == pytest.approx(10 * pricing.STT_PRICES_PER_MINUTE["chirp_3"])
    assert cost["lines"][0]["model"] == "chunked/chirp_3"
    assert cost["lines"][0]["requests"] == 11


def test_billed_seconds_round_up_per_request():
    assert pricing.billed_seconds(54.2) == 55
    assert pricing.billed_seconds(55.0) == 55
    assert pricing.billed_seconds(0) == 0


def test_billing_survives_reload(tmp_path):
    store = JobStore(tmp_path)
    job = _job(store)
    job.status = "done"
    job.record_claude(Result("x", input_tokens=7, model="claude-opus-5-5"))
    job.record_stt("batch", "chirp_3", 30, 1, simulated=True)
    store._write(job)
    data = json.loads((store.dir(job) / "job.json").read_text())
    assert "cost" not in data  # derived, not stored
    again = JobStore(tmp_path).get(job.id)
    assert again.billing == job.billing
    assert again.cost_summary() == job.cost_summary()
    assert again.cost_summary()["simulated"]


async def test_fake_llm_records_simulated_usage(tmp_path):
    settings = replace(Settings(), fake_llm=True, data_dir=tmp_path)
    store = JobStore(tmp_path)
    job = store.create(kind="text", filename="t", panes=["translation", "annotation"], target_language="French",
                       source_language="", context="")
    (store.dir(job) / "source.txt").write_text("One line.\nAnother line.")
    await run_job(job, store, LLM(settings), settings)
    assert job.status == "done"
    usage = job.billing["claude"][settings.model]
    assert usage["requests"] == 4 and usage["input"] > 0 and usage["output"] > 0
    summary = job.cost_summary()
    assert summary["simulated"] and summary["total"] > 0


def test_cost_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(jobapp, "settings", replace(Settings(), data_dir=tmp_path, fake_llm=True, fake_stt=True))
    with TestClient(jobapp.app) as client:
        job = _job(jobapp.store)
        job.record_claude(Result("x", input_tokens=1000, output_tokens=500, model="claude-opus-5-5"))
        job.record_stt("chunked", "chirp_3", 120, 3)

        resp = client.get(f"/jobs/{job.id}/cost")
        assert resp.status_code == 200
        body = resp.json()
        p = pricing.CLAUDE_PRICES["claude-opus-5-5"]
        claude = (1000 * p["input"] + 500 * p["output"]) / 1e6
        stt = 2 * pricing.STT_PRICES_PER_MINUTE["chirp_3"]
        assert body["currency"] == "USD"
        assert body["total"] == pytest.approx(claude + stt)
        assert body["services"]["Claude"] == pytest.approx(claude)
        assert body["services"]["Google Speech-to-Text v2"] == pytest.approx(stt)
        assert {line["item"] for line in body["lines"]} >= {"Input tokens", "Output tokens (incl. thinking)"}

        assert client.get(f"/jobs/{job.id}").json()["cost"]["total"] == pytest.approx(claude + stt)
        listed = {j["id"]: j for j in client.get("/jobs").json()}
        assert listed[job.id]["cost"]["total"] == pytest.approx(claude + stt)
        assert client.get("/jobs/nope/cost").status_code == 404
