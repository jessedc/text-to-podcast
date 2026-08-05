# Text-to-Podcast CLI — Implementation Plan (v1, CLI/interaction layer)

This is a step-by-step implementation strategy for the requirements in
`REQUIREMENTS.md`. It is a plan, not code. Each phase lists concrete file
changes keyed to the existing spine (`text-to-podcast/scripts/podcast.py`),
new assets, the new wrapper, and tests. Phases are ordered by dependency; many
sub-steps within a phase are independent and can be parallelized.

The plan absorbs the six decisions made before authoring:

| # | Decision | Choice |
|---|---|---|
| 1 | opencode adapter scope | **Include in v1** (ship bundled `opencode.json` + agent files) |
| 2 | Mode 1 entrypoint | **New `scripts/text_to_podcast.py`** wrapper; `podcast.py` stays the pure spine |
| 3 | Removed subcommands | **Delete** `detect-dialogue`, `scan-expansions`, `apply-expansions`, `verify-expansions` and their helpers + tests |
| 4 | `verify-expand` allowlist | **New `assets/expand-allowlist.json`** data file consulted by both prompt and verifier |
| 5 | Mode 1 parallelism | **Sequential** driver loop; metadata/TTS parallelism is a Mode 2-only optimization |
| 6 | State persistence | **Append-only `<slug>.log.jsonl`**, always written by the spine; `--resume` replays to last envelope |

## Architecture summary

```
text-to-podcast/                  ← repo root
├── REQUIREMENTS.md               (unchanged)
├── IMPLEMENTATION.md             (this file, new)
├── text-to-podcast/              ← skill/package root
│   ├── SKILL.md                  (updated — §6 below)
│   ├── scripts/
│   │   ├── podcast.py            (spine — modified: llm-expand slot, verify-expand,
│   │   │                          --dialogue/--voice-map, next.llm.argv, log.jsonl,
│   │   │                          retry routing; dead subcommands deleted)
│   │   ├── text_to_podcast.py    (NEW — Mode 1 driver loop + adapter execution)
│   │   ├── llm_adapters.py      (NEW — pure argv rendering: claude/pi/opencode/custom)
│   │   └── … leaf scripts        (unchanged: tts.py, tts_multivoice.py, wav2m4a.py, …)
│   ├── assets/
│   │   ├── reformat-prompt.md    (unchanged)
│   │   ├── metadata-prompt.md    (unchanged content; schema extracted → metadata-schema.json)
│   │   ├── metadata-schema.json (NEW — JSON schema for llm-metadata, used by adapters)
│   │   ├── expand-prompt.md      (NEW — llm-expand prompt)
│   │   ├── expand-allowlist.json (NEW — seed expansion pairs by category)
│   │   └── opencode/            (NEW — bundled opencode config + agent markdown)
│   │       ├── opencode.json
│   │       ├── t2p-reformat.md
│   │       ├── t2p-expand.md
│   │       └── t2p-metadata.md
│   └── tests/
│       └── test_podcast.py       (delete removed-subcommand tests; add new spine tests)
│       └── test_text_to_podcast.py (NEW — wrapper/driver-loop/adapter tests)
│       └── test_llm_adapters.py   (NEW — pure argv-rendering tests per harness)
```

**Unifying rule (unchanged):** the spine never calls an LLM. It only emits
`llm-*` actions. The spine now also pre-renders `next.llm.argv` (pure argv
construction, no subprocess). The wrapper execs that argv, captures stdout,
writes `next.output`. Mode 2 (the agent) ignores `next.llm` and fills the slot
itself. The spine persists every emitted envelope to `<slug>.log.jsonl` so both
modes get resumability for free.

---

## Phase 0 — Empirical harness verification (unblock adapters)

The requirements spec the adapter argv shapes from docs fetched 2026-06-25, but
§10.4/§10.5 flag undocumented behaviors that must be verified against the live
CLIs before the adapter code is locked. Run each probe, record findings in an
appendix to this doc (or `HARNOTES.md`), and update the per-harness renderers in
`llm_adapters.py` to match observed behavior.

- **0.1 `claude` adapter**
  - 0.1.1 Exit codes across success / error / refusal / timeout (the table is
    undocumented). Confirm whether exit code is reliable or whether
    `--output-format json` + `subtype` is the only safe signal.
  - 0.1.2 `--bare` keeps auth/model/built-in tools while skipping auto-loaded
    skills/plugins/MCP/`CLAUDE.md` (required so the skill doesn't self-invoke in
    Mode 1). Confirm.
  - 0.1.3 `--output-format json` envelope shape: confirm `result.subtype ==
    "success"` is the success signal and that `result.text` (or equivalent)
    carries the model output for text slots.
  - 0.1.4 `--json-schema '<schema>'` behavior for `llm-metadata`: confirm the
    schema is enforced and the JSON payload is in `result` (not the top-level
    envelope). Decide whether to pass the schema inline (stringified) or via a
    file flag if one exists.
  - 0.1.5 Stdin concat with `-p "<prompt text>"`: confirm `cat inputs... | claude
    -p "..." …` is the supported path (no `@file`/`--file` for `-p`).

