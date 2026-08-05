"""Tests for text_to_podcast.py — the Mode 1 driver loop.

A fake `subprocess.run` routes every wrapper subprocess call (podcast.py spine
steps, harness exec, tts leaf) to scripted envelopes/outputs so no real harness
or leaf script ever runs.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import podcast
import text_to_podcast as t2p
import llm_adapters
import pytest


CLEAN_TEXT = "The quick brown fox jumps over the lazy dog."
EXPAND_TEXT = "The quick brown fox jumps over the lazy dog."  # no expansions needed
META_JSON = json.dumps({"title": "T", "artist": "A", "description": "d", "date": "2024-01-01"})


def _claude_argv(slot: str) -> list[str]:
    return ["claude", "-p", llm_adapters.SLOT_INSTRUCTIONS[slot], "--output-format", "json"]


def _workdir_from_argv(argv):
    if "--dir" in argv:
        return argv[argv.index("--dir") + 1]
    return "."


def _subcommand(argv):
    for i, a in enumerate(argv):
        if a.endswith("podcast.py") and i + 1 < len(argv):
            return argv[i + 1]
    return None


class FakeRun:
    """Routes wrapper subprocess calls to scripted envelopes/outputs."""

    def __init__(self, workdir: Path):
        self.workdir = workdir
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        # spine (podcast.py) calls
        sub = _subcommand(argv)
        if sub:
            return self._spine(sub, argv)
        # harness calls
        if argv and argv[0] == "claude":
            return self._claude(argv)
        if argv and argv[0] == "pi":
            return self._pi(argv)
        # tts leaf
        if argv and any(m in " ".join(argv) for m in ("tts.py", "tts_multivoice.py")):
            wav = self._wav_path(argv)
            wav.write_bytes(b"WAV")
            return subprocess.CompletedProcess(argv, 0)
        return subprocess.CompletedProcess(argv, 0, stdout="")

    # ── spine envelopes ──
    def _spine(self, sub, argv):
        wd = self.workdir
        if sub == "plan":
            return self._env({"slug": "sm", "input_type": "url",
                              "next": {"action": "cli", "command": "podcast.py fetch https://x"}})
        if sub == "fetch":
            (wd / "sm.raw.txt").write_text(CLEAN_TEXT)
            return self._env({"slug": "sm", "stage": "raw", "produced": [str(wd / "sm.raw.txt")],
                              "next": {"action": "llm-reformat", "prompt": "assets/reformat-prompt.md",
                                        "inputs": [str(wd / "sm.raw.txt")], "output": str(wd / "sm.clean.txt"),
                                        "llm": {"harness": "claude", "argv": _claude_argv("reformat")},
                                        "then": f"podcast.py verify sm.raw.txt sm.clean.txt"}})
        if sub == "verify":
            return self._env({"slug": "sm", "stage": "verified", "ok": True,
                              "next": {"action": "cli", "command": "podcast.py expand sm"}})
        if sub == "expand":
            return self._env({"slug": "sm", "stage": "tts", "chunked": False,
                              "next": {"action": "llm-expand", "prompt": "assets/expand-prompt.md",
                                        "inputs": [str(wd / "sm.clean.txt")], "output": str(wd / "sm.tts.txt"),
                                        "llm": {"harness": "claude", "argv": _claude_argv("expand")},
                                        "then": "podcast.py verify-expand sm"}})
        if sub == "verify-expand":
            return self._env({"slug": "sm", "stage": "tts", "ok": True,
                              "next": {"action": "cli", "command": "podcast.py pick-tts-source sm"}})
        if sub == "pick-tts-source":
            src = wd / "sm.tts.txt"
            return self._env({"slug": "sm", "source": str(src), "wav": str(wd / "sm.wav"),
                              "next": {"action": "cli",
                                        "command": f"uv run --script scripts/tts.py {src} {wd / 'sm.wav'}",
                                        "then": "podcast.py metadata sm"}})
        if sub == "metadata":
            return self._env({"slug": "sm", "stage": "metadata",
                              "next": {"action": "llm-metadata", "prompt": "assets/metadata-prompt.md",
                                        "inputs": [str(wd / "sm.clean.txt")], "output": str(wd / "sm.meta.json"),
                                        "llm": {"harness": "claude", "argv": _claude_argv("metadata")},
                                        "then": "podcast.py assemble sm"}})
        if sub == "assemble":
            return self._env({"slug": "sm", "stage": "done", "produced": [str(wd / "sm.m4a")],
                              "next": {"action": "done"}})
        return self._env({"slug": "sm", "ok": False, "reason": f"unscripted subcommand {sub}",
                          "next": {"action": "human"}})

    # ── harness outputs ──
    def _claude(self, argv):
        # decide which slot by the -p instruction
        instr = argv[argv.index("-p") + 1] if "-p" in argv else ""
        if "metadata" in instr:
            text = META_JSON
        elif "expanded" in instr:
            text = EXPAND_TEXT
        else:
            text = CLEAN_TEXT
        env = {"type": "result", "subtype": "success", "is_error": False, "result": text}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(env))

    def _pi(self, argv):
        instr = argv[argv.index("-p") + 1] if "-p" in argv else ""
        text = META_JSON if "metadata" in instr else (EXPAND_TEXT if "expanded" in instr else CLEAN_TEXT)
        events = [
            json.dumps({"type": "session"}),
            json.dumps({"type": "agent_start"}),
            json.dumps({"type": "message_end", "message": {"role": "assistant",
                       "content": [{"type": "text", "text": text}]}}),
            json.dumps({"type": "agent_end", "messages": [{"role": "assistant",
                       "content": [{"type": "text", "text": text}]}]}),
        ]
        return subprocess.CompletedProcess(argv, 0, stdout="\n".join(events))

    def _wav_path(self, argv):
        # tts.py <src> <wav> ; find the .wav positional (after resolving scripts/)
        for a in argv:
            if a.endswith(".wav") or a.endswith("sm.wav"):
                return Path(a)
        return self.workdir / "sm.wav"

    def _env(self, d):
        if "ok" not in d:
            d["ok"] = True
        return subprocess.CompletedProcess(self.calls[-1], 0, stdout=json.dumps(d))


# ─── run_adapter unit ─────────────────────────────────────────────────────


def test_run_adapter_claude_writes_output_from_result(tmp_path, monkeypatch):
    inp = tmp_path / "in.txt"
    inp.write_text("body")
    out = tmp_path / "out.txt"
    env = {"slug": "x", "next": {"action": "llm-reformat", "inputs": [str(inp)], "output": str(out),
                                 "llm": {"harness": "claude",
                                         "argv": ["claude", "-p", "Apply the system prompt to the input text on stdin and output only the reformatted text.",
                                                  "--output-format", "json"]}}}

    def fake_run(argv, **kw):
        assert kw.get("input") == "body"  # stdin = concatenated inputs
        envj = {"type": "result", "subtype": "success", "is_error": False, "result": "REWRITTEN"}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(envj))

    monkeypatch.setattr(t2p.subprocess, "run", fake_run)
    res = t2p.run_adapter(env, str(tmp_path))
    assert res["ok"] is True
    assert res["subtype"] == "success"
    assert out.read_text() == "REWRITTEN"  # wrapper writes next.output, never the harness


def test_run_adapter_claude_is_error_is_failure(tmp_path, monkeypatch):
    inp = tmp_path / "in.txt"
    inp.write_text("body")
    env = {"slug": "x", "next": {"action": "llm-reformat", "inputs": [str(inp)],
                                 "output": str(tmp_path / "out.txt"),
                                 "llm": {"harness": "claude", "argv": ["claude", "-p", "x", "--output-format", "json"]}}}

    monkeypatch.setattr(t2p.subprocess, "run",
                        lambda a, **k: subprocess.CompletedProcess(a, 0, stdout=json.dumps(
                            {"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in"})))
    res = t2p.run_adapter(env, str(tmp_path))
    assert res["ok"] is False


def test_run_adapter_pi_parses_message_end(tmp_path, monkeypatch):
    inp = tmp_path / "in.txt"
    inp.write_text("body")
    out = tmp_path / "out.txt"
    env = {"slug": "x", "next": {"action": "llm-metadata", "inputs": [str(inp)], "output": str(out),
                                 "llm": {"harness": "pi", "argv": ["pi", "-p", "metadata", "--mode", "json"]}}}
    payload = json.dumps({"title": "T"})
    events = "\n".join([
        json.dumps({"type": "session"}),
        json.dumps({"type": "message_end", "message": {"role": "assistant",
                   "content": [{"type": "text", "text": payload}]}}),
        json.dumps({"type": "agent_end", "messages": [{"role": "assistant",
                   "content": [{"type": "text", "text": payload}]}]}),
    ])
    monkeypatch.setattr(t2p.subprocess, "run",
                        lambda a, **k: subprocess.CompletedProcess(a, 0, stdout=events))
    res = t2p.run_adapter(env, str(tmp_path))
    assert res["ok"] is True
    assert res["subtype"] == "agent_end"
    assert out.read_text() == payload


# ─── driver loop happy paths ─────────────────────────────────────────────


def _patch_prereqs(monkeypatch):
    monkeypatch.setattr(podcast.shutil, "which",
                        lambda n: f"/usr/bin/{n}" if n in {"uv", "ffmpeg", "espeak-ng", "docker"} else None)


def test_driver_single_voice_happy_path(tmp_path, monkeypatch):
    _patch_prereqs(monkeypatch)
    fake = FakeRun(tmp_path)
    monkeypatch.setattr(t2p.subprocess, "run", fake)
    rc = t2p.drive("https://x", workdir=str(tmp_path), harness="claude", llm_command=None,
                   dialogue=False, voice_map=None, voice=None, speed=None, keep=False,
                   dry_run=False, resume_slug=None, out=open("/dev/null", "w"))
    assert rc == 0
    # the wrapper wrote clean/tts/meta from captured harness stdout
    assert (tmp_path / "sm.clean.txt").read_text() == CLEAN_TEXT
    assert (tmp_path / "sm.tts.txt").read_text() == EXPAND_TEXT
    assert json.loads((tmp_path / "sm.meta.json").read_text())["title"] == "T"
    assert (tmp_path / "sm.wav").read_bytes() == b"WAV"
    # at least one claude adapter call happened
    assert any(c[0] == "claude" for c in fake.calls)


class _ChunkedFakeRun(FakeRun):
    """Like FakeRun but fetch reports needs_chunking=true so the driver exercises
    the per-chunk reformat loop: chunk -> reformat each chunk -> merge-chunks."""

    def _spine(self, sub, argv):
        wd = self.workdir
        if sub == "fetch":
            (wd / "sm.raw.txt").write_text("para one\n\npara two")
            return self._env({"slug": "sm", "stage": "raw", "needs_chunking": True,
                              "next": {"action": "llm-reformat", "prompt": "assets/reformat-prompt.md",
                                        "inputs": [str(wd / "sm.raw.txt")],
                                        "output": str(wd / "sm.clean.txt"),
                                        "command": "podcast.py chunk sm.raw.txt",
                                        "then": "podcast.py verify sm.raw.txt sm.clean.txt"}})
        if sub == "chunk":
            (wd / "sm.raw.001.txt").write_text("para one")
            (wd / "sm.raw.002.txt").write_text("para two")
            return self._env({"slug": "sm", "stage": "chunked", "chunks": 2,
                              "produced": [str(wd / "sm.raw.001.txt"), str(wd / "sm.raw.002.txt")],
                              "next": {"action": "llm-reformat", "prompt": "assets/reformat-prompt.md",
                                        "inputs": [str(wd / "sm.raw.001.txt"), str(wd / "sm.raw.002.txt")],
                                        "outputs": [str(wd / "sm.clean.001.txt"), str(wd / "sm.clean.002.txt")],
                                        "llm": {"harness": "claude", "argv": _claude_argv("reformat"), "chunked": True},
                                        "then": "podcast.py merge-chunks sm"}})
        if sub == "merge-chunks":
            return self._env({"slug": "sm", "stage": "clean",
                              "produced": [str(wd / "sm.clean.txt")],
                              "next": {"action": "done"}})
        return super()._spine(sub, argv)


def test_driver_chunked_reformat_runs_one_adapter_call_per_chunk(tmp_path, monkeypatch):
    _patch_prereqs(monkeypatch)
    fake = _ChunkedFakeRun(tmp_path)
    monkeypatch.setattr(t2p.subprocess, "run", fake)
    rc = t2p.drive("https://x", workdir=str(tmp_path), harness="claude", llm_command=None,
                   dialogue=False, voice_map=None, voice=None, speed=None, keep=False,
                   dry_run=False, resume_slug=None, out=open("/dev/null", "w"))
    assert rc == 0
    # one claude adapter call per chunk (the reformat argv is re-rendered per chunk)
    assert sum(1 for c in fake.calls if c[0] == "claude") == 2
    # each chunk's clean output was written from captured stdout
    assert (tmp_path / "sm.clean.001.txt").read_text() == CLEAN_TEXT
    assert (tmp_path / "sm.clean.002.txt").read_text() == CLEAN_TEXT


def test_driver_dry_run_does_not_exec_llm_or_tts(tmp_path, monkeypatch):
    _patch_prereqs(monkeypatch)
    fake = FakeRun(tmp_path)
    monkeypatch.setattr(t2p.subprocess, "run", fake)
    import io
    buf = io.StringIO()
    rc = t2p.drive("https://x", workdir=str(tmp_path), harness="claude", llm_command=None,
                   dialogue=False, voice_map=None, voice=None, speed=None, keep=False,
                   dry_run=True, resume_slug=None, out=buf)
    out = buf.getvalue()
    assert rc == 0
    # no harness exec, no tts exec
    assert not any(c[0] == "claude" for c in fake.calls)
    assert not any("tts.py" in " ".join(c) for c in fake.calls)
    # dry-run prints the rendered llm.argv
    assert "llm.argv" in out
    # intermediate outputs not written by harness
    assert not (tmp_path / "sm.clean.txt").exists()


def test_driver_voice_speed_rewrite_tts_argv(tmp_path, monkeypatch):
    _patch_prereqs(monkeypatch)
    seen_tts_cmd = []
    fake = FakeRun(tmp_path)

    orig_call = fake.__call__

    def tracking_call(argv, **kw):
        if "tts.py" in " ".join(argv) and "--dir" not in argv:
            seen_tts_cmd.append(" ".join(argv))
            # don't actually run leaf in dry-run; but we run non-dry here
            return orig_call(argv, **kw)
        return orig_call(argv, **kw)

    monkeypatch.setattr(t2p.subprocess, "run", tracking_call)
    rc = t2p.drive("https://x", workdir=str(tmp_path), harness="claude", llm_command=None,
                   dialogue=False, voice_map=None, voice="bm_lewis", speed=0.95, keep=False,
                   dry_run=False, resume_slug=None, out=open("/dev/null", "w"))
    assert rc == 0
    assert seen_tts_cmd, "tts.py was never exec'd"
    assert "--voice bm_lewis" in seen_tts_cmd[0]
    assert "--speed 0.95" in seen_tts_cmd[0]


# ─── resume ────────────────────────────────────────────────────────────────


def test_resume_reenters_at_last_envelope(tmp_path, monkeypatch):
    _patch_prereqs(monkeypatch)
    # write a log that ends at the expand envelope (llm-expand, output not yet present)
    log = tmp_path / "sm.log.jsonl"
    expand_env = {"slug": "sm", "stage": "tts", "next": {
        "action": "llm-expand", "prompt": "assets/expand-prompt.md",
        "inputs": [str(tmp_path / "sm.clean.txt")], "output": str(tmp_path / "sm.tts.txt"),
        "llm": {"harness": "claude", "argv": ["claude", "-p", "expanded", "--output-format", "json"]},
        "then": "podcast.py verify-expand sm"}}
    (tmp_path / "sm.clean.txt").write_text(CLEAN_TEXT)
    log.write_text(json.dumps({"ts": "t", "cmd": "expand", "envelope": expand_env}) + "\n")
    fake = FakeRun(tmp_path)
    monkeypatch.setattr(t2p.subprocess, "run", fake)
    rc = t2p.drive(None, workdir=str(tmp_path), harness="claude", llm_command=None,
                   dialogue=False, voice_map=None, voice=None, speed=None, keep=False,
                   dry_run=False, resume_slug="sm", out=open("/dev/null", "w"))
    assert rc == 0
    assert (tmp_path / "sm.tts.txt").read_text() == EXPAND_TEXT  # adapter ran and wrote output


def test_resume_missing_log_fails(tmp_path, monkeypatch):
    _patch_prereqs(monkeypatch)
    rc = t2p.drive(None, workdir=str(tmp_path), harness="claude", llm_command=None,
                   dialogue=False, voice_map=None, voice=None, speed=None, keep=False,
                   dry_run=False, resume_slug="nope", out=open("/dev/null", "w"))
    assert rc == 1


# ─── retry path ───────────────────────────────────────────────────────────


def test_driver_retries_then_human_on_repeated_verify_expand_failure(tmp_path, monkeypatch):
    _patch_prereqs(monkeypatch)
    fake = FakeRun(tmp_path)

    # override verify-expand to always fail (first → retry llm-expand, second → human)
    base = fake.__call__

    def failing(argv, **kw):
        sub = _subcommand(argv)
        if sub == "verify-expand":
            rc = getattr(failing, "count", 0)
            failing.count = rc + 1
            if rc == 0:
                # first failure → retry llm-expand
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(
                    {"slug": "sm", "stage": "tts", "ok": False, "reason": "missing token 'xyz'",
                     "retry_count": 1, "next": {"action": "llm-expand",
                       "prompt": "assets/expand-prompt.md", "inputs": [str(tmp_path / "sm.clean.txt")],
                       "output": str(tmp_path / "sm.tts.txt"), "retry_count": 1,
                       "llm": {"harness": "claude", "argv": ["claude", "-p", "expanded", "--output-format", "json"]},
                       "then": "podcast.py verify-expand sm --retry-count 1"}}))
            else:
                # second failure → human
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(
                    {"slug": "sm", "stage": "tts", "ok": False, "reason": "failed again",
                     "next": {"action": "human", "hint": "expand keeps failing"}}))
        return base(argv, **kw)

    monkeypatch.setattr(t2p.subprocess, "run", failing)
    # simulate the human quitting
    monkeypatch.setattr("builtins.input", lambda *a, **k: "q")
    rc = t2p.drive("https://x", workdir=str(tmp_path), harness="claude", llm_command=None,
                   dialogue=False, voice_map=None, voice=None, speed=None, keep=False,
                   dry_run=False, resume_slug=None, out=open("/dev/null", "w"))
    assert rc == 1  # human 'q' → quit
    # exactly two verify-expand calls (retry then give-up)
    assert failing.count == 2


# ─── --model injection ──────────────────────────────────────────────────────


def test_inject_model_pi():
    base = ["pi", "-p", "x", "--system-prompt", "y"]
    out = t2p._inject_model(base, "pi", "ollama/glm-5.2:cloud")
    assert out == ["pi", "--model", "ollama/glm-5.2:cloud", "-p", "x", "--system-prompt", "y"]


def test_inject_model_opencode():
    base = ["opencode", "run", "--format", "json", "-f", "in", "x", "--agent", "t2p-reformat", "--dir", "w"]
    out = t2p._inject_model(base, "opencode", "vllm/nvidia/Qwen3.6-35B-A3B-NVFP4")
    assert out == ["opencode", "run", "--model", "vllm/nvidia/Qwen3.6-35B-A3B-NVFP4", "--format", "json", "-f", "in", "x", "--agent", "t2p-reformat", "--dir", "w"]


def test_run_adapter_injects_model_into_pi_call(tmp_path, monkeypatch):
    inp = tmp_path / "in.txt"; inp.write_text("body")
    out = tmp_path / "out.txt"
    env = {"slug": "x", "next": {"action": "llm-reformat", "inputs": [str(inp)], "output": str(out),
                                 "llm": {"harness": "pi", "argv": ["pi", "-p", "x", "--system-prompt", "y"]}}}
    captured = {}
    def fake_run(argv, **kw):
        captured["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout="OUT")
    monkeypatch.setattr(t2p.subprocess, "run", fake_run)
    res = t2p.run_adapter(env, str(tmp_path), model="ollama/glm-5.2:cloud")
    assert res["ok"] is True
    assert "--model" in captured["argv"]
    assert captured["argv"][captured["argv"].index("--model") + 1] == "ollama/glm-5.2:cloud"
    assert out.read_text() == "OUT"


def test_print_prereq_notices_surfaces_hf_token_recommendation():
    import io
    buf = io.StringIO()
    env = {
        "prerequisites": {
            "ok": True,
            "missing_optional": [{"tool": "docker", "why": "URL→PDF fallback"}],
            "recommendations": [{
                "env": "HF_TOKEN",
                "why": "Kokoro pulls its model from the HF Hub — a token silences the warning",
                "hint": "export HF_TOKEN=<token>",
            }],
        },
        "notices": ["no --voice-map given; defaulted to HOST=female, GUEST=male."],
    }
    t2p._print_prereq_notices(env, buf)
    out = buf.getvalue()
    assert "[check] optional: docker — URL→PDF fallback" in out
    assert "[check] set HF_TOKEN:" in out
    assert "export HF_TOKEN=<token>" in out  # the indented hint
    assert "[check] no --voice-map given" in out


