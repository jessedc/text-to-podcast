#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# ///
"""
Verify an LLM-reformatted text against the raw extraction it came from.

Usage:
    uv run --script checkclean.py raw.txt clean.txt [--min-retention 0.5]

The reformat step is only allowed to join line wraps, fix paragraph breaks,
and DELETE page chrome — never to add, rewrite, or paraphrase. Two cheap
invariants follow, both checked on lowercased alphanumeric word tokens
(so hyphen rejoins and whitespace changes don't trip them):

  1. No novel words: every token in clean.txt must appear in raw.txt at
     least as many times. Novel or over-counted tokens mean the model
     rewrote something.
  2. Retention: clean must keep at least --min-retention of raw's tokens
     (default 0.5). A lower ratio usually means silent truncation, not
     chrome removal.

Exit status is 0 when both hold, 1 otherwise. This cannot catch reordering
or small same-word rewrites — still spot-check a few sentences — but it
reliably catches truncation and paraphrase, the common failure modes.
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def tokens(path: Path) -> Counter[str]:
    return Counter(WORD_RE.findall(path.read_text(encoding="utf-8").casefold()))


def main() -> int:
    ap = argparse.ArgumentParser(description="Check LLM-cleaned text against the raw source")
    ap.add_argument("raw", type=Path, help="Raw extracted text (input to the reformat)")
    ap.add_argument("clean", type=Path, help="Cleaned text (output of the reformat)")
    ap.add_argument("--min-retention", type=float, default=0.5,
                    help="Minimum clean/raw token ratio (default: 0.5)")
    args = ap.parse_args()

    raw, clean = tokens(args.raw), tokens(args.clean)
    raw_total, clean_total = sum(raw.values()), sum(clean.values())

    novel = clean - raw  # tokens in clean beyond their count in raw
    retention = clean_total / raw_total if raw_total else 0.0

    print(f"raw: {raw_total:,} words, clean: {clean_total:,} words, "
          f"retention: {retention:.0%}", file=sys.stderr)

    ok = True
    if novel:
        ok = False
        sample = ", ".join(f"{w}×{n}" for w, n in novel.most_common(20))
        print(f"FAIL: {sum(novel.values())} word(s) in clean not present in raw "
              f"(model rewrote text?): {sample}", file=sys.stderr)
    if retention < args.min_retention:
        ok = False
        print(f"FAIL: retention {retention:.0%} below {args.min_retention:.0%} "
              f"(silent truncation?)", file=sys.stderr)

    if ok:
        print("OK: no novel words, retention within bounds", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
