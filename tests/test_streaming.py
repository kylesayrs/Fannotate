"""End-to-end tests of event streaming: job server SSE → web server proxy → client.

Both servers run in-process under real uvicorn on ephemeral ports (httpx's ASGI transport would buffer
the response, which is exactly what we want to rule out). The LLM is replaced by a gated fake, so each
line is generated only when a test releases it; nothing talks to Claude or Google.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import socket
from collections import defaultdict
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

import fannotate.jobserver.app as jobapp
import fannotate.webserver.app as webapp
from fannotate.config import settings
from fannotate.jobserver.llm import Result

TIMEOUT = 5.0


class GateLLM:
    """Each call for (pane, line) blocks until the test calls release() for it."""

    def __init__(self) -> None:
        self.gates: dict[tuple[str, int], asyncio.Event] = defaultdict(asyncio.Event)

    def release(self, pane: str, *lines: int) -> None:
        for i in lines:
            self.gates[(pane, i)].set()

    async def generate(self, system, user, *, effort):
        pane = "translation" if system.startswith("You are translating") else "annotation"
        i = int(re.match(r"Line (\d+):", user).group(1)) - 1
        await self.gates[(pane, i)].wait()
        self.gates.pop((pane, i), None)  # one release lets one call through
        return Result(text=f"{pane} {i}", input_tokens=1, output_tokens=1)


@asynccontextmanager
async def serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}", server
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


@asynccontextmanager
async def job_server(tmp_path, monkeypatch):
    """The job server in fake mode, with a gated LLM. Yields (url, llm)."""
    monkeypatch.setattr(jobapp, "settings", dataclasses.replace(settings, data_dir=tmp_path, fake_llm=True,
                                                                fake_stt=True))
    async with serve(jobapp.app) as (job_url, _):
        llm = GateLLM()
        monkeypatch.setattr(jobapp, "llm", llm)
        yield job_url, llm


@pytest.fixture
async def stack(tmp_path, monkeypatch):
    """Job server + web server. Yields (job server url, proxied /api url, llm)."""
    async with job_server(tmp_path, monkeypatch) as (job_url, llm):
        fake = jobapp.settings
        monkeypatch.setattr(webapp, "settings", dataclasses.replace(fake, job_server_url=job_url))
        async with serve(webapp.app) as (web_url, _):
            yield job_url, f"{web_url}/api", llm


class Events:
    """Reads one SSE connection event by event, with a timeout on every read."""

    def __init__(self, client: httpx.AsyncClient, url: str):
        self.client, self.url = client, url
        self.comments = 0

    async def __aenter__(self):
        self._cm = self.client.stream("GET", self.url)
        self.resp = await self._cm.__aenter__()
        self._lines = self.resp.aiter_lines()
        return self

    async def __aexit__(self, *exc):
        await self._cm.__aexit__(*exc)

    async def next(self, timeout: float = TIMEOUT) -> dict | None:
        """The next event, or None when the server ends the stream."""
        async def read():
            data = []
            async for line in self._lines:
                if line.startswith(":"):
                    self.comments += 1
                elif line.startswith("data:"):
                    data.append(line[5:].strip())
                elif line == "" and data:
                    return json.loads("\n".join(data))
            return None

        return await asyncio.wait_for(read(), timeout)

    async def rest(self) -> list[dict]:
        out = []
        while (ev := await self.next()) is not None:
            out.append(ev)
        return out


async def create(client: httpx.AsyncClient, base: str, lines: int, panes: str = "translation") -> str:
    text = "\n".join(f"Sentence {i}." for i in range(lines))
    r = await client.post(f"{base}/jobs", data={"text": text, "panes": panes, "target_language": "French"})
    r.raise_for_status()
    return r.json()["id"]


async def until(cond, timeout: float = TIMEOUT) -> None:
    async def poll():
        while not cond():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout)


def apply(job: dict, ev: dict) -> None:
    """The client-side state machine (as in view.js), used to check replay gives the server's state."""
    if ev["type"] == "snapshot":
        job.clear()
        job.update(ev["job"])
    elif ev["type"] == "status":
        job.update(status=ev["status"], stage=ev["stage"], message=ev["message"])
    elif ev["type"] == "segments":
        job["segments"] = ev["segments"]
        for p in job["panes"]:
            job["outputs"][p] = [None] * len(ev["segments"])
            job["errors"][p] = [None] * len(ev["segments"])
    elif ev["type"] == "item":
        job["outputs"][ev["pane"]][ev["seg"]] = ev["text"]
        job["usage"] = ev["usage"]
    elif ev["type"] == "item_error":
        job["errors"][ev["pane"]][ev["seg"]] = ev["error"]
    elif ev["type"] == "done":
        job["status"], job["usage"] = "done", ev["usage"]
    elif ev["type"] == "error":
        job.update(status="error", message=ev["message"])


