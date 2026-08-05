"""Tests for the bundled opencode config and agent prompt references (Phase 5)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parent.parent / "assets"
OPENCODE = ASSETS / "opencode"


def test_opencode_json_exists_and_parses():
    cfg = json.loads((OPENCODE / "opencode.json").read_text(encoding="utf-8"))
    assert "agent" in cfg
    assert "permission" in cfg


def test_opencode_permissions_match_spec():
    cfg = json.loads((OPENCODE / "opencode.json").read_text(encoding="utf-8"))
    perm = cfg["permission"]
    assert perm["read"] == "allow"
    assert perm["glob"] == "allow"
    assert perm["grep"] == "allow"
    assert perm["edit"] == "deny"
    assert perm["bash"] == "deny"
    assert perm["task"] == "deny"


def test_opencode_registers_four_named_agents():
    cfg = json.loads((OPENCODE / "opencode.json").read_text(encoding="utf-8"))
    agents = cfg["agent"]
    for name in ("t2p-reformat", "t2p-expand", "t2p-metadata", "t2p-tag-dialogue"):
        assert name in agents, f"missing agent {name}"
        assert "description" in agents[name]
        assert agents[name]["prompt"].startswith("{file:")


def test_opencode_agent_file_refs_resolve_to_canonical_prompts():
    """The {file:../<prompt>.md} references must point at the canonical prompt assets."""
    cfg = json.loads((OPENCODE / "opencode.json").read_text(encoding="utf-8"))
    canonical = {
        "reformat-prompt.md": "reformat-prompt.md",
        "expand-prompt.md": "expand-prompt.md",
        "metadata-prompt.md": "metadata-prompt.md",
        "tag-dialogue-prompt.md": "tag-dialogue-prompt.md",
    }
    for name, agent in cfg["agent"].items():
        ref = agent["prompt"]
        assert ref.startswith("{file:"), f"{name} prompt is not a {{file:...}} ref: {ref!r}"
        path = ref[len("{file:"):].rstrip("}").strip()
        # reference is relative to the opencode.json location (assets/opencode/)
        target = (OPENCODE / path).resolve()
        assert target.exists(), f"{name} references missing prompt {target}"
        # drift guard: the referenced file IS the canonical asset (no duplicate drift)
        name_only = target.name
        assert name_only in canonical, f"{name} references unexpected prompt {name_only}"


def test_materialize_opencode_bundle_rewrites_and_copies(tmp_path):
    """The wrapper's materializer copies prompts and rewrites {file:...} to absolute."""
    import text_to_podcast as t2p

    t2p.materialize_opencode_bundle(str(tmp_path))
    cfg = json.loads((tmp_path / "opencode.json").read_text(encoding="utf-8"))
    prompts_dir = (tmp_path / ".opencode" / "prompts").resolve()
    for name, agent in cfg["agent"].items():
        ref = agent["prompt"]
        assert ref.startswith("{file:")
        p = Path(ref[len("{file:"):].rstrip("}").strip())
        assert p.is_absolute(), f"{name} prompt ref was not rewritten to absolute: {ref}"
        assert p.exists(), f"{name} rewritten prompt missing: {p}"
        # the copied prompt body equals the canonical asset body (drift guard)
        canonical = (ASSETS / Path(p).name).read_text(encoding="utf-8")
        assert p.read_text(encoding="utf-8") == canonical