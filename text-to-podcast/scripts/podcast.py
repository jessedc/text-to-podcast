#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""podcast.py — deterministic orchestrator for the text-to-podcast pipeline.

The leaf transformations that need judgment (reformat, expand, multivoice
tag-hole assignment, metadata extraction) stay with the LLM. Everything
mechanical — input classification, slug derivation, file naming, fallback wiring,
chunking, multivoice tag building, TTS-source selection, date/description
fixup, final assembly and cleanup — lives here. Expansion is an LLM slot
(`llm-expand`) gated by a deterministic verifier (`verify-expand`) that
consults `assets/expand-allowlist.json`. Multi-voice is declared upfront via
`plan --dialogue [--voice-map ...]`, not auto-detected.

Every subcommand prints a single JSON "state envelope" to stdout describing
what just happened and what the next step is:

    {
      "slug": "...",
      "stage": "raw|chunked|clean|tts|tagged|wav|m4a|done",
      "produced": ["<slug>.raw.txt"],
      "next": {
        "action": "llm-reformat|llm-expand|llm-tag-dialogue|llm-metadata|cli|human|done",
        "command": "...",     # shell command for the next step (when applicable)
        "prompt": "...",      # asset path, only for llm-* actions
        "inputs": [...],      # files the next step reads
        "output": "...",      # file the next step writes (when applicable)
        "then": "..."         # command to run after the llm/human step finishes
      }
    }

The LLM (or a shell loop, or a human) consumes `next` and decides what to run.
This keeps orchestration deterministic while leaving the text-processing holes
pluggable: a `--llm <harness>` flag (wired up alongside the Mode 1 wrapper) can
fill the `llm-*` actions without changing this spine.

Stdlib only, so it runs under plain `python` (handy for tests) as well as
`uv run --script`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import llm_adapters

SCRIPTS_DIR = Path(__file__).resolve().parent
ASSETS_DIR = SCRIPTS_DIR.parent / "assets"

REFORMAT_PROMPT = ASSETS_DIR / "reformat-prompt.md"
METADATA_PROMPT = ASSETS_DIR / "metadata-prompt.md"
EXPAND_PROMPT = ASSETS_DIR / "expand-prompt.md"
TAGDIALOGUE_PROMPT = ASSETS_DIR / "tag-dialogue-prompt.md"
EXPAND_ALLOWLIST = ASSETS_DIR / "expand-allowlist.json"
METADATA_SCHEMA = ASSETS_DIR / "metadata-schema.json"

DEFAULT_HARNESS = "claude"


def _asset_rel(p: Path) -> str:
    """Asset path relative to the skill root, e.g. 'assets/reformat-prompt.md'."""
    return str(p.relative_to(SCRIPTS_DIR.parent))


# Absolute asset paths for the llm adapters (which need real paths, not the
# relative skill-root form used in envelopes).
def _asset_abs(p: Path) -> str:
    return str(p)


_METADATA_SCHEMA_CACHE: str | None | None = None  # None = not loaded yet


def load_metadata_schema() -> str | None:
    """Read assets/metadata-schema.json once (cached). Returns None if absent.

    Used by the claude adapter's --json-schema flag for the llm-metadata slot.
    """
    global _METADATA_SCHEMA_CACHE
    if _METADATA_SCHEMA_CACHE is not None:
        return _METADATA_SCHEMA_CACHE if _METADATA_SCHEMA_CACHE != "" else None
    try:
        _METADATA_SCHEMA_CACHE = METADATA_SCHEMA.read_text(encoding="utf-8")
    except FileNotFoundError:
        _METADATA_SCHEMA_CACHE = ""  # sentinel: loaded-but-absent
        return None
    return _METADATA_SCHEMA_CACHE


# ─── llm block + state persistence ────────────────────────────────────────

def _llm_block(
    harness: str,
    llm_command: str | None,
    slot: str,
    prompt_abs: str,
    inputs: list[str],
    output: str | None = None,
    outputs: list[str] | None = None,
    *,
    schema: str | None = None,
    dir_: str | os.PathLike | None = None,
) -> dict:
    """Build the `next.llm` block: {harness, argv[, chunked, note]}.

    For chunked slots (outputs is a multi-element list) the argv is rendered for
    the first chunk as a representative; the wrapper re-renders per chunk via
    llm_adapters.render_argv. Mode 2 ignores this block entirely.
    """
    chunked = outputs is not None and len(inputs) > 1
    single_input = [inputs[0]] if inputs else []
    single_output = outputs[0] if outputs else output
    workdir = str(dir_) if dir_ is not None else None
    if harness == "custom" and not llm_command:
        return {
            "harness": harness,
            "argv": None,
            "error": "custom adapter requires --llm-command \"<template>\"",
        }
    try:
        argv = llm_adapters.render_argv(
            harness,
            slot,
            prompt_abs,
            single_input,
            single_output,
            schema=schema,
            llm_command=llm_command,
            workdir=workdir,
        )
    except Exception as e:  # render error should not crash the spine
        return {"harness": harness, "argv": None, "error": str(e)}
    block: dict = {"harness": harness, "argv": argv}
    if chunked:
        block["chunked"] = True
        block["note"] = (
            "one adapter call per chunk; re-render each via "
            "llm_adapters.render_argv(harness, slot, prompt, [chunk_in], chunk_out)"
        )
    return block


def _persist(slug: str, dir_: str | os.PathLike, envelope: dict, command: str | None = None) -> None:
    """Append one envelope to <slug>.log.jsonl (the resumability log).

    Each line is {"ts": iso8601, "cmd": str|None, "envelope": <full envelope>}.
    Append-only; never truncates. Called from _emit so every envelope the spine
    prints is also persisted. Best-effort: a write failure is swallowed so the
    pipeline never crashes on logging.
    """
    try:
        p = paths(slug, dir_).log
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "ts": _dt.datetime.now().isoformat(timespec="seconds"),
                        "cmd": command,
                        "envelope": envelope,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    except OSError:
        pass


CHUNK_THRESHOLD = 3_000  # raw words above this ⇒ reformat in chunks
DEFAULT_CHUNK_WORDS = 2_500
DESCRIPTION_INLINE_LIMIT = 500

# verify-expand thresholds (§6 predicate). Start strict; loosen via the
# allowlist file based on observed false-failures.
MAX_PARAGRAPH_DROP = 1
MAX_SENTENCE_DROP_PCT = 0.05  # tts may drop <= 5% of clean's sentences
CONTENT_TOKEN_MIN_LEN = 3
# Small function-word stoplist so the content-token check doesn't flag missing
# "the"/"and"/etc. Kept tiny on purpose — content words must survive.
_TOKEN_STOPLIST = {
    "the", "and", "but", "for", "are", "was", "were", "had", "has", "have",
    "not", "all", "you", "your", "our", "out", "its", "his", "her", "she",
    "him", "get", "got", "put", "use", "via", "per", "can", "may", "who",
    "how", "why", "yet", "too", "any", "one", "two", "our", "their", "them",
    "they", "this", "that", "than", "then", "from", "into", "with", "will",
    "would", "could", "should", "does", "did", "has", "been", "being", "such",
}
# After this many retries on the same llm-* slot, give up and emit `human`.
MAX_RETRY_BEFORE_HUMAN = 1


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

    def tts_chunk(self, i: int) -> Path:
        return self.dir / f"{self.slug}.tts.{i:03d}.txt"

    def existing_tts_chunks(self) -> list[Path]:
        return sorted(self.dir.glob(f"{self.slug}.tts.[0-9][0-9][0-9].txt"))

    @property
    def voices(self) -> Path:
        return self.dir / f"{self.slug}.voices.json"

    @property
    def log(self) -> Path:
        return self.dir / f"{self.slug}.log.jsonl"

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

    @property
    def tags_json(self) -> Path:
        return self.dir / f"{self.slug}.tags.json"

    @property
    def tagged(self) -> Path:
        return self.dir / f"{self.slug}.tagged.txt"

    def existing_clean_chunks(self) -> list[Path]:
        return sorted(self.dir.glob(f"{self.slug}.clean.[0-9][0-9][0-9].txt"))

    def intermediates(self) -> list[Path]:
        """Files the pipeline deletes after the .m4a is produced."""
        out = [
            self.pdf,
            self.raw,
            self.clean,
            self.tts,
            self.voices,
            self.log,
            self.wav,
            self.desc,
            self.meta,
            self.tags_json,
            self.tagged,
        ]
        i = 1
        while True:
            rc, cc, tc = self.raw_chunk(i), self.clean_chunk(i), self.tts_chunk(i)
            if not rc.exists() and not cc.exists() and not tc.exists():
                break
            out.extend([rc, cc, tc])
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