# ---------------------------------------------------------------------------------------------------

async def read_until_generating(es: Events) -> list[dict]:
    """Events up to the point where the job waits on the LLM (the snapshot may already be past it)."""
    seen = [await es.next()]
    assert seen[0]["type"] == "snapshot"
    while seen[0]["job"]["stage"] != "generating" and seen[-1].get("stage") != "generating":
        seen.append(await es.next())
    return seen


async def test_proxy_streams_each_event_as_it_happens(stack):
    _, api, llm = stack
    async with httpx.AsyncClient(timeout=None) as c:
        job_id = await create(c, api, 3)
        async with Events(c, f"{api}/jobs/{job_id}/events") as es:
            assert es.resp.headers["content-type"].startswith("text/event-stream")
            assert es.resp.headers["cache-control"] == "no-cache"
            assert es.resp.headers["x-accel-buffering"] == "no"
            assert "content-length" not in es.resp.headers
            await read_until_generating(es)

            # Each line arrives on its own while the following lines are still blocked, so nothing
            # between the generator and the client is holding events back.
            for i in range(3):
                llm.release("translation", i)
                ev = await es.next()
                assert (ev["type"], ev["seg"], ev["text"]) == ("item", i, f"translation {i}")

            tail = await es.rest()  # returns only because the server closes the stream after "done"
            assert [e["type"] for e in tail] == ["status", "done"]


def replay(events: list[dict]) -> dict:
    """Folds one connection's events into a job state; checks each line is delivered at most once."""
    assert events[0]["type"] == "snapshot" and all(e["type"] != "snapshot" for e in events[1:])
    items = [(e["pane"], e["seg"]) for e in events if e["type"] == "item"]
    assert len(items) == len(set(items)), items
    state: dict = {}
    for ev in events:
        apply(state, ev)
    return state


async def test_late_and_concurrent_subscribers_converge_on_server_state(stack):
    """Subscribers joining at different points (a reconnect is just a late join) all end up with exactly
    the server's final state: snapshot plus the events after it leave no gap and no duplicate."""
    job_url, api, llm = stack
    async with httpx.AsyncClient(timeout=None) as c:
        job_id = await create(c, api, 4, panes="translation,annotation")
        url = f"{api}/jobs/{job_id}/events"

        async with Events(c, url) as early, Events(c, f"{job_url}/jobs/{job_id}/events") as direct:
            early_events = await read_until_generating(early)
            direct_events = await read_until_generating(direct)
            llm.release("translation", 0, 1)
            llm.release("annotation", 0)
            await until(lambda: jobapp.store.get(job_id).outputs["annotation"][0] is not None)

            async with Events(c, url) as late:  # joins mid-job: its snapshot already holds lines 0-1
                late_events = [await late.next()]
                assert late_events[0]["job"]["outputs"]["translation"][:2] == ["translation 0", "translation 1"]
                llm.release("translation", 2, 3)
                llm.release("annotation", 1, 2, 3)
                late_events += await late.rest()
            early_events += await early.rest()
            direct_events += await direct.rest()

        final = (await c.get(f"{api}/jobs/{job_id}")).json()
        assert final["status"] == "done"
        assert final["outputs"]["annotation"] == [f"annotation {i}" for i in range(4)]
        for events in (early_events, direct_events, late_events):
            assert events[-1]["type"] == "done"
            assert replay(events) == final

        # Reconnecting after the job finished: one snapshot holding everything, then the stream ends.
        async with Events(c, url) as again:
            events = [await again.next(), *await again.rest()]
            assert [e["type"] for e in events] == ["snapshot"] and events[0]["job"] == final


