# Text-to-Podcast CLI — Requirements & Specification (v1, CLI/interaction layer)

## 1. What already exists and what changes

The repo already has the right architectural spine: `scripts/podcast.py` is a deterministic orchestrator that emits one JSON **state envelope** per subcommand, and every envelope carries a `next.action` contract (`cli | llm-reformat | llm-tag-dialogue | llm-metadata | human | done`). This is *already mode-agnostic*: an outer driver (shell loop or agent skill) interprets `next.action`. The CLI tool work is therefore mostly about **(a) formalizing the two drivers, (b) absorbing two new decisions into the spine, and (c) standardizing the LLM-call interface** so any harness can fill the `llm-*` slots.

Two decisions shift work into the LLM and reshape the stage list:

| Today | After |
|---|---|
| `apply-expansions` + `verify-expansions` are deterministic closed-set regex maps; LLM has no role. | **LLM does speech-friendly expansion** (`llm-expand`). Deterministic `verify-expansions` is replaced/augmented by a verification gate that checks the expansion didn't corrupt content (see §5). |
| `detect-dialogue` auto-detects multi-voice and pauses for a `human` confirmation. | **Multi-voice is declared upfront by the user** (`--dialogue` / `--voices` on `plan`). Auto-detection is removed from the spine. The `llm-tag-dialogue` slot is retained only for the tag-hole assignment case. |

## 2. Two operating modes (one spine, two drivers)

The spine and the envelope contract are identical in both modes. Only the **driver** that interprets `next.action = llm-*` differs.

### Mode 1 — CLI-driven (human on the command line)
- A single `text-to-podcast` entrypoint (wrapping `podcast.py`) runs the deterministic stages itself.
- When it hits `next.action = llm-*`, it **shells out to a harness CLI** (`claude`, `pi`, or `opencode`), passes the prompt + inputs, captures the model's text, writes it to `next.output`, then continues.
- Harness selection: `--llm {claude,pi,opencode}` (default: `claude`). The user can also set `--llm-command "..."` for any other harness.
- No agent skill is loaded; the human is the only human in the loop. `human` actions (none remain after the multivoice decision — see §4) would prompt on stdin.

### Mode 2 — Agent-skill-driven (LLM harness is the driver)
- `podcast.py` is invoked by the skill harness (Claude Code / etc.) per the existing `SKILL.md` flow.
- On `next.action = llm-*`, the CLI **does not shell out**. Instead it emits the envelope with the prompt path, inputs, and output, and **returns control to the harness**, which does the LLM work itself and writes `next.output`, then re-invokes `next.then`.
- This is exactly the current `SKILL.md` contract. Mode 2 needs no new code beyond keeping the envelope stable and absorbing the two decisions.

**Unifying rule:** the spine never calls an LLM directly. It only emits `llm-*` actions. Whether a subprocess harness or the parent agent fills them is the only difference between modes. This keeps the spine pure, testable, and single-source-of-truth.

## 3. Envelope contract (stabilize, don't redesign)

Keep the current envelope. Add one field to make Mode 1 self-sufficient:

```jsonc
{
  "slug": "...",
  "stage": "raw|clean|tts|tagged|wav|m4a|done",
  "produced": ["<slug>.clean.txt"],
  "next": {
    "action": "cli|llm-reformat|llm-expand|llm-tag-dialogue|llm-metadata|human|done",
    "command": "...",            // for cli: exact shell command to run next
    "prompt": "assets/...",      // for llm-*: prompt asset path
    "inputs": ["..."],           // for llm-*: files to feed the LLM
    "output": "...",             // for llm-*: file the LLM must write
    "llm": {                     // NEW — Mode 1 uses this; Mode 2 ignores it
      "harness": "claude|pi|opencode|custom",
      "argv": ["..."]            // fully-formed, ready to exec; no shell interpolation
    },
    "then": "..."                // command to run after the llm/human step
  }
}
```

The new `next.llm.argv` is **pre-rendered by the spine** from the chosen harness + the prompt + inputs. This is the key addition: Mode 1's driver is a thin exec loop, not a prompt-assembly layer. Mode 2's driver (the agent) reads `prompt`/`inputs`/`output` and ignores `llm`.

## 4. Revised stage list (absorbing the two decisions)

```
plan → fetch|ingest → llm-reformat → verify → llm-expand → verify-expand
      → [if --dialogue] tag-dialogue → [llm-tag-dialogue if holes] → merge-tags → verify-tags
      → tts (single) | tts_multivoice (dialogue)
      → llm-metadata (parallel-eligible with tts)
      → assemble → done
```

