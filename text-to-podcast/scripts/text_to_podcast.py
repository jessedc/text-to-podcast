#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""text_to_podcast.py — Mode 1 driver loop for the text-to-podcast pipeline.

This is the CLI entrypoint for end-to-end runs. It wraps the deterministic spine
(`podcast.py`) and fills the `llm-*` slots by exec'ing a harness CLI
(claude/pi/opencode/custom), capturing stdout, and writing `next.output` itself
(the single safety invariant: the harness never writes files; it is configured
read-only). The spine never calls an LLM — it only emits `llm-*` envelopes with a
pre-rendered `next.llm.argv`; this wrapper execs that argv.

Driver loop (§4.2):
  - cli  → if next.command is a podcast.py subcommand, run it via `podcast.py`
           and parse the JSON envelope it prints; if it is a leaf script
           (tts.py / tts_multivoice.py), exec it directly and then run next.then
           as the next cli step.
  - llm-* → run_adapter(envelope): exec next.llm.argv with stdin = concatenation
           of next.inputs; capture stdout; write next.output; then run next.then
           as a cli step. The spine's verifier subcommands decide retry vs human;
           the wrapper only execs what the spine emits.
  - human → prompt on stdin (failure fallback only).
  - done  → stop.

Flags (§4.1): --llm, --llm-command, --dialogue, --voice-map, --voice, --speed,
--keep, --workdir, --dry-run, --resume.

Stdlib only. Runnable under plain `python3` or `uv run --script`.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import llm_adapters
import podcast

SCRIPTS_DIR = Path(__file__).resolve().parent
ASSETS_DIR = SCRIPTS_DIR.parent / "assets"
OPENCODE_BUNDLE = ASSETS_DIR / "opencode"


# ─── helpers ────────────────────────────────────────────────────────────


def _run_podcast(args: list[str], workdir: str) -> dict:
    """Invoke `podcast.py <args...> --dir <workdir>` and parse its JSON envelope."""
    argv = ["uv", "run", "--script", str(SCRIPTS_DIR / "podcast.py"), *args, "--dir", workdir]
    r = subprocess.run(argv, capture_output=True, text=True)
    if r.returncode != 0 and not _looks_like_envelope(r.stdout):
        raise RuntimeError(
            f"podcast.py {' '.join(args)} exited {r.returncode}:\n{r.stderr.strip()}"
        )
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"podcast.py {' '.join(args)} did not print JSON:\n{r.stdout[:500]}\n--stderr--\n{r.stderr[:500]}"
        ) from e


def _looks_like_envelope(s: str) -> bool:
    s = s.strip()
    return s.startswith("{") and s.endswith("}")


def _is_podcast_cmd(command: str) -> bool:
    """True if `command` begins with the podcast.py invocation."""
    return command.lstrip().startswith(("podcast.py", "uv run --script")) and "podcast.py" in command


_LEAF_TTScript_MARKER = ("tts.py", "tts_multivoice.py")


def _is_leaf_tts_cmd(command: str) -> bool:
    return any(m in command for m in _LEAF_TTScript_MARKER)


def _cmd_tokens(command: str) -> list[str]:
    """Tokenize a `next.command` string, expanding the `scripts/...` relative form
    and the `podcast.py` shorthand to real runnable argv. Drops bracketed
    placeholder tokens like `[--voice female]` (a human hint, not real args)."""
    tokens = [t for t in shlex.split(command) if not (t.startswith("[") or t.endswith("]"))]
    if not tokens:
        return tokens
    # `podcast.py <sub> ...` → uv run --script <abs podcast.py> <sub> ...
    if tokens[0] == "podcast.py":
        return ["uv", "run", "--script", str(SCRIPTS_DIR / "podcast.py"), *tokens[1:]]
    # `uv run --script scripts/tts.py ...` → resolve scripts/ against the SKILL ROOT
    # (the command's "scripts/" is relative to the skill dir, not this scripts/ dir).
    if tokens[:3] == ["uv", "run", "--script"]:
        script_path = tokens[3]
        if script_path.startswith("scripts/"):
            tokens[3] = str(SCRIPTS_DIR.parent / script_path)
        return tokens
    return tokens


# ─── adapter execution ──────────────────────────────────────────────────


