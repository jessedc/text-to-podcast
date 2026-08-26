"""Tests for tts.strip_markdown — the deterministic markdown stripper.

tts.py imports kokoro/numpy/soundfile at module level, but the rest of the test
suite only imports stdlib modules. So we stub those three heavy modules before
importing tts; only strip_markdown (pure stdlib) is exercised here.
"""

from __future__ import annotations

import sys
import types

# Stub the third-party deps so importing tts.py needs no kokoro/torch install.
for _name in ("numpy", "soundfile"):
    sys.modules[_name] = types.ModuleType(_name)
_kokoro = types.ModuleType("kokoro")
_kokoro.KPipeline = object
sys.modules["kokoro"] = _kokoro

import tts  # noqa: E402  (conftest puts scripts/ on sys.path)

import pytest  # noqa: E402


# ─── the issue's motivating cases ────────────────────────────────────────


def test_heading_hash_not_spoken():
    assert tts.strip_markdown("# Welcome to the show") == "Welcome to the show"


def test_asterisk_emphasis_not_spoken():
    assert tts.strip_markdown("this is *important*") == "this is important"


def test_bold_not_spoken():
    assert tts.strip_markdown("a **very** long word") == "a very long word"


# ─── the rest of the markdown surface ────────────────────────────────────


@pytest.mark.parametrize(
    "src,expect",
    [
        ("### Third level heading", "Third level heading"),
        ("`inline code` stays", "inline code stays"),
        ("[link text](https://example.com)", "link text"),
        ("![alt text](img.png)", "alt text"),
        ("- bullet one", "bullet one"),
        ("* bullet star", "bullet star"),
        ("1. first item", "first item"),
        ("> a blockquote", "a blockquote"),
        ("text with __bold__ and ~~strike~~", "text with bold and strike"),
        ("<b>bold</b> text", "bold text"),
    ],
)
def test_strip_markdown_forms(src, expect):
    assert tts.strip_markdown(src) == expect


def test_horizontal_rule_removed():
    # The rule line itself is dropped; the surrounding paragraphs are kept.
    assert tts.strip_markdown("one\n\n---\n\ntwo") == "one\n\n\n\ntwo"


def test_plain_prose_unchanged():
    src = "The quick brown fox jumps over the lazy dog."
    assert tts.strip_markdown(src) == src


def test_emphasis_longest_first():
    # ***bold italic*** must not be partially eaten by the single-star rule.
    assert tts.strip_markdown("***both***") == "both"
