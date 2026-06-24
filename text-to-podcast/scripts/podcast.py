#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""podcast.py — deterministic orchestrator for the text-to-podcast pipeline.

The leaf transformations that need judgment (reformat, speech-friendly
expansion, metadata extraction) stay with the LLM. Everything mechanical —
input classification, slug derivation, file naming, fallback wiring, chunking,
dialogue/expansion *detection*, date/description fixup, final assembly and
cleanup — lives here.

Every subcommand prints a single JSON "state envelope" to stdout describing
what just happened and what the next step is:

    {
      "slug": "...",
      "stage": "raw|chunked|clean|tts|wav|m4a|done",
      "produced": ["<slug>.raw.txt"],
      "next": {
        "action": "llm-reformat|llm-expand|llm-metadata|cli|human|done",
        "command": "...",     # shell command for the next step (when applicable)
        "prompt": "...",      # asset path, only for llm-* actions
        "inputs": [...],      # files the next step reads
        "output": "...",      # file the next step writes (when applicable)
        "then": "..."         # command to run after the llm/human step finishes
      }
    }

The LLM (or a shell loop, or a human) consumes `next` and decides what to run.
This keeps orchestration deterministic while leaving the text-processing holes
pluggable: a future `--llm <runner>` flag could fill the `llm-*` actions without
changing this spine.

Stdlib only, so it runs under plain `python` (handy for tests) as well as
`uv run --script`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
ASSETS_DIR = SCRIPTS_DIR.parent / "assets"

REFORMAT_PROMPT = ASSETS_DIR / "reformat-prompt.md"
METADATA_PROMPT = ASSETS_DIR / "metadata-prompt.md"


def _asset_rel(p: Path) -> str:
    """Asset path relative to the skill root, e.g. 'assets/reformat-prompt.md'."""
    return str(p.relative_to(SCRIPTS_DIR.parent))


CHUNK_THRESHOLD = 3_000  # raw words above this ⇒ reformat in chunks
DEFAULT_CHUNK_WORDS = 2_500
DESCRIPTION_INLINE_LIMIT = 500


# ─── file-naming convention ──────────────────────────────────────────────


@dataclass(frozen=True)
class Paths:
    """All intermediate file names for one slug, derived deterministically."""

    dir: Path
    slug: str

    @property
    def pdf(self) -> Path:
        return self.dir / f"{self.slug}.pdf"

    @property
    def raw(self) -> Path:
        return self.dir / f"{self.slug}.raw.txt"

    def raw_chunk(self, i: int) -> Path:
        return self.dir / f"{self.slug}.raw.{i:03d}.txt"

    @property
    def clean(self) -> Path:
        return self.dir / f"{self.slug}.clean.txt"

    def clean_chunk(self, i: int) -> Path:
        return self.dir / f"{self.slug}.clean.{i:03d}.txt"

    @property
    def tts(self) -> Path:
        return self.dir / f"{self.slug}.tts.txt"

    @property
    def wav(self) -> Path:
        return self.dir / f"{self.slug}.wav"

    @property
    def m4a(self) -> Path:
        return self.dir / f"{self.slug}.m4a"

    @property
    def desc(self) -> Path:
        return self.dir / f"{self.slug}.desc.txt"

    @property
    def meta(self) -> Path:
        return self.dir / f"{self.slug}.meta.json"

    def existing_clean_chunks(self) -> list[Path]:
        return sorted(self.dir.glob(f"{self.slug}.clean.[0-9][0-9][0-9].txt"))

    def intermediates(self) -> list[Path]:
        """Files the pipeline deletes after the .m4a is produced."""
        out = [self.pdf, self.raw, self.clean, self.tts, self.wav, self.desc, self.meta]
        i = 1
        while True:
            rc, cc = self.raw_chunk(i), self.clean_chunk(i)
            if not rc.exists() and not cc.exists():
                break
            out.extend([rc, cc])
            i += 1
        return [p for p in out if p.exists()]


def paths(slug: str, dir_: str | os.PathLike = ".") -> Paths:
    return Paths(Path(dir_), slug)


# ─── pure helpers (unit-tested) ──────────────────────────────────────────

_URL_SCHEME = re.compile(r"^https?://", re.IGNORECASE)
_NON_SLUG = re.compile(r"[^a-zA-Z0-9]+")
_PDF_MAGIC = b"%PDF"


def classify_input(arg: str) -> str:
    """Return 'url', 'pdf', or 'text' for a CLI input argument."""
    if _URL_SCHEME.match(arg):
        return "url"
    p = Path(arg)
    if p.suffix.lower() == ".pdf":
        return "pdf"
    try:
        with open(p, "rb") as f:
            if f.read(4) == _PDF_MAGIC:
                return "pdf"
    except OSError:
        pass
    return "text"