def _resolve_under(path: str | None, workdir: str) -> str | None:
    """Resolve a relative path against the workdir (leaf scripts inherit the
    caller CWD, not --dir; envelopes may carry relative names)."""
    if path is None:
        return None
    p = Path(path)
    if not p.is_absolute():
        p = Path(workdir) / p
    return str(p)


def _resolve_prompt(rel: str | None) -> str:
    """Resolve a spine prompt ref like 'assets/reformat-prompt.md' to an
    absolute path under the skill root (the scripts/ parent)."""
    if not rel:
        return ""
    p = Path(rel)
    if not p.is_absolute():
        p = SCRIPTS_DIR.parent / p
    return str(p)


def _inject_model(argv: list[str], harness: str, model: str) -> list[str]:
    """Splice --model <model> into a harness argv without a shell. Placement:
    pi/claude → right after the binary; opencode → right after `run`."""
    if harness == "opencode":
        # argv == ["opencode", "run", ...]
        return argv[:2] + ["--model", model] + argv[2:]
    # pi / claude / custom: insert right after the binary token
    return [argv[0], "--model", model, *argv[1:]]


def _exec_adapter(
    argv: list[str] | None,
    harness: str,
    slot: str,
    inputs: list[str],
    output: str | None,
    workdir: str,
    *,
    dry_run: bool = False,
    model: str | None = None,
) -> dict:
    """Exec a pre-rendered harness argv (no shell) with stdin = concatenated inputs.

    Shared core for single-shot and per-chunk adapter calls. Writes `output`
    from captured stdout (the safety invariant: the harness never writes files).
    Returns {ok, stdout, stderr, subtype, [, wrote, returncode]}.
    """
    if argv is None:
        return {"ok": False, "stdout": "", "stderr": "no argv", "subtype": "missing-argv"}
    if model:
        argv = _inject_model(argv, harness, model)

    # opencode materializes its bundled config into the workdir before exec.
    if harness == "opencode":
        materialize_opencode_bundle(workdir)
        # opencode misinterprets a free-text message positional (our per-slot
        # instruction ends in '.') as a file path ("File not found"). Pass the
        # instruction via stdin instead; inputs are already attached via -f.
        instr = llm_adapters.SLOT_INSTRUCTIONS.get(slot, "")
        argv = [a for a in argv if a != instr]
        stdin_text = instr
    else:
        stdin_text = "\n---\n".join(Path(i).read_text(encoding="utf-8") for i in inputs)

    if dry_run:
        return {"ok": True, "stdout": "", "stderr": "", "subtype": "dry-run",
                "argv": argv, "stdin_preview": stdin_text[:200]}

    try:
        r = subprocess.run(argv, input=stdin_text, capture_output=True, text=True)
    except FileNotFoundError as e:
        return {"ok": False, "stdout": "", "stderr": str(e), "subtype": "harness-missing"}

    ok, stdout, subtype = _interpret(harness, slot, r)
    result = {"ok": ok, "stdout": stdout, "stderr": r.stderr, "subtype": subtype,
              "returncode": r.returncode}

    if ok and output:
        Path(output).write_text(stdout, encoding="utf-8")
        result["wrote"] = output
    return result


def run_adapter(envelope: dict, workdir: str, *, dry_run: bool = False, model: str | None = None) -> dict:
    """Single-shot: exec next.llm.argv with stdin = concatenated next.inputs.

    Writes next.output from captured stdout (never lets the harness write files).
    Returns {ok, stdout, stderr, subtype}. Per-harness post-processing per
    HARNOTES: claude parses the JSON envelope (subtype/is_error/result); pi
    parses the NDJSON stream for the last assistant message_end; opencode parses
    the JSON event stream; custom takes stdout as-is.

    If `model` is set, --model <model> is spliced into the harness argv
    (pi/opencode/claude) so Mode 1 can select the model without a spine change.
    """
    nxt = envelope.get("next", {})
    llm = nxt.get("llm", {}) or {}
    argv = llm.get("argv")
    harness = llm.get("harness", "claude")
    inputs = [_resolve_under(i, workdir) for i in nxt.get("inputs", [])]
    output = _resolve_under(nxt.get("output"), workdir) if nxt.get("output") else None
    slot = _slot_from_action(nxt.get("action", ""))

    if argv is None:
        return {
            "ok": False,
            "stdout": "",
            "stderr": llm.get("error", "no next.llm.argv available"),
            "subtype": "missing-argv",
        }
    return _exec_adapter(argv, harness, slot, inputs, output, workdir,
                         dry_run=dry_run, model=model)


