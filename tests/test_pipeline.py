import asyncio

from fannotate.config import Settings
from fannotate.jobserver.jobs import JobStore
from fannotate.jobserver.llm import GenerationError
from fannotate.jobserver.pipeline import run_job


class BrokeLLM:
    calls = 0

    async def generate(self, system, user, *, effort):
        BrokeLLM.calls += 1
        await asyncio.sleep(0)
        raise GenerationError("API error 400: credit balance is too low", fatal=True)


async def test_fatal_error_stops_job(tmp_path):
    store = JobStore(tmp_path)
    job = store.create(kind="text", filename="t", panes=["translation", "annotation"], target_language="French",
                       source_language="", context="")
    (store.dir(job) / "source.txt").write_text("\n".join(f"Line {i}." for i in range(50)))
    await run_job(job, store, BrokeLLM(), Settings())
    assert job.status == "error" and "credit balance" in job.message
    assert BrokeLLM.calls <= 2  # one warm-up call per pane, then nothing


class TimedLLM:
    """Translation is fast and annotation slow, like the real thing; records when calls start."""

    def __init__(self):
        self.t0 = asyncio.get_running_loop().time()
        self.starts = {"translation": [], "annotation": []}

    async def generate(self, system, user, *, effort):
        from fannotate.jobserver.llm import Result
        pane = "translation" if system.startswith("You are translating") else "annotation"
        self.starts[pane].append(asyncio.get_running_loop().time() - self.t0)
        await asyncio.sleep(0.01 if pane == "translation" else 0.03)
        return Result(text="x")


async def test_annotation_runs_alongside_translation(tmp_path):
    store = JobStore(tmp_path)
    job = store.create(kind="text", filename="t", panes=["translation", "annotation"], target_language="French",
                       source_language="", context="")
    (store.dir(job) / "source.txt").write_text("\n".join(f"Line {i}." for i in range(100)))
    llm = TimedLLM()
    await run_job(job, store, llm, Settings())
    assert job.status == "done"
    last_translation = max(llm.starts["translation"])
    started_early = sum(t < last_translation for t in llm.starts["annotation"])
    assert started_early >= 10, started_early  # annotations didn't wait for the whole translation pane
