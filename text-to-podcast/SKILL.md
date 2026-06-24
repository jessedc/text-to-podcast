---
name: text-to-podcast
description: Convert a web article or PDF into an .m4a podcast file with embedded title, artist, description, and date metadata. Use when the user wants to listen to a long article, paper, or document on a podcast player. Pipeline is URL or PDF → text → LLM reformat → speech (WAV) → LLM metadata extraction → M4A.
license: MIT
compatibility: Requires uv, ffmpeg, espeak-ng, and (only for the URL→PDF fallback) docker. Kokoro-82M weights (~315 MB) download to ~/.cache/huggingface on first tts run; the gotenberg/gotenberg:8 docker image (~700 MB) is pulled on first web2pdf run.
---

# text-to-podcast

Turn a web article or PDF into a sideloadable `.m4a` podcast episode with proper metadata.

## Where This Skill's Files Live

All `scripts/` and `assets/` paths below are relative to this skill's own directory — wherever your agent harness installed it (e.g. `~/.agents/skills/text-to-podcast/`) or where you cloned the repo — **not** the current working directory. Prefix every command with that path: `uv run --script <skill_dir>/scripts/web2txt.py "$URL"`.

## Pipeline

```
URL ──► scripts/web2txt.py ──────────────────────────────► raw .txt
 │       (fast path; exits 1 on paywalled / JS-only pages)    │
 └─────► scripts/web2pdf.py ──► .pdf ──► scripts/pdf2txt.py ──┤
         (fallback; PDF inputs enter here)                    │
                                                              ▼
                         (LLM applies assets/reformat-prompt.md,
                          verified by scripts/checkclean.py) ──► clean .txt
                                                   │
                          ┌────────────────────────┼────────────────────────┐
                          ▼                                                 ▼
                   scripts/tts.py ──► .wav      (LLM applies assets/metadata-prompt.md) ──► JSON
                                                   │                                          │
                                                   └─────────────────►  scripts/wav2m4a.py ──► .m4a
```

If the user already has a PDF, start at step 2. If they already have plain text, start at step 3.

## File Naming Convention

Use a single `<slug>` derived from the source (article title, author, or date) and apply it to all intermediate files. This makes the pipeline traceable and debuggable:

| Stage | File name | Example |
|-------|-----------|--------|
| PDF (step 1b, fallback only) | `<slug>.pdf` | `mythical-agent-month.pdf` |
| Raw text (step 1 or 2) | `<slug>.raw.txt` | `mythical-agent-month.raw.txt` |
| Clean text (step 3) | `<slug>.clean.txt` | `mythical-agent-month.clean.txt` |
| TTS text (step 3b, only if expansions were needed) | `<slug>.tts.txt` | `mythical-agent-month.tts.txt` |
| WAV (step 4) | `<slug>.wav` | `mythical-agent-month.wav` |
| Final M4A (step 6) | `<slug>.m4a` | `mythical-agent-month.m4a` |

After producing the `.m4a`, delete the intermediate `.pdf`, `.raw.txt`, `.clean.txt`, `.tts.txt`, and `.wav` files unless the user asks to keep them.

## Prerequisites

```sh
brew install uv ffmpeg espeak-ng
# docker only needed for the step 1b fallback (URL → PDF)
```

## Steps

### 1. URL → raw text (fast path; skip if input is already a PDF or text)

```sh
uv run --script scripts/web2txt.py <url> [output.raw.txt]
```

- Extracts the article directly from the HTML — no docker, no PDF round-trip, and far less chrome for step 3 to clean.
- Prepends discovered title / byline / date as header paragraphs so step 5 can find them.
- Output defaults to `YYYY-MM-DD-<url-slug>.raw.txt` in the current directory.
- **Exits 1** when the page can't be fetched or yields too little text (paywall, JS-rendered content). In that case fall back to step 1b.

### 1b. URL → PDF (fallback for JS-heavy or blocked pages)