def run_adapter_chunked(
    envelope: dict,
    workdir: str,
    *,
    dry_run: bool = False,
    model: str | None = None,
    llm_command: str | None = None,
) -> dict:
    """Per-chunk adapter loop for chunked llm-* slots (reformat / expand).

    The spine renders `next.llm.argv` for the first chunk only (with
    `chunked: true`); the wrapper re-renders argv per chunk via
    llm_adapters.render_argv, execs each, and writes each chunk's output. The
    spine's `then` (merge-chunks / merge-expand) concatenates the results.
    """
    nxt = envelope.get("next", {})
    llm = nxt.get("llm", {}) or {}
    harness = llm.get("harness", "claude")
    slot = _slot_from_action(nxt.get("action", ""))
    inputs = [_resolve_under(i, workdir) for i in nxt.get("inputs", [])]
    outputs = [_resolve_under(o, workdir) for o in nxt.get("outputs", [])]
    prompt_abs = _resolve_prompt(nxt.get("prompt"))

    if not inputs or len(inputs) != len(outputs):
        return {"ok": False, "stdout": "", "stderr": "chunked inputs/outputs mismatch",
                "subtype": "bad-chunked-envelope"}

    wrote_all: list[str] = []
    for chunk_in, chunk_out in zip(inputs, outputs):
        try:
            argv = llm_adapters.render_argv(
                harness, slot, prompt_abs, [chunk_in], chunk_out,
                llm_command=llm_command, workdir=workdir,
            )
        except Exception as e:  # render error should not crash the driver
            return {"ok": False, "stdout": "", "stderr": f"render_argv failed: {e}",
                    "subtype": "render-error"}
        res = _exec_adapter(argv, harness, slot, [chunk_in], chunk_out, workdir,
                            dry_run=dry_run, model=model)
        if not res["ok"]:
            # Surface the first failing chunk; the spine's verifier/merge step
            # downstream reports partial state if needed.
            res["chunk"] = chunk_in
            return res
        if res.get("wrote"):
            wrote_all.append(res["wrote"])
    return {"ok": True, "stdout": "", "stderr": "", "subtype": "chunked",
            "chunks": len(inputs), "wrote": wrote_all[-1] if wrote_all else None,
            "wrote_all": wrote_all}


def _slot_from_action(action: str) -> str:
    # action is like "llm-reformat" → "reformat"
    if action.startswith("llm-"):
        return action[4:]
    return action


def _interpret(harness: str, slot: str, r: subprocess.CompletedProcess) -> tuple[bool, str, str]:
    """Return (ok, output_text, subtype) per harness, stripping narration."""
    if harness == "claude":
        return _interpret_claude(slot, r)
    if harness == "pi":
        return _interpret_pi(slot, r)
    if harness == "opencode":
        return _interpret_opencode(r)
    # custom: exit 0 and stdout as-is
    return (r.returncode == 0, r.stdout, "custom")


def _interpret_claude(slot: str, r: subprocess.CompletedProcess) -> tuple[bool, str, str]:
    try:
        env = json.loads(r.stdout)
    except json.JSONDecodeError:
        return (False, r.stdout, "unparseable")
    subtype = env.get("subtype", "")
    is_error = env.get("is_error", False)
    ok = (subtype == "success") and (not is_error)
    text = env.get("result", "")
    if not ok:
        return (False, str(text) or str(env), subtype or "error")
    return (True, str(text), subtype)