Changes vs. today:
- `apply-expansions` (deterministic) → **`llm-expand`** (one LLM call) followed by a deterministic `verify-expand`.
- `detect-dialogue` is **removed**. Multi-voice is a `plan` flag: `--dialogue` (boolean, user-declared) and optionally `--voice-map "HOST=female,GUEST=male"`. When `--dialogue` is set, the spine routes through `tag-dialogue` → `tts_multivoice.py`; otherwise straight to `pick-tts-source` → `tts.py`.
- The `human` action for voice-map confirmation is **removed** (declared upfront). If the user declares `--dialogue` without a voice map, the spine applies the default (first→female, second→male) and prints it in the envelope; the CLI driver in Mode 1 can surface it as a non-blocking notice, not a gate.

## 5. Single-shot vs. multi-pass — recommendation

**Recommendation: one LLM call per slot, single-shot, gated by a deterministic verifier that can trigger at most one retry. Do not fuse slots.**

Reasoning, per the three questions you raised:

### Can cleaning, friendly expansion, and metadata be done in one call?
**No — keep them separate.** Three independent reasons:

1. **Data dependency + verification boundary.** `verify` (today `checkclean.py`) proves the reformat preserved body content verbatim by comparing `clean` against `raw`. If `reformat` and `expand` are fused, the output is *deliberately* non-verbatim (expansion rewrites for speech), so the verbatim-preservation check becomes meaningless. You'd lose the only mechanical guarantee on the most error-prone step. The whole rationale for the LLM-expand decision ("a good prompt **and a verification step** keep quality high") depends on the two steps being separately checkable.

