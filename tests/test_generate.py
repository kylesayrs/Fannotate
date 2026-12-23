import dataclasses
from types import SimpleNamespace

import pytest
from notebooklm import ResearchStatus

from fannotate.config import Settings
from fannotate.jobserver import generate
from fannotate.jobserver.generate import (
    LANGUAGES, STT_LANGUAGE, _heuristic_plan, augment_prompt, find_links, levels_for, make_plan, markdown_to_lines,
)
from fannotate.jobserver.jobs import JobStore
from fannotate.jobserver.llm import Result
from fannotate.jobserver.pipeline import run_job


def test_markdown_to_lines():
    md = "# 房价\n\n**小明：** 最近房价又涨了 [1, 2]。\n\n---\n\n- *小红*：真的吗？[3]\n"
    assert markdown_to_lines(md) == "房价\n\n小明： 最近房价又涨了。\n\n小红：真的吗？"


def test_heuristic_plan_respects_user_choice():
    assert _heuristic_plan("a short chat", "auto").research == "none"
    plan = _heuristic_plan("housing prices in Beijing", "fast")
    assert plan.research == "fast" and plan.query and plan.length == "default"
    assert _heuristic_plan("a short chat", "none").length == "short"


class EchoLLM:
    async def generate(self, system, user, *, effort):
        return Result(text="x")


async def test_generated_text_runs_through_pipeline(tmp_path):
    settings = dataclasses.replace(Settings(), fake_notebook=True, fake_llm=True)
    store = JobStore(tmp_path)
    job = store.create(kind="text", filename="p", panes=["translation"], target_language="English",
                       source_language="", context="",
                       generation={"prompt": "A short dialogue", "research": "auto", "plan": None})
    await run_job(job, store, EchoLLM(), settings)
    assert job.status == "done", job.message
    assert job.generation["plan"]["research"] == "none"
    assert len(job.segments) >= 3 and all(t == "x" for t in job.outputs["translation"])


async def test_generated_audio_sets_media(tmp_path):
    settings = dataclasses.replace(Settings(), fake_notebook=True, fake_llm=True, fake_stt=True)
    store = JobStore(tmp_path)
    job = store.create(kind="audio", filename="p", panes=[], target_language="English",
                       source_language="", context="",
                       generation={"prompt": "A podcast", "research": "none", "plan": None})
    await run_job(job, store, EchoLLM(), settings)
    assert job.status == "done", job.message
    assert job.media_path and job.media_path.endswith(".m4a") and job.segments


NPR = "https://www.npr.org/transcripts/nx-s1-5766186"
LINK_PROMPT = f"Use this transcript as the research source `{NPR}`. Generate a podcast about money."


def test_find_links():
    assert find_links(LINK_PROMPT) == [NPR]
    assert find_links(f"看看{NPR}。再看 ({NPR}), https://en.wikipedia.org/wiki/A_(b).") == [
        NPR, "https://en.wikipedia.org/wiki/A_(b)"]
    assert find_links("no links") == []


async def test_url_is_never_the_search_query():
    class UrlPlanner:
        async def generate(self, system, user, *, effort):
            return Result(text=f'{{"research": "fast", "query": "{NPR}", "language": "zh_Hans", "title": "t"}}')

    plan, _ = await make_plan(LINK_PROMPT, "fast", UrlPlanner(), dataclasses.replace(Settings(), fake_llm=False))
    assert plan.query and "http" not in plan.query


class FakeNotebook:
    """Records calls; research is accepted but never registers, like the real service with a URL query."""

    def __init__(self):
        self.calls = []
        self.notebooks = self.sources = self.research = self.artifacts = self

    async def create(self, title):
        return SimpleNamespace(id="nb")

    async def delete(self, nb):
        self.calls.append("delete")

    async def add_url(self, nb, url, wait):
        self.calls.append(("url", url))

    async def add_text(self, nb, title, text, wait):
        self.calls.append("text")

    async def start(self, nb, query, source, mode):
        self.calls.append("research")
        return SimpleNamespace(task_id="t")

    async def poll(self, nb, task):
        return SimpleNamespace(status=ResearchStatus.NOT_FOUND, sources=())

    async def list(self, nb):
        return [SimpleNamespace(id="s")]

    async def wait_all_until_ready(self, nb, ids, timeout):
        pass

    async def generate_audio(self, nb, **kw):
        return SimpleNamespace(task_id="a")

    async def wait_for_completion(self, nb, task, timeout):
        return SimpleNamespace(is_complete=True)

    async def download_audio(self, nb, path):
        return path


async def _run_notebook(tmp_path, prompt, research):
    nb, plan = FakeNotebook(), generate._heuristic_plan(prompt, research)
    await generate._in_notebook(nb, prompt, "audio", plan, tmp_path, Settings(), lambda m: None, prompt)
    return nb.calls


async def test_links_become_sources(tmp_path):
    assert await _run_notebook(tmp_path, LINK_PROMPT, "none") == [("url", NPR), "delete"]
    assert await _run_notebook(tmp_path, "a chat", "none") == ["text", "delete"]


async def test_research_that_never_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(generate, "RESEARCH_START_TIMEOUT", 0.02)
    monkeypatch.setattr(generate, "RESEARCH_POLL_INTERVAL", 0.01)
    # With a link there is still something to work from; without one the job fails promptly.
    assert await _run_notebook(tmp_path, LINK_PROMPT, "fast") == [("url", NPR), "research", "delete"]
    with pytest.raises(generate.SourceGenerationError, match="did not start"):
        await _run_notebook(tmp_path, "money", "fast")


def test_augment_prompt():
    assert augment_prompt("a chat") == "a chat"
    text = augment_prompt("a chat", "zh_Hans", "HSK 4")
    assert text.startswith("a chat\n") and "Mandarin Chinese" in text and "1,200 words" in text and "No idioms" in text
    assert "CEFR B1" in augment_prompt("a chat", "", "B1")
    assert "Audience" not in augment_prompt("a chat", "fr")
    for language in ("", *LANGUAGES):
        for level in levels_for(language):
            assert level in augment_prompt("a chat", language, level)


def test_offered_languages_are_supported():
    assert set(LANGUAGES) <= set(generate._languages()) and set(LANGUAGES) <= set(STT_LANGUAGE)


async def test_chosen_language_overrides_the_planner():
    class EnglishPlanner:
        async def generate(self, system, user, *, effort):
            return Result(text='{"research": "none", "language": "en", "title": "t"}')

    settings = dataclasses.replace(Settings(), fake_llm=False)
    assert (await make_plan("a chat", "auto", EnglishPlanner(), settings, "ja"))[0].language == "ja"
    assert (await make_plan("a chat", "auto", EnglishPlanner(), settings))[0].language == "en"


async def test_instructions_reach_gemini(tmp_path, monkeypatch):
    seen = {}

    async def fake_source(prompt, kind, plan, out_dir, settings, status, instructions):
        seen.update(prompt=prompt, language=plan.language, instructions=instructions)
        (out_dir / "source.txt").write_text("一。")

    monkeypatch.setattr("fannotate.jobserver.pipeline.generate_source", fake_source)
    store = JobStore(tmp_path)
    job = store.create(kind="text", filename="p", panes=[], target_language="English", source_language="", context="",
                       generation={"prompt": "a chat", "research": "none", "language": "zh_Hans", "level": "HSK 4",
                                   "plan": None})
    await run_job(job, store, EchoLLM(), dataclasses.replace(Settings(), fake_llm=True))
    assert job.status == "done", job.message
    assert seen["prompt"] == "a chat" and seen["language"] == "zh_Hans" and "HSK 4" in seen["instructions"]
