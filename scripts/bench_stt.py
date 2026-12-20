"""Time transcription strategies on one audio file.

uv run python -u scripts/bench_stt.py AUDIO LANGUAGE STRATEGY [MODEL] [OUT_JSON]
"""

import asyncio
import dataclasses
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

from fannotate.config import Settings
from fannotate.jobserver.transcribe import transcribe


async def main() -> None:
    src, language, strategy = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    overrides = {"stt_strategy": strategy}
    if len(sys.argv) > 4 and sys.argv[4]:
        overrides["stt_model"] = sys.argv[4]
    settings = dataclasses.replace(Settings(), **overrides)
    work = Path(tempfile.mkdtemp(prefix=f"bench-{strategy}-"))
    audio = work / f"source{src.suffix}"
    shutil.copy(src, audio)
    timings: dict = {}
    t = time.perf_counter()
    segments, lang = await transcribe(audio, language, settings, timings)
    wall = time.perf_counter() - t
    print(json.dumps({"strategy": strategy, "model": settings.stt_model, "location": settings.stt_location,
                      "wall_s": round(wall, 2), "segments": len(segments), "language": lang,
                      "timings": {k: round(v, 2) if isinstance(v, float) else v for k, v in timings.items()}},
                     ensure_ascii=False))
    if len(sys.argv) > 5:
        Path(sys.argv[5]).write_text(json.dumps([s.to_dict() for s in segments], ensure_ascii=False, indent=1))
    shutil.rmtree(work)


asyncio.run(main())
