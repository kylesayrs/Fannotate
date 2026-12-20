"""Prompt construction.

Each pane uses one system prompt per job that is identical for every line, so it can be cached
(explicit `cache_control` on the system block). Everything that varies per line — the line number,
its text, its translation and, with conditional generation, the outputs of the preceding lines —
goes in the user turn, after the cache breakpoint.
"""

from __future__ import annotations

from .segment import Segment


def render_document(segments: list[Segment], texts: list[str] | None = None) -> str:
    """Number every segment: `[12] text`. Paragraph breaks are kept as blank lines."""
    lines: list[str] = []
    for seg in segments:
        if seg.brk == 2 and lines:
            lines.append("")
        text = texts[seg.id] if texts is not None else seg.text
        lines.append(f"[{seg.id + 1}] {text}")
    return "\n".join(lines)


def _source_noun(kind: str) -> str:
    return "an automatic transcription of an audio recording" if kind == "audio" else "a text document"


def _previous_block(tag: str, previous: list[tuple[Segment, str]]) -> str:
    """The preceding lines' outputs, oldest first, as `[N] output`."""
    if not previous:
        return ""
    body = "\n".join(f"[{seg.id + 1}] {text}" for seg, text in previous)
    return f"<{tag}>\n{body}\n</{tag}>\n\n"


def translation_system(segments: list[Segment], kind: str, target_language: str, conditioned: bool = False) -> str:
    return f"""You are translating {_source_noun(kind)} one line at a time. The full source is below; each line is numbered.

<document>
{render_document(segments)}
</document>

The user will send one numbered line from this document. Translate only that line into {target_language}.
Use the surrounding document to resolve ambiguity: pronouns, omitted subjects, idioms, slang, tone, register and recurring terms. Keep names consistent across lines. If the line is already in {target_language}, return it unchanged.{_TRANSLATION_CONDITIONED if conditioned else ""}{" The transcription may contain recognition errors; translate what was most plausibly said." if kind == "audio" else ""}

Reply with the translation only: no quotation marks, no line number, no notes or commentary."""


_TRANSLATION_CONDITIONED = (
    " The user may also send your translations of the lines just before it, inside <previous_translations>."
    " Continue them: keep names, terms, register and tone consistent with them, and let the line read on"
    " naturally from them. Do not translate or repeat them."
)


def translation_user(seg: Segment, previous: list[tuple[Segment, str]] | None = None) -> str:
    return _previous_block("previous_translations", previous or []) + f"Line {seg.id + 1}:\n{seg.text}"


def annotation_system(
    segments: list[Segment],
    kind: str,
    language: str,
    context: str,
    has_translation: bool,
    conditioned: bool = False,
) -> str:
    ctx = f"\n\nContext from the reader:\n<reader_context>\n{context.strip()}\n</reader_context>" if context.strip() else ""
    source = "transcription" if kind == "audio" else "source text"
    trans = " and its translation" if has_translation else ""
    return f"""You are annotating {_source_noun(kind)} line by line for a reader who wants to understand what each line means in context. The full {source} is below; each line is numbered.

<document>
{render_document(segments)}
</document>{ctx}

The user will send one numbered line{trans}. Write a short annotation explaining what that line means in context. Cover whatever actually matters for this line: idioms and slang, cultural, historical or literary references, wordplay or double meanings, notable grammar or word choice, tone and implication, and how it connects to earlier or later lines. Skip anything obvious; if the line is plain, say so in one sentence.{" Do not restate the translation." if has_translation else ""}{_ANNOTATION_CONDITIONED if conditioned else ""}

Write in {language}. Keep it to 2–5 sentences or a few short bullet points. Use light markdown only (**bold**, *italics*, and "- " bullets); no headings and no line number."""


_ANNOTATION_CONDITIONED = (
    " The user may also send your annotations of the lines just before it, inside <previous_annotations>."
    " Build on them: do not re-explain a point already made there (refer back briefly if needed), and keep"
    " terminology consistent with them. Annotate only the current line."
)


def annotation_user(
    seg: Segment,
    translation: str | None,
    target_language: str,
    previous: list[tuple[Segment, str]] | None = None,
) -> str:
    msg = _previous_block("previous_annotations", previous or []) + f"Line {seg.id + 1}:\n{seg.text}"
    if translation:
        msg += f"\n\nTranslation ({target_language}):\n{translation}"
    return msg
