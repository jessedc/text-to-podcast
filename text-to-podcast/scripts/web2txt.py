#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "trafilatura>=1.8",
# ]
# ///
"""
web2txt.py — extract an article from a URL straight to raw text.

The fast path for web sources: no docker, no PDF round-trip, and none of
the column wraps or inline chrome that PDF extraction reintroduces. The
output still goes through the LLM reformat step, but as a light touch-up.

Usage:
    uv run --script web2txt.py <url> [output.raw.txt]

If the output path is omitted, the file is named YYYY-MM-DD-<url-slug>.raw.txt
(same slug scheme as web2pdf.py). Discovered metadata (title, byline, date)
is prepended as header paragraphs so the downstream metadata prompt can see
them.

Exits 1 when the page can't be fetched or yields too little text (paywall,
JS-rendered content) — fall back to web2pdf.py + pdf2txt.py in that case.
"""
from __future__ import annotations

import re
import sys
from datetime import date

import trafilatura

MIN_WORDS = 100  # below this, assume extraction failed and tell caller to fall back


def slugify(url: str) -> str:
    stripped = re.sub(r"^https?://", "", url)
    dashed = re.sub(r"[^a-zA-Z0-9]+", "-", stripped)
    return re.sub(r"^-+|-+$", "", dashed).lower()


def main() -> int:
    if len(sys.argv) < 2 or len(sys.argv) > 3:
        print("usage: web2txt.py <url> [output.raw.txt]", file=sys.stderr)
        return 2

    url = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) == 3 else f"{date.today().isoformat()}-{slugify(url)}.raw.txt"

    downloaded = trafilatura.fetch_url(url)
    if downloaded is None:
        print(f"error: could not fetch {url} — fall back to web2pdf.py", file=sys.stderr)
        return 1

    body = trafilatura.extract(downloaded, url=url, output_format="txt", include_comments=False)
    if not body or len(body.split()) < MIN_WORDS:
        print("error: extraction yielded too little text (paywall or JS-rendered page?) "
              "— fall back to web2pdf.py", file=sys.stderr)
        return 1

    # trafilatura's txt output puts one block per line; the rest of the
    # pipeline expects blank-line-separated paragraphs.
    paragraphs = [line.strip() for line in body.split("\n") if line.strip()]

    header: list[str] = []
    meta = trafilatura.extract_metadata(downloaded, default_url=url)
    if meta is not None:
        if meta.title:
            header.append(meta.title)
        byline = " · ".join(x for x in (f"by {meta.author}" if meta.author else "", meta.date or "") if x)
        if byline:
            header.append(byline)
    # Don't duplicate a title trafilatura already kept as the first block.
    if header and paragraphs and paragraphs[0] == header[0]:
        paragraphs = paragraphs[1:]

    text = "\n\n".join(header + paragraphs) + "\n"
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"Wrote {out} ({len(text.split()):,} words)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
