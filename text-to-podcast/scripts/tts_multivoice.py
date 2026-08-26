#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "kokoro>=0.9.4",
#   "soundfile>=0.12",
#   "numpy>=1.26",
# ]
# ///
"""Multi-voice Kokoro TTS for dialogue / interview transcripts.

Input is a text file whose blank-line-separated paragraphs each begin with a
speaker tag in square brackets, e.g.:

    [HOST] Welcome back to the show.

    [GUEST] Glad to be here.

Each tag is mapped to a voice with a repeatable --voice TAG=VOICE flag, where
VOICE is an alias (female/male) or a full Kokoro voice id (af_heart, bm_george,
…). A paragraph with no recognized tag uses --default-voice. Segments are joined
with a short pause, and a slightly longer pause on every speaker change so the
back-and-forth is easy to follow.

Example:
    uv run --script tts_multivoice.py interview.txt out.wav \
        --voice HOST=female --voice GUEST=bm_george
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
from kokoro import KPipeline

# Reuse the single-voice script's voice table and alias resolution so the two
# stay in sync.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from tts import (  # noqa: E402
    SAMPLE_RATE,
    _fade_edges as fade_edges,
    resolve_voice,
    KOKORO_REPO_ID,
    strip_markdown,
)

TAG_RE = re.compile(r"^\[([A-Za-z0-9_-]+)\]\s*(.*)$", re.DOTALL)


def main() -> int:
    ap = argparse.ArgumentParser(description="Multi-voice Kokoro TTS: tagged text → wav")
    ap.add_argument("input", type=Path, help="Input text file (UTF-8), paragraphs tagged [TAG]")
    ap.add_argument("output", type=Path, help="Output .wav path")
    ap.add_argument(
        "--voice",
        action="append",
        default=[],
        metavar="TAG=VOICE",
        help="Map a speaker tag to a voice (alias or full id). Repeatable.",
    )
    ap.add_argument("--default-voice", default="af_heart", metavar="VOICE",
                    help="Voice for untagged paragraphs. Default: af_heart.")
    ap.add_argument("--speed", type=float, default=1.0)
    args = ap.parse_args()

    voice_for_tag: dict[str, str] = {}
    for spec in args.voice:
        if "=" not in spec:
            raise SystemExit(f"--voice expects TAG=VOICE, got {spec!r}")
        tag, name = spec.split("=", 1)
        voice_for_tag[tag.strip()] = resolve_voice(name.strip())
    default_voice = resolve_voice(args.default_voice)

    raw = args.input.read_text(encoding="utf-8")
    paras = [p for p in (b.strip() for b in raw.split("\n\n")) if p]

    # Lazily build one pipeline per language code (voice[0]) and cache it.
    pipelines: dict[str, KPipeline] = {}

    def pipeline_for(voice: str) -> KPipeline:
        lang = voice[0]
        if lang not in pipelines:
            pipelines[lang] = KPipeline(lang_code=lang, repo_id=KOKORO_REPO_ID)
        return pipelines[lang]

    short_gap = np.zeros(int(SAMPLE_RATE * 0.35), dtype=np.float32)
    turn_gap = np.zeros(int(SAMPLE_RATE * 0.7), dtype=np.float32)

    # Write segments to disk as they're synthesized rather than accumulating
    # them — an hour of float32 audio is ~350 MB, too much for long dialogues.
    frames = 0
    prev_tag: str | None = None
    started = False
    with sf.SoundFile(args.output, "w", samplerate=SAMPLE_RATE, channels=1, subtype="PCM_16") as out:
        for i, para in enumerate(paras, 1):
            m = TAG_RE.match(para)
            if m:
                tag, text = m.group(1), m.group(2)
                voice = voice_for_tag.get(tag, default_voice)
            else:
                tag, text, voice = "", para, default_voice
            text = " ".join(text.split())
            # Strip markdown from the spoken text so Kokoro never reads "#" as
            # "hash" or "*" as "asterisk" (same guard as tts.py).
            text = strip_markdown(text)
            if not text:
                continue
            print(f"[{i}/{len(paras)}] ({tag or '-'}/{voice}) {text[:55]}{'…' if len(text) > 55 else ''}",
                  file=sys.stderr)
            chunks = [
                a.numpy() if hasattr(a, "numpy") else np.asarray(a)
                for _, _, a in pipeline_for(voice)(text, voice=voice, speed=args.speed)
            ]
            if not chunks:
                continue
            if started:
                gap = turn_gap if tag != prev_tag else short_gap
                out.write(gap)
                frames += len(gap)
            segment = fade_edges(np.concatenate(chunks))
            out.write(segment)
            frames += len(segment)
            started = True
            prev_tag = tag

    print(f"Wrote {args.output} ({frames / SAMPLE_RATE:.1f}s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
