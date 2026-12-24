"""Prompt → source material (audio overview or text) with Gemini Notebook (NotebookLM).

Google's official Gemini Notebook API (NotebookLM Enterprise, v1alpha) can start an audio
overview but has no way to download it, and no research or text endpoints, so this goes
through the unofficial ``notebooklm-py`` client, signed in with ``notebooklm login``.

Flow, in one scratch notebook (deleted afterwards unless FANNOTATE_NOTEBOOK_KEEP=1):

1. Plan: one cheap Claude call reads the prompt and decides whether it needs web research
   (and which query), the output language and the audio length. The user can force the
   research choice instead of "auto".
2. Sources: a notebook needs at least one. Links in the prompt are added as sources. With
   research, Gemini Notebook's web research (fast, or deep, which also writes a cited report)
   finds more and they are imported. With neither, the prompt itself is added as a text source.
3. Generate, from the prompt plus explicit rules for the chosen language and difficulty
   (`augment_prompt`): an audio overview steered by it (downloaded as .m4a), or a custom
   report written to it (downloaded as Markdown and flattened to plain lines).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from ..config import Settings
from .llm import LLM, GenerationError, Result

log = logging.getLogger(__name__)
# notebooklm-py polls every few seconds for minutes at a time; httpx logs each request at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)

RESEARCH_CHOICES = ("auto", "none", "fast", "deep")
KINDS = ("audio", "text")
MAX_LINKS = 10

RESEARCH_TIMEOUT = {"fast": 600.0, "deep": 2400.0}
# A search Gemini Notebook silently drops never shows up when polled; don't wait the full timeout for it.
RESEARCH_START_TIMEOUT = 90.0
RESEARCH_POLL_INTERVAL = 5.0
AUDIO_TIMEOUT = 2400.0
REPORT_TIMEOUT = 900.0

# Gemini Notebook output language → Speech-to-Text language code, so generated audio is not
# left to auto-detection.
STT_LANGUAGE = {
    "en": "en-US", "zh_Hans": "cmn-Hans-CN", "zh_Hant": "cmn-Hant-TW", "es": "es-ES", "es_419": "es-US",
    "es_MX": "es-US", "fr": "fr-FR", "fr_CA": "fr-FR", "de": "de-DE", "it": "it-IT", "pt_BR": "pt-BR",
    "pt_PT": "pt-PT", "ja": "ja-JP", "ko": "ko-KR", "ru": "ru-RU", "ar_eg": "ar-EG", "hi": "hi-IN",
    "tr": "tr-TR", "nl_NL": "nl-NL", "pl": "pl-PL", "vi": "vi-VN", "id": "id-ID", "he": "iw-IL", "iw": "iw-IL",
}


# Languages offered in the form (Gemini Notebook code → name used in the instructions). home.js lists the same codes.
LANGUAGES = {
    "en": "English", "es": "Spanish (Spain)", "es_419": "Spanish (Latin America)", "fr": "French", "de": "German",
    "it": "Italian", "pt_BR": "Portuguese (Brazil)", "pt_PT": "Portuguese (Portugal)", "ja": "Japanese",
    "ko": "Korean", "zh_Hans": "Mandarin Chinese (Simplified characters)",
    "zh_Hant": "Mandarin Chinese (Traditional characters)", "ru": "Russian", "ar_eg": "Arabic (Egypt)",
    "hi": "Hindi", "tr": "Turkish", "nl_NL": "Dutch", "pl": "Polish", "vi": "Vietnamese", "id": "Indonesian",
    "he": "Hebrew",
}

# Difficulty level → index into LEVEL_RULES. Each language uses the scale its learners know.
CEFR = {"A1": 0, "A2": 1, "B1": 2, "B2": 3, "C1": 4, "C2": 5}
SCALES = {
    "zh_Hans": {"HSK 1": 0, "HSK 2": 1, "HSK 3": 1, "HSK 4": 2, "HSK 5": 3, "HSK 6": 4},
    "zh_Hant": {f"TOCFL {i + 1}": i for i in range(6)},
    "ja": {"JLPT N5": 0, "JLPT N4": 1, "JLPT N3": 2, "JLPT N2": 3, "JLPT N1": 4},
    "ko": {f"TOPIK {i + 1}": i for i in range(6)},
}
HSK_WORDS = {"HSK 1": 150, "HSK 2": 300, "HSK 3": 600, "HSK 4": 1200, "HSK 5": 2500, "HSK 6": 5000}

_NO_FIGURES = "No idioms, proverbs, set literary phrases, slang, or elaborate metaphors."
_EXPLAIN = ("If a harder word cannot be avoided (a key term of the topic, for instance), explain it at once in "
            "simple words, then keep reusing that same word instead of synonyms.")
_SIMPLIFY = ("The sources are written for native adult speakers. Do not copy their wording: retell their ideas in "
             "simple words, and leave out details that cannot be said simply.")
# Named levels alone are followed only loosely, so each one is spelled out as concrete rules.
LEVEL_RULES = (
    ["Use only the most basic everyday words: people, family, food, time, places, simple actions and feelings.",
     "Every sentence is one short, simple statement or question of about 5 to 8 words. No subordinate clauses.",
     _NO_FIGURES, "Repeat important words and sentences often, and check understanding with simple questions.",
     _EXPLAIN, _SIMPLIFY],
    ["Use only very common everyday words that a beginner learns first.",
     "Keep sentences to about 10 words, with one idea each, joined only by simple words such as and, but, because.",
     _NO_FIGURES, "Repeat important words, and restate each main point in a second simple way.", _EXPLAIN, _SIMPLIFY],
    ["Use common, concrete, everyday words. Whenever a plain word and a formal or literary word mean the same, "
     "use the plain one.",
     "Keep sentences short, about 15 words at most, with one main idea and at most one subordinate clause.",
     _NO_FIGURES, _EXPLAIN, _SIMPLIFY],
    ["Use everyday vocabulary plus common words for abstract ideas. Avoid literary, bureaucratic and academic wording.",
     "Keep sentences clear and moderate in length, and avoid stacking clauses.",
     "Use an idiom only if it is very common, and make its meaning clear when you do.", _EXPLAIN],
    ["Use natural, varied vocabulary, including abstract and topic-specific words, common idioms and set phrases.",
     "Sentences can be complex, but avoid rare, archaic or highly literary wording."],
    ["Speak or write as for educated native speakers, with no simplification: full range of vocabulary, idioms, "
     "nuance and style."],
)


def levels_for(language: str) -> dict[str, int]:
    return SCALES.get(language, CEFR)


def augment_prompt(prompt: str, language: str = "", level: str = "") -> str:
    """The user's request plus explicit language and difficulty requirements for Gemini Notebook."""
    if not (language or level):
        return prompt
    out = [prompt, "", "Requirements, which take priority over any other language or level mentioned above "
                       "and over the style of the sources:"]
    if language:
        out.append(f"- Language: everything is in {LANGUAGES[language]}, from the first sentence to the last. "
                   "Do not switch languages, except for names that have no translation.")
    if level:
        size = f", who knows only about {HSK_WORDS[level]:,} words" if level in HSK_WORDS else ""
        name = level if " " in level else f"CEFR {level}"
        out.append(f"- Audience: a language learner at {name}{size}. They must be able to follow all of it.")
        out += [f"- {rule}" for rule in LEVEL_RULES[levels_for(language)[level]]]
        out.append("- Keep to this level all the way through; do not drift into harder language later on. "
                   "Do not talk about the level or these requirements.")
    return "\n".join(out)