def slugify_source(source: str, max_len: int = 80) -> str:
    """Derive a slug from a URL, file path, or bare title.

    URLs use host+path; files use the stem; anything else is slugified whole.
    """
    kind = classify_input(source)
    if kind == "url":
        s = _URL_SCHEME.sub("", source)
    elif kind in ("pdf", "text"):
        s = Path(source).stem if Path(source).stem else source
    else:
        s = source
    slug = _NON_SLUG.sub("-", s).strip("-").lower()
    return (slug[:max_len].rstrip("-")) or "podcast"


def count_words(text: str) -> int:
    return len(text.split())


# ─── prerequisites ─────────────────────────────────────────────────────

# (binary, purpose). docker is special-cased below: only the URL→PDF fallback needs it.
_REQUIRED_TOOLS = [
    ("uv", "runs the leaf scripts (uv run --script)"),
    ("ffmpeg", "WAV→M4A encoding + mastering (assemble)"),
    ("espeak-ng", "Kokoro phonemization (tts)"),
]


def check_prerequisites(input_kind: str | None = None) -> dict:
    """Probe for the skill's external dependencies at the earliest moment.

    input_kind is 'url' | 'pdf' | 'text' | None. docker is only flagged when
    the URL→PDF fallback could run (input_kind None or 'url'); for PDF/text
    inputs it is omitted so a missing docker does not noise up the plan.

    Returns per-tool presence, an ok flag (false only when a required tool is
    missing), and a brew hint. This is the fail-fast gate plan runs first.
    """
    present: list[str] = []
    missing_required: list[dict] = []
    missing_optional: list[dict] = []

    for name, why in _REQUIRED_TOOLS:
        if shutil.which(name):
            present.append(name)
        else:
            missing_required.append({"tool": name, "why": why})

    if input_kind in (None, "url"):
        if shutil.which("docker"):
            present.append("docker")
        else:
            missing_optional.append(
                {"tool": "docker", "why": "URL→PDF fallback (only if web2txt fails)"}
            )

    ok = not missing_required
    out: dict = {
        "ok": ok,
        "input_kind": input_kind,
        "present": present,
        "missing_required": missing_required,
        "missing_optional": missing_optional,
    }
    if missing_required:
        out["hint"] = "brew install " + " ".join(m["tool"] for m in missing_required)
    return out


def chunk_text(text: str, max_words: int = DEFAULT_CHUNK_WORDS) -> list[str]:
    """Split text into chunks of <= max_words at blank-line (paragraph) boundaries.

    A single paragraph larger than max_words stays as one chunk — we don't break
    mid-paragraph, since paragraph boundaries are where the reformat step is
    safest to cut.
    """
    paragraphs = text.split("\n\n")
    chunks: list[str] = []
    cur: list[str] = []
    cur_words = 0
    for para in paragraphs:
        wc = len(para.split())
        if cur and cur_words + wc > max_words:
            chunks.append("\n\n".join(cur))
            cur, cur_words = [para], wc
        else:
            cur.append(para)
            cur_words += wc
    if cur:
        chunks.append("\n\n".join(cur))
    return chunks


def needs_chunking(word_count: int, threshold: int = CHUNK_THRESHOLD) -> bool:
    return word_count > threshold


_SPEAKER_RE = re.compile(r"^([A-Z][A-Za-z0-9._'\-]{1,30}):\s", re.MULTILINE)
_VOICE_POOL = ["female", "male"]


def detect_dialogue(text: str, min_speakers: int = 2, min_turns: int = 3) -> dict:
    """Heuristic: is this a multi-speaker transcript?

    Matches repeated `Speaker:` labels at the start of lines. Returns whether
    dialogue was detected, the speakers, total turns, and a naive voice
    suggestion (first speaker→female, second→male). The actual assignment is
    confirmed by the user/LLM — this just flags it.
    """
    labels = _SPEAKER_RE.findall(text)
    if not labels:
        return {"dialogue": False, "speakers": [], "turns": 0}
    counts = Counter(labels)
    speakers = [s for s, _ in counts.most_common()]
    if len(speakers) < min_speakers or sum(counts.values()) < min_turns:
        return {"dialogue": False, "speakers": speakers, "turns": sum(counts.values())}
    suggested: dict[str, str] = {}
    for i, sp in enumerate(speakers[: len(_VOICE_POOL)]):
        suggested[sp] = _VOICE_POOL[i]
    return {
        "dialogue": True,
        "speakers": speakers,
        "turns": sum(counts.values()),
        "suggested_voices": suggested,
    }


