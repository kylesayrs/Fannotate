# Fannotate — implementation plan

## Architecture

Two Python (FastAPI) processes:

| Process | Port | Role |
|---|---|---|
| **Web server** (`fannotate.webserver`) | 8000 | Handles login, serves the home page and primary view (HTML/JS/CSS, no build step) and reverse-proxies the job endpoints under `/api/` to the job server, streaming bodies both ways (uploads, SSE, audio range requests). |
| **Job server** (`fannotate.jobserver`) | 8001 | Accepts jobs, runs the asyncio pipeline, persists job state to `data/jobs/<id>/`, and streams progress as Server-Sent Events. |

The browser never talks to Google or Anthropic directly; all keys live in the job server's environment.

The web server is the only public part. It authenticates the user (session cookie, users in `data/fannotate.db`) and passes the user id to the job server, which decides what that user may see and enforces the spending limits (`budget.py`). The job server only accepts requests carrying the secret in `data/internal_token`.

### Job server API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/jobs` | multipart: `file` or `text`, `panes`, `target_language`, `source_language`, `context` → `{id}` |
| `GET` | `/jobs/{id}` | full JSON snapshot |
| `GET` | `/jobs/{id}/events` | SSE: one `snapshot` event, then incremental events (`status`, `segments`, `item`, `item_error`, `done`, `error`) |
| `GET` | `/jobs/{id}/media` | original audio, with HTTP range support for seeking |

Every job keeps an append-only event log, so a client that connects late (or reconnects) gets a snapshot plus every event after it, with no gaps.

## Pipeline

**Generated sources** (`generate.py`) come first, then join the pipeline as an upload would. A prompt plus a type (audio or text) goes to Gemini Notebook through the unofficial `notebooklm-py` client (the official v1alpha API can start an audio overview but not download it, and has no research or text endpoints). One low-effort Claude call plans it: whether web research is needed (none / fast / deep, or the user forces one), the search query, the output language (unless chosen in the form) and the audio length. The form's language and difficulty (HSK, TOCFL, JLPT, TOPIK or CEFR, by language) become explicit rules on vocabulary, sentence length and idioms, appended to the prompt (`augment_prompt`); the result is stored in the job as `generation.instructions`. In a scratch notebook: links in the prompt are added as sources, research results are imported alongside them (with neither, the prompt is added as a text source), then an audio overview is generated and downloaded as `.m4a`, or a custom report is generated and flattened from Markdown into plain lines. The notebook is deleted afterwards. The planned language also fixes the Speech-to-Text language when the user left it on auto-detect.

```
audio ──► Google STT v2 (Chirp, word timestamps) ──┐
                                                   ├─► segments ─► translation (per line, parallel) ─► annotation (per line, parallel)
text  ──► line + sentence splitter ────────────────┘                     │                                  ▲
                                                                         └── line i's translation feeds ────┘ line i's annotation
```

1. **Transcription** — Google Cloud Speech-to-Text v2, `chirp_3` model in the `us` multi-region by default (configurable; `chirp_2` was withdrawn from us-central1), automatic punctuation and word time offsets. Audio is normalised with ffmpeg (16 kHz mono FLAC) when available. All audio goes through the GCS bucket. Default strategy `chunked`: cut at pauses (ffmpeg `silencedetect`) into pieces of at most 55 s, upload them, and run `Recognize` on every piece in parallel; word times are shifted back by each piece's offset and merged into one stream, so sentences that straddle a cut stay whole. Measured on an 18.4-min Mandarin lecture: 17.6 s end to end. The `batch` strategy (one `BatchRecognize` operation) is kept but is queue-bound: about 7 min even for a 10-s clip.
2. **Segmentation** — text: split by line, then by sentence (Latin and CJK punctuation, common abbreviations kept together); line and paragraph breaks are kept so the original pane keeps its layout. Audio: words are grouped into sentences on terminal punctuation, long pauses, or a length cap, each segment carrying start/end times.
3. **Translation** — one Messages API call per segment. The cached system prompt holds the whole numbered document and the instructions; the user message holds only `Line N: <text>`.
   - The suggested prompt put `<line_no>` inside the cached prefix. That makes every prefix unique and nothing would ever hit the cache, so the line number moved to the user turn.
   - The first call of each pane runs alone to write the cache; the remaining calls fan out concurrently (bounded by a semaphore) and read it. Firing everything at once would mean every request misses.
4. **Annotation** — same pattern. The cached prefix holds the source document (transcription for audio, never the audio itself) and the user's context; each user turn holds the line and that line's translation. Annotation of line *i* starts as soon as translation *i* is done, so both panes stream in parallel.
5. Model: `claude-opus-5-5`, adaptive thinking, effort `low` for translation and `medium` for annotation (configurable), with server-side refusal fallbacks enabled. Token usage, including cache reads and writes, is totalled per job and shown in the view.

## Front end

* **Home page**: drop a file or paste text, pick panes (transcription is always on for audio), output language, optional source language (audio), and context. Progress is shown live; once segmentation is done (the "initial waiting period") the browser is redirected to the primary view, which fills in line by line.
* **Primary view**: side-by-side vertical panes, each collapsible to a thin strip; at most three open (opening a fourth collapses the one opened longest ago). Hovering any segment highlights the same segment in every pane and scrolls the other panes to it. Audio pane: play/pause, seek, volume/mute, speed, a timeline with segment regions; clicking a segment anywhere seeks to it, and the playing segment is highlighted across panes.

## Extension points (kept in mind, not built yet)

* **Conditional generation** — `pipeline.run_pane` builds each user turn through a per-line callback, so it can await line *i-1*'s output and include it (sequential within a pane, still cache-friendly since the prefix is unchanged).
* **Limited context** — `prompts.render_document` takes the segment list; a windowed variant (lines *i-k…i+k*) would swap in there. Note that a per-line window changes the prefix per call, so it trades caching for fewer tokens; worth it only for very long documents.
* **Token streaming** — events are already streamed per line; switching `llm.generate` to `messages.stream()` and publishing `item_delta` events would stream within a line.
* Better segmentation (LLM- or model-based), retry of failed lines, auth/multi-user storage.