# Optional environment variables. Not tools, so they ride in `recommendations`
# rather than `missing_optional` (which stays about optional *binaries*).
# Kokoro pulls its model from the HF Hub; without a token huggingface_hub prints
# "You are sending unauthenticated requests…" and rate-limits downloads.
_HF_TOKEN_VARS = ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN")


def check_prerequisites(input_kind: str | None = None) -> dict:
    """Probe for the skill's external dependencies at the earliest moment.

    input_kind is 'url' | 'pdf' | 'text' | None. docker is only flagged when
    the URL→PDF fallback could run (input_kind None or 'url'); for PDF/text
    inputs it is omitted so a missing docker does not noise up the plan.

    Returns per-tool presence, an ok flag (false only when a required tool is
    missing), a brew hint, and `recommendations` (optional env vars that improve
    the run — e.g. HF_TOKEN for faster/authenticated Kokoro model downloads).
    This is the fail-fast gate plan runs first.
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

    recommendations: list[dict] = []
    if not any(os.environ.get(v) for v in _HF_TOKEN_VARS):
        recommendations.append(
            {
                "env": "HF_TOKEN",
                "why": (
                    "Kokoro TTS pulls its model from the HF Hub — a token enables "
                    "higher rate limits + faster downloads and silences the "
                    "'unauthenticated requests' warning"
                ),
                "hint": "export HF_TOKEN=<your huggingface.co access token>",
            }
        )

    ok = not missing_required
    out: dict = {
        "ok": ok,
        "input_kind": input_kind,
        "present": present,
        "missing_required": missing_required,
        "missing_optional": missing_optional,
        "recommendations": recommendations,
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


# Speaker labels: `Label:` at the start of a line. Used by _extract_speakers,
# tag_dialogue, merge_tags, verify_tags. Multi-voice is declared via
# `plan --dialogue` (which writes <slug>.voices.json); the spine no longer
# auto-detects dialogue.
_SPEAKER_RE = re.compile(r"^([A-Z][A-Za-z0-9._'\-]{1,30}):\s", re.MULTILINE)


def _extract_speakers(text: str) -> list[str]:
    """Distinct leading `Label:` speakers in first-seen order.

    Matches paragraphs whose first line begins with `Label:`. Pure inspection
    — it does not decide whether the text is "dialogue" (that is the user's
    `--dialogue` declaration); it only enumerates the labels present.
    """
    seen: list[str] = []
    seen_set: set[str] = set()
    for m in _SPEAKER_RE.finditer(text):
        label = m.group(1)
        if label not in seen_set:
            seen_set.add(label)
            seen.append(label)
    return seen


def parse_voice_map(spec: str | None) -> dict[str, str] | None:
    """Parse `--voice-map "HOST=female,GUEST=male"` into a dict.

    Returns None when spec is None/empty. Raises ValueError on a malformed
    pair so `plan` can surface a clear error.
    """
    if not spec:
        return None
    out: dict[str, str] = {}
    for pair in spec.split(","):
        pair = pair.strip()
        if not pair:
            continue
        if "=" not in pair:
            raise ValueError(f"bad voice-map pair {pair!r} (expected SPEAKER=voice)")
        sp, v = pair.split("=", 1)
        sp, v = sp.strip(), v.strip()
        if not sp or not v:
            raise ValueError(f"bad voice-map pair {pair!r} (empty speaker or voice)")
        out[sp] = v
    return out


# ─── expansion allowlist (loaded lazily, cached) ─────────────────────────

_ALLOWLIST_CACHE: tuple[str, dict] | None = None


def load_expand_allowlist(path: Path = EXPAND_ALLOWLIST) -> dict:
    """Load assets/expand-allowlist.json and normalize to {from_token: set(to_forms)}.

    Token comparison is case-insensitive, so keys/values are lowercased. The
    structure on disk is:
        {"version": 1, "categories": [{"name": str, "pairs": [{from, to:[...]}]}]}
    Raises a clear RuntimeError on malformed JSON or missing keys. Cached per
    path so tests pointing at alternate files are not poisoned by the cache.
    """
    global _ALLOWLIST_CACHE
    key = str(path)
    if _ALLOWLIST_CACHE is not None and _ALLOWLIST_CACHE[0] == key:
        return _ALLOWLIST_CACHE[1]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise RuntimeError(f"expand allowlist not found: {path}") from e
    except json.JSONDecodeError as e:
        raise RuntimeError(f"expand allowlist is not valid JSON: {e}") from e
    if not isinstance(raw, dict) or "categories" not in raw:
        raise RuntimeError("expand allowlist missing top-level 'categories'")
    table: dict[str, set[str]] = {}
    for cat in raw["categories"]:
        for pair in cat.get("pairs", []):
            frm = pair.get("from")
            tos = pair.get("to")
            if not isinstance(frm, str) or not isinstance(tos, list):
                raise RuntimeError(
                    f"expand allowlist pair malformed: {pair!r}"
                )
            table.setdefault(frm.lower(), set()).update(t.lower() for t in tos)
    _ALLOWLIST_CACHE = (key, table)
    return table


# ─── verify-expand predicate (deterministic) ─────────────────────────────

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SENT_RE = re.compile(r"[.!?]+")


def _content_tokens(text: str) -> set[str]:
    """Lowercase alphanumeric tokens of length >= CONTENT_TOKEN_MIN_LEN, minus stoplist."""
    return {
        t
        for t in _TOKEN_RE.findall(text.lower())
        if len(t) >= CONTENT_TOKEN_MIN_LEN and t not in _TOKEN_STOPLIST
    }


def _count_sentences(text: str) -> int:
    # A rough sentence count: terminal-punctuation runs that end a non-empty chunk.
    pieces = [p for p in _SENT_RE.split(text) if p.strip()]
    return len(pieces)


def _count_paragraphs(text: str) -> int:
    return len([p for p in text.split("\n\n") if p.strip()])


def _label_lines(text: str) -> set[str]:
    """Set of distinct `Label:` labels appearing at the start of a line."""
    return {m.group(1) for m in _SPEAKER_RE.finditer(text)}


def _line_of(text: str, idx: int) -> int:
    return text.count("\n", 0, idx) + 1


def _allowlist_relates(token: str, frm: str) -> bool:
    """Whether `token` is an allowlist `from` form, or a shape built from one.

    Bare startswith/endswith is far too loose for short `from` tokens: the
    ms→milliseconds entry would otherwise "explain" the deletion of `systems`,
    `problems`, `algorithms`, `terms` and `forms`, all of which end in "ms" —
    failing open on some of the most common words in a systems document.

    Only two shapes are real:
      * a plural of the from form  — "URLs" from "URL", "CDNs" from "CDN";
      * a numeric literal glued to a unit — "190gw" from "GW", "35ms" from "ms".

    The plural rule requires len(frm) >= CONTENT_TOKEN_MIN_LEN, because shorter
    entries are never checked as tokens in their own right and their "plurals"
    collide with ordinary words: `us` (microseconds) would match `uses`, and
    `ai` would match `ais`.
    """
    if token == frm:
        return True
    if (
        len(frm) >= CONTENT_TOKEN_MIN_LEN
        and token.startswith(frm)
        and token[len(frm):] in ("s", "es")
    ):
        return True
    if token.endswith(frm):
        prefix = token[: -len(frm)]
        if prefix and prefix.isdigit():
            return True
    return False


def verify_expand_check(clean: str, tts: str, allowlist: dict) -> tuple[bool, str]:
    """Run the §6 content-preservation predicate. Returns (ok, reason).

    First failure wins. The allowlist is the {from_token: set(to_forms)} table
    from load_expand_allowlist (case-insensitive).
    """
    # 1. No silent summarization: paragraph + sentence counts must not collapse.
    c_paras, t_paras = _count_paragraphs(clean), _count_paragraphs(tts)
    if c_paras - t_paras > MAX_PARAGRAPH_DROP:
        return False, (
            f"paragraph count dropped from {c_paras} to {t_paras} "
            f"(max drop {MAX_PARAGRAPH_DROP}) — possible summarization"
        )
    c_sents, t_sents = _count_sentences(clean), _count_sentences(tts)
    if c_sents:
        drop = (c_sents - t_sents) / c_sents
        if drop > MAX_SENTENCE_DROP_PCT:
            return False, (
                f"sentence count dropped from {c_sents} to {t_sents} "
                f"({drop:.0%} > {MAX_SENTENCE_DROP_PCT:.0%}) — possible summarization"
            )

    # 2. Content-token containment with allowlist.
    clean_tokens = _content_tokens(clean)
    tts_tokens = _content_tokens(tts)
    tts_lower = tts.lower()
    tts_token_set = set(tts_tokens)
    for token in sorted(clean_tokens):
        if token in tts_token_set:
            continue
        # Explained if an allowlist `from` relates to this token (see
        # _allowlist_relates) and one of that entry's `to` forms appears
        # anywhere in tts.
        explained = False
        for frm, tos in allowlist.items():
            if not _allowlist_relates(token, frm):
                continue
            if any(t in tts_lower for t in tos):
                explained = True
                break
        if explained:
            continue
        # report first unexplained missing token with a line number from clean
        m = re.search(re.escape(token), clean, re.IGNORECASE)
        line = _line_of(clean, m.start()) if m else 1
        return False, (
            f"content token {token!r} (line {line}) missing from tts "
            f"and not explained by the expansion allowlist"
        )

    # 3. No introduced Speaker: labels.
    clean_labels = _label_lines(clean)
    tts_labels = _label_lines(tts)
    introduced = tts_labels - clean_labels
    if introduced:
        return False, (
            f"introduced Speaker: label(s) {sorted(introduced)} — multivoice "
            "tagging is a separate, later deterministic step"
        )

    return True, "ok"


# ─── multivoice tagging (reads <slug>.voices.json) ───────────────────────

_TAG_PREFIX_RE = re.compile(r"^\[([^\]]+)\]\s*")


def _read_voices(slug: str, dir_: str | os.PathLike = ".") -> dict | None:
    """Load <slug>.voices.json. Returns None if absent (caller fails fast)."""
    p = paths(slug, dir_)
    if not p.voices.exists():
        return None
    return json.loads(p.voices.read_text(encoding="utf-8"))


def tag_dialogue(
    slug: str,
    dir_: str | os.PathLike = ".",
    *,
    harness: str = DEFAULT_HARNESS,
    llm_command: str | None = None,
) -> dict:
    """Inspect <slug>.tts.txt (or .clean.txt) for dialogue and pre-fill tags.json.

    Multi-voice must be declared via `plan --dialogue`, which wrote
    <slug>.voices.json. Without it, this fails fast (`human`) — the user forgot
    `--dialogue`. Splits the source into blank-line paragraphs and writes
    <slug>.tags.json: `{index, speaker}` for paragraphs whose leading `Label:`
    matches a declared speaker, `{index, speaker: "?", text_preview}` for
    everything else. When there are no holes the envelope routes straight to
    merge-tags; otherwise `llm-tag-dialogue` fills the `?` slots from the
    declared speakers (a constrained choice, not a free-form rewrite).
    """
    p = paths(slug, dir_)
    voices = _read_voices(slug, dir_)
    if voices is None:
        return _fail(
            slug,
            stage="clean",
            reason=f"{p.voices.name} not found — multi-voice requires `plan --dialogue`",
            hint="re-run plan with --dialogue [--voice-map HOST=female,GUEST=male]",
        )
    voice_map: dict[str, str] = voices.get("voice_map", {})
    speakers = list(voice_map.keys())
    speakers_set = set(speakers)
    src = p.tts if p.tts.exists() else p.clean
    if not src.exists():
        return _fail(
            slug,
            stage="clean",
            reason=f"no source text (neither {p.tts.name} nor {p.clean.name})",
            hint="run podcast.py expand <slug> first",
        )
    text = src.read_text(encoding="utf-8")
    # Labels actually present in the text (for diagnostics / hole labeling).
    present = _extract_speakers(text)
    paragraphs = text.split("\n\n")
    assignments: list[dict] = []
    holes: list[int] = []
    for i, para in enumerate(paragraphs):
        m = _SPEAKER_RE.match(para)
        if m and m.group(1) in speakers_set:
            assignments.append({"index": i, "speaker": m.group(1)})
        elif m:
            assignments.append(
                {
                    "index": i,
                    "speaker": "?",
                    "label_hint": m.group(1),
                    "text_preview": para[:120],
                }
            )
            holes.append(i)
        else:
            assignments.append(
                {
                    "index": i,
                    "speaker": "?",
                    "text_preview": para[:120],
                }
            )
            holes.append(i)
    payload = {
        "speakers": speakers,
        "voice_map": voice_map,
        "source": str(src),
        "assignments": assignments,
    }
    p.tags_json.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    out: dict = {
        "slug": slug,
        "stage": "clean",
        "dialogue": True,
        "speakers": speakers,
        "voice_map": voice_map,
        "labels_present": present,
        "holes": holes,
        "produced": [str(p.tags_json)],
    }
    if holes:
        out["next"] = {
            "action": "llm-tag-dialogue",
            "prompt": _asset_rel(TAGDIALOGUE_PROMPT),
            "inputs": [str(p.tags_json)],
            "output": str(p.tags_json),
            "llm": _llm_block(
                harness,
                llm_command,
                "tag-dialogue",
                _asset_abs(TAGDIALOGUE_PROMPT),
                [str(p.tags_json)],
                str(p.tags_json),
                dir_=dir_,
            ),
            "note": (
                'replace every `speaker: "?"` entry in '
                f"{p.tags_json.name} with one of {speakers} "
                "(use text_preview for context); then run merge-tags"
            ),
            "then": f"podcast.py merge-tags {slug}",
        }
    else:
        out["next"] = {"action": "cli", "command": f"podcast.py merge-tags {slug}"}
    return out


def merge_tags(slug: str, dir_: str | os.PathLike = ".") -> dict:
    """Build <slug>.tagged.txt from <slug>.tags.json + its recorded source.

    Validates that every assignment picks a known speaker (no `?` remaining),
    then writes `[SPEAKER] …` per paragraph with any leading `Speaker:` label
    stripped. The LLM's only write surface is the tags.json slots; this function
    owns the paragraph rewriting and label stripping.
    """
    p = paths(slug, dir_)
    if not p.tags_json.exists():
        return _fail(
            slug,
            stage="clean",
            reason=f"{p.tags_json.name} not found",
            hint="run podcast.py tag-dialogue <slug> first",
        )
    payload = json.loads(p.tags_json.read_text(encoding="utf-8"))
    speakers = list(payload["speakers"])
    speakers_set = set(speakers)
    assignments = payload["assignments"]
    src = Path(payload["source"])
    if not src.exists():
        return _fail(
            slug,
            stage="clean",
            reason=f"recorded source {src} no longer exists",
        )
    text = src.read_text(encoding="utf-8")
    paragraphs = text.split("\n\n")
    if len(assignments) != len(paragraphs):
        return _fail(
            slug,
            stage="clean",
            reason=(
                f"{p.tags_json.name} has {len(assignments)} assignments but "
                f"{src.name} has {len(paragraphs)} paragraphs — "
                "regenerate tags.json"
            ),
        )
    unfilled = [a["index"] for a in assignments if a["speaker"] not in speakers_set]
    if unfilled:
        return _fail(
            slug,
            stage="clean",
            reason=(
                f'{len(unfilled)} assignments still have speaker "?" '
                f"(indices {unfilled})"
            ),
            hint=(
                f"fill every `?` in {p.tags_json.name} from {speakers}, "
                "then re-run merge-tags"
            ),
        )
    out_paras: list[str] = []
    for para, a in zip(paragraphs, assignments):
        sp = a["speaker"]
        body = _SPEAKER_RE.sub("", para, count=1).lstrip()
        out_paras.append(f"[{sp}] {body}")
    p.tagged.write_text("\n\n".join(out_paras) + "\n", encoding="utf-8")
    return {
        "slug": slug,
        "stage": "clean",
        "produced": [str(p.tagged)],
        "next": {"action": "cli", "command": f"podcast.py verify-tags {slug}"},
    }


def verify_tags(slug: str, dir_: str | os.PathLike = ".") -> dict:
    """Validate <slug>.tagged.txt and emit the ready-to-run multivoice command.

    Checks: every non-blank paragraph begins with `[SPEAKER]` where SPEAKER is in
    the known speakers set; no residual `Speaker:` label lines. On success the
    envelope's `next.command` is the exact `tts_multivoice.py` argv — the voice
    map comes from <slug>.tags.json (copied from <slug>.voices.json at tag time),
    not from SKILL.md prose, so the LLM never transcribes voice ids.
    """
    p = paths(slug, dir_)
    if not p.tagged.exists() or not p.tags_json.exists():
        return _fail(
            slug,
            stage="clean",
            reason=f"{p.tagged.name if not p.tagged.exists() else p.tags_json.name} not found",
            hint="run podcast.py merge-tags <slug> first",
        )
    payload = json.loads(p.tags_json.read_text(encoding="utf-8"))
    speakers = set(payload["speakers"])
    voice_map = payload.get("voice_map", {})
    tagged = p.tagged.read_text(encoding="utf-8")
    bad: list[dict] = []
    residuals: list[int] = []
    for i, para in enumerate(tagged.split("\n\n")):
        if not para.strip():
            continue
        m = _TAG_PREFIX_RE.match(para)
        if not m:
            bad.append({"index": i, "reason": "missing [SPEAKER] tag"})
            continue
        if m.group(1) not in speakers:
            bad.append({"index": i, "reason": f"unknown speaker {m.group(1)!r}"})
        body = _TAG_PREFIX_RE.sub("", para, count=1)
        if _SPEAKER_RE.match(body):
            residuals.append(i)
    if bad or residuals:
        return _fail(
            slug,
            stage="clean",
            reason=(
                f"{len(bad)} tag problem(s) and {len(residuals)} residual label(s) — "
                f"first issue: {bad[0] if bad else {'index': residuals[0], 'reason': 'residual Speaker: label'}}"
            ),
            hint="re-run podcast.py merge-tags <slug>; if still bad, re-run tag-dialogue",
        )
    voice_args = " ".join(f"--voice {sp}={v}" for sp, v in voice_map.items())
    cmd = (
        f"uv run --script scripts/tts_multivoice.py {p.tagged} {p.wav}"
        + (f" {voice_args}" if voice_args else "")
    ).strip()
    return {
        "slug": slug,
        "stage": "clean",
        "ok": True,
        "speakers": sorted(speakers),
        "voice_map": voice_map,
        "produced": [str(p.tagged)],
        "next": {
            "action": "cli",
            "command": cmd,
            "then": f"podcast.py metadata {slug}",
            "note": "run tts_multivoice.py (leaf, no envelope); then run next.then to emit llm-metadata",
        },
    }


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
            "then": f"podcast.py metadata {slug}",
            "note": "run tts.py (leaf, no envelope); then run next.then to emit llm-metadata",
        },
    }


def finalize_metadata(
    meta_json: str, slug: str, dir_: str | os.PathLike = ".", *, output: str | None = None
) -> dict:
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

    m4a_path = str(Path(output).expanduser() if output else p.m4a)
    argv = [
        "uv",
        "run",
        "--script",
        str(SCRIPTS_DIR / "wav2m4a.py"),
        str(p.wav),
        m4a_path,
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
        "m4a": m4a_path,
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
    url: str,
    slug: str,
    dir_: str | os.PathLike = ".",
    runner=subprocess.run,
    *,
    harness: str = DEFAULT_HARNESS,
    llm_command: str | None = None,
) -> dict:
    """URL → raw text. Fast path web2txt; on exit 1 fall back to web2pdf+pdf2txt."""
    p = paths(slug, dir_)
    args = [url, str(p.raw)]
    r = run_uv_script("web2txt.py", *args, runner=runner)
    if r.returncode == 0:
        return _raw_state(
            slug, p, source="web", harness=harness, llm_command=llm_command, dir_=dir_
        )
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
    return _raw_state(
        slug, p, source="pdf-fallback", harness=harness, llm_command=llm_command, dir_=dir_
    )


def ingest(
    path: str,
    slug: str,
    dir_: str | os.PathLike = ".",
    runner=subprocess.run,
    *,
    harness: str = DEFAULT_HARNESS,
    llm_command: str | None = None,
) -> dict:
    """Local PDF or text file → <slug>.raw.txt."""
    kind = classify_input(path)
    p = paths(slug, dir_)
    if kind == "pdf":
        r = run_uv_script("pdf2txt.py", path, str(p.raw), runner=runner)
        if r.returncode != 0:
            return _fail(slug, stage="raw", reason=f"pdf2txt exited {r.returncode}")
        return _raw_state(
            slug, p, source="pdf-input", harness=harness, llm_command=llm_command, dir_=dir_
        )
    # plain text: copy
    shutil.copyfile(path, p.raw)
    return _raw_state(
        slug, p, source="text-input", harness=harness, llm_command=llm_command, dir_=dir_
    )


def _raw_state(
    slug: str,
    p: Paths,
    *,
    source: str,
    harness: str = DEFAULT_HARNESS,
    llm_command: str | None = None,
    dir_: str | os.PathLike = ".",
) -> dict:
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
        # single-shot: pre-render the adapter argv for Mode 1.
        nxt["llm"] = _llm_block(
            harness,
            llm_command,
            "reformat",
            _asset_abs(REFORMAT_PROMPT),
            [str(p.raw)],
            str(p.clean),
            dir_=dir_,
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
    raw: str,
    clean: str,
    slug: str | None = None,
    runner=subprocess.run,
    *,
    harness: str = DEFAULT_HARNESS,
    llm_command: str | None = None,
    retry_count: int = 0,
    dir_: str | os.PathLike = ".",
) -> dict:
    # Resolve relative raw/clean against --dir so leaf scripts (which inherit the
    # caller's CWD, not --dir) find the files; emit absolute paths so any retry
    # envelope's inputs/output are usable by the driver.
    raw_p = Path(raw)
    if not raw_p.is_absolute():
        raw_p = Path(dir_) / raw_p
    clean_p = Path(clean)
    if not clean_p.is_absolute():
        clean_p = Path(dir_) / clean_p
    r = run_uv_script("checkclean.py", str(raw_p), str(clean_p), runner=runner)
    ok = r.returncode == 0
    if slug is None:
        slug = clean_p.stem.removesuffix(".clean")
    state: dict = {
        "slug": slug,
        "stage": "verified" if ok else "verify-failed",
        "ok": ok,
        "stderr": (r.stderr or "").strip(),
    }
    if ok:
        state["next"] = {
            "action": "cli",
            "command": f"podcast.py expand {slug}",
            "note": (
                "speech-friendly expansion is now an llm-expand slot gated by "
                "verify-expand; metadata extraction can run from <slug>.clean.txt "
                "in parallel with tts"
            ),
        }
    else:
        # retry routing: re-emit llm-reformat once, then give up to human.
        if retry_count >= MAX_RETRY_BEFORE_HUMAN:
            state["next"] = {
                "action": "human",
                "hint": (
                    "reformat keeps failing checkclean (see stderr); inspect the "
                    "diff and reformat the offending region manually"
                ),
            }
        else:
            state["retry_count"] = retry_count + 1
            state["next"] = {
                "action": "llm-reformat",
                "prompt": _asset_rel(REFORMAT_PROMPT),
                "inputs": [str(raw_p)],
                "output": str(clean_p),
                "retry_count": retry_count + 1,
                "reason": (r.stderr or "").strip() or "checkclean failed",
                "llm": _llm_block(
                    harness,
                    llm_command,
                    "reformat",
                    _asset_abs(REFORMAT_PROMPT),
                    [str(raw_p)],
                    str(clean_p),
                    dir_=dir_,
                ),
                "then": (
                    f"podcast.py verify {raw_p.name} {clean_p.name} "
                    f"--slug {slug} --retry-count {retry_count + 1}"
                ),
                "note": "redo the reformat for the offending region (see stderr), then re-verify",
            }
    return state


def chunk_command(
    raw_path: str,
    max_words: int = DEFAULT_CHUNK_WORDS,
    dir_: str | os.PathLike = ".",
    *,
    harness: str = DEFAULT_HARNESS,
    llm_command: str | None = None,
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
            "llm": _llm_block(
                harness,
                llm_command,
                "reformat",
                _asset_abs(REFORMAT_PROMPT),
                produced,
                outputs=clean_targets,
                dir_=dir_,
            ),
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


# ─── expand / merge-expand / verify-expand ──────────────────────────────


def expand(
    slug: str,
    dir_: str | os.PathLike = ".",
    *,
    harness: str = DEFAULT_HARNESS,
    llm_command: str | None = None,
) -> dict:
    """Emit the llm-expand plan for <slug>.clean.txt → <slug>.tts.txt.

    Reuses the reformat path's chunking decision: if <slug>.clean.NNN.txt chunks
    exist (the chunked reformat path), expand each chunk → <slug>.tts.NNN.txt and
    point at merge-expand. If the clean text is large but no chunks exist yet,
    chunk it now (same paragraph-boundary splitter). Otherwise single-shot
    clean.txt → tts.txt → verify-expand.
    """
    p = paths(slug, dir_)
    if not p.clean.exists():
        return _fail(
            slug,
            stage="tts",
            reason=f"{p.clean.name} not found",
            hint="run podcast.py fetch/ingest + reformat + verify first",
        )
    existing = p.existing_clean_chunks()
    if not existing and needs_chunking(count_words(p.clean.read_text(encoding="utf-8"))):
        # Chunk the clean text now (reformat was single-shot but the text is big).
        text = p.clean.read_text(encoding="utf-8")
        for i, piece in enumerate(chunk_text(text), 1):
            p.clean_chunk(i).write_text(piece, encoding="utf-8")
        existing = p.existing_clean_chunks()

    if existing:
        inputs = [str(c) for c in existing]
        outputs = [str(p.tts_chunk(i)) for i in range(1, len(existing) + 1)]
        return {
            "slug": slug,
            "stage": "tts",
            "chunked": True,
            "chunks": len(existing),
            "produced": [],
            "next": {
                "action": "llm-expand",
                "prompt": _asset_rel(EXPAND_PROMPT),
                "inputs": inputs,
                "outputs": outputs,
                "llm": _llm_block(
                    harness,
                    llm_command,
                    "expand",
                    _asset_abs(EXPAND_PROMPT),
                    inputs,
                    outputs=outputs,
                    dir_=dir_,
                ),
                "then": f"podcast.py merge-expand {slug}",
                "note": "one llm-expand call per chunk; merge-expand concatenates",
            },
        }
    # single-shot
    return {
        "slug": slug,
        "stage": "tts",
        "chunked": False,
        "produced": [],
        "next": {
            "action": "llm-expand",
            "prompt": _asset_rel(EXPAND_PROMPT),
            "inputs": [str(p.clean)],
            "output": str(p.tts),
            "llm": _llm_block(
                harness,
                llm_command,
                "expand",
                _asset_abs(EXPAND_PROMPT),
                [str(p.clean)],
                str(p.tts),
                dir_=dir_,
            ),
            "then": f"podcast.py verify-expand {slug}",
        },
    }


def merge_expand(slug: str, dir_: str | os.PathLike = ".") -> dict:
    """Concatenate <slug>.tts.NNN.txt → <slug>.tts.txt, then point at verify-expand."""
    p = paths(slug, dir_)
    chunks = p.existing_tts_chunks()
    if not chunks:
        return _fail(
            slug,
            stage="tts",
            reason="no <slug>.tts.NNN.txt chunks found",
            hint="run the per-chunk llm-expand calls first",
        )
    body = "\n\n".join(c.read_text(encoding="utf-8").strip() for c in chunks)
    p.tts.write_text(body + "\n", encoding="utf-8")
    return {
        "slug": slug,
        "stage": "tts",
        "produced": [str(p.tts)],
        "next": {"action": "cli", "command": f"podcast.py verify-expand {slug}"},
    }


def verify_expand(
    slug: str,
    retry_count: int = 0,
    dir_: str | os.PathLike = ".",
    *,
    harness: str = DEFAULT_HARNESS,
    llm_command: str | None = None,
) -> dict:
    """Deterministic verifier for the llm-expand slot (§6 predicate).

    Runs per-chunk when <slug>.tts.NNN.txt exists, else single-shot on tts.txt.
    On failure of chunk *k*, narrows the retry to that chunk. After
    MAX_RETRY_BEFORE_HUMAN retries, emits `human` with the full diagnostic.
    """
    p = paths(slug, dir_)
    try:
        allowlist = load_expand_allowlist()
    except RuntimeError as e:
        return _fail(slug, stage="tts", reason=str(e))

    tts_chunks = p.existing_tts_chunks()
    clean_chunks = p.existing_clean_chunks()

    if tts_chunks and clean_chunks and len(tts_chunks) == len(clean_chunks):
        # per-chunk verification
        for k, (cpath, tpath) in enumerate(zip(clean_chunks, tts_chunks), 1):
            clean = cpath.read_text(encoding="utf-8")
            tts = tpath.read_text(encoding="utf-8")
            ok, reason = verify_expand_check(clean, tts, allowlist)
            if not ok:
                return _expand_retry_or_human(
                    slug, reason, retry_count, [str(cpath)], str(tpath),
                    harness=harness, llm_command=llm_command, dir_=dir_,
                )
        produced = [str(p.tts)] if p.tts.exists() else []
        return {
            "slug": slug,
            "stage": "tts",
            "ok": True,
            "chunks": len(tts_chunks),
            "produced": produced,
            "next": _after_expand_next(slug, p),
        }

    # single-shot
    if not p.tts.exists():
        return _fail(
            slug,
            stage="tts",
            reason=f"{p.tts.name} not found",
            hint="run podcast.py expand <slug> (and the llm-expand call) first",
        )
    src = p.clean if p.clean.exists() else (clean_chunks[0] if clean_chunks else None)
    if src is None:
        return _fail(slug, stage="tts", reason=f"{p.clean.name} not found")
    clean = src.read_text(encoding="utf-8")
    tts = p.tts.read_text(encoding="utf-8")
    ok, reason = verify_expand_check(clean, tts, allowlist)
    if not ok:
        return _expand_retry_or_human(
            slug, reason, retry_count, [str(src)], str(p.tts),
            harness=harness, llm_command=llm_command, dir_=dir_,
        )
    return {
        "slug": slug,
        "stage": "tts",
        "ok": True,
        "produced": [str(p.tts)],
        "next": _after_expand_next(slug, p),
    }


def _after_expand_next(slug: str, p: Paths) -> dict:
    """Route after a successful expand: single-voice vs. dialogue (voices.json)."""
    if p.voices.exists():
        return {"action": "cli", "command": f"podcast.py tag-dialogue {slug}"}
    return {"action": "cli", "command": f"podcast.py pick-tts-source {slug}"}


def _expand_retry_or_human(
    slug: str,
    reason: str,
    retry_count: int,
    inputs: list[str],
    output: str,
    *,
    harness: str = DEFAULT_HARNESS,
    llm_command: str | None = None,
    dir_: str | os.PathLike = ".",
) -> dict:
    """Re-emit llm-expand for a narrowed scope, or give up to `human`."""
    if retry_count >= MAX_RETRY_BEFORE_HUMAN:
        return _fail(
            slug,
            stage="tts",
            reason=f"verify-expand failed after {retry_count} retry/retries: {reason}",
            hint=(
                "the llm-expand output keeps failing the content-preservation "
                "check; inspect the diff and expand manually, or loosen "
                "assets/expand-allowlist.json"
            ),
        )
    return {
        "slug": slug,
        "stage": "tts",
        "ok": False,
        "reason": reason,
        "retry_count": retry_count + 1,
        "next": {
            "action": "llm-expand",
            "prompt": _asset_rel(EXPAND_PROMPT),
            "inputs": inputs,
            "output": output,
            "retry_count": retry_count + 1,
            "llm": _llm_block(
                harness,
                llm_command,
                "expand",
                _asset_abs(EXPAND_PROMPT),
                inputs,
                output,
                dir_=dir_,
            ),
            "then": (
                f"podcast.py verify-expand {slug} --retry-count {retry_count + 1}"
            ),
            "reason": reason,
        },
    }


# ─── metadata (emits llm-metadata) ─────────────────────────────────────


def metadata(
    slug: str,
    dir_: str | os.PathLike = ".",
    *,
    harness: str = DEFAULT_HARNESS,
    llm_command: str | None = None,
) -> dict:
    """Emit the llm-metadata plan: apply assets/metadata-prompt.md to
    <slug>.clean.txt → <slug>.meta.json, then assemble.

    This is the spine step that hands off to the metadata LLM slot; it runs after
    TTS (the wrapper execs the tts leaf command, then runs `next.then` = this).
    """
    p = paths(slug, dir_)
    if not p.clean.exists():
        return _fail(
            slug,
            stage="metadata",
            reason=f"{p.clean.name} not found",
            hint="run the pipeline through reformat + verify first",
        )
    schema = load_metadata_schema()
    nxt = {
        "action": "llm-metadata",
        "prompt": _asset_rel(METADATA_PROMPT),
        "inputs": [str(p.clean)],
        "output": str(p.meta),
        "then": f"podcast.py assemble {slug}",
    }
    if schema is not None:
        nxt["schema"] = _asset_rel(METADATA_SCHEMA)
    nxt["llm"] = _llm_block(
        harness,
        llm_command,
        "metadata",
        _asset_abs(METADATA_PROMPT),
        [str(p.clean)],
        str(p.meta),
        schema=schema,
        dir_=dir_,
    )
    return {
        "slug": slug,
        "stage": "metadata",
        "produced": [],
        "next": nxt,
    }


# ─── assemble ───────────────────────────────────────────────────────────


def assemble(
    slug: str,
    meta_path: str | None = None,
    keep: bool = False,
    dir_: str | os.PathLike = ".",
    runner=subprocess.run,
    output: str | None = None,
) -> dict:
    """Run wav2m4a with finalized metadata, then clean up intermediates.

    `output` overrides the final .m4a path (default: <dir>/<slug>.m4a)."""
    p = paths(slug, dir_)
    mp = Path(meta_path) if meta_path else p.meta
    if not mp.exists():
        return _fail(
            slug,
            stage="assemble",
            reason=f"metadata not found at {mp}",
            hint="write the LLM metadata JSON there (or pass --meta PATH)",
        )
    finalized = finalize_metadata(mp.read_text(encoding="utf-8"), slug, dir_, output=output)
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
    m4a_path = Path(finalized["m4a"])
    deleted: list[str] = []
    if not keep:
        for f in p.intermediates():
            if f == p.m4a or f == m4a_path:
                continue
            try:
                f.unlink()
                deleted.append(str(f))
            except OSError:
                pass
    return {
        "slug": slug,
        "stage": "done",
        "produced": [str(m4a_path)],
        "kept_intermediates": keep,
        "deleted": deleted,
        "next": {"action": "done"},
    }


# ─── plan ────────────────────────────────────────────────────────────────


def plan(
    input_arg: str,
    dir_: str | os.PathLike = ".",
    *,
    dialogue: bool = False,
    voice_map: dict[str, str] | None = None,
) -> dict:
    """Classify input, derive slug, check prerequisites, emit the stage plan.

    When `dialogue` is True, writes <slug>.voices.json carrying the voice map
    (defaulted to first declared speaker→female, second→male when voice_map is
    None) and branches the stage list through tag-dialogue / tts_multivoice.
    """
    kind = classify_input(input_arg)
    slug = slugify_source(input_arg)
    p = paths(slug, dir_)
    prereqs = check_prerequisites(kind)

    notices: list[str] = []
    if dialogue:
        vmap = voice_map
        defaulted = False
        if vmap is None:
            # default: derive speakers from leading labels in the raw text if
            # available, else placeholder HOST/GUEST. We can't read raw yet
            # (fetch hasn't run), so use neutral placeholders the user can edit.
            # The actual speakers are re-extracted at tag-dialogue time.
            vmap = {"HOST": "female", "GUEST": "male"}
            defaulted = True
            notices.append(
                "no --voice-map given; defaulted to HOST=female, GUEST=male. "
                "Re-run plan with --voice-map \"SPEAKER=voice,...\" to override."
            )
        p.voices.write_text(
            json.dumps(
                {"dialogue": True, "voice_map": vmap, "defaulted": defaulted},
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    stages = [
        {
            "name": "fetch-or-ingest",
            "kind": "cli",
            "command": (
                f"podcast.py fetch {shlex.quote(input_arg)}"
                if kind == "url"
                else f"podcast.py ingest {shlex.quote(input_arg)}"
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
            "prompt": _asset_rel(EXPAND_PROMPT),
            "inputs": [str(p.clean)],
            "output": str(p.tts),
            "then": f"podcast.py verify-expand {slug}",
            "note": "llm-expand (speech-friendly); gated by deterministic verify-expand",
        },
        {
            "name": "verify-expand",
            "kind": "cli",
            "command": f"podcast.py verify-expand {slug}",
        },
    ]
    if dialogue:
        stages += [
            {
                "name": "tag-dialogue",
                "kind": "cli",
                "command": f"podcast.py tag-dialogue {slug}",
                "note": (
                    "writes <slug>.tags.json; if any paragraph has no leading "
                    "Speaker: label, an llm-tag-dialogue step fills the holes"
                ),
            },
            {
                "name": "tag-holes",
                "kind": "llm",
                "prompt": None,
                "conditional": "only if tag-dialogue reports holes",
                "inputs": [str(p.tags_json)],
                "output": str(p.tags_json),
                "then": f"podcast.py merge-tags {slug}",
            },
            {
                "name": "merge-tags",
                "kind": "cli",
                "command": f"podcast.py merge-tags {slug}",
            },
            {
                "name": "verify-tags",
                "kind": "cli",
                "command": f"podcast.py verify-tags {slug}",
            },
            {
                "name": "tts_multivoice",
                "kind": "cli",
                "command": "# emitted by verify-tags (tts_multivoice.py argv)",
            },
        ]
    else:
        stages += [
            {
                "name": "tts",
                "kind": "cli",
                "command": f"podcast.py pick-tts-source {slug}",
                "note": "single-voice tts.py command",
            },
        ]
    stages += [
        {
            "name": "metadata",
            "kind": "llm",
            "prompt": _asset_rel(METADATA_PROMPT),
            "inputs": [str(p.clean)],
            "output": str(p.meta),
            "note": "parallel-eligible with tts; Mode 1 runs it sequentially after tts",
        },
        {"name": "assemble", "kind": "cli", "command": f"podcast.py assemble {slug}"},
    ]

    first = stages[0]["command"]
    out: dict = {
        "slug": slug,
        "input_type": kind,
        "input": input_arg,
        "dialogue": dialogue,
        "prerequisites": prereqs,
        "stages": stages,
    }
    if notices:
        out["notices"] = notices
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


def _emit(state: dict, *, dir_: str | os.PathLike = ".", cmd: str | None = None) -> int:
    if state.get("slug"):
        _persist(state["slug"], dir_, state, command=cmd)
    print(json.dumps(state, indent=2, ensure_ascii=False))
    return 0 if state.get("ok", True) else 1


_HELP_EPILOG = """\
STATE ENVELOPE
  Every subcommand prints one JSON object to stdout describing what happened
  and what to do next:

    {"slug": "...", "stage": "raw|chunked|clean|verified|tts|tagged|wav|m4a|done",
     "produced": ["<slug>.raw.txt", ...],
     "next": {"action": "...", "command": "...", "prompt": "...",
              "inputs": [...], "output": "...", "then": "..."}}

  Read `next` to decide what to run. `ok` is false on failure (exit code 1).