```sh
uv run --script scripts/web2pdf.py <url> [output.pdf]
```

- Output defaults to `YYYY-MM-DD-<url-slug>.pdf` in the current directory.
- Spins up a throwaway Gotenberg docker container; the container is stopped on exit.
- For slow / JS-heavy pages, set `WAIT_DELAY=15s` (default `5s`).
- Continue with step 2 to get raw text.

### 2. PDF → raw text

```sh
uv run --script scripts/pdf2txt.py <input.pdf> <output.raw.txt>
```

The PDF extractor emits column-wrap line breaks and may include page chrome (nav menus, ad blocks, tag lists, footers). That is fixed in step 3.

### 3. LLM reformat — clean the text

Read `assets/reformat-prompt.md` and apply it to the raw text produced in step 2. Write the result to a new file, e.g. `<name>.clean.txt`.

The prompt's hard rules:
- Body content must be preserved character-for-character. No paraphrasing, summarizing, or reordering.
- Only inline page chrome (ads, nav, tag lists, copyright footers) may be removed.
- PDF column-wrap line breaks within a paragraph are joined into one line.
- Section headings are placed on their own line with blank lines above and below.

**Long inputs: reformat in chunks.** Reproducing a whole document verbatim in one pass is the most truncation-prone step in the pipeline. If the raw text is long (roughly > 3,000 words), split it at paragraph boundaries into chunks of ~2,000–3,000 words, apply the prompt to each chunk separately, and concatenate the results with a blank line between chunks.

**Then verify the output mechanically** — never trust the reformat unchecked:

```sh
uv run --script scripts/checkclean.py <name>.raw.txt <name>.clean.txt
```

This fails (exit 1) if the clean text contains words not present in the raw text (the model rewrote something) or retains less than half of the raw words (silent truncation). On failure, redo the reformat for the offending region; on a low-retention warning for a chrome-heavy page, eyeball what was dropped. The check can't catch reordering, so also spot-check that a few body sentences match the input verbatim.

### 3b. Speech-friendly expansion (optional; only when the text needs it)

TTS reads abbreviations literally, so `190GW` comes out as "one hundred ninety G W". After `checkclean.py` passes, scan the clean text for unit abbreviations and initialisms that would trip up the voice and expand them — **only where the expansion is completely obvious**. Write the result to `<slug>.tts.txt` and synthesize from that file in step 4; leave `<slug>.clean.txt` untouched (it stays the faithful text for metadata extraction, and expansions would fail `checkclean.py`, which is why this pass runs after it).

Expand (examples):
- Units glued to numbers: `190GW` → `190 gigawatts`, `35ms` → `35 milliseconds`, `4TB` → `4 terabytes`.
- Symbols: `~50` → `about 50`, `&` → `and`, `±` → `plus or minus`.
- Initialisms that read better as words: `YoY` → `year over year`, `Q1 2028` → `the first quarter of 2028`.

Do NOT touch:
- Acronyms that are fine spoken as letters or words and names that are meant that way: `AI`, `CEO`, `GPU`, `NASA`, product and company names.
- Anything where the expansion is a guess rather than a certainty — when in doubt, leave it verbatim.
- Any other wording. This pass changes only the expanded tokens, nothing else.

Verify the pass did only what it claims: `diff <slug>.clean.txt <slug>.tts.txt` and confirm every change is an intended expansion. If nothing needed expanding, skip the file and synthesize from `<slug>.clean.txt` directly.

### 4. Text → WAV (speech synthesis)

Synthesize from `<slug>.tts.txt` if step 3b produced one, otherwise from `<slug>.clean.txt`:

```sh
uv run --script scripts/tts.py <clean.txt or tts.txt> <output.wav> [--voice VOICE] [--speed 1.0]
```