# Expansion *detection* only — application is a judgment call the LLM/user makes.
_UNIT_MAP = {
    "GW": "gigawatts",
    "MW": "megawatts",
    "kW": "kilowatts",
    "GB": "gigabytes",
    "TB": "terabytes",
    "MB": "megabytes",
    "KB": "kilobytes",
    "GHz": "gigahertz",
    "MHz": "megahertz",
    "Hz": "hertz",
    "ms": "milliseconds",
    "ns": "nanoseconds",
    "µs": "microseconds",
    "us": "microseconds",
    "kg": "kilograms",
    "km": "kilometers",
    "cm": "centimeters",
    "mm": "millimeters",
}
_ACRONYM_MAP = {
    "YoY": "year over year",
    "MoM": "month over month",
    "QoQ": "quarter over quarter",
    "WoW": "week over week",
}
_UNIT_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s?("
    + "|".join(re.escape(k) for k in sorted(_UNIT_MAP, key=len, reverse=True))
    + r")\b"
)
_TILDE_NUM_RE = re.compile(r"~\s?(\d)")
_QUARTER_RE = re.compile(r"\b(Q[1-4])\s+(\d{4})\b")
_SYMBOL_RE = re.compile(r"[&±]")


def _line_of(text: str, idx: int) -> int:
    return text.count("\n", 0, idx) + 1


def scan_expansions(text: str) -> list[dict]:
    """Return TTS-unfriendly tokens a speech-friendly expansion pass should review.

    This only finds candidates; it never edits. The LLM/user decides which to
    expand (the skill's "only where completely obvious" rule). Each candidate
    carries a suggestion so the decision is a yes/no/edit, not a free-form write.
    """
    out: list[dict] = []
    for m in _UNIT_RE.finditer(text):
        num, unit = m.group(1), m.group(2)
        out.append(
            {
                "match": m.group(0),
                "suggestion": f"{num} {_UNIT_MAP[unit]}",
                "line": _line_of(text, m.start()),
                "reason": "unit-glued",
            }
        )
    for m in _QUARTER_RE.finditer(text):
        q, yr = m.group(1), m.group(2)
        ordinals = {"Q1": "first", "Q2": "second", "Q3": "third", "Q4": "fourth"}
        out.append(
            {
                "match": m.group(0),
                "suggestion": f"the {ordinals[q]} quarter of {yr}",
                "line": _line_of(text, m.start()),
                "reason": "quarter-initialism",
            }
        )
    for acro, expansion in _ACRONYM_MAP.items():
        for m in re.finditer(rf"\b{re.escape(acro)}\b", text):
            out.append(
                {
                    "match": acro,
                    "suggestion": expansion,
                    "line": _line_of(text, m.start()),
                    "reason": "initialism",
                }
            )
    for m in _TILDE_NUM_RE.finditer(text):
        out.append(
            {
                "match": m.group(0),
                "suggestion": f"about {m.group(1)}",
                "line": _line_of(text, m.start()),
                "reason": "approx-symbol",
            }
        )
    for m in _SYMBOL_RE.finditer(text):
        sym = m.group(0)
        out.append(
            {
                "match": sym,
                "suggestion": "and" if sym == "&" else "plus or minus",
                "line": _line_of(text, m.start()),
                "reason": "symbol",
            }
        )
    out.sort(key=lambda c: c["line"])
    return out


def pick_tts_source(slug: str, dir_: str | os.PathLike = ".") -> dict:
    """Decide which file TTS synthesizes from: <slug>.tts.txt if present, else clean."""
    p = paths(slug, dir_)
    used_tts = p.tts.exists()
    src = p.tts if used_tts else p.clean
    return {
        "source": str(src),
        "used_expansion_file": used_tts,
        "wav": str(p.wav),
        "next": {
            "action": "cli",
            "command": f"uv run --script scripts/tts.py {src} {p.wav} [--voice female]",
        },
    }


def finalize_metadata(meta_json: str, slug: str, dir_: str | os.PathLike = ".") -> dict:
    """Validate + fix LLM metadata: empty date ⇒ today, long description ⇒ file.

    Returns the corrected metadata and the `wav2m4a.py` argv (without invoking
    anything) so the caller can preview exactly what assembly will run.
    """
    meta = json.loads(meta_json)
    title = meta.get("title") or slug
    artist = meta.get("artist") or "Unknown"
    desc = meta.get("description") or ""
    raw_date = meta.get("date") or ""
    iso_date = raw_date if raw_date else date.today().isoformat()

    p = paths(slug, dir_)
    description_file: str | None = None
    if len(desc) > DESCRIPTION_INLINE_LIMIT:
        p.desc.write_text(desc, encoding="utf-8")
        description_file = str(p.desc)

    argv = [
        "uv",
        "run",
        "--script",
        "scripts/wav2m4a.py",
        str(p.wav),
        str(p.m4a),
        "--title",
        title,
        "--artist",
        artist,
        "--date",
        iso_date,
    ]
    if description_file:
        argv += ["--description-file", description_file]
    else:
        argv += ["--description", desc]

    return {
        "slug": slug,
        "metadata": {
            "title": title,
            "artist": artist,
            "description": desc,
            "date": iso_date,
        },
        "description_file": description_file,
        "wav2m4a_argv": argv,
        "next": {"action": "cli", "command": f"podcast.py assemble {slug}"},
    }


# ─── subprocess plumbing (thin wrappers over the leaf scripts) ────────────


