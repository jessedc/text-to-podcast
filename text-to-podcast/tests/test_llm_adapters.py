"""Unit tests for llm_adapters.render_argv (pure argv rendering, no subprocess)."""

from __future__ import annotations

import json
from pathlib import Path

import llm_adapters
import pytest

PROMPT = "/abs/path/assets/reformat-prompt.md"
INPUTS = ["/work/x.raw.txt"]
OUTPUT = "/work/x.clean.txt"


# ─── claude ──────────────────────────────────────────────────────────────


def test_claude_text_slot_argv_shape():
    argv = llm_adapters.render_argv("claude", "reformat", PROMPT, INPUTS, OUTPUT)
    assert argv[0] == "claude"
    assert "-p" in argv
    assert "--output-format" in argv
    assert "json" in argv  # always json (exit codes unreliable)
    assert "--system-prompt-file" in argv
    assert PROMPT in argv
    assert "--tools" in argv and "Read,Glob,Grep" in argv
    assert "--permission-mode" in argv and "plan" in argv
    assert "--bare" in argv
    assert "--max-turns" in argv and "8" in argv
    assert "--json-schema" not in argv  # text slot


def test_claude_metadata_slot_adds_json_schema():
    schema = '{"type":"object"}'
    argv = llm_adapters.render_argv(
        "claude", "metadata", PROMPT, INPUTS, OUTPUT, schema=schema
    )
    assert "--json-schema" in argv
    assert schema in argv


def test_claude_instruction_constant_per_slot():
    r = llm_adapters.render_argv("claude", "expand", PROMPT, INPUTS, OUTPUT)
    assert llm_adapters.SLOT_INSTRUCTIONS["expand"] in r
    r2 = llm_adapters.render_argv("claude", "metadata", PROMPT, INPUTS, OUTPUT, schema="{}")
    assert llm_adapters.SLOT_INSTRUCTIONS["metadata"] in r2


# ─── pi ──────────────────────────────────────────────────────────────────


def test_pi_text_slot_inlines_prompt_and_uses_atfile(tmp_path):
    prompt = tmp_path / "p.md"
    prompt.write_text("BE A PIRATE.")
    argv = llm_adapters.render_argv("pi", "reformat", str(prompt), INPUTS, OUTPUT)
    assert argv[0] == "pi"
    assert "-p" in argv
    assert "--system-prompt" in argv
    assert "BE A PIRATE." in argv  # inlined file contents (no --system-prompt-file)
    assert "--no-session" in argv
    assert "-nc" in argv
    assert "--tools" in argv and "read,grep,find,ls" in argv
    assert "@/work/x.raw.txt" in argv
    assert "--mode" not in argv  # text slot


def test_pi_metadata_slot_adds_mode_json(tmp_path):
    prompt = tmp_path / "p.md"
    prompt.write_text("meta prompt")
    argv = llm_adapters.render_argv("pi", "metadata", str(prompt), INPUTS, OUTPUT)
    assert "--mode" in argv and "json" in argv


# ─── opencode ────────────────────────────────────────────────────────────


def test_opencode_argv_shape():
    argv = llm_adapters.render_argv(
        "opencode", "expand", PROMPT, INPUTS, OUTPUT, workdir="/work"
    )
    assert argv[0] == "opencode"
    assert "run" in argv
    assert "--format" in argv and "json" in argv
    assert "--dangerously-skip-permissions" in argv
    assert "-f" in argv and "/work/x.raw.txt" in argv
    assert "--agent" in argv and "t2p-expand" in argv
    assert "--dir" in argv and "/work" in argv


def test_opencode_requires_workdir():
    with pytest.raises(ValueError):
        llm_adapters.render_argv("opencode", "expand", PROMPT, INPUTS, OUTPUT)


def test_opencode_multiple_inputs_repeat_f():
    argv = llm_adapters.render_argv(
        "opencode", "reformat", PROMPT, ["/a", "/b"], OUTPUT, workdir="/w"
    )
    assert argv.count("-f") == 2


# ─── custom ─────────────────────────────────────────────────────────────


def test_custom_template_substitution_and_shlex():
    tmpl = "my-runner --prompt {prompt} --in {inputs} --out {output}"
    argv = llm_adapters.render_argv(
        "custom", "reformat", "/p.md", ["/a.txt", "/b.txt"], "/o.txt", llm_command=tmpl
    )
    assert argv == ["my-runner", "--prompt", "/p.md", "--in", "/a.txt", "/b.txt", "--out", "/o.txt"]


def test_custom_requires_llm_command():
    with pytest.raises(ValueError):
        llm_adapters.render_argv("custom", "reformat", PROMPT, INPUTS, OUTPUT)


# ─── validation ──────────────────────────────────────────────────────────


def test_unknown_harness_raises():
    with pytest.raises(ValueError):
        llm_adapters.render_argv("hugo", "reformat", PROMPT, INPUTS, OUTPUT)


def test_unknown_slot_raises():
    with pytest.raises(ValueError):
        llm_adapters.render_argv("claude", "bogus", PROMPT, INPUTS, OUTPUT)


def test_empty_inputs_raises():
    with pytest.raises(ValueError):
        llm_adapters.render_argv("claude", "reformat", PROMPT, [], OUTPUT)