- **0.2 `pi` adapter**
  - 0.2.1 `pi -p "<prompt>"` exit codes (undocumented) and whether
    `--mode json` event filtering (`message_end`/`agent_end`) is the reliable
    success signal.
  - 0.2.2 `--no-session` ephemeral behavior; `-nc` skipping `AGENTS.md`/
    `CLAUDE.md` context.
  - 0.2.3 `@file` args + piped stdin merging into the prompt: confirm both are
    merged into `-p` and that ordering is predictable.
  - 0.2.4 `--tools read,grep,find,ls` is the read-only set (no `edit`/`write`/
    `bash`); confirm no OS sandbox exists and that the parent CLI writing
    `next.output` (not pi) is the safety invariant.

- **0.3 `opencode` adapter** (highest friction — most unknowns)
  - 0.3.1 `opencode run --format json -f <input> "<prompt>" --agent <name> --dir
    <workdir>`: confirm stdin behavior with `-f` and the JSON event stream shape.
  - 0.3.2 **Agent markdown prompt referencing:** confirm whether opencode agent
    markdown can `@reference` external files (e.g. `@../reformat-prompt.md`) or
    whether the prompt must be inlined into the agent markdown. **This decides
    the structure of `assets/opencode/t2p-*.md`** (reference vs duplicate). If
    inlining is required, add a test that asserts the inlined content matches
    the canonical prompt asset (drift guard).
  - 0.3.3 `ask`-permission behavior without `--dangerously-skip-permissions`,
    and whether `allow`/`deny` rules in `opencode.json` are honored for
    `read`/`grep`/`find` (allow) and `edit`/`write`/`bash` (deny). Confirm
    `--dangerously-skip-permissions` is safe **only** with the deny rules in
    place.
  - 0.3.4 Config discovery: does `opencode run --dir <workdir>` find
    `opencode.json` in `<workdir>`, or must the config live in cwd/parents?
    Decide whether the wrapper materializes `assets/opencode/` into
    `<workdir>/.opencode/` before exec (small side effect, owned by the wrapper,
    not the spine).

**Gate:** do not write `llm_adapters.py` or the opencode bundled config until
0.1–0.3 findings are recorded. If a probe contradicts the requirements spec,
update this plan's adapter section before coding.

---

## Phase 1 — Spine: absorb the two decisions

All changes in `text-to-podcast/scripts/podcast.py` unless noted. Keep the spine
stdlib-only and runnable under plain `python3` / `uv run --script`.

### 1.1 Delete dead code

Remove the deterministic-expansion machinery and the dialogue auto-detector:

- Subcommands: `detect-dialogue`, `scan-expansions`, `apply-expansions`,
  `verify-expansions` (from `build_parser`, `main`, their `add(...)` blocks, and
  the `_HELP_EPILOG` worked examples).
- Helpers + closed-set regex maps: `scan_expansions`, `apply_expansions`,
  `_apply_edits`, `verify_expansions`, `detect_dialogue` (the function),
  `detect_dialogue_command`, and any module-level maps/patterns they used.
- Update `verify` (checkclean) success `next.command` from `apply-expansions` to
  the new `expand` subcommand (see 1.4).
- Update `_HELP_EPILOG`: rewrite the two WORKED EXAMPLE blocks to the new stage
  list (§4). Remove the `llm-tag-dialogue` description's dependency on
  detect-dialogue.

### 1.2 Extract `_extract_speakers`

`tag-dialogue` still needs the speaker set, but it must come from leading-label
matching on the text, not from the removed `detect_dialogue` heuristic. Add a
thin pure helper:

```
_extract_speakers(text) -> list[str]
    # match ^Label:  paragraphs; return distinct labels in first-seen order
```

`tag-dialogue` uses this only when the run is in `--dialogue` mode (the wrapper
persists `<slug>.voices.json` at plan time — see 1.5). `tag-dialogue` should
**fail fast** with `next.action: human` if called on a slug that has no
`<slug>.voices.json` (i.e. the user forgot `--dialogue`).

### 1.3 Add `--dialogue` / `--voice-map` to `plan`

- Add flags to the `plan` subparser: `--dialogue` (store_true) and
  `--voice-map "HOST=female,GUEST=male"` (string, parsed into a dict).
- When `--dialogue` is set, `plan` writes `<slug>.voices.json` containing
  `{ "dialogue": true, "voice_map": {...} }`. If `--voice-map` is omitted, apply
  the default (first declared speaker → female, second → male) and include a
  `defaulted: true` field; the envelope prints a **non-blocking notice** (not a
  `human` gate).
- The `plan` stage list branches per §4:
  - Single-voice: `… → verify → expand → verify-expand → pick-tts-source → tts →
    llm-metadata → assemble`.
  - Dialogue:   `… → verify → expand → verify-expand → tag-dialogue → [llm-tag-dialogue
    if holes] → merge-tags → verify-tags → tts_multivoice → llm-metadata → assemble`.