def _script(name: str) -> Path:
    return SCRIPTS_DIR / name


def run_uv_script(
    script: str, *args: str, env: dict | None = None, runner=subprocess.run
) -> subprocess.CompletedProcess:
    """Invoke a sibling leaf script via `uv run --script`.

    `runner` is injectable so tests can stub subprocess.run without touching the
    real binary.
    """
    argv = ["uv", "run", "--script", str(_script(script)), *args]
    return runner(argv, capture_output=True, text=True, env=env)


def fetch(
    url: str, slug: str, dir_: str | os.PathLike = ".", runner=subprocess.run
) -> dict:
    """URL → raw text. Fast path web2txt; on exit 1 fall back to web2pdf+pdf2txt."""
    p = paths(slug, dir_)
    args = [url, str(p.raw)]
    r = run_uv_script("web2txt.py", *args, runner=runner)
    if r.returncode == 0:
        return _raw_state(slug, p, source="web")
    # fallback: URL → PDF → text
    r2 = run_uv_script("web2pdf.py", url, str(p.pdf), runner=runner)
    if r2.returncode != 0:
        return _fail(
            slug,
            stage="raw",
            reason=f"web2txt exited {r.returncode} and web2pdf exited {r2.returncode}",
            hint="ask the user for a PDF or plain text and start at podcast.py ingest",
        )
    r3 = run_uv_script("pdf2txt.py", str(p.pdf), str(p.raw), runner=runner)
    if r3.returncode != 0:
        return _fail(
            slug,
            stage="raw",
            reason=f"pdf2txt exited {r3.returncode}",
            hint="corrupt or image-only PDF; ask for an alternative source",
        )
    return _raw_state(slug, p, source="pdf-fallback")


def ingest(
    path: str, slug: str, dir_: str | os.PathLike = ".", runner=subprocess.run
) -> dict:
    """Local PDF or text file → <slug>.raw.txt."""
    kind = classify_input(path)
    p = paths(slug, dir_)
    if kind == "pdf":
        r = run_uv_script("pdf2txt.py", path, str(p.raw), runner=runner)
        if r.returncode != 0:
            return _fail(slug, stage="raw", reason=f"pdf2txt exited {r.returncode}")
        return _raw_state(slug, p, source="pdf-input")
    # plain text: copy
    shutil.copyfile(path, p.raw)
    return _raw_state(slug, p, source="text-input")


def _raw_state(slug: str, p: Paths, *, source: str) -> dict:
    text = p.raw.read_text(encoding="utf-8") if p.raw.exists() else ""
    wc = count_words(text)
    chunked = needs_chunking(wc)
    nxt = {
        "action": "llm-reformat",
        "prompt": _asset_rel(REFORMAT_PROMPT),
        "inputs": [str(p.raw)],
        "output": str(p.clean),
        "then": f"podcast.py verify {p.raw.name} {p.clean.name}",
    }
    if chunked:
        nxt["command"] = f"podcast.py chunk {p.raw.name}"
        nxt["note"] = (
            f"raw text is {wc:,} words (> {CHUNK_THRESHOLD}); chunk first, "
            "reformat each chunk, then `podcast.py merge-chunks " + slug + "`"
        )
    else:
        nxt["command"] = (
            f"# apply {nxt['prompt']} to {p.raw.name} → {p.clean.name}; "
            f"then run: {nxt['then']}"
        )
    return {
        "slug": slug,
        "stage": "raw",
        "source": source,
        "produced": [str(p.raw)],
        "word_count": wc,
        "needs_chunking": chunked,
        "next": nxt,
    }


def verify(
    raw: str, clean: str, slug: str | None = None, runner=subprocess.run
) -> dict:
    r = run_uv_script("checkclean.py", raw, clean, runner=runner)
    ok = r.returncode == 0
    state: dict = {
        "slug": slug,
        "stage": "verified" if ok else "verify-failed",
        "ok": ok,
        "stderr": (r.stderr or "").strip(),
    }
    if ok:
        state["next"] = {
            "action": "cli",
            "command": f"podcast.py scan-expansions {clean}",
            "note": (
                "speech-friendly expansion always runs next; "
                "metadata extraction can run now in parallel"
            ),
        }
    else:
        state["next"] = {
            "action": "llm-reformat",
            "note": "redo the reformat for the offending region (see stderr), then re-verify",
        }
    return state


def chunk_command(
    raw_path: str, max_words: int = DEFAULT_CHUNK_WORDS, dir_: str | os.PathLike = "."
) -> dict:
    """Write raw text into numbered chunk files; emit chunk list for the reformat step."""
    raw = Path(raw_path)
    slug = raw.stem.removesuffix(".raw")
    p = paths(slug, dir_)
    text = raw.read_text(encoding="utf-8")
    pieces = chunk_text(text, max_words)
    produced: list[str] = []
    clean_targets: list[str] = []
    for i, piece in enumerate(pieces, 1):
        rc = p.raw_chunk(i)
        rc.write_text(piece, encoding="utf-8")
        produced.append(str(rc))
        clean_targets.append(str(p.clean_chunk(i)))
    return {
        "slug": slug,
        "stage": "chunked",
        "chunks": len(pieces),
        "produced": produced,
        "next": {
            "action": "llm-reformat",
            "prompt": _asset_rel(REFORMAT_PROMPT),
            "inputs": produced,
            "outputs": clean_targets,
            "then": f"podcast.py merge-chunks {slug}",
        },
    }


