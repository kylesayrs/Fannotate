"""Split sources into segments (per sentence for now)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

# brk: how a segment starts relative to the previous one.
SAME_LINE, NEW_LINE, NEW_PARAGRAPH = 0, 1, 2


@dataclass
class Segment:
    id: int
    text: str
    brk: int = NEW_LINE
    start: float | None = None  # seconds, audio only
    end: float | None = None

    def to_dict(self) -> dict:
        return {"id": self.id, "text": self.text, "brk": self.brk, "start": self.start, "end": self.end}

    @classmethod
    def from_dict(cls, d: dict) -> "Segment":
        return cls(**{k: d.get(k) for k in ("id", "text", "brk", "start", "end")})


# Latin terminal punctuation (+ closing quotes/brackets) followed by whitespace, or CJK terminal punctuation.
# The lookbehind tries each run of punctuation once, not once per character (quadratic on "......").
_BOUNDARY = re.compile(r"(?<![.!?…])([.!?…]+[\"'”’)\]»]*)(\s+)|([。！？]+[」』”’）)]*)")
_ABBREV = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e", "cf", "no", "vol",
    "fig", "p", "pp", "approx", "mt", "ft", "gen", "col", "lt", "sgt", "capt", "rev", "inc", "ltd", "co",
}
_TERMINAL = re.compile(r"[.!?…。！？][\"'”’)\]»」』）]*$")


def _is_abbreviation(piece: str) -> bool:
    if not piece.endswith("."):
        return False
    last = piece.rsplit(None, 1)[-1].rstrip(".").lower()
    return last in _ABBREV or (len(last) == 1 and last.isalpha())


def split_sentences(line: str) -> list[str]:
    pieces: list[str] = []
    start = 0
    for m in _BOUNDARY.finditer(line):
        end = m.end(1) if m.group(1) else m.end(3)
        piece = line[start:end].strip()
        if piece:
            pieces.append(piece)
        start = m.end()
    tail = line[start:].strip()
    if tail:
        pieces.append(tail)

    merged: list[str] = []
    for piece in pieces:
        if merged and _is_abbreviation(merged[-1]):
            merged[-1] = f"{merged[-1]} {piece}"
        else:
            merged.append(piece)
    return merged


def segment_text(text: str) -> list[Segment]:
    segments: list[Segment] = []
    pending_break = NEW_LINE
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line:
            if segments:
                pending_break = NEW_PARAGRAPH
            continue
        for j, sentence in enumerate(split_sentences(line)):
            brk = pending_break if j == 0 else SAME_LINE
            segments.append(Segment(id=len(segments), text=sentence, brk=brk if segments else NEW_LINE))
        pending_break = NEW_LINE
    return segments


@dataclass
class Word:
    text: str
    start: float
    end: float


_NO_SPACE_LANGS = ("zh", "ja", "th", "lo", "km", "my", "cmn", "yue")


def segment_words(
    words: list[Word],
    language: str | None = None,
    max_words: int | None = None,
    pause: float = 1.5,
) -> list[Segment]:
    """Group timed words into sentence segments.

    Ends on terminal punctuation or a long pause. Run-on stretches (common in ASR output, which
    often uses commas only) are broken at a comma once they get long, and hard-capped at `max_words`.
    """
    no_space = bool(language and language.lower().startswith(_NO_SPACE_LANGS))
    joiner = "" if no_space else " "
    # Chinese/Japanese ASR "words" are single characters, so the limits are in characters there.
    if max_words is None:
        max_words = 80 if no_space else 40
    soft_limit = max_words // 2
    words = clean_words(words)
    segments: list[Segment] = []
    current: list[Word] = []

    def flush() -> None:
        if not current:
            return
        text = joiner.join(w.text for w in current).strip()
        if text:
            brk = NEW_LINE
            if segments and segments[-1].end is not None and current[0].start - segments[-1].end > pause * 2:
                brk = NEW_PARAGRAPH
            segments.append(Segment(len(segments), text, brk, current[0].start, current[-1].end))
        current.clear()

    for w in words:
        if current and w.start - current[-1].end > pause:
            flush()
        current.append(w)
        if (
            _TERMINAL.search(w.text)
            or len(current) >= max_words
            or (len(current) >= soft_limit and _COMMA.search(w.text))
        ):
            flush()
    flush()
    return segments


_COMMA = re.compile(r"[,，、;；:：][\"'”’)\]»」』）]*$")


def _is_punctuation(text: str) -> bool:
    return all(unicodedata.category(c).startswith("P") or c.isspace() for c in text)


def clean_words(words: list[Word]) -> list[Word]:
    """Repair ASR word lists: attach punctuation tokens to the preceding word, and fill in missing
    end times (Chirp 3 reports end=0 for the word before a punctuation token)."""
    out: list[Word] = []
    for w in words:
        if _is_punctuation(w.text):
            if out:
                prev = out[-1]
                out[-1] = Word(prev.text + w.text, prev.start, max(prev.end, w.end, prev.start))
            continue
        out.append(Word(w.text, w.start, w.end))
    for i, w in enumerate(out):
        if w.end <= w.start:
            nxt = out[i + 1].start if i + 1 < len(out) else w.start
            w.end = max(w.start, nxt)
    return out


def segment_timed_transcripts(chunks: list[tuple[str, float, float]]) -> list[Segment]:
    """Fallback when there are no word timings: sentence-split each (text, start, end) chunk and
    spread its time span over the sentences in proportion to their length."""
    segments: list[Segment] = []
    for text, start, end in chunks:
        sentences = split_sentences(" ".join(text.split()))
        total = sum(len(s) for s in sentences) or 1
        t = start
        for s in sentences:
            dur = (end - start) * len(s) / total
            segments.append(Segment(len(segments), s, NEW_LINE, round(t, 3), round(t + dur, 3)))
            t += dur
    return segments