async def test_finished_and_interrupted_jobs_after_restart(tmp_path, monkeypatch):
    """After a job-server restart the event log is gone; the persisted snapshot alone must be enough."""
    async with job_server(tmp_path, monkeypatch) as (api, llm):
        async with httpx.AsyncClient(timeout=None) as c:
            done_id = await create(c, api, 2)
            llm.release("translation", 0, 1)
            await until(lambda: jobapp.store.get(done_id).finished)
            running_id = await create(c, api, 2)
            await until(lambda: jobapp.store.get(running_id).stage == "generating")
            before = (await c.get(f"{api}/jobs/{done_id}")).json()

    # A new job server on the same data directory, as after a restart.
    async with job_server(tmp_path, monkeypatch) as (job_url, _):
        async with httpx.AsyncClient(timeout=None) as c:
            async with Events(c, f"{job_url}/jobs/{done_id}/events") as es:
                events = [await es.next(), *await es.rest()]
            assert [e["type"] for e in events] == ["snapshot"]
            assert events[0]["job"] == before

            async with Events(c, f"{job_url}/jobs/{running_id}/events") as es:
                events = [await es.next(), *await es.rest()]
            assert [e["type"] for e in events] == ["snapshot"]  # ends instead of waiting forever
            assert events[0]["job"]["status"] == "error"
            assert "restarted" in events[0]["job"]["message"]


async def test_client_disconnect_releases_upstream_stream(stack, monkeypatch):
    """Closing the browser's connection to the web server must also end the proxied job-server stream,
    or every abandoned tab would hold a job-server connection (and a slot in the proxy's pool)."""
    _, api, llm = stack
    waiting = 0
    real_wait = jobapp.store.wait

    async def counting_wait(*args, **kwargs):
        nonlocal waiting
        waiting += 1
        try:
            return await real_wait(*args, **kwargs)
        finally:
            waiting -= 1

    monkeypatch.setattr(jobapp.store, "wait", counting_wait)
    async with httpx.AsyncClient(timeout=None) as c:
        job_id = await create(c, api, 2)
        clients = [httpx.AsyncClient(timeout=None) for _ in range(5)]
        streams = [Events(cl, f"{api}/jobs/{job_id}/events") for cl in clients]
        for es in streams:
            await es.__aenter__()
            await read_until_generating(es)
        await until(lambda: waiting == 5)

        for es, cl in zip(streams, clients):
            await es.__aexit__(None, None, None)
            await cl.aclose()
        await until(lambda: waiting == 0)

        # The job itself is unaffected and a new subscriber still works.
        llm.release("translation", 0, 1)
        async with Events(c, f"{api}/jobs/{job_id}/events") as es:
            assert (await es.next())["type"] == "snapshot"
            await es.rest()
        assert jobapp.store.get(job_id).status == "done"


async def test_idle_stream_sends_keepalives_through_proxy(stack, monkeypatch):
    _, api, llm = stack
    monkeypatch.setattr(jobapp, "KEEPALIVE_SECONDS", 0.05)
    async with httpx.AsyncClient(timeout=None) as c:
        job_id = await create(c, api, 1)
        async with Events(c, f"{api}/jobs/{job_id}/events") as es:
            await read_until_generating(es)
            await asyncio.sleep(0.3)  # nothing to send: only keep-alive comments
            llm.release("translation", 0)
            assert (await es.next())["type"] == "item"
            assert es.comments >= 2
            await es.rest()


async def test_proxy_ends_event_stream_cleanly_when_upstream_drops(tmp_path, monkeypatch):
    """If the job server dies mid-stream, the browser should see an ordinary end of stream (EventSource
    then reconnects and gets a fresh snapshot), not an aborted response and a traceback in the log."""
    upstream = FastAPI()

    @upstream.get("/jobs/x/events")
    async def events():
        async def stream():
            yield 'data: {"type": "snapshot"}\n\n'
            await asyncio.sleep(0.05)
            raise RuntimeError("job server went away")  # uvicorn drops the connection mid-body

        return StreamingResponse(stream(), media_type="text/event-stream")

    async with serve(upstream) as (job_url, _):
        monkeypatch.setattr(webapp, "settings", dataclasses.replace(settings, job_server_url=job_url))
        async with serve(webapp.app) as (web_url, _):
            async with httpx.AsyncClient(timeout=None) as c:
                async with Events(c, f"{web_url}/api/jobs/x/events") as es:
                    assert await es.next() == {"type": "snapshot"}
                    assert await es.next() is None