- The voice-map declaration flows downstream via `<slug>.voices.json` (read by
  `tag-dialogue`, `merge-tags`, `verify-tags` when building the
  `tts_multivoice.py` argv). Replace the current `suggested_voices` plumbing in
  `tag-dialogue`/`merge_tags`/`verify_tags` with reads from this file.

### 1.4 Add the `expand` subcommand (emits `llm-expand`)

New subcommand `expand <slug>`:

- Reads `<slug>.clean.txt` (post-verify). If `needs_chunking` was true at
  fetch/ingest, the reformat path already chunked; expand must chunk the
  **clean** text the same way. Reuse `chunk_text` to split `<slug>.clean.txt`
  into `<slug>.clean.NNN.txt` (or reuse the existing clean chunks if present)
  and emit a per-chunk `llm-expand` plan: one action per chunk with
  `inputs=[<slug>.clean.NNN.txt]`, `output=<slug>.tts.NNN.txt`,
  `then="podcast.py merge-expand <slug>"`.
  - **Design note:** reformat chunks `<slug>.raw.NNN` → `<slug>.clean.NNN`;
    expand reuses those `clean.NNN` files as its inputs and writes
    `<slug>.tts.NNN.txt`. Add a `merge-expand` subcommand (sibling to
    `merge-chunks`) that concatenates `<slug>.tts.NNN.txt` → `<slug>.tts.txt`,
    then points at `verify-expand`. (Chunking for expand is local and safe —
    expansions don't cross paragraph boundaries.)
- Single-shot: one prompt → one output file per chunk. The envelope carries
  `next.action: "llm-expand"`, `prompt: "assets/expand-prompt.md"`,
  `inputs`, `output`, `then`, and the new `next.llm` block (Phase 2).
- Non-chunked path: `inputs=[<slug>.clean.txt]`, `output=<slug>.tts.txt`,
  `then="podcast.py verify-expand <slug>"`.

Add `merge-expand <slug>` subcommand (concatenate tts chunks → tts.txt, then
`next.command = podcast.py verify-expand <slug>`).

### 1.5 Add `verify-expand` subcommand (deterministic verifier)

New subcommand `verify-expand <slug>`. Implements the §6 predicate. On the
chunked path, runs per-chunk against `<slug>.clean.NNN.txt` ↔
`<slug>.tts.NNN.txt`; on failure of chunk *k*, narrows the retry to chunk *k*.

Predicate (in order, first failure wins):

1. **No silent summarization:** sentence count and paragraph count of `tts`
   must not drop below `clean` by more than a small threshold (e.g. paragraph
   count drop > 1, or sentence count drop > 5%). Configurable constants at top
   of file; start strict.
2. **Content-token containment with allowlist:** tokenize both files
   (alphanumeric tokens, length ≥ 3, case-insensitive, minus a small stoplist).
   Every content token in `clean` must be present in `tts` **or** be
   explainable via the allowlist: load `assets/expand-allowlist.json`; for each
   `from` token in the allowlist, any occurrence in `clean` is "explained" if
   any of its `to` forms appears in `tts` (anywhere — expand is local but the
   verifier just needs the expansion to exist in the output, not co-located).
   Report the first unexplained missing token (line + token).
3. **No introduced `Speaker:` labels:** `tts` must not contain lines matching
   `^<Label>:` that weren't in `clean` (multivoice tagging is a separate later
   deterministic step). This catches an over-eager expand deciding to label
   speakers.

On success: `next.action: "cli"` → `pick-tts-source <slug>` (single-voice) or
`tag-dialogue <slug>` (dialogue, decided by presence of `<slug>.voices.json`).

On failure: re-emit `next.action: "llm-expand"` with `reason` (the diff summary),
`retry_count` (incremented), and narrowed `inputs`/`output` to the failing
chunk. After `retry_count >= 1`, emit `next.action: "human"` with the full
diagnostic instead of looping (Phase 2.5 formalizes the retry convention).

### 1.6 Update `plan` stage list to §4

Rewrite the `stages` list in `plan()` to match §4 exactly, branching on
`--dialogue`. Replace the old `expand` (cli, apply-expansions) and `expand-verify`
(cli, verify-expansions) entries with `expand` (llm) and `verify-expand` (cli).
Drop `detect-dialogue`. Keep `metadata` as an `llm` stage marked
"parallel-eligible with tts" (Phase 5 decision: Mode 1 runs it sequentially after
TTS; Mode 2 may parallelize).

---

## Phase 2 — Spine: envelope additions (`next.llm.argv`, persistence, retry)

### 2.1 New `scripts/llm_adapters.py` (pure argv rendering)

Stdlib-only module, no subprocess. Exposes:

```
render_argv(harness, prompt_path, inputs, output_path, schema=None) -> list[str]
```