- `--voice` accepts a convenience **alias** or a **full voice id**:
  - `female` → `af_heart` (American female, warm) — this is the default
  - `male` → `bm_george` (British male)
  - any full Kokoro id works too, e.g. `af_bella`, `am_michael`, `bf_emma`, `bm_lewis`. The id prefix encodes language+gender (`a`=American, `b`=British; `f`=female, `m`=male). Run `uv run --script scripts/tts.py -h` 's error path or read `VOICES` in `scripts/tts.py` for the full list.
- First run downloads the Kokoro-82M weights (~315 MB).
- The script splits on blank lines, so very long inputs stream paragraph by paragraph.

**Dialogue transcripts — offer multiple voices.** If the input is a conversation with two or more speakers (interview Q&A, panel, podcast script, screenplay — typically marked by repeated speaker labels like `Interviewer:` / `Candidate:`, `Host:` / `Guest:`, or character names), a single narrator reads every turn in the same voice, which is flat and hard to follow. **Detect this and ask the user** whether they'd like a multi-voice rendering before synthesizing — confirm the voice assignment too (e.g. "Interviewer = British female `bf_emma`, Candidate = British male `bm_george`?"). If they want one voice, just use `tts.py` as above. If they want multiple voices, use `scripts/tts_multivoice.py` (see step 4b). When producing a multi-voice version alongside an existing single-voice file, write it to a distinct output name (e.g. `<slug>-2voice.m4a`) so you don't overwrite the other.

### 4b. Text → WAV with multiple voices (dialogue transcripts only)

Tag each blank-line-separated paragraph with a speaker tag in square brackets, then map each tag to a voice:

```sh
uv run --script scripts/tts_multivoice.py <tagged.txt> <output.wav> \
  --voice INTERVIEWER=female \
  --voice CANDIDATE=male \
  [--default-voice af_heart] [--speed 1.0]
```

Input format (drop the spoken `Interviewer:`/`Candidate:` labels — the distinct voices carry that; an untagged paragraph uses `--default-voice`):

```
[INTERVIEWER] Walk me through a time you set the strategy for a team you owned.

[CANDIDATE] The strategy was a clear build-versus-buy call. My team was tasked with…
```

- `--voice TAG=VOICE` is repeatable; `VOICE` takes the same aliases / ids as `tts.py`.
- A slightly longer pause is inserted on each speaker change so turns are easy to follow.
- Voices may span languages — the script builds one Kokoro pipeline per language code on demand.

The output WAV then continues through steps 5–6 unchanged.

### 5. LLM metadata extraction

Read `assets/metadata-prompt.md` and apply it to the cleaned text from step 3. The model returns a single JSON object:

```json
{"title": "...", "artist": "...", "description": "...", "date": "YYYY-MM-DD"}
```

Parse it. If `date` is the empty string, substitute today's date in `YYYY-MM-DD` form.

### 6. WAV → M4A podcast

```sh
uv run --script scripts/wav2m4a.py <input.wav> <output.m4a> \
  --title "<title>" \
  --artist "<artist>" \
  --date <date> \
  --description "<description>"
```

If the description would exceed **500 characters**, write it to a file (e.g., `<slug>.desc.txt`) and pass `--description-file <path>` instead of `--description`. Short descriptions can be passed inline.

By default this step also **masters** the audio: a voice EQ/compression chain plus two-pass loudness normalization to −16 LUFS (Apple Podcasts / EBU R128) with a −1.5 dBTP true-peak ceiling, then a 48 kHz resample. This is what makes the output sit at podcast loudness and sound produced rather than raw. See the module docstring in `scripts/wav2m4a.py` for the full chain. Pass `--no-master` to encode the WAV untouched.

Other flags (with sensible defaults):

| Flag           | Default                            |
| -------------- | ---------------------------------- |
| `--album`      | same as `--title`                  |
| `--genre`      | `Podcast`                          |
| `--bitrate`    | `128k`                             |
| `--target-lufs`| `-16` (integrated loudness target) |
| `--no-master`  | off (mastering on by default)      |