def merge_chunks(slug: str, dir_: str | os.PathLike = ".") -> dict:
    """Concatenate <slug>.clean.NNN.txt → <slug>.clean.txt."""
    p = paths(slug, dir_)
    chunks = p.existing_clean_chunks()
    if not chunks:
        return _fail(slug, stage="clean", reason="no <slug>.clean.NNN.txt chunks found")
    body = "\n\n".join(c.read_text(encoding="utf-8").strip() for c in chunks)
    p.clean.write_text(body + "\n", encoding="utf-8")
    return {
        "slug": slug,
        "stage": "clean",
        "produced": [str(p.clean)],
        "next": {
            "action": "cli",
            "command": f"podcast.py verify {p.raw.name} {p.clean.name}",
        },
    }


def detect_dialogue_command(clean_path: str) -> dict:
    text = Path(clean_path).read_text(encoding="utf-8")
    info = detect_dialogue(text)
    slug = Path(clean_path).stem.removesuffix(".clean")
    out: dict = {"slug": slug, "stage": "clean", **info}
    if info["dialogue"]:
        out["next"] = {
            "action": "human",
            "note": (
                "multi-speaker transcript detected; confirm voice assignment "
                f"{info['suggested_voices']}, then run tts_multivoice.py "
                "(see SKILL.md step 4b)"
            ),
        }
    else:
        p = paths(slug, ".")
        out["next"] = {
            "action": "cli",
            "command": f"podcast.py pick-tts-source {slug}",
            "note": f"single-voice render; metadata may be extracted from {p.clean.name} now",
        }
    return out


def assemble(
    slug: str,
    meta_path: str | None = None,
    keep: bool = False,
    dir_: str | os.PathLike = ".",
    runner=subprocess.run,
) -> dict:
    """Run wav2m4a with finalized metadata, then clean up intermediates."""
    p = paths(slug, dir_)
    mp = Path(meta_path) if meta_path else p.meta
    if not mp.exists():
        return _fail(
            slug,
            stage="assemble",
            reason=f"metadata not found at {mp}",
            hint="write the LLM metadata JSON there (or pass --meta PATH)",
        )
    finalized = finalize_metadata(mp.read_text(encoding="utf-8"), slug, dir_)
    # persist the corrected metadata for traceability
    p.meta.write_text(json.dumps(finalized["metadata"], indent=2), encoding="utf-8")

    if not p.wav.exists():
        return _fail(slug, stage="assemble", reason=f"WAV not found: {p.wav}")

    argv = finalized["wav2m4a_argv"]
    r = runner(argv, capture_output=True, text=True)
    if r.returncode != 0:
        return _fail(
            slug,
            stage="assemble",
            reason=f"wav2m4a exited {r.returncode}",
            stderr=(r.stderr or ""),
        )
    deleted: list[str] = []
    if not keep:
        for f in p.intermediates():
            if f == p.m4a:
                continue
            try:
                f.unlink()
                deleted.append(str(f))
            except OSError:
                pass
    return {
        "slug": slug,
        "stage": "done",
        "produced": [str(p.m4a)],
        "kept_intermediates": keep,
        "deleted": deleted,
        "next": {"action": "done"},
    }


def plan(input_arg: str, dir_: str | os.PathLike = ".") -> dict:
    """Classify input, derive slug, check prerequisites, emit the stage plan.

    This is the front door and the earliest fail-fast point: required tools
    (uv/ffmpeg/espeak-ng) are probed before any stage runs, and docker is
    probed only when the input is a URL (the web2pdf fallback). If a required
    tool is missing, `ok` is false and `next` is a human action with the brew
    hint — the stages are still listed for inspection.
    """
    kind = classify_input(input_arg)
    slug = slugify_source(input_arg)
    p = paths(slug, dir_)
    prereqs = check_prerequisites(kind)
    stages = [
        {
            "name": "fetch-or-ingest",
            "kind": "cli",
            "command": (
                f"podcast.py fetch {input_arg}"
                if kind == "url"
                else f"podcast.py ingest {input_arg}"
            ),
            "output": str(p.raw),
        },
        {
            "name": "reformat",
            "kind": "llm",
            "prompt": _asset_rel(REFORMAT_PROMPT),
            "inputs": [str(p.raw)],
            "output": str(p.clean),
            "then": f"podcast.py verify {p.raw.name} {p.clean.name}",
        },
        {
            "name": "verify",
            "kind": "cli",
            "command": f"podcast.py verify {p.raw.name} {p.clean.name}",
        },
        {
            "name": "expand",
            "kind": "llm",
            "command": f"podcast.py scan-expansions {p.clean.name}",
            "note": "always run; if no candidates, <slug>.tts.txt is a verbatim copy of <slug>.clean.txt",
        },
        {"name": "tts", "kind": "cli", "command": f"podcast.py pick-tts-source {slug}"},
        {
            "name": "metadata",
            "kind": "llm",
            "prompt": _asset_rel(METADATA_PROMPT),
            "inputs": [str(p.clean)],
            "output": str(p.meta),
            "note": "runs in parallel with tts",
        },
        {"name": "assemble", "kind": "cli", "command": f"podcast.py assemble {slug}"},
    ]
    first = stages[0]["command"]
    out: dict = {
        "slug": slug,
        "input_type": kind,
        "input": input_arg,
        "prerequisites": prereqs,
        "stages": stages,
    }
    if prereqs["ok"]:
        out["next"] = {"action": "cli", "command": first}
    else:
        out["ok"] = False
        out["next"] = {
            "action": "human",
            "hint": (
                f"install missing prerequisites first: {prereqs['hint']}; "
                "then re-run plan"
            ),
        }
    return out