class SourceGenerationError(Exception):
    pass


_URL = re.compile(r"https?://[^\s<>\"'`，。；：！？、）】》」]+")


def find_links(prompt: str) -> list[str]:
    """URLs in the prompt, without the punctuation around them, in order and without repeats."""
    links = []
    for url in _URL.findall(prompt):
        url = url.rstrip(".,;:!?*")
        while url.endswith((")", "]")) and url.count(url[-1]) > url.count({")": "(", "]": "["}[url[-1]]):
            url = url[:-1].rstrip(".,;:!?*")
        links.append(url)
    return list(dict.fromkeys(links))


def _without_links(text: str) -> str:
    return re.sub(r"\s+", " ", _URL.sub(" ", text).replace("``", " ")).strip()


@dataclass
class Plan:
    research: str  # none | fast | deep
    query: str
    language: str  # a notebooklm language code, e.g. "zh_Hans"; empty: let Gemini Notebook decide
    length: str  # short | default | long (audio only)
    title: str
    decided_by: str = "user"  # "claude" when research was "auto"

    def to_dict(self) -> dict:
        return asdict(self)


def _languages() -> dict[str, str]:
    from notebooklm._app.language import SUPPORTED_LANGUAGES

    return SUPPORTED_LANGUAGES


PLAN_SYSTEM = """You prepare requests for Gemini Notebook, which writes audio overviews (spoken \
conversations) and text documents from the sources in a notebook. Read the user's request and \
reply with one JSON object only, no prose:

{"research": "none" | "fast" | "deep",
 "query": "<web search query for the research, in the language best suited to find sources; topic words, \
never a URL; empty if none>",
 "language": "<output language code from the list below>",
 "length": "short" | "default" | "long",
 "title": "<a short title for the piece, in its output language>"}

research:
- "none" when the piece can be written from general knowledge: fiction, everyday conversations, \
  language-practice dialogues, explanations of stable, well-known topics.
- "fast" when it should reflect real, specific or current facts: news, prices, statistics, recent \
  events, particular people, places, products or works.
- "deep" only when the request asks for a thorough, analytical treatment of a broad topic that \
  needs many sources.
- Links in the request are always read and added as sources, separately from this research. If the \
  request is to be based on them, choose "none" unless it also asks for information beyond them.
Always fill in "query" with the topic if the request says research was chosen by the user.
language: the language the piece should be in (stated or implied); English if unclear.
length: "short" if the request says short, brief or quick; "long" if it asks for long or in-depth; \
otherwise "default".

Language codes: {languages}"""