def _interpret_pi(slot: str, r: subprocess.CompletedProcess) -> tuple[bool, str, str]:
    """pi: text slots print plain stdout (default --mode text); only --mode json
    (metadata) emits an NDJSON event stream. Branch on the slot."""
    if slot != "metadata":
        # text mode: stdout is the result text directly.
        ok = r.returncode == 0 and bool(r.stdout.strip())
        return (ok, r.stdout, "text" if ok else "empty-or-error")
    # --mode json: NDJSON event stream; take the last assistant message_end text.
    last_assistant = ""
    saw_agent_end = False
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "agent_end":
            saw_agent_end = True
            msgs = ev.get("messages", [])
            for m in msgs:
                if m.get("role") == "assistant":
                    content = m.get("content", [])
                    if isinstance(content, list):
                        last_assistant = "".join(
                            c.get("text", "") for c in content if c.get("type") == "text"
                        )
        elif ev.get("type") == "message_end":
            msg = ev.get("message", {})
            if msg.get("role") == "assistant":
                content = msg.get("content", [])
                if isinstance(content, list):
                    last_assistant = "".join(
                        c.get("text", "") for c in content if c.get("type") == "text"
                    )
    ok = saw_agent_end and bool(last_assistant)
    return (ok, last_assistant, "agent_end" if saw_agent_end else "no-agent_end")


def _interpret_opencode(r: subprocess.CompletedProcess) -> tuple[bool, str, str]:
    # opencode --format json emits NDJSON events. The assistant text lives in
    # {"type":"text","part":{"type":"text","text":"<output>"}} events (one per
    # step; the last is the final answer). Also tolerate older message/content
    # shapes. Keep robust across versions.
    last_text = ""
    saw_step = False
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = ev.get("type")
        if etype == "text":
            part = ev.get("part") or {}
            txt = part.get("text") if isinstance(part, dict) else None
            if isinstance(txt, str) and txt:
                last_text = txt
            continue
        if etype in ("step_start", "step_finish"):
            saw_step = True
            continue
        # fallback: message/content shape
        msg = ev.get("message") or ev
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            content = msg.get("content", [])
            if isinstance(content, list):
                txt = "".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
                if txt:
                    last_text = txt
    ok = bool(last_text) and r.returncode == 0
    return (ok, last_text, "opencode-text" if last_text else "opencode-empty")


# ─── opencode bundle materialization (Phase 5) ───────────────────────────