2. **Different output shapes and verification strategies.**
   - `llm-reformat`: long text in → long text out; verified by word-set containment (`checkclean`).
   - `llm-expand`: long text in → long text out; verified by a **content-preservation check** (every *informational* token still present; only expansions/rewrites for speech permitted) — a different predicate than reformat's. Details in §6.
   - `llm-metadata`: long text in → tiny JSON out; verified by JSON-schema validation + field rules (today's `finalize-metadata` fixups).
   Fusing expand+metadata into one call means one response carrying both a long rewritten text and a JSON object — hard to delimit reliably, and you can't independently retry just the metadata if the schema fails.

3. **Parallelism.** Today metadata runs alongside TTS. Fusing expand+metadata would serialize them behind one large call. Keeping them separate preserves the "metadata in parallel with synthesis" optimization.

### Can all LLM work be done in a single shot per slot (not multi-pass)?
**Yes — single-shot per slot, with verifier-driven retry.** The spine already implements this pattern for reformat (`verify` failure → re-run `llm-reformat` for the offending region). Extend the same pattern to `llm-expand`:

- Each `llm-*` action is **one prompt → one output file**, single-shot.
- A deterministic verifier runs after. On failure, the envelope routes back to the same `llm-*` action with a `reason` and a narrowed scope (e.g. the chunk or the failing region), allowing **one retry**. After two failures, the envelope emits `next.action: human` with the diagnostic — do not loop indefinitely.
- This is "multi-pass" only in the failure path, never in the happy path. It keeps cost and latency bounded while preserving quality.

### Is chunking still needed?
Yes, and it stays deterministic (spine-owned). Long raw text is split at paragraph boundaries into ≤2500-word chunks; `llm-reformat` and `llm-expand` run per-chunk; `merge-chunks` concatenates. A single LLM call per chunk, single-shot. The verifier runs per-chunk too, so a failure narrows to one chunk.

## 6. The `llm-expand` slot (new — replaces deterministic expansion)

This is the substantive new LLM work. Spec:

- **Input:** `<slug>.clean.txt` (post-verify, verbatim-preserved).
- **Output:** `<slug>.tts.txt` — the speech-friendly text that TTS reads.
- **Prompt asset:** new `assets/expand-prompt.md` (to be authored). Mandate: expand glued units (`190GW`→`190 gigawatts`), abbreviations where unambiguous (`Q1 2028`→`the first quarter of 2028`), symbols (`&`→`and`, `~50`→`approximately 50`, `±`→`plus or minus`), and **light prosody repair for speech** (spell-out-friendly forms, de-jargoning *only* where a spoken rendering is unambiguous). Preserve meaning, ordering, and every informational fact. No summarizing, no commentary, no new claims.
- **Verifier (`verify-expand`, deterministic):** replaces `verify-expansions`. Predicate (stronger than byte-equality, weaker than reformat's verbatim check):
  1. Sentence/paragraph count must not drop beyond a small threshold (no silent summarization).
  2. A normalized token-set check: every *content* token (alphanumeric, length ≥3, case-insensitive, minus a small stoplist) in `clean.txt` must appear in `tts.txt` *or* be explainable as a documented expansion (e.g. `GW`→`gigawatts` — the verifier consults an allowlist of expansion pairs the prompt is permitted to produce). This catches both corruption and hallucinated additions.
  3. No `Speaker:` labels may be introduced (multivoice tagging is a separate, later, deterministic step).
- **On failure:** envelope routes back to `llm-expand` for the offending chunk with the diff; one retry, then `human`.
- **The closed-set regex maps in `podcast.py` (`scan_expansions`, `apply_expansions`) are removed.** Their coverage moves into the prompt + the verifier's expansion allowlist.

## 7. Harness adapter interface (Mode 1)

The spine renders `next.llm.argv` per harness. Each adapter is a thin function `{prompt_path, inputs[], output_path} → argv[]`. Spec the three built-ins from current docs (fetched 2026-06-25):

### `claude` adapter (default)
- Read-only, structured output, no side effects:
  - `claude -p "<prompt text>" --output-format text --append-system-prompt-file <prompt_path> --tools "Read,Glob,Grep" --permission-mode plan --bare --max-turns 8`
  - Inputs passed via **stdin** (concatenated with a separator): `cat inputs... | claude -p "..." ...`. (No documented `@file`/`--file` flag for `-p`; stdin is the documented path.)
  - For `llm-metadata` (JSON output): add `--output-format json --json-schema '<metadata schema>'` and read `result` from the JSON envelope; check `result.subtype == "success"`.
  - Read-only sandbox: `--tools "Read,Glob,Grep"` + `--permission-mode plan` + `--bare` (skip auto-loaded skills/plugins/MCP/CLAUDE.md — important so the skill doesn't recursively invoke itself in Mode 1).
  - Error detection: prefer `--output-format json` + `subtype` over exit codes (the exit-code table is undocumented).

### `pi` adapter
- `pi -p "<prompt>" --system-prompt-file <prompt_path> --tools read,grep,find,ls --no-session` with inputs via `@file` args and/or piped stdin (stdin is merged into the prompt in `-p`).
- For metadata: `pi --mode json "<prompt>"` and filter `message_end`/`agent_end` events for the JSON payload.
- Read-only: `--tools read,grep,find,ls` (no `edit`/`write`/`bash`). No OS sandbox — run in a working dir with no write permission needed beyond `next.output` (the parent CLI writes the captured stdout to `next.output`, not the harness).
- `--no-session` for ephemeral runs; `-nc` to skip `AGENTS.md`/`CLAUDE.md` context.

### `opencode` adapter
- `opencode run --format json -f <input> "<prompt>" --agent <predefined-agent> --dir <workdir>`.
- **No CLI system-prompt flag** — opencode requires a pre-defined agent (in `opencode.json` or an agent markdown file) carrying the prompt, or an `AGENTS.md`. The adapter must **materialize a throwaway agent config** (or ship a bundled `opencode.json` with the three named agents: `t2p-reformat`, `t2p-expand`, `t2p-metadata`) that references the prompt assets. This is the highest-friction adapter; document it but don't default to it.
- Permissions: pre-configure `allow` for `read`/`grep`/`find` and `deny` for `edit`/`write`/`bash` in the bundled config; or pass `--dangerously-skip-permissions` only if the deny rules are in place. (Skip-permissions without deny rules is unsafe.)
- Parse `--format json` events for output and errors; exit codes are undocumented.

### `custom` adapter
- `--llm-command '<template with {prompt} {inputs} {output}>'`. The spine substitutes and execs; the user owns safety.

### Universal adapter contract (so the spine stays harness-agnostic)
- The adapter **writes `next.output` itself** from captured harness stdout, never lets the harness write files (all three are configured read-only). This is the single safety invariant that makes Mode 1 tractable.
- The adapter returns `{ok: bool, stdout: str, stderr: str, subtype: str}`. On `ok: false`, the spine emits an envelope routing back to the same `llm-*` action with `reason` (one retry), then `human`.
- Strip harness narration reliably: use `--output-format text` (claude) / `-p` stdout filtered from stderr (pi) / `--format default` (opencode) for the text slots; use the JSON modes only for `llm-metadata` and for error detection.

## 8. CLI surface (Mode 1 entrypoint)

A thin wrapper `text-to-podcast` (separate from `podcast.py`, or a `run` subcommand on it) that owns the driver loop:

```
text-to-podcast <url|pdf|txt>
  [--llm {claude,pi,opencode,custom}] [--llm-command "..."]
  [--dialogue] [--voice-map "HOST=female,GUEST=male"]
  [--voice female|male|<kokoro-id>] [--speed 1.0]
  [--keep] [--workdir <dir>] [--dry-run]
  [--resume <slug>]   # re-enter the loop from the last envelope on disk
```

- `--dry-run`: print each envelope + rendered `next.llm.argv` without exec'ing LLM calls or TTS. Useful for previewing cost and for Mode 2 (the agent reads the dry-run plan).
- `--resume <slug>`: re-read the last written `<slug>.state.json` and continue. Implies the spine **persists every envelope to `<slug>.state.json`** alongside the produced files (new, small addition — needed for resumability in both modes).
- The loop: read `next` → if `cli`, exec `next.command` in-process or via `uv run --script`; if `llm-*`, call the adapter, write `next.output`, then exec `next.then`; if `human`, prompt on stdin (only reachable as a failure fallback now); if `done`, stop.
- Deterministic stages stay as today's `podcast.py` subcommands (fetch, ingest, verify, chunk, merge-chunks, tag-dialogue, merge-tags, verify-tags, pick-tts-source, assemble). The wrapper calls them; it doesn't reimplement them.

## 9. Mode 2 (skill) changes to `SKILL.md`

Minimal, because the contract is unchanged in shape:
- Update the stage list to match §4 (remove `detect-dialogue`, rename `apply-expansions`→`llm-expand`, add `verify-expand`).
- Add `--dialogue`/`--voice-map` to the `plan` invocation examples.
- Add `llm-expand` to the `next.action` contract list with its prompt + verifier.
- State explicitly: **in Mode 2 the agent fills every `llm-*` action; it never shells out to `claude`/`pi`/`opencode`.** The `next.llm` field is present but ignored.
- Keep the existing `--bare`/`--safe-mode` guidance out of the skill (that's Mode 1's concern).

## 10. Open questions to resolve before implementation

1. **`verify-expand` predicate strength.** The content-token-set check + expansion allowlist is the crux of the LLM-expand decision. Needs a concrete allowlist design (is it prompt-guiding or verifier-enforcing? likely both: prompt lists permitted expansion categories, verifier checks a token-level allowlist of `from→to` pairs the prompt is allowed to emit). **Recommendation: start strict (allowlist-enforced) and loosen based on observed failures.**
2. **Chunk boundary interaction with `llm-expand`.** Expansions are local, so per-chunk expansion is safe. Confirm the verifier runs per-chunk and `merge-chunks` concatenates `tts.txt` chunks.
3. **opencode adapter friction.** Shipping a bundled `opencode.json` with three named agents is the only clean path (no CLI system-prompt flag). Decide whether to support opencode in v1 or defer. **Recommendation: defer opencode to v1.1; ship `claude` (default) + `pi` + `custom`.**
4. **Undocumented harness behavior to verify empirically** before baking into the adapter code: `claude -p` exit codes; `pi -p` exit codes; `opencode run` stdin behavior; `opencode run` `ask`-permission behavior without `--dangerously-skip-permissions`. All three harnesses recommend parsing JSON events over exit codes — budget for that.
5. **`--bare` for `claude` in Mode 1.** Confirm `--bare` doesn't strip auth/model (the docs say it keeps auth/model/built-in tools). Needed so the skill doesn't self-invoke.
6. **State persistence format.** `<slug>.state.json` (one envelope) vs. an append-only `<slug>.log.jsonl`. **Recommendation: latest-envelope snapshot for `--resume`, plus optional `--keep`-governed log.**

## 11. What does not change

- File naming (`<slug>.*`), slug derivation, input classification, the web2txt→web2pdf+pdf2txt fallback, chunking strategy, `tts.py`/`tts_multivoice.py`/`wav2m4a.py` leaf scripts, mastering chain, metadata fixups in `finalize-metadata`/`assemble`, the `verify` (checkclean) predicate for reformat.
- The principle that the spine is stdlib-only and runs under plain `python` (testability).
- The principle that the spine makes no text judgments.