def _heuristic_plan(prompt: str, research: str, language: str = "") -> Plan:
    return Plan(
        research="none" if research == "auto" else research,
        query=(_without_links(prompt) or prompt) if research not in ("auto", "none") else "",
        language=language,
        length="short" if re.search(r"\b(short|brief|quick)\b", prompt, re.I) else "default",
        title=prompt[:60],
        decided_by="default" if research == "auto" else "user",
    )


async def make_plan(
    prompt: str, research: str, llm: LLM, settings: Settings, language: str = ""
) -> tuple[Plan, Result | None]:
    """Decide research, language and length.

    `research` other than "auto", and a non-empty `language`, override Claude's choice.
    """
    if settings.fake_llm:
        return _heuristic_plan(prompt, research, language), None
    languages = _languages()
    system = PLAN_SYSTEM.replace("{languages}", ", ".join(f"{k} ({v})" for k, v in languages.items()))
    try:
        user = prompt if research in ("auto", "none") else f"{prompt}\n\n(Research chosen by the user: {research})"
        if language:
            user += f"\n\n(Output language chosen by the user, also for the title: {language})"
        result = await llm.generate(system, user, effort="low")
    except GenerationError as e:
        raise SourceGenerationError(f"Could not plan the generation: {e}") from e
    match = re.search(r"\{.*\}", result.text, re.S)
    try:
        data = json.loads(match.group(0)) if match else {}
    except json.JSONDecodeError:
        data = {}
    if not data:
        log.warning("unparseable plan %r; using defaults", result.text[:200])
        return _heuristic_plan(prompt, research, language), result

    chosen = data.get("research") if data.get("research") in ("none", "fast", "deep") else "none"
    plan = Plan(
        research=chosen if research == "auto" else research,
        # A URL is not a search query: Gemini Notebook accepts it but never runs the search.
        query=_without_links(str(data.get("query") or "")) or _without_links(prompt) or str(data.get("title") or prompt),
        language=language or (data.get("language") if data.get("language") in languages else ""),
        length=data.get("length") if data.get("length") in ("short", "default", "long") else "default",
        title=str(data.get("title") or "").strip()[:80] or prompt[:60],
        decided_by="claude" if research == "auto" else "user",
    )
    if plan.research == "none":
        plan.query = ""
    return plan, result


# --- text clean-up -----------------------------------------------------------
_CITATION = re.compile(r"\s?\[\d+(?:\s*[-–,]\s*\d+)*\]")