next.action VALUES
  cli              Run `next.command` yourself — no judgment needed.
  llm-reformat     Apply assets/reformat-prompt.md to `inputs` and write `output`.
  llm-expand       Apply assets/expand-prompt.md to `inputs` (speech-friendly
                   expansion, no summarizing) and write `output`; verify-expand
                   checks it. The expansion allowlist (assets/expand-allowlist.json)
                   lists the permitted from→to expansions.
  llm-tag-dialogue Fill the `speaker: "?"` slots in `inputs` (<slug>.tags.json) from
                   the declared speakers (use text_preview for context), write to `output`.
  llm-metadata     Apply assets/metadata-prompt.md to `inputs` → <slug>.meta.json.
  human            Ask the user (failure fallback / missing prerequisites).
  done             The .m4a exists; the pipeline is finished.

DETERMINISTIC vs LLM
  podcast.py owns: input classification, slug, file naming, fallback wiring,
    chunking, multivoice tag building, TTS-source selection, date & description
    fixup, assembly, cleanup, and the verify-expand content-preservation gate.
  The LLM owns: reformat, expand, multivoice tag-hole assignment (conditional),
    and metadata extraction. Everything the LLM needs — prompt path, input
    files, output file, and the command to run afterward — is in the envelope, so
    the LLM never re-derives it. The LLM never transcribes voice ids; verify-tags
    builds the tts_multivoice.py argv from <slug>.tags.json.

