---
name: text-to-podcast
description: Turn a web article or PDF into a .m4a podcast episode with proper metadata. Use when the user wants to convert a URL, PDF, or plain text into a spoken podcast audio file. The pipeline is orchestrated by scripts/podcast.py (the deterministic spine — input classification, slug, file naming, fallback wiring, chunking, dialogue/expansion detection AND application, multivoice tag building, TTS-source selection, date/description fixup, assembly, cleanup) with the LLM handling only the three text slots: reformat, multivoice tag-hole assignment (conditional), and metadata extraction.
---

# text-to-podcast

Turn a web article or PDF into a sideloadable `.m4a` podcast episode with proper metadata.

## Where This Skill's Files Live

All `scripts/` and `assets/` paths below are relative to this skill's own directory — wherever your agent harness installed it (e.g. `~/.agents/skills/text-to-podcast/`) or where you cloned the repo — **not** the current working directory. Prefix commands with that path: `uv run --script <skill_dir>/scripts/podcast.py …`.

## Prerequisites

`podcast.py` probes for its external dependencies at the earliest moment — `plan` runs the gate before emitting anything actionable, and `podcast.py check-prereqs [input]` checks independently. `uv`, `ffmpeg`, and `espeak-ng` are required for every path; `docker` is only checked for URL inputs (the web2pdf fallback). If a required tool is missing, `plan` returns `ok: false` with `next.action: human` and a `brew install …` hint (the exact command for whatever is missing) instead of proceeding.

## How the pipeline is split

Deterministic orchestration lives in **`scripts/podcast.py`**; the LLM only fills three text slots. `podcast.py` owns input classification, slug derivation, file naming, the web2txt→web2pdf+pdf2txt fallback, chunking, dialogue/expansion *detection* and *application*, multivoice tag building, TTS-source selection, date/description fixup, assembly, and cleanup. It never makes a judgment call about text — including which expansions to apply (the closed-set maps are the sole authority) and how to map speakers to voices.

Every `podcast.py` subcommand prints one JSON **state envelope** to stdout whose `next` field tells you exactly what to run next:

```json
{"slug": "...", "stage": "raw|chunked|clean|verified|tts|wav|m4a|done",
 "produced": ["<slug>.raw.txt"],
 "next": {"action": "cli|llm-reformat|llm-tag-dialogue|llm-metadata|human|done",
          "command": "...", "prompt": "assets/reformat-prompt.md",
          "inputs": [...], "output": "...", "then": "..."}}
```

**`next.action` is the contract:**
- `cli` → run `next.command` yourself.
- `llm-reformat` → apply `next.prompt` to `next.inputs`, write `next.output`, then run `next.then`.
- `llm-tag-dialogue` → fill every `speaker: "?"` slot in `next.inputs` (`<slug>.tags.json`) from the speakers list (a constrained choice, not a free-form rewrite); write back to `next.output`, then run `next.then`. Only fires when dialogue is detected AND at least one paragraph has no leading `Speaker:` label.
- `llm-metadata` → apply `next.prompt` to `next.inputs` → `<slug>.meta.json`, then run `assemble` once the WAV exists.
- `human` → ask the user (only for multi-voice voice-map confirmation).
- `done` → the `.m4a` exists.

There is no `llm-expand` action — speech-friendly expansion is fully deterministic (`apply-expansions` + `verify-expansions`). If you notice a TTS-unfriendly token the scanner missed, **report it to the user; do not expand it yourself.** Extending the closed-set maps in `podcast.py` is the only sanctioned way to add coverage.

`podcast.py --help` is fully self-documenting — read it for the command list, the envelope spec, and a worked example. Each subcommand also has its own `--help`.

## Running a conversion

Start with `plan`, which also fail-fast checks prerequisites, then follow `next`:

```sh
uv run --script scripts/podcast.py plan <url-or-pdf-or-text>
# → prints the full stage list, a prerequisites block, and the first command to run.
```

If `plan` returns `ok: false` with `next.action: human`, install the missing prerequisites (`hint` gives the brew command) and re-run `plan` before going further.

Then loop: run the `cli`/`human`/`done` actions directly; for the `llm-*` actions, do the text transform described below and write the named output file, then run `next.then`. The envelope always names the prompt, the input files, the output file, and the follow-up command — you never re-derive them.

### Routing

Hand `plan` whatever the user gave you — URL, PDF, or pasted text. It classifies the input (`classify_input`) and picks the first subcommand: URLs go to `fetch`, PDFs and plain text both go to `ingest` (which copies text to `<slug>.raw.txt`). You never pick the entry point yourself.

### Jumping in mid-pipeline