def markdown_to_lines(md: str) -> str:
    """Flatten a Markdown report into plain lines the segmenter can split."""
    out: list[str] = []
    for line in md.splitlines():
        s = line.strip()
        if len(s) > 5000:  # no real paragraph is this long, and the patterns below are slow on one
            out.append(s)
            continue
        if re.fullmatch(r"[-*_]{3,}", s) or s.startswith("|---"):
            continue
        s = re.sub(r"^#{1,6}\s*", "", s)
        s = re.sub(r"^>\s?", "", s)
        s = re.sub(r"^[-*+]\s+", "", s)
        s = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), s)
        s = re.sub(r"(?<!\w)[*_](\S.*?\S|\S)[*_](?!\w)", r"\1", s)
        s = re.sub(r"\[([^\]]+)\]\((?:[^)]+)\)", r"\1", s)
        s = _CITATION.sub("", s)
        out.append(s)
    text = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


TEXT_INSTRUCTIONS = (
    "Write exactly the piece requested below, in full, and nothing else: no preface, no analysis of "
    "the sources, no headings unless the piece itself has them, no citations. Put each paragraph, "
    "or each line of dialogue (with the speaker's name), on its own line.\n\nRequest: "
)


# --- generation ----------------------------------------------------------------
async def generate_source(
    prompt: str,
    kind: str,
    plan: Plan,
    out_dir: Path,
    settings: Settings,
    status: Callable[[str], None],
    instructions: str = "",
) -> Path:
    """Run the notebook steps; returns the downloaded audio file or the plain-text file.

    `instructions` is what Gemini Notebook is told to produce (see `augment_prompt`); by default the prompt.
    """
    if settings.fake_notebook:
        return await _fake(prompt, kind, out_dir, status)
    try:
        from notebooklm import NotebookLMClient
    except ImportError as e:  # pragma: no cover
        raise SourceGenerationError("notebooklm-py is not installed (uv sync).") from e

    try:
        async with NotebookLMClient.from_storage(profile=settings.notebook_profile) as client:
            return await _in_notebook(client, prompt, kind, plan, out_dir, settings, status, instructions or prompt)
    except SourceGenerationError:
        raise
    except Exception as e:  # noqa: BLE001
        raise SourceGenerationError(_explain(e)) from e


def _explain(e: Exception) -> str:
    from notebooklm import AuthError, RateLimitError

    log.error("Gemini Notebook failed", exc_info=e)
    if isinstance(e, AuthError) or isinstance(e, FileNotFoundError) or "storage_state" in str(e):
        log.error("Gemini Notebook is not signed in, or the sign-in expired: run `uv run notebooklm login`.")
        return "Generating sources is unavailable. Please tell the administrator (Gemini Notebook needs a new sign-in)."
    if isinstance(e, RateLimitError):
        return "Gemini Notebook's rate limit or daily quota was reached. Try again later."
    return "Gemini Notebook returned an error. Try again later."


async def _add_link(client, notebook_id: str, url: str) -> None:
    from notebooklm import SourceError

    try:
        await client.sources.add_url(notebook_id, url, wait=True)
    except SourceError as e:
        raise SourceGenerationError(
            f"Gemini Notebook could not read {url}. The page may block automated readers or need a sign-in."
        ) from e


async def _research(client, notebook_id: str, plan: Plan, settings: Settings, status: Callable[[str], None]) -> None:
    from notebooklm import ResearchStatus

    label = "Deep research (this can take 5–20 minutes)" if plan.research == "deep" else "Researching the web"
    status(f"{label}: {plan.query}")
    start = await client.research.start(notebook_id, plan.query, source="web", mode=plan.research)
    loop = asyncio.get_running_loop()
    began, seen = loop.time(), False
    while True:
        task = await client.research.poll(notebook_id, start.task_id)
        if task.status in (ResearchStatus.COMPLETED, ResearchStatus.FAILED):
            break
        seen = seen or task.status == ResearchStatus.IN_PROGRESS
        elapsed = loop.time() - began
        if not seen and elapsed >= RESEARCH_START_TIMEOUT:
            raise SourceGenerationError(f"Gemini Notebook did not start the web research for “{plan.query}”.")
        if elapsed >= RESEARCH_TIMEOUT[plan.research]:
            raise SourceGenerationError(f"Web research did not finish within {elapsed / 60:.0f} minutes.")
        await asyncio.sleep(RESEARCH_POLL_INTERVAL)
    if task.status != ResearchStatus.COMPLETED or not task.sources:
        raise SourceGenerationError(f"Research found nothing to use (status: {task.status.value}).")
    reports = [s for s in task.sources if s.report_markdown]
    pages = [s for s in task.sources if not s.report_markdown][: settings.notebook_max_sources]
    chosen = reports + pages
    status(f"Importing {len(chosen)} research source{'s' if len(chosen) != 1 else ''}…")
    await client.research.import_sources_with_verification(notebook_id, start.task_id, chosen, max_elapsed=600)