def materialize_opencode_bundle(workdir: str) -> None:
    """Copy the bundled opencode.json + prompt assets into <workdir>/.opencode/
    and write <workdir>/opencode.json with {file:...} paths rewritten to absolute
    copies. Idempotent. The bundled config denies edit/write/bash/task so
    --dangerously-skip-permissions is safe.
    """
    if not OPENCODE_BUNDLE.exists():
        return
    target_dir = Path(workdir) / ".opencode"
    prompts_dir = target_dir / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)

    config_src = OPENCODE_BUNDLE / "opencode.json"
    if not config_src.exists():
        return
    try:
        config = json.loads(config_src.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return

    # Copy the three prompt assets and rewrite agent prompt {file:...} refs.
    prompt_assets = {
        "reformat": ASSETS_DIR / "reformat-prompt.md",
        "expand": ASSETS_DIR / "expand-prompt.md",
        "metadata": ASSETS_DIR / "metadata-prompt.md",
        "tag-dialogue": ASSETS_DIR / "tag-dialogue-prompt.md",
    }
    for name, src in prompt_assets.items():
        if src.exists():
            dst = prompts_dir / src.name
            dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    agents = config.get("agent", {})
    for aname, aconf in agents.items():
        if isinstance(aconf, dict) and isinstance(aconf.get("prompt"), str):
            aconf["prompt"] = _rewrite_file_ref(aconf["prompt"], prompts_dir, prompt_assets)
    (Path(workdir) / "opencode.json").write_text(
        json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def _rewrite_file_ref(prompt_value: str, prompts_dir: Path, prompt_assets: dict) -> str:
    """Turn `{file:../reformat-prompt.md}`-style refs into absolute {file:...} paths
    pointing at the materialized copies in <workdir>/.opencode/prompts/."""
    if not prompt_value.startswith("{file:"):
        return prompt_value  # inline prompt, leave as-is
    ref = prompt_value[len("{file:"):].rstrip("}").strip()
    name = Path(ref).name
    for src in prompt_assets.values():
        if src.name == name:
            return f"{{file:{(prompts_dir / name).resolve()}}}"
    return prompt_value


# ─── voice / speed rewriting of the tts argv ─────────────────────────────


def cleanup_opencode_bundle(workdir: str) -> None:
    """Remove the materialized opencode.json + .opencode/ from the workdir (done)."""
    import shutil as _sh
    oc = Path(workdir) / "opencode.json"
    if oc.exists():
        try: oc.unlink()
        except OSError: pass
    dot = Path(workdir) / ".opencode"
    if dot.exists():
        try: _sh.rmtree(dot)
        except OSError: pass


def rewrite_tts_argv(command: str, voice: str | None, speed: float | None) -> str:
    """Append --voice / --speed to a tts.py or tts_multivoice.py command string.

    Minimal coupling: we only append flags, never rewrite existing ones.
    """
    if voice is None and speed is None:
        return command
    extras = []
    if voice is not None:
        extras += ["--voice", voice]
    if speed is not None:
        extras += ["--speed", str(speed)]
    return command.rstrip() + " " + " ".join(extras)


# ─── resume ─────────────────────────────────────────────────────────────


def read_last_envelope(slug: str, workdir: str) -> dict | None:
    """Replay <slug>.log.jsonl to the last envelope line."""
    log = Path(workdir) / f"{slug}.log.jsonl"
    if not log.exists():
        return None
    last = None
    for line in log.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            last = json.loads(line).get("envelope")
        except json.JSONDecodeError:
            continue
    return last


# ─── driver loop ─────────────────────────────────────────────────────────


def drive(
    input_arg: str | None,
    *,
    workdir: str,
    harness: str,
    llm_command: str | None,
    dialogue: bool,
    voice_map: dict[str, str] | None,
    voice: str | None,
    speed: float | None,
    keep: bool,
    dry_run: bool,
    resume_slug: str | None,
    model: str | None = None,
    output: str | None = None,
    out=sys.stdout,
) -> int:
    """Run the full pipeline. Returns 0 on done, 1 on a hard failure."""
    # 1. Obtain the first envelope.
    if resume_slug:
        env = read_last_envelope(resume_slug, workdir)
        if env is None:
            print(f"no log found for --resume {resume_slug!r} in {workdir}", file=sys.stderr)
            return 1
        slug = env.get("slug", resume_slug)
        print(f"[resume] re-entering at stage={env.get('stage')} action={env.get('next',{}).get('action')}", file=out)
        printed_current = False
    else:
        plan_args = ["plan", input_arg]
        if dialogue:
            plan_args += ["--dialogue"]
        if voice_map:
            plan_args += ["--voice-map", ",".join(f"{k}={v}" for k, v in voice_map.items())]
        plan_args += ["--llm", harness]
        if llm_command:
            plan_args += ["--llm-command", llm_command]
        env = _run_podcast(plan_args, workdir)
        slug = env.get("slug")
        if not env.get("next"):
            _print_envelope(env, out, dry_run=dry_run, prefix="[plan] ")
            _print_prereq_notices(env, out)
            return 0 if env.get("ok", True) else 1
        log_path = Path(workdir) / (slug + ".log.jsonl")
        print(f"[plan] {slug}  input={env.get('input_type')}  stages={len(env.get('stages', []))}  → {log_path}", file=out)
        _print_prereq_notices(env, out)
        # plan's next is the first cli command; step into the loop with a cli action.
        env = {"slug": slug, "stage": "plan", "next": env["next"]}
        printed_current = True  # plan header above already covers the synth env

    # 2. Loop on next.action.
    steps = 0
    MAX_STEPS = 200
    while True:
        steps += 1
        if steps > MAX_STEPS:
            print(f"[abort] exceeded {MAX_STEPS} steps — possible loop", file=sys.stderr)
            return 1
        nxt = env.get("next", {}) or {}
        action = nxt.get("action")
        # Print one concise line per envelope here; the full envelope is already
        # persisted to <slug>.log.jsonl by the spine. Skip the tts-leaf routing
        # env (its command is printed by the tts branch after voice/speed rewrite).
        if not printed_current and not (action == "cli" and _is_leaf_tts_cmd(nxt.get("command", ""))):
            _print_envelope(env, out, dry_run=dry_run)
        printed_current = False
        if action == "done":
            if harness == "opencode" and not keep:
                cleanup_opencode_bundle(workdir)
            return 0
        if action == "human":
            if dry_run:
                return 0
            hint = nxt.get("hint") or nxt.get("note") or "human intervention required"
            print(f"\nHUMAN ACTION REQUIRED:\n{hint}\n", file=out)
            try:
                resp = input("Press Enter to continue, or 'q' to quit: ").strip()
            except EOFError:
                return 1
            if resp.lower() == "q":
                return 1
            # After a human action, re-run the same `then`/command if present.
            then = nxt.get("then") or nxt.get("command")
            if not then:
                return 0
            env = _step_cli(then, slug, workdir, harness, llm_command, out, dry_run=dry_run, keep=keep, output=output)
            if env is None:
                return 1
            continue
        if action == "cli":
            command = nxt.get("command", "")
            then = nxt.get("then")
            if _is_leaf_tts_cmd(command):
                command = rewrite_tts_argv(command, voice, speed)
                _print_cli(command, out, dry_run=dry_run, prefix="[tts] ")
                if dry_run:
                    # skip the tts exec; run next.then to keep advancing deterministic stages
                    env = _step_cli(then, slug, workdir, harness, llm_command, out, dry_run=True, keep=keep, output=output) if then else None
                else:
                    rc = _exec_leaf(command)
                    if rc != 0:
                        print(f"[tts] leaf command exited {rc}", file=sys.stderr)
                        return 1
                    env = _step_cli(then, slug, workdir, harness, llm_command, out, dry_run=dry_run, keep=keep, output=output) if then else None
                if env is None:
                    # nothing to run after tts; pipeline should have routed to metadata
                    return 0
                continue
            if _is_podcast_cmd(command):
                env = _step_cli(command, slug, workdir, harness, llm_command, out, dry_run=dry_run, keep=keep, output=output)
                if env is None:
                    return 1
                continue
            # unknown cli command (e.g. a comment line) — print and stop
            _print_cli(command, out, dry_run=dry_run, prefix="[cli] ")
            return 0
        if action and action.startswith("llm-"):
            llm = nxt.get("llm", {}) or {}
            # Chunked pre-step: the spine emitted a deterministic chunk command
            # (e.g. podcast.py chunk) instead of a pre-rendered argv — the raw
            # text exceeds the chunk threshold. Run it; it re-emits the per-chunk
            # llm-* envelope with a real llm.argv (chunked: true). This is a
            # deterministic cli stage, so it runs in dry-run too.
            if not llm.get("argv") and _is_podcast_cmd(nxt.get("command", "")):
                env = _step_cli(nxt["command"], slug, workdir, harness, llm_command, out,
                                dry_run=dry_run, keep=keep, output=output)
                if env is None:
                    return 1
                continue
            if dry_run:
                # In dry-run the llm-* slot is not exec'd, so its output is never
                # produced and downstream cli stages (verify/verify-expand) that
                # depend on it cannot run. Per §8.5, print the rendered argv and stop
                # (deterministic stages before this point — fetch/ingest/chunk — ran).
                _print_argv(llm.get("argv"), out)
                print(f"  (dry-run; full envelope in {Path(workdir) / (slug + '.log.jsonl')})", file=out)
                return 0
            # Chunked multi-input slot (reformat/expand over N chunks): re-render
            # argv per chunk, exec each, then the spine's `then` merges the outputs.
            if llm.get("chunked") and len(nxt.get("inputs", [])) > 1:
                res = run_adapter_chunked(env, workdir, dry_run=False, model=model,
                                         llm_command=llm_command)
            else:
                res = run_adapter(env, workdir, dry_run=False, model=model)
            _print_adapter_result(res, out)
            if not res["ok"]:
                # The spine's verifier decides retry vs human; but if the adapter
                # itself failed (missing argv / harness error), surface and stop.
                detail = (res.get("stderr") or res.get("stdout") or "").strip()
                print(f"[adapter] failed: {res.get('subtype')}: {detail[:300]}", file=sys.stderr)
                return 1
            then = nxt.get("then")
            if not then:
                return 0
            env = _step_cli(then, slug, workdir, harness, llm_command, out, dry_run=False, keep=keep, output=output)
            if env is None:
                return 1
            continue
        # unknown action
        print(f"[unknown action] {action!r}", file=sys.stderr)
        return 1


def _step_cli(
    command: str | None,
    slug: str,
    workdir: str,
    harness: str,
    llm_command: str | None,
    out,
    *,
    dry_run: bool,
    keep: bool = False,
    output: str | None = None,
) -> dict | None:
    """Run a podcast.py cli step and return its envelope."""
    if not command:
        return None
    if dry_run and not _is_podcast_cmd(command):
        _print_cli(command, out, dry_run=True, prefix="[cli] ")
        return None
    tokens = _cmd_tokens(command) + ["--dir", workdir, "--llm", harness]
    if llm_command:
        tokens += ["--llm-command", llm_command]
    if " assemble " in f" {command} ":
        if keep:
            tokens += ["--keep"]
        if output:
            tokens += ["--output", os.path.abspath(os.path.expanduser(output))]
    r = subprocess.run(tokens, capture_output=True, text=True)
    if not _looks_like_envelope(r.stdout):
        print(f"[cli] non-JSON output from {command}:\n{r.stdout[:300]}\n--stderr--\n{r.stderr[:300]}", file=sys.stderr)
        return None
    return json.loads(r.stdout)


def _exec_leaf(command: str) -> int:
    tokens = _cmd_tokens(command)
    r = subprocess.run(tokens)
    return r.returncode


# ─── printing ───────────────────────────────────────────────────────────


def _print_prereq_notices(env: dict, out) -> None:
    """Surface the plan's prerequisites + notices so the user acts on them.

    The spine already gates on *missing required* tools (emits a `human` next
    with a brew hint), but optional tools, env-var recommendations (e.g.
    HF_TOKEN), and non-blocking notices would otherwise be buried in the JSON
    log. Print them as `[check]` lines right under the plan header.
    """
    prereqs = env.get("prerequisites") or {}
    for m in prereqs.get("missing_optional", []):
        print(f"[check] optional: {m.get('tool', '?')} — {m.get('why', '')}", file=out)
    for r in prereqs.get("recommendations", []):
        print(f"[check] set {r.get('env', '?')}: {r.get('why', '')}", file=out)
        if r.get("hint"):
            print(f"        {r['hint']}", file=out)
    for n in env.get("notices", []) or []:
        print(f"[check] {n}", file=out)


def _short(path) -> str:
    """Basename of a path (full paths live in the persisted log)."""
    return os.path.basename(str(path)) if path else ""


def _print_envelope(env: dict, out, *, dry_run: bool = False, prefix: str = "") -> None:
    """One-line progress summary. The full envelope is already appended to
    <slug>.log.jsonl by the spine, so stdout stays terse."""
    nxt = env.get("next", {}) or {}
    action = nxt.get("action", "")
    tag = prefix.strip() or f"[{env.get('stage') or action or '?'}]"
    bits: list[str] = []

    produced = env.get("produced")
    if produced:
        bits.append("+ " + ", ".join(_short(p) for p in produced))
    if env.get("word_count") is not None:
        bits.append(f"{env['word_count']} words")
    if env.get("needs_chunking"):
        bits.append("chunked")

    if action.startswith("llm-"):
        ins = ", ".join(_short(i) for i in nxt.get("inputs", []))
        outp = _short(nxt.get("output"))
        harness = (nxt.get("llm") or {}).get("harness", "")
        bits.append(f"{ins} → {outp}" + (f" ({harness})" if harness else ""))
    elif action == "cli":
        bits.append(nxt.get("command", ""))
    elif action == "human":
        bits.append(nxt.get("hint") or nxt.get("note") or "intervention required")
    elif action == "done":
        if produced:
            bits = ["+ " + ", ".join(_short(p) for p in produced)]
        elif nxt.get("output"):
            bits.append("→ " + _short(nxt.get("output")))

    line = f"{tag} {' '.join(bits)}".rstrip()
    if dry_run:
        line += "  (dry-run)"
    print(line, file=out)


def _print_cli(command: str, out, *, dry_run: bool, prefix: str = "") -> None:
    flag = "(dry-run, not exec'd) " if dry_run else ""
    print(f"{prefix}{flag}{command}", file=out)


def _print_argv(argv: list[str] | None, out) -> None:
    """Terse harness summary; the full argv (with system prompt) is in the log."""
    if argv is None:
        print("  llm.argv: <none>", file=out)
        return
    binary = argv[0] if argv else "?"
    model = None
    for i, a in enumerate(argv):
        if a == "--model" and i + 1 < len(argv):
            model = argv[i + 1]
    desc = binary
    if model:
        desc += f" --model {model}"
    # show the @input file refs (pi) or trailing inputs without dumping prompts
    tail = [a for a in argv if str(a).startswith("@")]
    if tail:
        desc += "  inputs: " + " ".join(tail)
    print(f"  llm.argv: {desc}", file=out)


def _print_adapter_result(res: dict, out) -> None:
    if res.get("ok"):
        wrote = res.get("wrote")
        chunks = res.get("chunks")
        extra = f" ({chunks} chunks)" if chunks else ""
        print(f"[adapter] ok{extra}" + (f" → wrote {_short(wrote)}" if wrote else ""), file=out)
    else:
        chunk = res.get("chunk")
        where = f" (chunk {_short(chunk)})" if chunk else ""
        # harnesses like claude report is_error in the stdout envelope (stderr is
        # empty), so surface stdout too — otherwise the real reason is hidden.
        detail = (res.get("stderr") or res.get("stdout") or "").strip()
        print(f"[adapter] failed{where}: {res.get('subtype')}: {detail[:160]}", file=out)


# ─── CLI ─────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="text-to-podcast",
        description=(
            "Mode 1 driver for the text-to-podcast pipeline. Runs the deterministic "
            "spine (podcast.py) and fills the llm-* slots by exec'ing a harness CLI "
            "(claude/pi/opencode/custom), capturing stdout, and writing next.output. "
            "The spine never calls an LLM; it pre-renders next.llm.argv which this "
            "wrapper execs."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("input", nargs="?", help="A URL, .pdf, or text path (omit with --resume).")
    ap.add_argument("--llm", default="claude", choices=sorted(llm_adapters.VALID_HARNESSES),
                    help="LLM harness for llm-* slots (default: claude).")
    ap.add_argument("--llm-command", default=None,
                    help='Custom adapter template with {prompt} {inputs} {output} (--llm custom).')
    ap.add_argument("--dialogue", action="store_true",
                    help="Declare a multi-voice input (routes through tag-dialogue / tts_multivoice).")
    ap.add_argument("--voice-map", default=None,
                    help='Voice map, e.g. "HOST=female,GUEST=male".')
    ap.add_argument("--voice", default=None,
                    help="Voice alias or Kokoro id, appended to the tts.py / tts_multivoice.py argv.")
    ap.add_argument("--speed", type=float, default=None, help="TTS speed (appended to the tts argv).")
    ap.add_argument("--model", default=None,
                    help="Model id (provider/model) for the pi/opencode/claude harness (spliced into the harness argv).")
    ap.add_argument("--keep", action="store_true", help="Keep intermediates (passes through to assemble).")
    ap.add_argument("-o", "--output", default=None,
                    help="Final .m4a path (default: <workdir>/<slug>.m4a). Passed through to assemble.")
    ap.add_argument("--workdir", default=".", help="Working directory for intermediate files.")
    ap.add_argument("--dry-run", action="store_true",
                    help="Print envelopes + next.llm.argv without exec'ing llm-* or tts; deterministic cli stages still run.")
    ap.add_argument("--resume", default=None, help="Re-enter the loop from the last envelope of this slug.")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.resume is None and not args.input:
        ap.error("input is required (unless --resume <slug> is given)")

    # Expand ~ and make absolute so the path survives re-tokenization in the
    # spine's command strings (subprocess does not expand ~; a quoted "~/..."
    # arg arrives literally). Leave URLs untouched — podcast.py classifies them
    # itself via the ^https?:// scheme, and abspath() would mangle a URL into a
    # bogus filesystem path like "/cwd/https:/host/path".
    if args.input and not podcast._URL_SCHEME.match(args.input):
        args.input = os.path.abspath(os.path.expanduser(args.input))

    voice_map = None
    if args.voice_map:
        try:
            voice_map = podcast.parse_voice_map(args.voice_map)
        except ValueError as e:
            ap.error(str(e))

    keep = args.keep
    # --keep on the wrapper passes through to assemble; the spine reads --keep there.

    return drive(
        args.input,
        workdir=args.workdir,
        harness=args.llm,
        llm_command=args.llm_command,
        dialogue=args.dialogue,
        voice_map=voice_map,
        voice=args.voice,
        speed=args.speed,
        keep=keep,
        dry_run=args.dry_run,
        resume_slug=args.resume,
        model=args.model,
        output=args.output,
    )


if __name__ == "__main__":
    raise SystemExit(main())