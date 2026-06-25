# Phase 0 — Empirical harness verification findings

Recorded 2026-06-25 against the live CLIs installed on this machine:
- `claude` (Claude Code) at `/Users/jesse/.local/bin/claude`
- `pi` at the fnm-managed path
- `opencode` 1.17.11 at `/opt/homebrew/bin/opencode`

These findings finalize the adapter argv shapes in `scripts/llm_adapters.py`
(Phase 2) and the bundled opencode config (Phase 5). Each section maps a
IMPLEMENTATION.md §0 probe to the observed behavior and the decision taken.

---

## 0.1 `claude` adapter

### 0.1.1 Exit codes are NOT reliable
`claude -p "say hi" --output-format text --bare` returns **exit 0** even on an
auth failure, printing `Not logged in · Please run /login` to stdout. Exit codes
across success/error/refusal are undocumented and, empirically, unreliable.

**Decision:** Always use `--output-format json` for every claude slot (text and
metadata) and parse the single JSON result envelope. Do not trust exit codes.

### 0.1.2 `--bare` confirmed; auth caveat
`--bare` is documented (and confirmed present) as: "skip hooks, LSP, plugin
sync, attribution, auto-memory, background prefetches, keychain reads, and
CLAUDE.md auto-discovery." It keeps auth/model/built-in tools. **Caveat:** with
`--bare`, "Anthropic auth is strictly `ANTHROPIC_API_KEY` or `apiKeyHelper` via
`--settings` (OAuth and keychain are never read)." So `--bare` requires an API
key, not a Claude subscription/OAuth login. This is the chosen Mode 1 invariant
(so the skill does not self-invoke); document it for users.

### 0.1.3 `--output-format json` envelope shape (empirically observed)
A single JSON object is printed to stdout:

```jsonc
{
  "type": "result",
  "subtype": "success",          // success signal
  "is_error": true,              // TRUE on auth/error; false on real success
  "result": "Not logged in · …", // model output text (string), top-level
  "stop_reason": "stop_sequence",
  "session_id": "...",
  "usage": {...},
  ...
}
```

**Corrections vs. the plan/REQUIREMENTS spec:**
- The success signal is `subtype == "success" && is_error == false` — **not**
  `result.subtype` (the spec wrote `result.subtype`/`result.text`; in reality
  `subtype` and `result` are top-level siblings, and the text is the
  top-level `result` string).
- The model output for text slots is the **top-level `result`** string (not
  `result.text`).

**Decision:** claude adapter returns `ok = (subtype == "success" && !is_error)`,
`stdout = result`, `subtype = subtype`.

### 0.1.4 `--json-schema` confirmed
`--json-schema <schema>` is a real flag (shown in `--help`); it accepts an
inline JSON Schema string, e.g. `--json-schema '{"type":"object",...}'`. Used
only for the `llm-metadata` slot alongside `--output-format json`. The JSON
payload is returned in the top-level `result` field (as a JSON string to be
parsed by the wrapper). Not runtime-verified against a real model call (auth
gated), but the flag and envelope shape are confirmed; revisit in Phase 8.

### 0.1.5 Stdin concat with `-p`
Confirmed path: `cat inputs... | claude -p "<prompt>" ...`. No `@file`/`--file`
for `-p` (the `--file` flag that exists is for Claude Code file-resource
download at startup, unrelated). The wrapper concatenates `next.inputs` with a
`\n---\n` separator and pipes to stdin.

### 0.1.6 `--system-prompt-file` vs `--append-system-prompt-file`
Both flags exist (not listed in the main options, but referenced in the `--bare`
docstring: "Explicitly provide context via: `--system-prompt[-file]`,
`--append-system-prompt[-file]`"). Confirmed by running them (no "unknown
option" error).

**Decision:** use `--system-prompt-file <prompt_path>` (replace, not append) so
the asset prompt is the sole system prompt under `--bare`. This deviates from
the plan's `--append-system-prompt-file` choice but is cleaner (the asset prompt
should be authoritative, not appended to a default). The short `-p` positional
is a constant per-slot instruction string (the "do the transform" instruction).

### Finalized claude argv