async def _in_notebook(client, prompt, kind, plan, out_dir, settings, status, instructions) -> Path:
    from notebooklm import AudioFormat, AudioLength, ReportFormat, ResearchError

    nb = await client.notebooks.create(f"Fannotate: {plan.title}")
    log.info("notebook %s for %r (%s)", nb.id, plan.title, plan)
    try:
        # Sources
        links = find_links(prompt)
        if links:
            status(f"Reading {links[0] if len(links) == 1 else f'{len(links)} links'}…")
            await asyncio.gather(*(_add_link(client, nb.id, url) for url in links))
        if plan.research != "none":
            try:
                await _research(client, nb.id, plan, settings, status)
            except (SourceGenerationError, ResearchError) as e:
                if not links:
                    raise
                log.warning("research failed, continuing with the prompt's links only: %s", e)
                status("Web research failed; continuing with the linked pages only…")
        elif not links:
            status("Adding the prompt as the notebook's source…")
            await client.sources.add_text(nb.id, plan.title, prompt, wait=True)

        sources = await client.sources.list(nb.id)
        if not sources:
            raise SourceGenerationError("The notebook has no usable sources.")
        await client.sources.wait_all_until_ready(nb.id, [s.id for s in sources], timeout=300)

        # Generation
        if kind == "audio":
            status("Generating the audio overview (usually 3–10 minutes)…")
            gen = await client.artifacts.generate_audio(
                nb.id,
                language=plan.language or None,
                instructions=instructions,
                audio_format=AudioFormat.DEEP_DIVE,
                audio_length={"short": AudioLength.SHORT, "long": AudioLength.LONG}.get(plan.length, AudioLength.DEFAULT),
            )
            done = await client.artifacts.wait_for_completion(nb.id, gen.task_id, timeout=AUDIO_TIMEOUT)
            if not done.is_complete:
                raise SourceGenerationError(f"Audio overview failed: {done.error or 'unknown error'}")
            status("Downloading the audio…")
            return Path(await client.artifacts.download_audio(nb.id, str(out_dir / "source.m4a")))

        status("Writing the text…")
        gen = await client.artifacts.generate_report(
            nb.id, ReportFormat.CUSTOM, language=plan.language or None, custom_prompt=TEXT_INSTRUCTIONS + instructions
        )
        done = await client.artifacts.wait_for_completion(nb.id, gen.task_id, timeout=REPORT_TIMEOUT)
        if not done.is_complete:
            raise SourceGenerationError(f"Text generation failed: {done.error or 'unknown error'}")
        md = Path(await client.artifacts.download_report(nb.id, str(out_dir / "generated.md")))
        dest = out_dir / "source.txt"
        dest.write_text(markdown_to_lines(md.read_text(encoding="utf-8")), encoding="utf-8")
        return dest
    finally:
        if settings.notebook_keep:
            log.info("keeping notebook %s", nb.id)
        else:
            try:
                await client.notebooks.delete(nb.id)
            except Exception:  # noqa: BLE001
                log.warning("could not delete notebook %s", nb.id, exc_info=True)


async def _fake(prompt: str, kind: str, out_dir: Path, status: Callable[[str], None]) -> Path:
    """Offline stand-in: a few placeholder lines, or 30 s of tone for audio."""
    status("Generating (fake notebook)…")
    await asyncio.sleep(1.0)
    if kind == "text":
        dest = out_dir / "source.txt"
        dest.write_text(
            f"Fake generated text for: {prompt}\n\nA: This is the first line.\nB: And this is the second one.\n"
            "A: Set FANNOTATE_FAKE_NOTEBOOK=0 for real generation.\n",
            encoding="utf-8",
        )
        return dest
    if not shutil.which("ffmpeg"):
        raise SourceGenerationError("ffmpeg is required for fake audio generation.")
    dest = out_dir / "source.m4a"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=30", str(dest),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise SourceGenerationError(f"ffmpeg failed: {err.decode(errors='replace')[-300:]}")
    return dest