Normally you run `plan` and let it tell you where to start. The exception: if the user already has intermediate artifacts on disk (e.g. they reformatted `<slug>.clean.txt` by hand), you can skip `plan` and call the subcommand directly — e.g. `podcast.py verify <slug>.raw.txt <slug>.clean.txt`. Only do this when the state is known and complete; otherwise fall back to `plan`.

## The LLM steps

These are the only places judgment is applied. Everything else is `podcast.py`.

### 1. Reformat — clean the raw text (`llm-reformat`)

Read `assets/reformat-prompt.md` and apply it to the raw text named in `next.inputs`. Write the result to `next.output` (typically `<slug>.clean.txt`, or `<slug>.clean.NNN.txt` per chunk when `fetch`/`ingest` reported `needs_chunking: true`).

The prompt's hard rules:
- Body content must be preserved character-for-character. No paraphrasing, summarizing, or reordering.
- Only inline page chrome (ads, nav, tag lists, copyright footers) may be removed.
- PDF column-wrap line breaks within a paragraph are joined into one line.
- Section headings go on their own line with blank lines above and below.

**Chunking is deterministic.** When the raw text is long, `podcast.py fetch`/`ingest` sets `needs_chunking: true` and points `next.command` at `podcast.py chunk`. Run it: it splits at paragraph boundaries into `<slug>.raw.NNN.txt` chunks of ≤2500 words, and the envelope's `inputs`/`outputs` list each chunk pair. Reformat each chunk separately, then run `podcast.py merge-chunks <slug>` to concatenate the `<slug>.clean.NNN.txt` files into `<slug>.clean.txt`.

**Then verify mechanically — never trust the reformat unchecked:**

```sh
uv run --script scripts/podcast.py verify <slug>.raw.txt <slug>.clean.txt
```

This wraps `scripts/checkclean.py`, which fails (exit 1) if the clean text contains words not present in the raw (the model rewrote something) or retains less than half of the raw words (silent truncation). On failure the envelope points back at `llm-reformat` for the offending region. The check can't catch reordering, so also spot-check that a few body sentences match the input verbatim. On success, the envelope routes straight to `apply-expansions` (deterministic) — no LLM step.

### 2. Metadata extraction (`llm-metadata`)

Read `assets/metadata-prompt.md` and apply it to `<slug>.clean.txt`. The model returns a single JSON object:

```json
{"title": "...", "artist": "...", "description": "...", "date": "YYYY-MM-DD"}
```

Write it to `<slug>.meta.json`. `podcast.py assemble` (and `finalize-metadata`) handle the rest deterministically: empty `date` → today, `description` >500 chars → written to `<slug>.desc.txt` with `--description-file`, missing `title`/`artist` → sensible defaults. You don't fix these up yourself.

Run `podcast.py finalize-metadata <slug>` to preview the exact `wav2m4a.py` argv before assembly.

## Deterministic phase: speech-friendly expansion

This runs between reformat and TTS, but the LLM has no role here. TTS reads abbreviations literally, so `190GW` comes out as "one hundred ninety G W". `podcast.py` detects and applies the expansions wholesale:

```sh
uv run --script scripts/podcast.py apply-expansions <slug>    # → <slug>.tts.txt
uv run --script scripts/podcast.py verify-expansions <slug>  # → next=detect-dialogue
```

`apply-expansions` scans `<slug>.clean.txt` with the closed-set maps in `podcast.py` (units glued to numbers like `190GW`/`35ms`/`4TB`, `Q1 2028`, `YoY`/`MoM`/`QoQ`, `~50`, `&`, `±`) and writes `<slug>.tts.txt` with every candidate applied. When there are no candidates, `<slug>.tts.txt` is a verbatim copy of `<slug>.clean.txt`, so downstream always reads `<slug>.tts.txt`. `<slug>.clean.txt` is left untouched — it's the faithful text for metadata; expansions would fail `checkclean`, which is why this pass runs after `verify`.

`verify-expansions` recomputes the expected `<slug>.tts.txt` from `<slug>.clean.txt` and compares byte for byte. Any divergence means the file was touched after `apply-expansions` wrote it — re-run `apply-expansions` and re-verify.

**Inspection only:** `podcast.py scan-expansions <slug>.clean.txt` prints the candidate list without writing anything. Use it to audit what would change. It does not write `<slug>.tts.txt` and is never a pipeline step.

**The closed-set maps are the sole authority on what expands.** Tokens not in the maps (`AI`, `CEO`, `GPU`, `NASA`, product/company names, currency glued to numbers, dates, percentages) are not expanded. If you notice a token that should be, report it to the user — extending the maps in `podcast.py` is the fix. Do not hand-edit `<slug>.tts.txt` to expand things the scanner missed; `verify-expansions` will reject the divergence.

## Branch: multi-voice dialogues

For interview Q&A, panels, podcasts, screenplays — anything with repeated `Speaker:` labels — a single narrator is flat. The pipeline branches after `verify-expansions`:

```sh
uv run --script scripts/podcast.py detect-dialogue <slug>.clean.txt
```

When `dialogue: false`, the envelope routes straight to `pick-tts-source` (single-voice); this section does not apply. When `dialogue: true`, the envelope's `next.action` is `human` with the suggested voice map (first speaker→`female`, second→`male`). **Confirm the assignment with the user** (e.g. "Interviewer = British female `bf_emma`, Candidate = British male `bm_george`?"). If they want one voice, run `pick-tts-source <slug>` and the single-voice `tts.py` command. Otherwise proceed to deterministic tagging:

```sh
uv run --script scripts/podcast.py tag-dialogue <slug>    # → <slug>.tags.json
```

`tag-dialogue` splits `<slug>.tts.txt` (or `<slug>.clean.txt` if no tts.txt) into blank-line paragraphs and writes `<slug>.tags.json`. Each entry is `{index, speaker}` for paragraphs whose leading `Label:` matches a detected speaker, or `{index, speaker: "?", text_preview}` for everything else. The envelope's `holes` field lists the indices that need a speaker.

- **No holes** → the envelope's `next.action` is `cli` → `merge-tags`. The LLM is not invoked.
- **Holes present** → `next.action` is `llm-tag-dialogue`. **Your only edit is to replace each `speaker: "?"` in `<slug>.tags.json` with one of the known speakers** (use `text_preview` for context). You don't rewrite paragraphs, you don't touch `<slug>.tagged.txt`, you don't transcribe voice ids. Then run:

```sh
uv run --script scripts/podcast.py merge-tags <slug>   # → <slug>.tagged.txt
uv run --script scripts/podcast.py verify-tags <slug>    # → prints the tts_multivoice.py command
```

`merge-tags` validates that no `?` remains, strips leading `Speaker:` labels, prepends `[SPEAKER]` per paragraph, and writes `<slug>.tagged.txt`. `verify-tags` asserts every paragraph has a known-speaker tag with no residual labels and emits the ready-to-run `tts_multivoice.py` argv — the voice map comes from `<slug>.tags.json`, not from this prose, so you never transcribe voice ids.

Run the printed command (the output WAV is `<slug>.wav`). Input format:

```
[INTERVIEWER] Walk me through a time you set the strategy for a team you owned.

[CANDIDATE] The strategy was a clear build-versus-buy call. My team was tasked with…
```

When producing a multi-voice version alongside a single-voice file, write to a distinct name (e.g. `<slug>-2voice.m4a`). The output WAV then continues through `finalize-metadata`/`assemble` unchanged.

## Text → WAV (speech synthesis)

**Single-voice path** (when `detect-dialogue` returned `dialogue: false`):

```sh
uv run --script scripts/podcast.py pick-tts-source <slug>
# → prints the exact tts.py command (synthesizes from <slug>.tts.txt, always produced by apply-expansions)
```

**Multi-voice path:** `verify-tags` already emitted the `tts_multivoice.py` argv (see "Branch: multi-voice dialogues" above). You don't call `pick-tts-source` in this case.

Run the printed command. `tts.py` / `tts_multivoice.py` flags:

- `--voice` accepts an **alias** (`female`→`af_heart` default, `male`→`bm_george`) or a **full Kokoro id** (`af_bella`, `am_michael`, `bf_emma`, `bm_lewis`, …). The id prefix encodes language+gender (`a`=American, `b`=British; `f`=female, `m`=male). Run `uv run --script scripts/tts.py -h` or read `VOICES` in `scripts/tts.py` for the full list.
- `--speed` (default `1.0`).
- First run downloads the Kokoro-82M weights (~315 MB). The scripts split on blank lines, so very long inputs stream paragraph by paragraph.

## Final assembly

```sh
uv run --script scripts/podcast.py assemble <slug>           # deletes intermediates
uv run --script scripts/podcast.py assemble <slug> --keep    # keep them for debugging
```

This runs `scripts/wav2m4a.py` with the finalized metadata. By default it **masters** the audio: a voice EQ/compression chain plus two-pass loudness normalization to −16 LUFS (Apple Podcasts / EBU R128) with a −1.5 dBTP true-peak ceiling, then a 48 kHz resample. See the module docstring in `scripts/wav2m4a.py` for the full chain. Pass `--no-master` to `wav2m4a.py` only if you bypass `assemble` and encode untouched. After producing the `.m4a`, intermediates (`.pdf`, `.raw.txt`, `.clean.txt`, `.tts.txt`, `.tags.json`, `.tagged.txt`, `.wav`, `.desc.txt`, `.meta.json`, and any chunk files) are deleted unless `--keep` is set.

## File naming

All intermediate files are derived from a single `<slug>` that `podcast.py` owns — you don't name them. For reference:

| Stage | File |
|-------|------|
| Raw text | `<slug>.raw.txt` (chunked: `<slug>.raw.NNN.txt`) |
| Clean text | `<slug>.clean.txt` (chunked: `<slug>.clean.NNN.txt`) |
| TTS text (always, post-expansion) | `<slug>.tts.txt` |
| Multi-voice tag slots (conditional) | `<slug>.tags.json` |
| Multi-voice tagged text (conditional) | `<slug>.tagged.txt` |
| WAV | `<slug>.wav` |
| Metadata JSON | `<slug>.meta.json` |
| Long description | `<slug>.desc.txt` |
| Final | `<slug>.m4a` |
| PDF (fallback only) | `<slug>.pdf` |

## Worked example

```sh
URL="https://example.com/posts/the-mythical-agent-month"
S="$HOME/.agents/skills/text-to-podcast"   # or your clone path

uv run --script "$S/scripts/podcast.py" plan "$URL"
# → slug=example-com-posts-the-mythical-agent-month, first command = fetch

uv run --script "$S/scripts/podcast.py" fetch "$URL"
# → <slug>.raw.txt, next.action=llm-reformat

# (LLM) apply assets/reformat-prompt.md → <slug>.clean.txt
uv run --script "$S/scripts/podcast.py" verify "<slug>.raw.txt" "<slug>.clean.txt"
# → next.action=cli (apply-expansions)

uv run --script "$S/scripts/podcast.py" apply-expansions "<slug>"
# → <slug>.tts.txt (deterministic; verbatim copy of <slug>.clean.txt if no candidates)
uv run --script "$S/scripts/podcast.py" verify-expansions "<slug>"
# → next.action=cli (detect-dialogue)

uv run --script "$S/scripts/podcast.py" detect-dialogue "<slug>.clean.txt"
# → dialogue:false, next=cli (pick-tts-source)

uv run --script "$S/scripts/podcast.py" pick-tts-source "<slug>"
# → prints: uv run --script scripts/tts.py <slug>.tts.txt <slug>.wav [--voice female]
# (run it)

# (LLM) apply assets/metadata-prompt.md → <slug>.meta.json
uv run --script "$S/scripts/podcast.py" assemble "<slug>"
# → <slug>.m4a, intermediates deleted
```

## Troubleshooting

Recover in place — don't abort the pipeline. `podcast.py` commands exit non-zero and emit `ok: false` with a `reason`; read the envelope.

**Setup** — run `podcast.py check-prereqs <input>` (or re-run `plan`) and act on its `hint`: it names exactly which tool is missing and the install command. Do not guess or hardcode an install command yourself — read the recommendation from the envelope and relay it to the user. `docker` missing is only relevant for URL inputs (the web2pdf fallback); with a PDF or text in hand, start at `ingest`.

**Step 1 (fetch)** — `fetch` exits 1 with `next.action: human` only if both web2txt *and* the web2pdf fallback fail; ask the user for a PDF or plain text and run `ingest`. For slow/JS-heavy pages the fallback bumps Gotenberg's wait delay automatically; if it still loads blank, retry `fetch` with `WAIT_DELAY=15s` in the env (up to `30s`).

**Step 2 (PDF → text)** — corrupt/password-protected PDF, or image-only PDF with no selectable text → ask for an alternative source.

**Step 3 (reformat)** — `verify` fails → redo the reformat for the offending region (chunked if needed), re-`verify`. If it keeps failing, manually strip the obvious chrome and retry.

**Step 4 (TTS)** — robotic prosody → different `--voice` (e.g. `male`, or `bm_lewis`) or `--speed 0.95`. `--voice` rejected → use an alias or full Kokoro id. OOM on a paragraph → break that paragraph up in the `.clean.txt` and retry (then re-run `apply-expansions`). Multi-voice: if `verify-tags` rejects `<slug>.tagged.txt`, re-run `merge-tags`; if a tag came out in the wrong voice despite `verify-tags` passing, the bracketed tag didn't match the `--voice TAG=VOICE` arg `verify-tags` emitted (tags are case-sensitive, must be first on the paragraph) — re-confirm the voice map with the user and re-run `tag-dialogue`.

**Step 5 (metadata)** — `date` missing → `assemble` substitutes today automatically. `title`/`artist` missing → re-run the metadata prompt with a longer excerpt including the byline, or edit `<slug>.meta.json` manually before `assemble`.

**Step 6 (assemble)** — ffmpeg fails → check disk space, lower `--bitrate` via `wav2m4a.py`, or `--no-master` to isolate the mastering chain. Description over 500 chars → `assemble` routes it to `<slug>.desc.txt` automatically; no action needed.

**General** — debugging? `assemble --keep` retains intermediates. You can start at any subcommand if you know the state.