Text slots (reformat/expand/tag-dialogue):
```
claude -p "<SLOT_INSTRUCTION>" \
  --output-format json \
  --system-prompt-file <prompt_path> \
  --tools "Read,Glob,Grep" --permission-mode plan --bare --max-turns 8
```
Inputs via stdin (concatenated). Parse the JSON envelope; `stdout` = `result`.

Metadata slot (`llm-metadata`):
```
claude -p "<METADATA_INSTRUCTION>" \
  --output-format json --json-schema '<metadata schema JSON string>' \
  --system-prompt-file <prompt_path> \
  --tools "Read,Glob,Grep" --permission-mode plan --bare --max-turns 8
```
`stdout` = `result` (the JSON payload string); wrapper parses it.

Per-slot instruction constants (kept in `llm_adapters.py`):
- reformat: `"Apply the system prompt to the input text on stdin and output only the reformatted text."`
- expand: `"Apply the system prompt to the input text on stdin and output only the speech-friendly expanded text."`
- tag-dialogue: `"Apply the system prompt to the tags JSON on stdin and output only the filled tags JSON."`
- metadata: `"Apply the system prompt to the input text on stdin and output only the metadata JSON object."`

---

## 0.2 `pi` adapter

### 0.2.1 Exit codes / `--mode json`
`pi -p "..." --mode json` emits a **stream of newline-delimited JSON events**
(not one object). Observed event types in order: `session`, `agent_start`,
`turn_start`, `message_start` (user), `message_end` (user), `message_start`
(assistant), `message_update` (`text_start`/`text_delta`/`text_end`),
`message_end` (assistant, carries the full assistant text in
`message.content[*].text`), `turn_end`, `agent_end` (carries all messages).

**Decision:** success = an `agent_end` event is present (and the last assistant
`message_end` has non-empty content). The model output text is the
concatenation of `message.content[*].text` from the **last assistant
`message_end`** event. Exit code is not the primary signal.

### 0.2.2 `--no-session` / `-nc`
Both confirmed in `--help`:
- `--no-session` — "Don't save session (ephemeral)."
- `-nc` / `--no-context-files` — "Disable AGENTS.md and CLAUDE.md discovery and
  loading."

Both are used in the adapter argv.

### 0.2.3 `@file` args + stdin
`@file` args are documented and confirmed (e.g. `pi @prompt.md "question"`).
`-p "<prompt>"` is the non-interactive print mode. Inputs are passed as `@file`
args appended after the `-p` instruction; the file contents are merged into the
user message. Ordering: `-p` text first, then `@file` contents (predictable).

### 0.2.4 `--tools read,grep,find,ls`
`--tools` / `-t` accepts a comma-separated allowlist. `read,grep,find,ls` is the
read-only set (no `edit`/`write`/`bash`). Confirmed present. There is no OS
sandbox; the safety invariant is that the **wrapper** writes `next.output` from
captured stdout, never the harness.

