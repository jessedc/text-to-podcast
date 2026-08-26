#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "kokoro>=0.9.4",
#   "soundfile>=0.12",
#   "numpy>=1.26",
# ]
# ///
"""
Kokoro-82M text-to-speech.

Usage:
    uv run --script tts.py input.txt out.wav [--voice af_heart] [--speed 1.0]

Voice name prefix encodes language + gender: a=American, b=British, j=Japanese,
z=Mandarin, e=Spanish, f=French, h=Hindi, i=Italian, p=Brazilian Portuguese;
f=female, m=male.
"""
from __future__ import annotations

import argparse
import re
import sys
import warnings
from pathlib import Path

import numpy as np
import soundfile as sf
from kokoro import KPipeline


SAMPLE_RATE = 24_000

# Kokoro's model definition triggers two noisy torch warnings on every load
# (an LSTM dropout=0.2/num_layers=1 mismatch and the deprecated
# torch.nn.utils.weight_norm). They come from third-party library code we
# can't change, so silence them at import time — they carry no information
# for the user. Do this before KPipeline is constructed below.
warnings.filterwarnings("ignore", message="dropout option adds dropout after all but last recurrent layer")
warnings.filterwarnings("ignore", message="`torch.nn.utils.weight_norm` is deprecated")

# The model repo on the HF Hub. Passing it explicitly silences the kokoro
# package's "WARNING: Defaulting repo_id to hexgrad/Kokoro-82M" print.
KOKORO_REPO_ID = "hexgrad/Kokoro-82M"

VOICES = [
    # American English — female
    "af_heart", "af_alloy", "af_aoede", "af_bella", "af_jessica",
    "af_kore", "af_nicole", "af_nova", "af_river", "af_sarah", "af_sky",
    # American English — male
    "am_adam", "am_echo", "am_eric", "am_fenrir", "am_liam",
    "am_michael", "am_onyx", "am_puck", "am_santa",
    # British English — female
    "bf_alice", "bf_emma", "bf_isabella", "bf_lily",
    # British English — male
    "bm_daniel", "bm_fable", "bm_george", "bm_lewis",
    # Japanese
    "jf_alpha", "jf_gongitsune", "jf_nezumi", "jf_tebukuro", "jm_kumo",
    # Mandarin Chinese
    "zf_xiaobei", "zf_xiaoni", "zf_xiaoxiao", "zf_xiaoyi",
    "zm_yunjian", "zm_yunxi", "zm_yunxia", "zm_yunyang",
    # Spanish
    "ef_dora", "em_alex", "em_santa",
    # French
    "ff_siwis",
    # Hindi
    "hf_alpha", "hf_beta", "hm_omega", "hm_psi",
    # Italian
    "if_sara", "im_nicola",
    # Brazilian Portuguese
    "pf_dora", "pm_alex", "pm_santa",
]
DEFAULT_VOICE = "af_heart"

# Convenience aliases so callers can say --voice female / --voice male without
# memorizing the full voice-id table. These resolve to a full id below.
VOICE_ALIASES = {"female": "af_heart", "male": "bm_george"}


def resolve_voice(name: str) -> str:
    """Map an alias (female/male) or a full voice id to a valid voice id."""
    if name in VOICE_ALIASES:
        return VOICE_ALIASES[name]
    if name in VOICES:
        return name
    raise SystemExit(
        f"Unknown voice {name!r}. Use an alias ({', '.join(VOICE_ALIASES)}) "
        f"or a full voice id (e.g. af_heart, bm_george). Full list: {', '.join(VOICES)}"
    )


def _fade_edges(audio: np.ndarray, fade_ms: float = 15.0) -> np.ndarray:
    # Ramp the first/last few ms to zero so the segment starts and ends on a
    # zero-crossing. Kokoro's chunk boundaries land at arbitrary amplitudes;
    # butting them straight against silence (or each other) steps the waveform
    # and produces an audible click. A short linear fade removes that step.
    n = int(SAMPLE_RATE * fade_ms / 1000.0)
    if n == 0 or audio.size < 2 * n:
        return audio
    out = audio.copy()
    ramp = np.linspace(0.0, 1.0, n, dtype=np.float32)
    out[:n] *= ramp
    out[-n:] *= ramp[::-1]
    return out


# Markdown syntax that must not reach the synthesizer. Kokoro reads the literal
# punctuation, so a "# Heading" becomes "hash heading" and a "*" becomes
# "asterisk". The reformat/expand LLM slots normally remove these, but markdown
# files can slip through, so strip deterministically at the TTS boundary. The
# strip is conservative: it drops the formatting markers but keeps the words,
# so prose is preserved and the content-preservation gates upstream are unaffected.
_MD_CODE_SPAN = re.compile(r"`{1,3}([^`]*?)`{1,3}")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MD_HEADING = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_MD_QUOTE = re.compile(r"^>\s?", re.MULTILINE)
_MD_BULLET = re.compile(r"^\s*[-*+]\s+", re.MULTILINE)
_MD_ORDERED = re.compile(r"^\s*\d+[.)]\s+", re.MULTILINE)
_MD_RULE = re.compile(r"^[ \t]*([-*_])\1{2,}[ \t]*$", re.MULTILINE)
_MD_EMPHASIS = re.compile(r"\*\*\*([^*]+)\*\*\*")
_MD_BOLD_STAR = re.compile(r"\*\*([^*]+)\*\*")
_MD_EM_STAR = re.compile(r"\*([^*]+)\*")
_MD_BOLD_UNDER = re.compile(r"__([^_]+)__")
_MD_EM_UNDER = re.compile(r"_([^_]+)_")
_MD_STRIKE = re.compile(r"~~([^~]+)~~")
_MD_HTML = re.compile(r"<[^>]+>")