MULTI-VOICE IS DECLARED, NOT DETECTED
  Pass `plan --dialogue [--voice-map "HOST=female,GUEST=male"]`. plan writes
  <slug>.voices.json and routes through tag-dialogue → tts_multivoice. Without
  --dialogue the single-voice path (pick-tts-source → tts.py) is used. There is
  no auto-detection and no human voice-map confirmation gate.

WORKED EXAMPLE (single voice)
  $ podcast.py plan https://example.com/post          # → stage list + first command
  $ podcast.py fetch https://example.com/post         # → <slug>.raw.txt, next=llm-reformat
  # (LLM applies assets/reformat-prompt.md → <slug>.clean.txt)
  $ podcast.py verify <slug>.raw.txt <slug>.clean.txt # → next=cli (expand)
  $ podcast.py expand <slug>                          # → next=llm-expand
  # (LLM applies assets/expand-prompt.md → <slug>.tts.txt)
  $ podcast.py verify-expand <slug>                   # → next=cli (pick-tts-source)
  $ podcast.py pick-tts-source <slug>                  # → prints the tts.py command
  # (run tts.py; LLM applies assets/metadata-prompt.md → <slug>.meta.json)
  $ podcast.py assemble <slug>                        # → <slug>.m4a, intermediates deleted

WORKED EXAMPLE (multi-voice)
  $ podcast.py plan https://example.com/interview --dialogue --voice-map "HOST=female,GUEST=male"
  ... fetch, reformat, verify as above ...
  $ podcast.py expand <slug>                          # → next=llm-expand
  # (LLM applies assets/expand-prompt.md → <slug>.tts.txt)
  $ podcast.py verify-expand <slug>                   # → next=cli (tag-dialogue)
  $ podcast.py tag-dialogue <slug>                    # → <slug>.tags.json; if no holes → next=cli
  # (LLM fills `speaker: "?"` slots in <slug>.tags.json, IF any; else skip)
  $ podcast.py merge-tags <slug>                     # → <slug>.tagged.txt
  $ podcast.py verify-tags <slug>                    # → prints the tts_multivoice.py command
  # (run the printed command → <slug>.wav)
  # (LLM applies assets/metadata-prompt.md → <slug>.meta.json)
  $ podcast.py assemble <slug>