### 0.2.5 No `--system-prompt-file` (correction vs. plan)
`pi --help` exposes only `--system-prompt <text>` and
`--append-system-prompt <text>` ("Append text **or file contents** to the system
prompt"). Empirically, `--append-system-prompt /tmp/pi_sysp.txt` **reads the
file** (a pirate instruction file produced a pirate response) — but it appends
to pi's default coding-assistant prompt, which we do not want for a pure
text-transform slot. `--system-prompt-file` does **not** exist (`Error: Unknown
option: --system-prompt-file`).

**Decision:** the renderer reads the prompt asset file and inlines its contents
into `--system-prompt <contents>` (replace, not append). This is a small,
acceptable side effect (one file read; no subprocess) and keeps the asset prompt
authoritative. Prompts are ~1–3 KB, well within argv limits.

### Finalized pi argv

Text slots:
```
pi -p "<SLOT_INSTRUCTION>" \
  --system-prompt "<prompt file contents>" \
  --tools read,grep,find,ls --no-session -nc \
  @<input1> @<input2> ...
```
Parse the NDJSON stream; `stdout` = last assistant `message_end` content text.

Metadata slot:
```
pi -p "<METADATA_INSTRUCTION>" \
  --system-prompt "<prompt file contents>" \
  --mode json --tools read,grep,find,ls --no-session -nc \
  @<input1>
```
`stdout` = last assistant `message_end` content text (the JSON payload string).

---

## 0.3 `opencode` adapter (highest friction)

### 0.3.1 `opencode run` shape
`opencode run --help` confirms:
- `opencode run [message..]` — message positionals are the prompt.
- `-f, --file <file(s)>` — file(s) to attach to the message (array, repeatable).
- `--format {default,json}` — `json` = raw JSON events stream (like pi). Default = formatted.
- `--agent <name>` — agent to use.
- `--dir <dir>` — directory to run in.
- `--dangerously-skip-permissions` — auto-approve permissions not explicitly denied.

**Decision:** adapter uses
`opencode run --format json -f <input> "<SLOT_INSTRUCTION>" --agent t2p-<slot> --dir <workdir>`.
Parse the JSON event stream for the final agent message (analogous to pi). Not
runtime-verified with a real provider (config uses local llamacpp/vllm); revisit
in Phase 8.

### 0.3.2 Agent prompt referencing — `{file:...}` is supported (KEY FINDING)
Per the official opencode docs (https://opencode.ai/docs/agents/), agent
`prompt` config supports `{file:./prompts/build.txt}` — "This path is relative
to where the config file is located." So a `opencode.json` agent entry can
reference an external prompt file by relative path. There is **no need to
inline** the prompt body into the agent markdown.

**Decision (resolves the Phase 0.3.2 branch):** ship a bundled
`assets/opencode/opencode.json` that defines three agents (`t2p-reformat`,
`t2p-expand`, `t2p-metadata`) whose `prompt` fields reference the canonical
prompt assets via `{file:...}`. The wrapper (Phase 5.3) materializes
`opencode.json` into the workdir **and** ensures the referenced prompt files
resolve (by copying the prompt assets next to the config and rewriting the
`{file:...}` paths to the materialized locations, or by materializing the whole
`assets/` tree). The drift-guard test (§7.5) asserts the `{file:...}` targets
resolve to the canonical prompt asset contents.

We do **not** ship separate agent markdown files (`t2p-*.md`); the plan listed
them provisionally, but JSON-config `{file:...}` referencing is cleaner and
avoids duplication. `assets/opencode/` contains only `opencode.json`.

### 0.3.3 Permissions
opencode permission keys (per docs): `read`, `edit`, `glob`, `grep`, `list`,
`bash`, `task`, `external_directory`, etc. The bundled `opencode.json` sets:
- `permission.read`: "allow"
- `permission.glob`: "allow"
- `permission.grep`: "allow"
- `permission.edit`: "deny"
- `permission.bash`: "deny"
- `permission.task`: "deny"

With these deny rules in place, `--dangerously-skip-permissions` is safe (it
only auto-approves things not explicitly denied, and edit/bash/task are denied).
**Decision:** the opencode adapter argv includes `--dangerously-skip-permissions`
because opencode `run` is non-interactive (cannot `ask`); the deny rules are the
safety backstop. Document this clearly.

### 0.3.4 Config discovery
opencode discovers global config at `~/.config/opencode/opencode.json` and
per-project config at the project root (`opencode.json`) when run with `--dir
<workdir>`. **Decision:** the wrapper writes the bundled `opencode.json` to
`<workdir>/opencode.json` (project root) before exec, with agent `prompt`
`{file:...}` paths rewritten to absolute paths pointing at the materialized
prompt copies (copied into `<workdir>/.opencode/prompts/`). Cleaned up on
`done` unless `--keep`.

### Finalized opencode argv
```
opencode run --format json --dangerously-skip-permissions \
  -f <input> "<SLOT_INSTRUCTION>" --agent t2p-<slot> --dir <workdir>
```
The wrapper materializes `<workdir>/opencode.json` + `<workdir>/.opencode/prompts/*.md`
before exec. Parse the JSON event stream for the final agent message text.

---

## Gate summary

All §0.1–§0.3 probes are recorded. The adapter code in Phase 2 and the bundled
config in Phase 5 follow the "Finalized … argv" blocks above. Two plan
assumptions were corrected by empirical findings:

1. **claude always-json** (exit codes are unreliable; text slots also use
   `--output-format json` and read the top-level `result` field). The spec's
   `result.subtype`/`result.text` was wrong — `subtype` and `result` are
   top-level.
2. **pi has no `--system-prompt-file`** — the renderer inlines the prompt file
   contents into `--system-prompt`.

opencode's runtime behavior (event stream shape, `{file:...}` resolution under
`--dir`) is documented from `--help` + official docs and will be confirmed in
Phase 8 integration; the adapter is written to the documented shape.
---

## Phase 8 — integration validation results (2026-06-25)

### 8.5 `--dry-run` (validated, all three adapters)
Ran `text_to_podcast.py <local .txt> --dry-run --llm {claude,pi,opencode}` on a
small local text file (no network — `ingest` copies). The wrapper ran the
deterministic `plan`/`ingest` stages and printed the rendered `next.llm.argv` for
the first llm-* slot, then stopped (dry-run does not exec llm-* or tts, and
downstream cli stages that depend on missing llm outputs cannot run). Eyeballed
argv shapes match the finalized HARNOTES blocks:
- claude: `claude -p <instr> --output-format json --system-prompt-file <abs>
  --tools Read,Glob,Grep --permission-mode plan --bare --max-turns 8`
- pi: `pi -p <instr> --system-prompt <inlined prompt> --tools read,grep,find,ls
  --no-session -nc @<input>`
- opencode: `opencode run --format json --dangerously-skip-permissions -f <input>
  <instr> --agent t2p-reformat --dir <workdir>`

### 8.3 `pi` adapter real smoke (validated, reformat slot)
Ran `run_adapter` with a real `pi` call (local ollama provider `glm-5.2:cloud`).
The wrapper exec'd the pi argv, captured stdout, and wrote `next.output`
correctly. **This caught a real Phase 0/2 bug:** pi in **text mode** (the default,
used for reformat/expand/tag-dialogue) prints plain text to stdout — NOT the
NDJSON event stream. Only `--mode json` (metadata slot) emits NDJSON. The
`_interpret_pi` helper originally assumed NDJSON for every slot and returned
`ok=False` ("no-agent_end"). Fixed: `_interpret_pi` now branches on slot — text
slots take stdout as-is (`ok = returncode==0 and stdout non-empty`), the metadata
slot parses the NDJSON stream for `agent_end`/`message_end`. HARNOTES §0.2.1 is
corrected accordingly: the `agent_end` success signal applies only to `--mode
json`; text slots use plain stdout + exit code.

Model-quality note: the local ollama model truncated the body in this smoke
(dropped the final sentences). That is exactly what the deterministic `verify`
(checkclean) gate exists to catch — word retention would fall below 50% and the
spine would re-emit `llm-reformat` (then `human`). The adapter *wiring* is
correct; a stronger model (claude/pi with a capable provider) is needed for real
runs.

### Items requiring real harness credentials / heavy deps (manual checklist)
The following need resources not exercised here and are left as a manual
runbook for the user (credentials/network/kokoro weights/ffmpeg):
- **8.1 / 8.2** Mode 1 full end-to-end with `claude` (needs `ANTHROPIC_API_KEY`
  for `--bare`; OAuth won't work) and `pi`, single-voice and `--dialogue
  --voice-map` multi-voice, including real fetch + Kokoro TTS + ffmpeg mastering.
- **8.4** `opencode` adapter full smoke (validates bundled-config materialization
  + the event-stream parser against a real provider). The argv shape and
  materializer are unit-tested; the live event-stream shape is best-effort and
  may need adjustment per opencode version.
- **8.6** `--resume` after interrupting mid-pipeline (kill after `verify`, resume,
  assert it continues from `expand`). The resume path is unit-tested with a
  faked log; a live interrupt test is manual.
- **8.7** Mode 2 dry run: walk the updated `SKILL.md` flow as the agent and confirm
  it fills `llm-*` slots and ignores `next.llm`.
- **8.8** `verify-expand` false-failure rate across ~5 diverse real inputs; loosen
  `assets/expand-allowlist.json` if the strict allowlist over-rejects.
