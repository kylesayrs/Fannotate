# Fannotate

Upload audio or text, or generate it from a prompt in a chosen language and difficulty, and get side-by-side, line-aligned panes: original (with an audio player), transcription, translation and annotation. Hover a line in any pane to highlight it everywhere. On a phone, one pane fills the screen: swipe left or right (or use the tabs) to move between them.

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
* **Gemini Notebook** (the Generate tab): `uv run notebooklm login` once, on the job server's machine (browser sign-in, saved under `~/.notebooklm`). This uses the unofficial [notebooklm-py](https://github.com/teng-lin/notebooklm-py) client, because Google's official Gemini Notebook API can't download audio overviews and has no research or text endpoints. Generation runs in a scratch notebook that is deleted afterwards (`FANNOTATE_NOTEBOOK_KEEP=1` keeps it).
* `ffmpeg` is required for audio: it converts to 16 kHz mono FLAC and finds the cut points.

`scripts/bench_stt.py` times a transcription strategy on one file.

## Users

Everything needs a login, and users only see their own annotations. There is no sign-up; add users with the script, on the machine that hosts the servers:

```bash
uv run python scripts/users.py add NAME
uv run python scripts/users.py --help    # password, rename, budget, disable, delete, claim, list
```

`claim NAME` gives a user the annotations made before there were users.

To put it on the internet, and for the spending limits, see [docs/DEPLOY.md](docs/DEPLOY.md).

## Run

```bash
./run.sh
```

Open http://127.0.0.1:8000. The web server (8000) proxies `/api/*` to the job server (8001); they can also be started on their own:

```bash
uv run uvicorn fannotate.jobserver.app:app --port 8001
uv run uvicorn fannotate.webserver.app:app --port 8000
```

Both must use the same data directory: it holds the users and the secret the web server uses to reach the job server.

Offline mode, for UI work without any API calls: `FANNOTATE_FAKE_LLM=1 FANNOTATE_FAKE_STT=1 FANNOTATE_FAKE_NOTEBOOK=1 ./run.sh`.

Job state and uploads are stored in `data/jobs/<id>/`.

## Tests

```bash
uv run pytest
```

## Layout

```
fannotate/
  config.py              settings from env / .env
  db.py                  users, sessions, usage ledger (SQLite, data/fannotate.db)
  security.py            password hashing, shared secret, login throttle
  jobserver/
    app.py               REST + SSE endpoints
    jobs.py              job state, event log, persistence
    generate.py          prompt → Gemini Notebook research + audio overview / text
    pipeline.py          segments → translation → annotation orchestration
    transcribe.py        Google STT v2 (sync / batch), ffmpeg normalisation
    segment.py           sentence segmentation for text and timed words
    prompts.py           cached system prompts + per-line user turns
    llm.py               Claude Messages API calls
    budget.py            prices and spending limits
  webserver/
    app.py               login, pages + streaming reverse proxy
    templates/           login.html, index.html, view.html
    static/              css, js (no build step)
```

## TODO

- [ ] Improve logo, lean into "fan" imagery, each pane is a segment of the fan
- [ ] Display API/service costs: show the job's total dollar cost on the main page; clicking it opens a new tab with a page showing that job's cost breakdown
- [ ] Implement flash cards
- [x] Add log in and security for public use