Dispatches to per-harness renderers. Signatures match the §7 spec, adjusted by
Phase 0 findings:

- `claude`: `["claude", "-p", "<prompt text>", "--output-format", "text",
  "--append-system-prompt-file", <prompt_path>, "--tools", "Read,Glob,Grep",
  "--permission-mode", "plan", "--bare", "--max-turns", "8"]` with inputs via
  stdin (the wrapper does `cat inputs | <argv>`). For `llm-metadata` (schema not
  None): swap `--output-format text` → `--output-format json --json-schema
  <schema string>`.
- `pi`: `["pi", "-p", "<prompt>", "--system-prompt-file", <prompt_path>, "--tools",
  "read,grep,find,ls", "--no-session", "-nc"]` with `@file` args appended for
  each input. For metadata: `--mode json`.
- `opencode`: `["opencode", "run", "--format", "json", "-f", <input>, "<prompt>",
  "--agent", <agent_name>, "--dir", <workdir>]` where `<agent_name>` is
  `t2p-reformat` / `t2p-expand` / `t2p-metadata` (chosen by the caller — the
  spine maps slot→agent name) and `<workdir>` is the slug's working dir (the
  wrapper materializes the bundled `opencode/` config there before exec — see
  Phase 5). For the text slots, `--format default` may be preferable per §7
  universal contract; finalize in Phase 0.3.
- `custom`: parse `--llm-command "<template with {prompt} {inputs} {output}>"`;
  substitute and return as a `shlex.split` argv. User owns safety.

The prompt *text* for `-p` slots (claude/pi) is the contents of `prompt_path`
read by the renderer? No — keep the renderer pure and file-light: pass
`--append-system-prompt-file <prompt_path>` (claude) / `--system-prompt-file
<prompt_path>` (pi) so the prompt asset is referenced by path, not inlined
into argv. This avoids argv-length blowups on long prompts and keeps the
renderer side-effect-free. (Phase 0 confirms both flags exist.)

`<prompt text>` for the `-p` positional in claude/pi is a short instruction
string assembled by the renderer, e.g. `"Apply the system prompt to the input
text on stdin and output only the transformed text."` — a constant per slot,
not the full prompt. The full prompt lives in the asset file referenced by the
`--*-system-prompt-file` flag.

### 2.2 Thread `--llm` / `--llm-command` through the spine

- Add `--llm {claude,pi,opencode,custom}` (default `claude`) and `--llm-command
  "<template>"` to the shared `dir_parent` parser so every subcommand accepts
  them.
- Thread `harness` + `llm_command` into every function that emits an `llm-*`
  envelope: `plan`, `_raw_state` (fetch/ingest), `chunk_command`, `expand`,
  `merge-expand`, `tag_dialogue`, `verify` (failure path → `llm-reformat`),
  `verify-expand` (failure path → `llm-expand`), `verify_tags` (no llm-* emitted
  today, but keep consistent), and the metadata-emitting step.
- In Mode 2 the agent invokes subcommands without `--llm`; the spine still
  populates `next.llm` with the default (`claude`) so the field is always
  present, and Mode 2 ignores it (per §9).

### 2.3 Populate `next.llm` on every `llm-*` envelope

Add to each `llm-*` envelope:

```jsonc
"next": {
  "action": "llm-expand",
  "prompt": "assets/expand-prompt.md",
  "inputs": ["<slug>.clean.txt"],
  "output": "<slug>.tts.txt",
  "llm": { "harness": "claude", "argv": ["claude", "-p", "...", ...] },
  "then": "podcast.py verify-expand <slug>"
}
```

`next.llm.argv` is rendered via `llm_adapters.render_argv(...)`. For
`llm-metadata`, pass `schema=<contents of assets/metadata-schema.json>` so the
claude renderer emits `--json-schema`. The spine reads the schema file once at
module load (cache it).

### 2.4 State persistence: append-only `<slug>.log.jsonl`

- Add `_persist(slug, dir_, envelope, command=None)` helper. Called from
  `_emit` (or from each subcommand right before `_emit`) so every envelope the
  spine prints is also appended to `<slug>.log.jsonl`.
- Each log line is a JSON object: `{"ts": <iso8601>, "cmd": <str|none>,
  "envelope": <the full envelope dict>}`. Append-only, no truncation.
- `Paths`: add a `log` property → `<dir>/<slug>.log.jsonl`. Add `log` to the
  `intermediates()` list so `assemble` cleans it up **unless** `--keep` is set
  (preserve audit trail when the user keeps intermediates).
- This is the single resumability mechanism for **both** modes (Mode 2's agent
  gets persistence for free since the spine does it).

### 2.5 Retry routing convention

Formalize the verifier-failure → retry pattern (§5):

- Verifier envelopes (`verify`, `verify-expand`, `verify-tags`) on failure emit
  `next.action` = the same `llm-*` slot, plus `reason` (diagnostic string),
  `retry_count` (defaults 0 on first failure, increments on each subsequent
  failure of the same slot), and narrowed `inputs`/`output` to the offending
  chunk/region.
