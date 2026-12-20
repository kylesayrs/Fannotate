# Fannotate

Upload audio or text and get side-by-side, line-aligned panes: original (with an audio player), transcription, translation and annotation. Hover a line in any pane to highlight it everywhere.

See [PLAN.md](PLAN.md) for the architecture and pipeline design.

<img width="1440" height="790" alt="three_section_example" src="https://github.com/user-attachments/assets/0407a6a0-a985-423d-bd6d-bdf6791eb90d" />
<img width="1440" height="792" alt="two_section_example" src="https://github.com/user-attachments/assets/a00d5b80-8a54-40fb-a97e-3e6cb00a1fc7" />

## Setup

```bash
uv sync
cp .env.example .env    # then fill it in
```

* **Claude**: `ant auth login`. The job server authenticates only through the `ant` CLI profile and ignores `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN`.
* **Google Speech-to-Text v2**: enable the Speech-to-Text API on a project, run `gcloud auth application-default login`, set `GOOGLE_CLOUD_PROJECT` and `FANNOTATE_GCS_BUCKET`. All audio is uploaded to the bucket. By default it is cut at pauses into pieces under a minute, transcribed in parallel with `Recognize` (about 20 s for 20 min of audio); `FANNOTATE_STT_STRATEGY=batch` uses one `BatchRecognize` operation instead, which is much slower.
* `ffmpeg` is required for audio: it converts to 16 kHz mono FLAC and finds the cut points.

`scripts/bench_stt.py` times a transcription strategy on one file.

## Run

```bash
./run.sh
```

Open http://127.0.0.1:8000. The web server (8000) proxies `/api/*` to the job server (8001); they can also be started on their own:

```bash
uv run uvicorn fannotate.jobserver.app:app --port 8001
uv run uvicorn fannotate.webserver.app:app --port 8000
```

Offline mode, for UI work without any API calls: `FANNOTATE_FAKE_LLM=1 FANNOTATE_FAKE_STT=1 ./run.sh`.

Job state and uploads are stored in `data/jobs/<id>/`.

## Security

Both servers spend your Claude and Google Cloud credentials, so they are locked to this machine:

* They listen on `127.0.0.1` only. Don't pass `--host 0.0.0.0`.
* They accept only loopback `Host` names, which blocks DNS rebinding. They also refuse browser requests from any other origin, including other ports on localhost, so a web page you visit cannot start jobs. To allow another host name, set `FANNOTATE_ALLOWED_HOSTS`.
* Pages are served with a strict Content-Security-Policy, and cannot be framed.
* `ANTHROPIC_BASE_URL` is ignored, so your `ant` login token can only go to the Anthropic API.
* `run.sh` uses `uv run --locked`, so dependencies come only from the hashes pinned in `uv.lock`.

Keep credentials out of the repo: prefer `gcloud auth application-default login` to key files. `.gitignore` excludes `.env` and common key-file names.

## Tests

```bash
uv run pytest
```

## Layout

```
fannotate/
  config.py              settings from env / .env
  jobserver/
    app.py               REST + SSE endpoints
    jobs.py              job state, event log, persistence
    pipeline.py          segments → translation → annotation orchestration
    transcribe.py        Google STT v2 (sync / batch), ffmpeg normalisation
    segment.py           sentence segmentation for text and timed words
    prompts.py           cached system prompts + per-line user turns
    llm.py               Claude Messages API calls
  webserver/
    app.py               static pages + streaming reverse proxy
    static/              index.html, view.html, css, js (no build step)
```

## TODO

- [ ] Improve logo
- [ ] Clean up upload page: lay out the selection elements vertically, not horizontally, to match the verticality of the pane layouts
- [ ] Display API/service costs: show the job's total dollar cost on the main page; clicking it opens a new tab with a page showing that job's cost breakdown
- [ ] Investigate and test streaming
- [ ] Decide on / add conditional generation: line-by-line translation/annotation conditioned on the translation/annotation of previous lines, for more coherent output