## Worked example

```sh
URL="https://example.com/posts/the-mythical-agent-month"

uv run --script scripts/web2txt.py "$URL" article.raw.txt
# fallback if web2txt exits 1:
#   uv run --script scripts/web2pdf.py "$URL" article.pdf
#   uv run --script scripts/pdf2txt.py article.pdf article.raw.txt

# Step 3: agent applies assets/reformat-prompt.md to article.raw.txt
#         and writes article.clean.txt

uv run --script scripts/checkclean.py article.raw.txt article.clean.txt

uv run --script scripts/tts.py article.clean.txt article.wav

# Step 5: agent applies assets/metadata-prompt.md to article.clean.txt
#         and parses the returned JSON

uv run --script scripts/wav2m4a.py article.wav article.m4a \
  --title "The Mythical Agent-Month" \
  --artist "Simon Willison" \
  --date 2026-02-14 \
  --description "Simon Willison argues that adding more AI agents to a stalled project rarely produces linear speedups, because coordination overhead grows faster than throughput."
```

## Troubleshooting

Recover in place — don't abort the pipeline.

**Setup**
- **`espeak-ng` not found** (Kokoro needs it for phonemization) or **`ffmpeg` not found** — `brew install espeak-ng ffmpeg`.
- **`docker` not found / refusing to start** — only needed for the step 1b fallback; with a PDF or text in hand, skip it entirely.

**Step 1 (URL → text / PDF)**
- **web2txt exits 1** (fetch failed, paywall, JS-rendered) — fall back to step 1b. If that also fails, ask the user for a PDF or plain text and start at step 2 or 3.
- **Page loaded blank / timeout in step 1b** — bump `WAIT_DELAY` (e.g. `WAIT_DELAY=15s uv run --script scripts/web2pdf.py …`, up to `30s`), retry.

**Step 2 (PDF → text)**
- **Corrupt or password-protected PDF** — ask the user to re-export or provide a different file.
- **Empty output** — the PDF may be images only (no selectable text); ask for an alternative source.

**Step 3 (LLM reformat)**
- **`checkclean.py` fails** — redo the reformat for the offending region, chunked as described in step 3. If it keeps failing, manually strip the obvious chrome and retry.

**Step 4 (text → WAV)**
- **Robotic prosody** — try a different `--voice` (e.g. `male`, or a specific id like `bm_lewis`) or nudge `--speed` down to `0.95`.
- **`--voice` rejected / "Unknown voice"** — pass an alias (`female`/`male`) or a full Kokoro id; the full list is the `VOICES` table in `scripts/tts.py`.
- **OOM or crash on a paragraph** — the script splits on blank lines; break the offending paragraph up in the `.clean.txt` file and retry.
- **Kokoro model download fails** — check connectivity; the weights cache at `~/.cache/huggingface`, so retries pick up where they left off.
- **Multi-voice: a tag came out in the wrong/default voice** — that tag wasn't passed via `--voice TAG=VOICE`, or the bracketed tag in the text doesn't match (tags are case-sensitive and must be the first thing on the paragraph, e.g. `[CANDIDATE] …`).

**Step 5 (metadata extraction)**
- **`date` missing or unparseable** — substitute today's date in `YYYY-MM-DD` form.
- **`title` or `artist` missing** — re-run with a longer excerpt that includes the byline, or pass manual values in step 6.
- **`description` too generic** — refocus on the article's main thesis or unique angle.

**Step 6 (WAV → M4A)**
- **ffmpeg fails** — check disk space, lower `--bitrate` (e.g. `96k`), or try `--no-master` to isolate whether the mastering chain is the cause.
- **Description over 500 characters** — write it to `<slug>.desc.txt` and use `--description-file`.

**General**
- Debugging? Keep the intermediate files instead of deleting them after step 6.
- You can start at any step: PDF in hand → step 2; plain text → step 3.