- Track `retry_count` by reading it back from the prior envelope in the log
  (the spine is stateless across invocations; the wrapper/agent passes
  `--retry-count N`? simpler: the verifier reads the last envelope for the slug
  from `<slug>.log.jsonl` to compute the next `retry_count`). Decide: have the
  verifier subcommand accept `--retry-count N` (default 0) so the driver
  threads it; the spine stays explicit.
- When `retry_count >= 1` and the verifier fails again, emit
  `next.action: "human"` with the full diagnostic instead of a third `llm-*`
  attempt. **Never loop indefinitely.**

---

## Phase 3 — New assets

### 3.1 `assets/expand-prompt.md`

Author per §6. Mandates:

- Expand glued units (`190GW` → `190 gigawatts`), abbreviations where
  unambiguous (`Q1 2028` → `the first quarter of 2028`), symbols (`&` → `and`,
  `~50` → `approximately 50`, `±` → `plus or minus`).
- Light prosody repair for speech (spell-out-friendly forms, de-jargoning only
  where a spoken rendering is unambiguous).
- **Preserve meaning, ordering, and every informational fact.** No summarizing,
  no commentary, no new claims.
- Do **not** introduce `Speaker:` labels (multivoice tagging is a separate,
  later, deterministic step).
- Reference the expansion categories in `assets/expand-allowlist.json` so the
  model's output stays within the verifier's explainable set. The prompt should
  frame the allowlist as "the expansions you may perform; do not invent others."

### 3.2 `assets/expand-allowlist.json`

Seed ~40–60 pairs grouped by category, covering the cases the old regex maps
handled plus the §6 examples. Proposed structure:

```jsonc
{
  "version": 1,
  "categories": [
    { "name": "units",      "pairs": [{"from": "GW", "to": ["gigawatts"]}, {"from": "MW", "to": ["megawatts"]}, {"from": "ms", "to": ["milliseconds"]}, {"from": "kg", "to": ["kilograms"]}] },
    { "name": "abbreviations","pairs": [{"from": "Q1", "to": ["the first quarter"]}, {"from": "Q2", "to": ["the second quarter"]}, {"from": "YoY", "to": ["year over year"]}, {"from": "MoM", "to": ["month over month"]}] },
    { "name": "symbols",    "pairs": [{"from": "&", "to": ["and"]}, {"from": "~", "to": ["approximately"]}, {"from": "±", "to": ["plus or minus"]}, {"from": "%", "to": ["percent"]}] },
    { "name": "initialisms","pairs": [{"from": "AI", "to": ["A.I."]}, {"from": "API", "to": ["A.P.I."]}] }
  ]
}
```

`verify-expand` loads this file; for each `from` token in `clean`, the token is
"explained" if any of its `to` forms appears in `tts`. **Start strict** (§10.1);
loosen the file based on observed false-failures during Phase 8.

### 3.3 `assets/metadata-schema.json`

Extract the JSON schema currently implicit in `finalize_metadata` /
`metadata-prompt.md` into a standalone schema file. Used by the `claude`
adapter's `--json-schema` flag for `llm-metadata`, and referenced by
`metadata-prompt.md`. Keep `metadata-prompt.md` content unchanged otherwise;
add a one-line pointer to the schema file.

---

## Phase 4 — Wrapper: `scripts/text_to_podcast.py` (Mode 1 driver)

Stdlib-only, `uv run --script` runnable. Owns the driver loop and adapter
**execution** (argv rendering lives in the spine/`llm_adapters.py`; the wrapper
execs `next.llm.argv`, captures stdout, writes `next.output`).

### 4.1 CLI surface (§8)

```
text-to-podcast <url|pdf|txt>
  [--llm {claude,pi,opencode,custom}] [--llm-command "..."]
  [--dialogue] [--voice-map "HOST=female,GUEST=male"]
  [--voice female|male|<kokoro-id>] [--speed 1.0]
  [--keep] [--workdir <dir>] [--dry-run] [--resume <slug>]
```

All flags pass through to the appropriate `podcast.py` subcommands:
`--llm`/`--llm-command` go to every spine call; `--dialogue`/`--voice-map` go to
`plan`; `--keep` goes to `assemble`; `--workdir` → `--dir` everywhere;
`--voice`/`--speed` are wrapper-side rewrites of the emitted tts argv (4.6);
`--dry-run` and `--resume` are wrapper-only.

### 4.2 Driver loop

Invoke `podcast.py plan <input> [--dialogue] [--voice-map ...] --llm <h>
--llm-command "..." --dir <workdir>`; parse stdout JSON. Then loop on
`next.action`:

- `cli` → subprocess `podcast.py <next.command tokens>` with `--dir <workdir>`
  (and `--llm`/`--llm-command` threaded so any `llm-*` the cli stage emits is
  pre-rendered). Parse stdout JSON → next envelope.