FILE NAMING (all derived from <slug>)
  <slug>.raw.txt   <slug>.raw.NNN.txt    <slug>.clean.txt   <slug>.clean.NNN.txt
  <slug>.tts.txt   <slug>.tts.NNN.txt   <slug>.voices.json   <slug>.tags.json
  <slug>.tagged.txt   <slug>.wav   <slug>.m4a   <slug>.desc.txt   <slug>.meta.json
"""


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="podcast.py",
        description=(
            "Deterministic orchestrator for the text-to-podcast pipeline.\n\n"
            "Owns every mechanical decision (input classification, slug, file naming, "
            "fallback wiring, chunking, multivoice tag building, TTS-source selection, "
            "date/description fixup, the verify-expand gate, assembly, cleanup) and "
            "shells out to the leaf scripts in scripts/ for the actual transforms. The "
            "LLM only fills four text slots: reformat, expand, multivoice tag-hole "
            "assignments (conditional), and metadata extraction. Every command prints a "
            "JSON state envelope telling the LLM exactly which prompt to apply to which "
            "files and what to run next. Multi-voice is declared via `plan --dialogue`, "
            "not auto-detected. Stdlib only — runs under plain `python3` or "
            "`uv run --script`."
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
    dir_parent.add_argument(
        "--llm",
        default=DEFAULT_HARNESS,
        choices=sorted(llm_adapters.VALID_HARNESSES),
        help=f"LLM harness for Mode 1 llm-* slots (default: {DEFAULT_HARNESS}). "
        "Mode 2 ignores the rendered argv.",
    )
    dir_parent.add_argument(
        "--llm-command",
        default=None,
        help='Custom adapter template with {prompt} {inputs} {output} (--llm custom).',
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
            "The front door — run this first to see the whole pipeline for a given input. "
            "Pass --dialogue (with optional --voice-map) for multi-voice inputs."
        ),
    )
    s.add_argument("input", help="A URL, a .pdf path, or a plain-text file path.")
    s.add_argument(
        "--dialogue",
        action="store_true",
        help="Declare a multi-voice input; routes through tag-dialogue / tts_multivoice.",
    )
    s.add_argument(
        "--voice-map",
        help='Voice map, e.g. "HOST=female,GUEST=male". Default: first→female, second→male.',
    )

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
        help="Probe for uv/ffmpeg/espeak-ng/docker (+ HF_TOKEN recommendation).",
        description=(
            "Probe for the skill's external dependencies. Required tools (uv, ffmpeg, "
            "espeak-ng) must be present for any path; docker is only checked for URL "
            "inputs (the web2pdf fallback). Also surfaces an optional HF_TOKEN "
            "recommendation (Kokoro pulls its model from the HF Hub — a token "
            "silences the 'unauthenticated requests' warning and speeds downloads). "
            "Pass an input to classify it first, or run with no input to check the "
            "full set (docker included as optional). `plan` runs this gate "
            "automatically; use this command to check independently."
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
            "(no novel words, >=50% retention). On success, advance to expand (the "
            "llm-expand slot); on failure, point back at re-reformatting the offending region."
        ),
    )
    s.add_argument("raw", help="Path to the raw text (input to the reformat).")
    s.add_argument("clean", help="Path to the cleaned text (output of the reformat).")
    s.add_argument("--slug", help="Slug, for traceability in the emitted state.")
    s.add_argument(
        "--retry-count",
        type=int,
        default=0,
        help="Retry count threaded by the driver (default 0).",
    )

    s = add(
        "expand",
        help="Emit the llm-expand plan (speech-friendly expansion).",
        description=(
            "Read <slug>.clean.txt and emit the llm-expand plan: apply "
            "assets/expand-prompt.md to produce <slug>.tts.txt (or per-chunk "
            "<slug>.tts.NNN.txt when the reformat path chunked). Expansion is an LLM "
            "slot gated by verify-expand. Reuses the reformat path's chunking decision."
        ),
    )
    s.add_argument("slug", help="The slug to expand into <slug>.tts.txt.")

    s = add(
        "merge-expand",
        help="Concatenate tts chunks → tts.txt.",
        description=(
            "Concatenate <slug>.tts.NNN.txt (produced by the per-chunk llm-expand calls) "
            "into <slug>.tts.txt, then point at verify-expand. The expand counterpart to "
            "merge-chunks."
        ),
    )
    s.add_argument("slug", help="The slug whose tts chunks should be merged.")

    s = add(
        "verify-expand",
        help="Deterministic content-preservation check for llm-expand.",
        description=(
            "Verify <slug>.tts.txt against <slug>.clean.txt (or per-chunk) using the §6 "
            "predicate: no silent summarization (paragraph/sentence counts), every "
            "content token of clean is present in tts or explained by "
            "assets/expand-allowlist.json, and no Speaker: labels were introduced. On "
            "failure, re-emits llm-expand for the failing chunk with a reason and "
            "retry_count; after one retry, emits human. Pass --retry-count N to thread "
            "the retry counter from the driver loop."
        ),
    )
    s.add_argument("slug", help="The slug whose tts.txt is being verified.")
    s.add_argument(
        "--retry-count",
        type=int,
        default=0,
        help="Retry count threaded by the driver (default 0).",
    )

    s = add(
        "tag-dialogue",
        help="Pre-fill <slug>.tags.json from declared speakers.",
        description=(
            "Requires <slug>.voices.json (written by `plan --dialogue`). Splits "
            "<slug>.tts.txt (or .clean.txt) into paragraphs and writes <slug>.tags.json: "
            "{index, speaker} for paragraphs whose leading `Label:` matches a declared "
            "speaker, {index, speaker: '?', text_preview} for everything else. Fails "
            "fast (human) if voices.json is missing. When there are no holes the envelope "
            "routes straight to merge-tags; otherwise the LLM fills the '?' slots."
        ),
    )
    s.add_argument("slug", help="The slug to tag.")

    s = add(
        "merge-tags",
        help="Build <slug>.tagged.txt from <slug>.tags.json.",
        description=(
            "Validate that every assignment in <slug>.tags.json picks a known "
            "speaker (no '?' remaining), then write <slug>.tagged.txt with "
            "`[SPEAKER] …` per paragraph and leading `Speaker:` labels stripped. "
            "Fails if any assignment is still '?'. Runs verify-tags next."
        ),
    )
    s.add_argument("slug", help="The slug whose tags are being merged.")

    s = add(
        "verify-tags",
        help="Validate <slug>.tagged.txt and emit the multivoice argv.",
        description=(
            "Check every non-blank paragraph in <slug>.tagged.txt begins with "
            "`[SPEAKER]` (SPEAKER in the known set, no residual `Speaker:` labels). "
            "On success emit the ready-to-run tts_multivoice.py argv with the voice "
            "map from <slug>.tags.json — the LLM never transcribes voice ids."
        ),
    )
    s.add_argument("slug", help="The slug whose tagged.txt is being verified.")

    s = add(
        "pick-tts-source",
        help="Choose the file TTS synthesizes from.",
        description=(
            "Single-voice path: choose the file to synthesize from — <slug>.tts.txt "
            "if it exists, else <slug>.clean.txt — and emit the exact tts.py command "
            "to run. For multi-voice inputs use verify-tags instead, which emits the "
            "tts_multivoice.py command directly."
        ),
    )
    s.add_argument("slug", help="The slug to pick a TTS source for.")

    s = add(
        "metadata",
        help="Emit the llm-metadata plan (clean.txt → meta.json).",
        description=(
            "Emit the llm-metadata envelope: apply assets/metadata-prompt.md to "
            "<slug>.clean.txt and write <slug>.meta.json, then assemble. This is the "
            "spine handoff to the metadata LLM slot; the wrapper runs it after TTS "
            "(the tts leaf command's next.then points here)."
        ),
    )
    s.add_argument("slug", help="The slug whose metadata is being extracted.")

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
            "delete intermediate files (.pdf/.raw.txt/.clean.txt/.tts.txt/.voices.json/"
            ".tags.json/.tagged.txt/.wav/.desc.txt/.meta.json and any chunk files). "
            "Pass --keep to retain them for debugging."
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
    s.add_argument(
        "-o", "--output", default=None,
        help="Final .m4a path (default: <dir>/<slug>.m4a). Relative paths resolve against CWD.",
    )

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    d = args.dir
    h = args.llm
    lc = args.llm_command
    E = lambda state: _emit(state, dir_=d, cmd=args.cmd)

    if args.cmd == "plan":
        try:
            vmap = parse_voice_map(args.voice_map)
        except ValueError as e:
            ap.error(str(e))
        return E(plan(args.input, d, dialogue=args.dialogue, voice_map=vmap))
    if args.cmd == "slug":
        return E({"slug": slugify_source(args.input), "next": {"action": "done"}})
    if args.cmd == "check-prereqs":
        kind = classify_input(args.input) if args.input else None
        return E(check_prerequisites(kind))
    if args.cmd == "fetch":
        slug = args.slug or slugify_source(args.url)
        return E(fetch(args.url, slug, d, harness=h, llm_command=lc))
    if args.cmd == "ingest":
        slug = args.slug or slugify_source(args.path)
        return E(ingest(args.path, slug, d, harness=h, llm_command=lc))
    if args.cmd == "chunk":
        return E(chunk_command(args.raw, args.words, d, harness=h, llm_command=lc))
    if args.cmd == "merge-chunks":
        return E(merge_chunks(args.slug, d))
    if args.cmd == "verify":
        return E(
            verify(
                args.raw,
                args.clean,
                getattr(args, "slug", None),
                harness=h,
                llm_command=lc,
                retry_count=args.retry_count,
                dir_=d,
            )
        )
    if args.cmd == "expand":
        return E(expand(args.slug, d, harness=h, llm_command=lc))
    if args.cmd == "merge-expand":
        return E(merge_expand(args.slug, d))
    if args.cmd == "verify-expand":
        return E(
            verify_expand(
                args.slug, retry_count=args.retry_count, dir_=d,
                harness=h, llm_command=lc,
            )
        )
    if args.cmd == "tag-dialogue":
        return E(tag_dialogue(args.slug, d, harness=h, llm_command=lc))
    if args.cmd == "merge-tags":
        return E(merge_tags(args.slug, d))
    if args.cmd == "verify-tags":
        return E(verify_tags(args.slug, d))
    if args.cmd == "pick-tts-source":
        return E(pick_tts_source(args.slug, d))
    if args.cmd == "metadata":
        return E(metadata(args.slug, d, harness=h, llm_command=lc))
    if args.cmd == "finalize-metadata":
        mp = args.meta or str(paths(args.slug, d).meta)
        return E(finalize_metadata(Path(mp).read_text(encoding="utf-8"), args.slug, d))
    if args.cmd == "assemble":
        return E(assemble(args.slug, args.meta, args.keep, d, output=args.output))
    ap.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())