# ─── tiny state helpers ──────────────────────────────────────────────────


def _fail(
    slug: str | None,
    stage: str,
    reason: str,
    *,
    hint: str | None = None,
    stderr: str | None = None,
) -> dict:
    nxt: dict = {"action": "human" if hint else "cli"}
    if hint:
        nxt["hint"] = hint
    out: dict = {
        "slug": slug,
        "stage": stage,
        "ok": False,
        "reason": reason,
        "next": nxt,
    }
    if stderr:
        out["stderr"] = stderr.strip()
    return out


# ─── CLI ─────────────────────────────────────────────────────────────────


def _emit(state: dict) -> int:
    print(json.dumps(state, indent=2, ensure_ascii=False))
    return 0 if state.get("ok", True) else 1


_HELP_EPILOG = """\
STATE ENVELOPE
  Every subcommand prints one JSON object to stdout describing what happened
  and what to do next:

    {"slug": "...", "stage": "raw|chunked|clean|verified|tts|wav|m4a|done",
     "produced": ["<slug>.raw.txt", ...],
     "next": {"action": "...", "command": "...", "prompt": "...",
              "inputs": [...], "output": "...", "then": "..."}}

  Read `next` to decide what to run. `ok` is false on failure (exit code 1).

next.action VALUES
  cli            Run `next.command` yourself — no judgment needed.
  llm-reformat   Apply assets/reformat-prompt.md to `inputs` and write `output`.
  llm-expand     Apply speech-friendly expansions (see scan-expansions) → <slug>.tts.txt (always; verbatim copy if no candidates).
  llm-metadata   Apply assets/metadata-prompt.md to `inputs` → <slug>.meta.json.
  human          Ask the user (e.g. confirm a multi-voice assignment).
  done           The .m4a exists; the pipeline is finished.

DETERMINISTIC vs LLM
  podcast.py owns: input classification, slug, file naming, fallback wiring,
    chunking, dialogue/expansion *detection*, TTS-source selection, date &
    description fixup, assembly, and cleanup.
  The LLM owns: the three llm-* text transforms (reformat, expand, metadata).
  Everything the LLM needs — prompt path, input files, output file, and the
  command to run afterward — is in the envelope, so the LLM never re-derives it.

WORKED EXAMPLE
  $ podcast.py plan https://example.com/post          # → stage list + first command
  $ podcast.py fetch https://example.com/post         # → <slug>.raw.txt, next=llm-reformat
  # (LLM applies assets/reformat-prompt.md → <slug>.clean.txt)
  $ podcast.py verify <slug>.raw.txt <slug>.clean.txt # → next=cli (scan-expansions)
  $ podcast.py scan-expansions <slug>.clean.txt       # → candidates, next=llm-expand
  # (LLM applies expansions → <slug>.tts.txt; verbatim copy if no candidates)
  $ podcast.py detect-dialogue <slug>.clean.txt       # → next=cli (pick-tts-source)
  $ podcast.py pick-tts-source <slug>                 # → prints the tts.py command (uses <slug>.tts.txt)
  # (run tts.py; LLM applies assets/metadata-prompt.md → <slug>.meta.json)
  $ podcast.py assemble <slug>                        # → <slug>.m4a, intermediates deleted

FILE NAMING (all derived from <slug>)
  <slug>.raw.txt   <slug>.raw.NNN.txt    <slug>.clean.txt   <slug>.clean.NNN.txt
  <slug>.tts.txt   <slug>.wav   <slug>.m4a   <slug>.desc.txt   <slug>.meta.json
"""


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="podcast.py",
        description=(
            "Deterministic orchestrator for the text-to-podcast pipeline.\n\n"
            "Owns every mechanical decision (input classification, slug, file naming, "
            "fallback wiring, chunking, dialogue/expansion detection, TTS-source "
            "selection, date/description fixup, assembly, cleanup) and shells out to "
            "the leaf scripts in scripts/ for the actual transforms. The three "
            "text-processing steps (reformat, speech-friendly expansion, metadata "
            "extraction) stay with the LLM; every command prints a JSON state envelope "
            "telling the LLM exactly which prompt to apply to which files and what to "
            "run next. Stdlib only — runs under plain `python3` or `uv run --script`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_HELP_EPILOG,
    )
    # `--dir` is shared by every subcommand via a parent parser so callers can
    # place it after the subcommand (e.g. `podcast.py chunk x.raw.txt --dir /tmp`).
    dir_parent = argparse.ArgumentParser(add_help=False)
    dir_parent.add_argument(
        "--dir",
        default=".",
        help="Working directory for intermediate files (default: cwd).",
    )
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def add(name: str, **kw) -> argparse.ArgumentParser:
        kw.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
        return sub.add_parser(name, parents=[dir_parent], **kw)

    s = add(
        "plan",
        help="Classify an input and emit the full stage plan.",
        description=(
            "Classify an input (URL, PDF, or plain text), derive its slug, and emit "
            "the ordered stage list with file names and which stages are CLI vs LLM. "
            "The front door — run this first to see the whole pipeline for a given input."
        ),
    )
    s.add_argument("input", help="A URL, a .pdf path, or a plain-text file path.")

    s = add(
        "slug",
        help="Print the slug derived from an input.",
        description=(
            "Print the slug that would be derived from an input. URLs use host+path; "
            "files use the stem; bare titles are slugified. Shared by every stage so "
            "all intermediate files agree on a name."
        ),
    )
    s.add_argument("input", help="A URL, a .pdf path, a text path, or a bare title.")

    s = add(
        "check-prereqs",
        help="Probe for uv/ffmpeg/espeak-ng/docker.",
        description=(
            "Probe for the skill's external dependencies. Required tools (uv, ffmpeg, "
            "espeak-ng) must be present for any path; docker is only checked for URL "
            "inputs (the web2pdf fallback). Pass an input to classify it first, or run "
            "with no input to check the full set (docker included as optional). `plan` "
            "runs this gate automatically; use this command to check independently."
        ),
    )
    s.add_argument(
        "input",
        nargs="?",
        help="Optional input to classify (url/pdf/text); omit to check all tools.",
    )

    s = add(
        "fetch",
        help="URL → raw text (auto-fallback to PDF).",
        description=(
            "URL → <slug>.raw.txt via web2txt.py (fast path). On exit 1 "
            "(paywall/JS-rendered), automatically fall back to web2pdf.py + pdf2txt.py. "
            "Emits the word count and whether chunking is needed (>3000 words)."
        ),
    )
    s.add_argument("url", help="Article URL to fetch.")
    s.add_argument("--slug", help="Override the derived slug.")

    s = add(
        "ingest",
        help="Local PDF/text → raw text.",
        description=(
            "Local file → <slug>.raw.txt. PDFs go through pdf2txt.py; plain text is "
            "copied. Use this when the user already has a PDF or text file instead of a URL."
        ),
    )
    s.add_argument("path", help="Path to a local .pdf or .txt file.")
    s.add_argument("--slug", help="Override the derived slug.")

    s = add(
        "chunk",
        help="Split raw text into reformat-sized chunks.",
        description=(
            "Split <slug>.raw.txt into <slug>.raw.NNN.txt chunks of at most --words "
            "words, cutting only at blank-line (paragraph) boundaries. Run this before "
            "the LLM reformat when fetch/ingest reported needs_chunking=true; reformat "
            "each chunk independently to avoid truncation, then run merge-chunks."
        ),
    )
    s.add_argument("raw", help="Path to the raw text file (e.g. <slug>.raw.txt).")
    s.add_argument(
        "--words",
        type=int,
        default=DEFAULT_CHUNK_WORDS,
        help=f"Max words per chunk (default: {DEFAULT_CHUNK_WORDS}).",
    )

    s = add(
        "merge-chunks",
        help="Concatenate clean chunks → clean.txt.",
        description=(
            "Concatenate <slug>.clean.NNN.txt (produced by reformating each chunk) "
            "into <slug>.clean.txt, then point at verify. The counterpart to chunk."
        ),
    )
    s.add_argument("slug", help="The slug whose clean chunks should be merged.")

    s = add(
        "verify",
        help="Run checkclean.py on raw vs clean.",
        description=(
            "Run checkclean.py to confirm the LLM reformat preserved the raw text "
            "(no novel words, >=50% retention). On success, advance to detect-dialogue; "
            "on failure, point back at re-reformatting the offending region."
        ),
    )
    s.add_argument("raw", help="Path to the raw text (input to the reformat).")
    s.add_argument("clean", help="Path to the cleaned text (output of the reformat).")
    s.add_argument("--slug", help="Slug, for traceability in the emitted state.")

    s = add(
        "scan-expansions",
        help="Find TTS-unfriendly tokens to review.",
        description=(
            "Scan clean text for TTS-unfriendly tokens (190GW, 35ms, Q1 2028, YoY, "
            "~50, &, +/-) and emit candidates with line numbers and suggested "
            "expansions. Detection only — the LLM applies the completely obvious "
            "ones and writes <slug>.tts.txt (always; a verbatim copy of <slug>.clean.txt "
            "when there are no candidates). Run detect-dialogue afterward."
        ),
    )
    s.add_argument("clean", help="Path to the cleaned text to scan.")

    s = add(
        "detect-dialogue",
        help="Detect multi-speaker transcripts.",
        description=(
            "Heuristic: is this a multi-speaker transcript (repeated `Speaker:` labels)? "
            "If yes, emit the speakers and a suggested voice map and hand to the user to "
            "confirm; if no, advance to single-voice TTS via pick-tts-source."
        ),
    )
    s.add_argument("clean", help="Path to the cleaned text to inspect.")

    s = add(
        "pick-tts-source",
        help="Choose the file TTS synthesizes from.",
        description=(
            "Choose the file to synthesize from: <slug>.tts.txt if it exists, else "
            "<slug>.clean.txt. Emits the exact tts.py command to run."
        ),
    )
    s.add_argument("slug", help="The slug to pick a TTS source for.")

    s = add(
        "finalize-metadata",
        help="Fix metadata JSON + build wav2m4a argv.",
        description=(
            "Validate and fix LLM metadata JSON: empty date → today, description >500 "
            "chars → written to <slug>.desc.txt (so wav2m4a uses --description-file), "
            "defaults for missing title/artist. Emits the exact wav2m4a.py argv — a "
            "preview of what assemble will run."
        ),
    )
    s.add_argument("slug", help="The slug whose metadata is being finalized.")
    s.add_argument(
        "--meta",
        help="Metadata JSON path (default: <slug>.meta.json in --dir).",
    )

    s = add(
        "assemble",
        help="Run wav2m4a and clean up intermediates.",
        description=(
            "Run wav2m4a.py with the finalized metadata to produce <slug>.m4a, then "
            "delete intermediate files (.pdf/.raw.txt/.clean.txt/.tts.txt/.wav/.desc.txt/"
            ".meta.json and any chunk files). Pass --keep to retain them for debugging."
        ),
    )
    s.add_argument("slug", help="The slug to assemble into the final .m4a.")
    s.add_argument(
        "--meta",
        help="Metadata JSON path (default: <slug>.meta.json in --dir).",
    )
    s.add_argument(
        "--keep", action="store_true", help="Keep intermediate files after encoding."
    )

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    d = args.dir

    if args.cmd == "plan":
        return _emit(plan(args.input, d))
    if args.cmd == "slug":
        return _emit({"slug": slugify_source(args.input), "next": {"action": "done"}})
    if args.cmd == "check-prereqs":
        kind = classify_input(args.input) if args.input else None
        return _emit(check_prerequisites(kind))
    if args.cmd == "fetch":
        slug = args.slug or slugify_source(args.url)
        return _emit(fetch(args.url, slug, d))
    if args.cmd == "ingest":
        slug = args.slug or slugify_source(args.path)
        return _emit(ingest(args.path, slug, d))
    if args.cmd == "chunk":
        return _emit(chunk_command(args.raw, args.words, d))
    if args.cmd == "merge-chunks":
        return _emit(merge_chunks(args.slug, d))
    if args.cmd == "verify":
        return _emit(verify(args.raw, args.clean, getattr(args, "slug", None)))
    if args.cmd == "scan-expansions":
        text = Path(args.clean).read_text(encoding="utf-8")
        slug = Path(args.clean).stem.removesuffix(".clean")
        return _emit(
            {
                "slug": slug,
                "stage": "clean",
                "candidates": scan_expansions(text),
                "next": {
                    "action": "llm-expand",
                    "note": (
                        "apply the expansions → <slug>.tts.txt, then "
                        "`podcast.py detect-dialogue <slug>.clean.txt`; "
                        "if there are no candidates, write <slug>.tts.txt "
                        "as a verbatim copy of <slug>.clean.txt so the "
                        "pass always runs"
                    ),
                },
            }
        )
    if args.cmd == "detect-dialogue":
        return _emit(detect_dialogue_command(args.clean))
    if args.cmd == "pick-tts-source":
        return _emit(pick_tts_source(args.slug, d))
    if args.cmd == "finalize-metadata":
        mp = args.meta or str(paths(args.slug, d).meta)
        return _emit(
            finalize_metadata(Path(mp).read_text(encoding="utf-8"), args.slug, d)
        )
    if args.cmd == "assemble":
        return _emit(assemble(args.slug, args.meta, args.keep, d))
    ap.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