def strip_markdown(text: str) -> str:
    """Remove markdown formatting tokens so TTS doesn't read them aloud.

    Handles headings, emphasis/bold/italic (star and underscore), inline code,
    links and images (keeping the link/image label text), bullet and ordered
    list markers, blockquotes, horizontal rules, strikethrough, and HTML tags.
    Markers are dropped but the words are kept.
    """
    text = _MD_CODE_SPAN.sub(r"\1", text)  # `code` -> code
    text = _MD_IMAGE.sub(r"\1", text)      # ![alt](url) -> alt
    text = _MD_LINK.sub(r"\1", text)       # [text](url) -> text
    text = _MD_HEADING.sub("", text)        # #,##,... Heading -> Heading
    text = _MD_QUOTE.sub("", text)          # > text -> text
    text = _MD_BULLET.sub("", text)         # - / * / + item -> item
    text = _MD_ORDERED.sub("", text)        # 1. item -> item
    text = _MD_RULE.sub("", text)           # --- / *** / ___ -> (blank)
    # Emphasis must be stripped longest-first so **bold** isn't eaten by *em*.
    for pat in (_MD_EMPHASIS, _MD_BOLD_STAR, _MD_EM_STAR,
                _MD_BOLD_UNDER, _MD_EM_UNDER, _MD_STRIKE):
        text = pat.sub(r"\1", text)
    text = _MD_HTML.sub("", text)           # <b>text</b> -> text
    return text


def _is_heading(para: str) -> bool:
    # A line with no sentence-final punctuation that is either short (the
    # reformat prompt's 1-10 word heading rule) or title-cased — some authors
    # write sentence-length headings. A longer pause before one marks the
    # section break the way a human narrator would.
    words = para.split()
    if not words or len(words) > 25 or para[-1] in ".?!…:;,":
        return False
    if len(words) <= 10 and (para[0].isupper() or para[0].isdigit()):
        return True
    alpha = [w for w in words if w[0].isalpha()]
    return bool(alpha) and sum(w[0].isupper() for w in alpha) / len(alpha) >= 0.7


def synth(text: str, voice: str, speed: float):
    """Yield audio segments one paragraph at a time so the caller can write
    them to disk incrementally — an hour of float32 audio is ~350 MB, too much
    to accumulate in memory for book-length inputs."""
    pipeline = KPipeline(lang_code=voice[0], repo_id=KOKORO_REPO_ID)  # 'a' = American English, 'b' = British, etc.
    # Split on blank lines so very long inputs don't blow up in one go.
    # Within a paragraph, collapse single newlines to spaces — PDF extraction
    # hard-wraps mid-sentence and Kokoro otherwise reads those as pauses.
    paragraphs = [" ".join(p.split()) for p in text.split("\n\n") if p.strip()]
    para_gap = np.zeros(int(SAMPLE_RATE * 0.4), dtype=np.float32)
    heading_gap = np.zeros(int(SAMPLE_RATE * 0.9), dtype=np.float32)

    started = False
    for i, para in enumerate(paragraphs, 1):
        # Strip markdown first so Kokoro never reads "#" as "hash" or "*" as
        # "asterisk". The heading check runs on the stripped text too, so a
        # "## Welcome" heading still gets its longer pause as "Welcome".
        para = strip_markdown(para)
        print(f"[{i}/{len(paragraphs)}] {para[:60]}{'…' if len(para) > 60 else ''}", file=sys.stderr)
        # Concatenate this paragraph's chunks into one continuous span, then fade
        # only its outer edges. The intra-paragraph chunks are meant to be
        # seamless speech, so we don't fade between them — only at the paragraph
        # boundary, where the pause would otherwise create a click.
        para_chunks = [
            audio.numpy() if hasattr(audio, "numpy") else np.asarray(audio)
            for _, _, audio in pipeline(para, voice=voice, speed=speed)
        ]
        if not para_chunks:
            continue
        if started:
            yield heading_gap if _is_heading(para) else para_gap
        yield _fade_edges(np.concatenate(para_chunks))
        started = True
    if started:
        yield para_gap  # brief tail so playback doesn't cut off abruptly


def main() -> int:
    ap = argparse.ArgumentParser(description="Kokoro TTS: text file → wav")
    ap.add_argument("input", type=Path, help="Input text file (UTF-8)")
    ap.add_argument("output", type=Path, help="Output .wav path")
    ap.add_argument(
        "--voice",
        default=DEFAULT_VOICE,
        metavar="VOICE",
        help="Alias (female/male) or full voice id (e.g. af_heart, bm_george). Default: af_heart.",
    )
    ap.add_argument("--speed", type=float, default=1.0)
    args = ap.parse_args()

    voice = resolve_voice(args.voice)
    text = args.input.read_text(encoding="utf-8")
    frames = 0
    with sf.SoundFile(args.output, "w", samplerate=SAMPLE_RATE, channels=1, subtype="PCM_16") as out:
        for segment in synth(text, voice, args.speed):
            out.write(segment)
            frames += len(segment)
    print(f"Wrote {args.output} ({frames / SAMPLE_RATE:.1f}s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
