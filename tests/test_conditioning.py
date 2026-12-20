"""Conditional generation: lines see the outputs of the lines before them."""

import asyncio
import re

import pytest

from fannotate.config import Settings, _conditioning
from fannotate.jobserver import prompts
from fannotate.jobserver.jobs import JobStore
from fannotate.jobserver.llm import LLM, Result
from fannotate.jobserver.pipeline import run_job, runs
from fannotate.jobserver.segment import Segment


def _line_no(user: str) -> int:
    return int(re.search(r"^Line (\d+):", user, re.M).group(1)) - 1


class RecordingLLM:
    """Echoes each line, records every request and the order calls finish in."""

    def __init__(self):
        self.users = {"translation": {}, "annotation": {}}
        self.systems = {}
        self.done = {"translation": [], "annotation": []}

    async def generate(self, system, user, *, effort):
        pane = "translation" if system.startswith("You are translating") else "annotation"
        i = _line_no(user)
        self.systems[pane] = system
        self.users[pane][i] = user
        await asyncio.sleep(0.001 * ((i * 7) % 5))  # finish out of order unless forced
        self.done[pane].append(i)
        return Result(text=f"{pane[0].upper()}{i}")


def _job(tmp_path, n=20, panes=("translation", "annotation")):
    store = JobStore(tmp_path)
    job = store.create(kind="text", filename="t", panes=list(panes), target_language="French",
                       source_language="", context="")
    (store.dir(job) / "source.txt").write_text("\n".join(f"Sentence {i}." for i in range(n)))
    return store, job


def test_runs_split():
    assert [list(r) for r in runs(5, 2)] == [[0, 1], [2, 3], [4]]
    assert [list(r) for r in runs(5, 0)] == [[0, 1, 2, 3, 4]]
    assert runs(0, 8) == []


def test_mode_parsing():
    assert _conditioning("off") == "off" and _conditioning("0") == "off"
    assert _conditioning("1") == "both" and _conditioning("Translation") == "translation"
    with pytest.raises(ValueError):
        _conditioning("sometimes")
    s = Settings(conditional_generation="translation")
    assert s.conditioned("translation") and not s.conditioned("annotation")
    assert not Settings(conditional_generation="both", conditioning_window=0).conditioned("translation")


def test_prompt_includes_previous_outputs():
    segs = [Segment(i, f"src {i}") for i in range(3)]
    user = prompts.translation_user(segs[2], [(segs[0], "t0"), (segs[1], "t1")])
    assert user == "<previous_translations>\n[1] t0\n[2] t1\n</previous_translations>\n\nLine 3:\nsrc 2"
    assert prompts.translation_user(segs[0], []) == "Line 1:\nsrc 0"
    ann = prompts.annotation_user(segs[1], "t1", "French", [(segs[0], "a0")])
    assert ann.startswith("<previous_annotations>\n[1] a0\n</previous_annotations>\n\nLine 2:\nsrc 1")
    assert ann.endswith("Translation (French):\nt1")
    # The system prompt only mentions the previous outputs when they are sent; it is the same for every line.
    assert "previous_translations" in prompts.translation_system(segs, "text", "French", conditioned=True)
    assert "previous_translations" not in prompts.translation_system(segs, "text", "French")
    assert "previous_annotations" in prompts.annotation_system(segs, "text", "French", "", True, conditioned=True)


async def test_translation_conditioned_in_order(tmp_path):
    store, job = _job(tmp_path, n=20)
    llm = RecordingLLM()
    settings = Settings(conditional_generation="translation", conditioning_window=3, conditioning_run=8)
    await run_job(job, store, llm, settings)
    assert job.status == "done"

    t = llm.users["translation"]
    assert "<previous" not in t[0] and "<previous" not in t[8] and "<previous" not in t[16]  # run starts
    assert t[5].startswith("<previous_translations>\n[3] T2\n[4] T3\n[5] T4\n</previous_translations>")
    assert t[9].startswith("<previous_translations>\n[9] T8\n</previous_translations>")  # never crosses a run
    # Within each run, lines finished in order.
    order = llm.done["translation"]
    for r in runs(20, 8):
        seen = [i for i in order if i in r]
        assert seen == list(r)
    # Annotation is not conditioned in this mode, but still gets its own line's translation.
    assert all("<previous" not in u for u in llm.users["annotation"].values())
    assert "Translation (French):\nT7" in llm.users["annotation"][7]
    assert job.outputs["translation"] == [f"T{i}" for i in range(20)]


async def test_both_conditioned_whole_document(tmp_path):
    store, job = _job(tmp_path, n=6)
    llm = RecordingLLM()
    await run_job(job, store, llm, Settings(conditional_generation="both", conditioning_window=2, conditioning_run=0))
    assert llm.done["translation"] == list(range(6)) and llm.done["annotation"] == list(range(6))
    assert llm.users["annotation"][4].startswith("<previous_annotations>\n[3] A2\n[4] A3\n</previous_annotations>")
    assert "previous_annotations" in llm.systems["annotation"]


async def test_off_sends_no_previous_outputs(tmp_path):
    store, job = _job(tmp_path, n=10)
    llm = RecordingLLM()
    await run_job(job, store, llm, Settings(conditional_generation="off"))
    assert job.status == "done"
    for pane in ("translation", "annotation"):
        assert all("<previous" not in u for u in llm.users[pane].values())
        assert "previous_" not in llm.systems[pane]


async def test_failed_line_is_skipped_in_window(tmp_path):
    from fannotate.jobserver.llm import GenerationError

    class FlakyLLM(RecordingLLM):
        async def generate(self, system, user, *, effort):
            if system.startswith("You are translating") and _line_no(user) == 1:
                raise GenerationError("declined")
            return await super().generate(system, user, effort=effort)

    store, job = _job(tmp_path, n=4, panes=("translation",))
    llm = FlakyLLM()
    await run_job(job, store, llm, Settings(conditional_generation="translation", conditioning_window=3))
    assert job.errors["translation"][1] == "declined"
    assert llm.users["translation"][2].startswith("<previous_translations>\n[1] T0\n</previous_translations>")


async def test_fake_llm_with_previous_outputs():
    llm = LLM(Settings(fake_llm=True))
    segs = [Segment(0, "Bonjour."), Segment(1, "Ça va ?")]
    system = prompts.translation_system(segs, "text", "English", conditioned=True)
    result = await llm.generate(system, prompts.translation_user(segs[1], [(segs[0], "Hello.")]), effort="low")
    assert result.text == "⟨translated⟩ Ça va ?"