- `llm-*` → call `run_adapter(envelope)` (4.3); on `ok`, write captured stdout
  to `next.output`, then subprocess `next.then` as a cli step. On `ok: false`,
  the spine's retry routing already emitted the next envelope (the wrapper just
  continues the loop with it) — verify this by reading the envelope returned by
  the **verifier** re-run, not by the wrapper fabricating a retry.
  - **Important:** the wrapper does *not* invent retries. It only execs what the
    spine emits. The spine's `verify-*` subcommands decide retry vs. human.
- `human` → prompt on stdin (failure fallback only; reachable via
  verify-give-up or missing prerequisites).
- `done` → stop, print final envelope.

The wrapper subprocesses `podcast.py` rather than importing it, so the spine's
`_emit`/`_persist` runs in-process and the log.jsonl is written by the spine.
The wrapper only reads `<slug>.log.jsonl` for `--resume`.

### 4.3 `run_adapter(envelope) -> {ok, stdout, stderr, subtype}`

Exec `next.llm.argv` (a `list[str]`, no shell) with `stdin` = concatenation of
`next.inputs` (separated by a clear delimiter, e.g. `\n---\n`). Capture stdout +
stderr. Per-harness post-processing:

- **claude, text slots** (`reformat`, `expand`, `tag-dialogue`): argv uses
  `--output-format text`; stdout is the result. `ok` = exit 0 (or per Phase 0,
  the reliable signal). Parse `--output-format json` only when `subtype` is
  needed for error detection.
- **claude, `llm-metadata`**: argv uses `--output-format json --json-schema
  <schema>`; parse the JSON envelope, `ok = (result.subtype == "success")`,
  `stdout = result.text` (the JSON payload).
- **pi, text slots**: filter stderr events; `stdout` = the merged prompt stdout.
  For `llm-metadata`: `pi --mode json`, filter `message_end`/`agent_end` for the
  JSON payload.
- **opencode**: parse `--format json` (or `--format default` for text slots per
  §7 / Phase 0.3) event stream; extract the final agent message; for metadata,
  the JSON payload.
- **custom**: exec the user template's argv; `ok` = exit 0; `stdout` captured
  as-is. User owns parsing/safety.

Write `stdout` to `next.output` (the wrapper writes it, never the harness — the
single safety invariant per §7 universal contract). Return the result dict.

### 4.4 `--dry-run`

Print each envelope + the rendered `next.llm.argv` without exec'ing LLM calls
or TTS. **Deterministic cli stages still run** (fetch, ingest, verify,
chunk, merge-chunks, expand-emit, verify-expand, tag-dialogue, merge-tags,
verify-tags, pick-tts-source) — only `llm-*` and the actual `tts.py`/
`tts_multivoice.py` exec are short-circuited (print the command instead). This
matches §8 ("without exec'ing LLM calls or TTS") and lets the agent in Mode 2
read the dry-run plan.

### 4.5 `--resume <slug>`

- Read `<slug>.log.jsonl` from `--workdir` (default cwd); replay to the last
  envelope.
- Re-enter the loop from that envelope's `next`:
  - If `next.action` is `llm-*` **and** `next.output` already exists on disk →
    skip the llm step, exec `next.then`.
  - If `next.action` is `llm-*` and `next.output` is missing → re-do the llm
    step (call `run_adapter`).
  - If `cli`/`human`/`done` → proceed as in 4.2.
- This is read-only on the log; no log rewriting.

### 4.6 `--voice` / `--speed`

`pick-tts-source` and `verify-tags` emit the `tts.py` / `tts_multivoice.py`
argv as a `next.command` string. The wrapper rewrites that command before exec
to inject `--voice <v>` and/or `--speed <s>` (and per-speaker voices for
multivoice if `--voice` is repeated — decide syntax; simplest is one `--voice`
for single-voice and `--voice-map` already covers multivoice). Document that
`--voice`/`--speed` are wrapper-level conveniences, not spine flags.

### 4.7 `--keep`

Pass through to `podcast.py assemble --keep`. The log.jsonl is cleaned up by
`assemble`'s intermediates cleanup **unless** `--keep` is set (per 2.4).

---

## Phase 5 — opencode bundled config

Owned by the wrapper + assets, not the spine.

### 5.1 `assets/opencode/opencode.json`

Define `allow` for `read`/`grep`/`find` and `deny` for `edit`/`write`/`bash`.
Register three named agents: `t2p-reformat`, `t2p-expand`, `t2p-metadata`
referencing the agent markdown files.

### 5.2 Agent markdown files

`t2p-reformat.md`, `t2p-expand.md`, `t2p-metadata.md`. Structure decided by
Phase 0.3.2:

- If opencode agent markdown supports `@reference` to external files → each
  agent file is a thin wrapper that `@references` the canonical prompt asset
  (`../reformat-prompt.md`, `../expand-prompt.md`, `../metadata-prompt.md`).
