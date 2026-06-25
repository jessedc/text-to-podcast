#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""llm_adapters.py — pure argv rendering for the text-to-podcast llm-* slots.

The spine (podcast.py) calls `render_argv` to pre-render `next.llm.argv` for
Mode 1's driver. This module never spawns a subprocess and never writes files;
it only builds argv lists. Per-harness shapes are finalized in HARNOTES.md
(Phase 0). The wrapper (text_to_podcast.py) execs the argv, captures stdout,
and writes `next.output` itself — the single safety invariant.

Slots: reformat, expand, tag-dialogue, metadata.
Harnesses: claude (default), pi, opencode, custom.

Stdlib only.
"""

from __future__ import annotations

import shlex
from pathlib import Path

# Per-slot short instruction string (the `-p` positional for claude/pi). The
# full prompt lives in the asset file referenced by the --system-prompt[-file]
# / {file:...} mechanism, so argv stays small.
SLOT_INSTRUCTIONS: dict[str, str] = {
    "reformat": (
        "Apply the system prompt to the input text on stdin and output only "
        "the reformatted text."
    ),
    "expand": (
        "Apply the system prompt to the input text on stdin and output only "
        "the speech-friendly expanded text."
    ),
    "tag-dialogue": (
        "Apply the system prompt to the tags JSON on stdin and output only "
        "the filled tags JSON object."
    ),
    "metadata": (
        "Apply the system prompt to the input text on stdin and output only "
        "the metadata JSON object."
    ),
}

VALID_SLOTS = set(SLOT_INSTRUCTIONS)
VALID_HARNESSES = {"claude", "pi", "opencode", "custom"}


def render_argv(
    harness: str,
    slot: str,
    prompt_path: str,
    inputs: list[str],
    output_path: str | None = None,
    *,
    schema: str | None = None,
    llm_command: str | None = None,
    workdir: str | None = None,
) -> list[str]:
    """Render a ready-to-exec argv for one llm-* slot call.

    `prompt_path` is the absolute path to the prompt asset. `inputs` are the
    input file paths (claude merges them on stdin; pi/opencode attach them as
    files). `schema` is the metadata JSON Schema string (claude metadata only).
    `llm_command` is the custom template (harness=="custom" only). `workdir` is
    the slug working directory (opencode --dir). Returns a list[str]; no shell.
    """
    if harness not in VALID_HARNESSES:
        raise ValueError(f"unknown harness {harness!r}; expected one of {sorted(VALID_HARNESSES)}")
    if slot not in VALID_SLOTS:
        raise ValueError(f"unknown slot {slot!r}; expected one of {sorted(VALID_SLOTS)}")
    if not inputs:
        raise ValueError(f"render_argv({harness},{slot}): inputs must be non-empty")
    if harness == "claude":
        return _claude(slot, prompt_path, schema)
    if harness == "pi":
        return _pi(slot, prompt_path, inputs, schema is not None)
    if harness == "opencode":
        return _opencode(slot, prompt_path, inputs, workdir)
    return _custom(llm_command, slot, prompt_path, inputs, output_path)


# ─── claude ──────────────────────────────────────────────────────────────


def _claude(slot: str, prompt_path: str, schema: str | None) -> list[str]:
    """claude -p <instruction> --output-format json --system-prompt-file <prompt>
    --tools Read,Glob,Grep --permission-mode plan --bare --max-turns 8
    [--json-schema <schema> for metadata].

    Always uses --output-format json (claude exit codes are unreliable; the
    JSON envelope's subtype/is_error/result are the signal — see HARNOTES §0.1).
    Inputs are merged on stdin by the wrapper. --bare requires an API key, not
    OAuth (documented caveat).
    """
    argv = [
        "claude",
        "-p",
        SLOT_INSTRUCTIONS[slot],
        "--output-format",
        "json",
        "--system-prompt-file",
        str(prompt_path),
        "--tools",
        "Read,Glob,Grep",
        "--permission-mode",
        "plan",
        "--bare",
        "--max-turns",
        "8",
    ]
    if schema is not None:
        # metadata slot: enforce the JSON Schema and read the payload from
        # the top-level `result` field of the JSON envelope.
        argv += ["--json-schema", schema]
    return argv


# ─── pi ──────────────────────────────────────────────────────────────────


def _pi(slot: str, prompt_path: str, inputs: list[str], metadata: bool) -> list[str]:
    """pi -p <instruction> --system-prompt <inline prompt contents>
    [--mode json for metadata] --tools read,grep,find,ls --no-session -nc
    @<input> @<input> ...

    pi has no --system-prompt-file (HARNOTES §0.2.5), so the renderer reads the
    prompt asset and inlines it into --system-prompt (replace, not append). The
    wrapper parses the NDJSON event stream and takes the last assistant
    message_end content as the output.
    """
    prompt_contents = Path(prompt_path).read_text(encoding="utf-8")
    argv = [
        "pi",
        "-p",
        SLOT_INSTRUCTIONS[slot],
        "--system-prompt",
        prompt_contents,
    ]
    if metadata:
        argv += ["--mode", "json"]
    argv += ["--tools", "read,grep,find,ls", "--no-session", "-nc"]
    argv += [f"@{p}" for p in inputs]
    return argv


# ─── opencode ─────────────────────────────────────────────────────────────


def _opencode(slot: str, prompt_path: str, inputs: list[str], workdir: str | None) -> list[str]:
    """opencode run --format json --dangerously-skip-permissions
    -f <input> ... <instruction> --agent t2p-<slot> --dir <workdir>

    The agent (t2p-<slot>) and its read-only permissions are defined in the
    bundled opencode.json that the wrapper materializes into <workdir> before
    exec (Phase 5). --dangerously-skip-permissions is safe because the bundled
    config denies edit/write/bash/task. workdir is required.
    """
    if not workdir:
        raise ValueError("opencode adapter requires a workdir (--dir)")
    argv = [
        "opencode",
        "run",
        "--format",
        "json",
        "--dangerously-skip-permissions",
    ]
    for p in inputs:
        argv += ["-f", str(p)]
    argv += [
        SLOT_INSTRUCTIONS[slot],
        "--agent",
        f"t2p-{slot}",
        "--dir",
        str(workdir),
    ]
    return argv


# ─── custom ───────────────────────────────────────────────────────────────


def _custom(
    llm_command: str | None,
    slot: str,
    prompt_path: str,
    inputs: list[str],
    output_path: str | None,
) -> list[str]:
    """Parse --llm-command "<template with {prompt} {inputs} {output}>" and
    shlex.split it. The user owns safety and parsing.
    """
    if not llm_command:
        raise ValueError(
            "custom adapter requires --llm-command "
            '"<template with {prompt} {inputs} {output}>"'
        )
    rendered = llm_command.format(
        prompt=str(prompt_path),
        inputs=" ".join(inputs),
        output=str(output_path) if output_path is not None else "",
    )
    return shlex.split(rendered)


def parse_argv_string(argv: list[str]) -> str:
    """Inverse of shlex.split for display: join an argv back into a shell string."""
    return " ".join(shlex.quote(a) for a in argv)


if __name__ == "__main__":
    import json
    import sys

    ap = __import__("argparse").ArgumentParser(description="Render an llm-* argv.")
    ap.add_argument("harness", choices=sorted(VALID_HARNESSES))
    ap.add_argument("slot", choices=sorted(VALID_SLOTS))
    ap.add_argument("prompt", help="prompt asset path")
    ap.add_argument("--inputs", nargs="+", required=True)
    ap.add_argument("--output")
    ap.add_argument("--schema", help="metadata schema JSON string")
    ap.add_argument("--llm-command")
    ap.add_argument("--workdir")
    args = ap.parse_args()
    print(
        json.dumps(
            render_argv(
                args.harness,
                args.slot,
                args.prompt,
                args.inputs,
                args.output,
                schema=args.schema,
                llm_command=args.llm_command,
                workdir=args.workdir,
            ),
            indent=2,
        )
    )
    sys.exit(0)