- If inlining is required → inline the prompt content and add a test
  (`test_opencode_assets.py`) asserting the inlined body equals the canonical
  asset's body (drift guard; fails if someone edits the prompt but not the
  opencode copy, or vice versa).

### 5.3 Materialization

Before exec'ing an opencode adapter argv, the wrapper copies
`assets/opencode/{opencode.json,t2p-*.md}` into `<workdir>/.opencode/` (or
wherever Phase 0.3.4 confirms opencode discovers config). Small side effect,
wrapper-owned. Clean up the copy on `done` unless `--keep`.

---

## Phase 6 — `SKILL.md` update (Mode 2)

Minimal, contract shape unchanged:

- 6.1 Update the stage list to match §4: remove `detect-dialogue`, rename
  `apply-expansions` → `llm-expand`, add `verify-expand`. Update the two WORKED
  EXAMPLE blocks.
- 6.2 Add `--dialogue`/`--voice-map` to the `plan` invocation examples.
- 6.3 Add `llm-expand` to the `next.action` contract list with its prompt +
  verifier description. Update the "There is no `llm-expand` action" paragraph
  (currently in SKILL.md) to the opposite.
- 6.4 State explicitly: **in Mode 2 the agent fills every `llm-*` action; it
  never shells out to `claude`/`pi`/`opencode`.** The `next.llm` field is present
  but ignored. Keep `--bare`/`--safe-mode` guidance out (Mode 1's concern).
- 6.5 Note state persistence: the spine writes `<slug>.log.jsonl` for every
  envelope; the agent may consult it for resumability.
- 6.6 Note the metadata JSON schema is in `assets/metadata-schema.json`.

---

## Phase 7 — Tests

### 7.1 Delete removed-subcommand tests

In `tests/test_podcast.py`: remove the `scan_expansions`, `apply-expansions`,
`verify-expansions`, `detect-dialogue` (function + command) test blocks. Remove
fixtures/helpers specific to the closed-set maps.

### 7.2 New spine tests (`tests/test_podcast.py`)

- `expand` subcommand: emits `llm-expand` envelope with correct `prompt`/
  `inputs`/`output`/`then`; chunked path emits per-chunk inputs/outputs and
  `then=merge-expand`.
- `merge-expand`: concatenates `tts.NNN` → `tts.txt`, points at `verify-expand`.
- `verify-expand` predicate, cases:
  - happy path (clean expansion of `190GW`→`190 gigawatts`, allowlist-explained)
    passes;
  - missing content token (not in allowlist, not in `tts`) fails with the token
    + line in `reason`;
  - introduced `Speaker:` label fails;
  - paragraph-count drop beyond threshold fails (silent summarization);
  - allowlist-covered expansion passes even when `from` token no longer appears
    verbatim in `tts` (because a `to` form does).
- `expand-allowlist.json` loading: malformed file → clear error.
- `--dialogue`/`--voice-map` on `plan`:
  - `--dialogue` writes `<slug>.voices.json` and stage list branches through
    tag-dialogue/tts_multivoice;
  - `--dialogue` without `--voice-map` applies default (first→female,
    second→male) and emits a non-blocking notice (not `human`);
  - `--voice-map "HOST=female,GUEST=male"` is parsed and persisted.
- `_extract_speakers`: distinct labels in first-seen order; no labels → empty.
- `tag-dialogue` without `<slug>.voices.json` → `next.action: human` (forgot
  `--dialogue`).
- `next.llm.argv` rendering: for each `llm-*` envelope, `next.llm.harness` and
  `next.llm.argv` are populated and consistent with `llm_adapters.render_argv`
  for the chosen `--llm`.
- `<slug>.log.jsonl` persistence: each emitted envelope is appended as one JSON
  line with `ts`/`cmd`/`envelope`; `assemble` cleans it up unless `--keep`.
- Retry routing: `verify-expand` failure on `retry_count=0` → re-emits
  `llm-expand` with `retry_count=1` + narrowed chunk; second failure →
  `next.action: human`.

### 7.3 New adapter tests (`tests/test_llm_adapters.py`)

Pure unit tests on `render_argv` (no subprocess):

- claude text slot argv shape (flags, `--append-system-prompt-file`, `--bare`,
  `--tools Read,Glob,Grep`, `--permission-mode plan`, `--max-turns 8`);
- claude metadata slot: `--output-format json --json-schema <schema string>`;
- pi text/metadata argv (`--system-prompt-file`, `--no-session`, `-nc`,
  `--mode json`);
- opencode argv (`--format json`, `-f <input>`, `--agent t2p-<slot>`, `--dir
  <workdir>`);
- custom: template substitution + `shlex.split` argv; missing placeholders →
  error.

### 7.4 New wrapper tests (`tests/test_text_to_podcast.py`)

Use a fake adapter / fake subprocess (no real harness):

- driver loop single-voice happy path: plan → fetch → llm-reformat (fake writes
  clean.txt) → verify → llm-expand (fake writes tts.txt) → verify-expand →
  pick-tts-source → tts (fake writes wav) → llm-metadata (fake writes meta.json)
  → assemble → done.
- driver loop dialogue path: includes tag-dialogue → merge-tags → verify-tags
  → tts_multivoice.
- `--dry-run`: prints envelopes + `next.llm.argv`, does not exec llm-* or tts,
  does run deterministic cli stages.
- `--resume`: write a fake `<slug>.log.jsonl`, assert the loop re-enters at the
  last envelope; covers the "output already exists → skip llm, run then" and
  "output missing → re-do llm" branches.
- `--voice`/`--speed`: assert the emitted `tts.py` argv is rewritten before
  exec.
- `run_adapter`: fake subprocess returns stdout/stderr/subtype; asserts
  `next.output` is written from captured stdout (not by the harness); asserts
  metadata JSON parsing picks `result.text` and checks `subtype == "success"`.
- failure path: a verifier returns failure with `retry_count=0`; the loop
  continues with the re-emitted `llm-*` envelope (no infinite loop); second
  failure → `human` → wrapper prompts stdin (faked).

### 7.5 opencode asset tests (`tests/test_opencode_assets.py`)

- `opencode.json` permissions match spec (`allow read/grep/find`, `deny
  edit/write/bash`); three named agents registered.
- Agent markdown files exist and (if inlining) their prompt body equals the
  canonical prompt asset body (drift guard).
- If `@reference` is used (per Phase 0.3.2), assert the referenced paths resolve
  to existing prompt assets.

---

## Phase 8 — Integration validation

Run on real inputs after unit tests pass. Use a small URL and a small PDF.

- 8.1 Mode 1 end-to-end, single-voice, `claude` adapter (default).
- 8.2 Mode 1 end-to-end, multi-voice (`--dialogue --voice-map`), `claude`.
- 8.3 Mode 1 with `pi` adapter on the same small input.
- 8.4 Mode 1 with `opencode` adapter on the same small input (validates bundled
  config materialization).
- 8.5 `--dry-run` on both single-voice and dialogue plans; eyeball the
  rendered `next.llm.argv` for each adapter.
- 8.6 `--resume` after interrupting mid-pipeline (kill after `verify`, resume,
  assert it continues from `expand`).
- 8.7 Mode 2 dry run: walk the updated `SKILL.md` flow as the agent; confirm it
  fills `llm-*` slots and ignores `next.llm`.
- 8.8 `verify-expand` false-failure rate: run `llm-expand` + `verify-expand` on
  ~5 diverse inputs; if the allowlist is too strict, loosen
  `assets/expand-allowlist.json` and document the additions.

---

## Milestone checklist (gates between phases)

1. **Phase 0 done** → findings recorded; adapter argv shapes finalized.
2. **Phase 1 + 2 done** → spine emits the new envelopes; all spine unit tests
   pass; `podcast.py plan --dialogue … --llm claude` prints a correct envelope
   with `next.llm.argv`.
3. **Phase 3 done** → `expand-prompt.md`, `expand-allowlist.json`,
   `metadata-schema.json` exist and are referenced correctly.
4. **Phase 4 done** → wrapper drives a single-voice run end-to-end with a
   **fake** adapter (real harness smoke is Phase 8).
5. **Phase 5 done** → opencode bundled config ships; opencode adapter smoke
   passes.
6. **Phase 6 done** → `SKILL.md` reflects the new stage list and Mode 2 rules.
7. **Phase 7 done** → full unit test suite green.
8. **Phase 8 done** → real-harness smoke for all three adapters; allowlist
   tuned.

---

## Risks / items that may force plan revision

- **opencode prompt referencing (Phase 0.3.2):** if neither `@reference` nor a
  clean inlining path works, opencode may need a throwaway-agent materialization
  at exec time (side effect inside `run_adapter`). This pushes opencode toward
  v1.1 despite decision #1. Flag during Phase 0.
- **`claude --json-schema` stability:** if the flag rejects inline-stringified
  schemas or changes envelope shape, `llm-metadata` may need a file-based
  schema flag or a post-parse validation in the wrapper. Phase 0.1.4.
- **Allowlist false-positive rate:** the §6 predicate is the crux of the
  LLM-expand decision. Start strict (decision #4); expect to loosen during
  Phase 8.8. If false-failures dominate, consider switching from "any `to` form
  appears anywhere in `tts`" to a locality-aware check (the expansion appears
  near the original token's position).
- **`retry_count` threading:** the `--retry-count` flag on verifier
  subcommands is the explicit alternative to the spine reading its own log. If
  threading it through the wrapper proves noisy, fall back to "verifier reads
  the last envelope from `<slug>.log.jsonl`" (the spine already writes it).
- **`pick-tts-source` / `verify-tags` argv rewriting for `--voice`/`--speed`:**
  the wrapper rewrites a string command. If the emitted command shape changes in
  the spine, the rewrite logic must track it. Keep the rewrite minimal (append
  flags) to avoid coupling.