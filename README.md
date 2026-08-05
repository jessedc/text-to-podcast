# Text to Podcast Agent Skill

An agent skill and CLI workflow that generates high quality, mastered `.m4a` podcast episodes with embeded date, title, artist and description meta data from URLs, PDFs or plain text files.

It runs in **two modes** from a single deterministic spine:

- **Mode 1 — CLI:** `text-to-podcast <url|pdf|txt>` runs the whole pipeline for you, filling the LLM text slots by shelling out to a harness CLI (`claude` / `pi` / `opencode` / a custom command). No agent required.
- **Mode 2 — Agent skill:** the agent harness invokes `podcast.py` per [`SKILL.md`](text-to-podcast/SKILL.md) and fills the LLM slots itself — it never shells out to another LLM.

Both modes share the same spine, the same JSON state-envelope contract, and the same `<slug>.log.jsonl` resumability.

## Where Files Live

The skill itself lives in the [`text-to-podcast/`](text-to-podcast/) subdirectory of this repo, which contains **9 Python scripts** in `text-to-podcast/scripts/` and **6 LLM/data assets** in `text-to-podcast/assets/`:

| Directory | Contents |
|-----------|----------|
| `text-to-podcast/scripts/` | `podcast.py` (deterministic spine), `text_to_podcast.py` (Mode 1 driver), `llm_adapters.py` (harness argv rendering), `web2txt.py` (URL→text), `web2pdf.py` (URL→PDF fallback), `pdf2txt.py` (PDF→text), `checkclean.py` (reformat verification), `tts.py` (text→speech), `tts_multivoice.py` (dialogue→speech), `wav2m4a.py` (WAV→M4A) |
| `text-to-podcast/assets/` | `reformat-prompt.md`, `expand-prompt.md` + `expand-allowlist.json` (speech-friendly expansion), `tag-dialogue-prompt.md`, `metadata-prompt.md` + `metadata-schema.json`, `opencode/opencode.json` (bundled opencode agents) |
| `text-to-podcast/SKILL.md` | The agent skill instructions (frontmatter + pipeline steps + troubleshooting) |

When installed via `npx skills add`, these files live in your agent harness's skills directory, for example:

```
~/.agents/skills/text-to-podcast/scripts/
~/.agents/skills/text-to-podcast/assets/
```

The skill instructions (in `SKILL.md`) always reference these paths **relative to the skill directory**, not your project's current directory. If you clone this repo and reference it directly, adjust paths accordingly.

## Installing

You can install this skill into Claude Code, Gemini, Cursor, and other agents that support the [Agent Skills](https://agentskills.io/home) format:

```bash
npx skills add https://github.com/jessedc/text-to-podcast --skill text-to-podcast
```

Alternatively, you can clone this repository or download a release and install it however you like.

### Prerequisites

```bash
brew install uv ffmpeg espeak-ng
```

`docker` is only required for the URL → PDF fallback used on paywalled or JS-heavy pages; the direct HTML extraction fast path and PDF / plain-text inputs don't need it.

Kokoro-82M voice weights (~315 MB) are downloaded to `~/.cache/huggingface` on the first TTS run. The `gotenberg/gotenberg:8` docker image (~700 MB) is pulled on the first `web2pdf.py` run.

For Mode 1 you also need the chosen LLM harness on your PATH (`claude`, `pi`, or `opencode`). Note `claude --bare` requires an `ANTHROPIC_API_KEY` (OAuth login won't work in `--bare` mode); `pi` and `opencode` use their own provider config.

## Using this skill

### Mode 1 — CLI (end to end)

```bash
uv run --script text-to-podcast/scripts/text_to_podcast.py <url-or-pdf-or-text> \
  [--llm claude|pi|opencode|custom] [--llm-command "..."] \
  [--dialogue] [--voice-map "HOST=female,GUEST=male"] \
  [--voice female|male|<kokoro-id>] [--speed 1.0] \
  [--keep] [--workdir <dir>] [--dry-run] [--resume <slug>]
```

`--dry-run` prints each envelope + the rendered `next.llm.argv` without exec'ing LLM calls or TTS (deterministic stages still run) — useful for previewing cost and which harness will be used. `--resume <slug>` re-enters the loop from the last envelope in `<slug>.log.jsonl`.

### Mode 2 — Agent skill

The skill is called Text to Podcast, and can be triggered in Claude Code:

> /text-to-podcast

The agent then follows [`SKILL.md`](text-to-podcast/SKILL.md), invoking `podcast.py` subcommands and filling the four LLM text slots itself (reformat, expand, conditional tag-dialogue, metadata). You can also trigger it with natural language:

> Use the Text to Podcast skill to turn this article into a podcast episode.

## The pipeline

The deterministic spine (`scripts/podcast.py`) owns input classification, slug derivation, file naming, the web2txt→web2pdf+pdf2txt fallback, chunking, the `verify-expand` content-preservation gate, multivoice tag building, TTS-source selection, date/description fixup, assembly, and cleanup. It never calls an LLM — it only emits `llm-*` actions with a pre-rendered `next.llm.argv`. The LLM fills four text slots:

1. **URL/PDF/text → raw text** — `web2txt.py` (fast path, falls back to `web2pdf.py` + `pdf2txt.py` for paywalled/JS-heavy pages) or `pdf2txt.py` / a copy for local inputs.
2. **`llm-reformat`** — Strips page chrome and rejoins column-wrap line breaks while preserving body prose verbatim; verified mechanically with `checkclean.py`. Chunked for long inputs.
3. **`llm-expand`** — Makes the cleaned text speech-friendly (expand glued units like `190GW`→`190 gigawatts`, abbreviations, symbols) per `assets/expand-allowlist.json`, preserving meaning/ordering/every fact; gated by the deterministic `verify-expand` (no silent summarization, no introduced `Speaker:` labels).
4. **Text → WAV** — `tts.py` (single voice) or `tts_multivoice.py` (dialogue, declared via `plan --dialogue [--voice-map ...]`; no auto-detection).
5. **`llm-metadata`** — Pulls a `{title, artist, description, date}` JSON object from the cleaned text, validated against `assets/metadata-schema.json`.
6. **WAV → M4A** — `wav2m4a.py` masters the audio to podcast loudness and packages it with metadata for podcast players.

Every step prints one JSON state envelope whose `next` field names exactly what to run next. Verifiers (`verify`, `verify-expand`, `verify-tags`) re-emit the failing slot once with a narrowed scope and `reason`, then give up to `human` — never loop indefinitely.

If you already have a PDF, start at `ingest`. If you already have plain text, start at `ingest` (it copies text to `<slug>.raw.txt`). You can also jump to any later `podcast.py` subcommand if the intermediate files are already on disk.

## How It Works

Ten Python scripts (run with `uv`, dependencies declared inline via PEP 723), all under `text-to-podcast/scripts/`:

- **`podcast.py`** — The deterministic orchestrator spine. Emits one JSON state envelope per subcommand; owns every mechanical decision and the `verify-expand` gate.
- **`text_to_podcast.py`** — The Mode 1 driver loop. Runs the spine, execs `next.llm.argv` for `llm-*` slots, captures stdout, and writes `next.output` itself (the harness is configured read-only — the single safety invariant). Supports `--dry-run`, `--resume`, `--voice`/`--speed`, opencode-bundle materialization.
- **`llm_adapters.py`** — Pure argv rendering for `claude`/`pi`/`opencode`/`custom` per slot (no subprocess). The spine pre-renders `next.llm.argv` via this module; Mode 1 execs it, Mode 2 ignores it.
- **`web2txt.py`** — Extracts an article from a URL straight to text with [trafilatura](https://trafilatura.readthedocs.io/), prepending the discovered title, byline, and date. Exits 1 on paywalled or JS-rendered pages so the agent falls back to the PDF route.
- **`web2pdf.py`** — Renders a URL to PDF using a throwaway [Gotenberg](https://gotenberg.dev/) docker container. Supports a `WAIT_DELAY` env var for slow / JS-heavy pages.
- **`pdf2txt.py`** — Extracts plain text from a PDF.
- **`checkclean.py`** — Verifies the LLM reformat: fails if the cleaned text contains words absent from the raw text (rewriting) or retains too little of it (silent truncation).
- **`tts.py`** — Synthesises speech with the [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) TTS model. Streams audio to disk paragraph by paragraph and pauses longer before section headings.
- **`tts_multivoice.py`** — Renders dialogue transcripts (`[HOST]` / `[GUEST]`-tagged paragraphs) with a distinct voice per speaker.
- **`wav2m4a.py`** — Masters the audio (voice EQ, compression, two-pass loudness normalization to −16 LUFS) and encodes WAV to M4A with `ffmpeg`, embedding title, artist, album, date, description, and genre metadata.

The four LLM-driven steps use the prompts/data in `text-to-podcast/assets/`:

- **`reformat-prompt.md`** — Rules for removing page chrome and rejoining PDF column-wrap line breaks without paraphrasing or reordering body content.
- **`expand-prompt.md`** + **`expand-allowlist.json`** — Rules + the permitted `from→to` expansion set for the `llm-expand` slot, enforced by `verify-expand`.
- **`tag-dialogue-prompt.md`** — Rules for filling `speaker: "?"` slots in `<slug>.tags.json` (a constrained choice, not a rewrite).
- **`metadata-prompt.md`** + **`metadata-schema.json`** — Rules for extracting `title`, `artist`, `description`, and `date` as a single JSON object, plus the JSON Schema enforced by the `claude` adapter's `--json-schema` flag.

## Example prompts

> Turn this Simon Willison post into an M4A I can listen to in my podcast app: https://simonwillison.net/2026/feb/14/the-mythical-agent-month/

> I have a PDF of a long research paper, can you produce a podcast version with proper metadata?

> Here's a plain-text file of an essay — turn it into a podcast episode: notes.txt

> Convert the cleaned-up article in `article.clean.txt` to speech using the male voice.

> Turn this interview transcript into a podcast with a different voice for each speaker.

Multi-voice is **declared upfront, not auto-detected** — say so in your prompt so the agent passes `--dialogue` (and optionally `--voice-map`) to `plan`. The more specific you are about speakers and voices, the less the agent defaults:

> This transcript is a two-person dialogue — render it multi-voice, a different voice for each speaker.

> It's an interview with a host and a guest. Make the host female and the guest male.

> This is a panel with three speakers: ALICE, BOB, and CAROL. Use ALICE=female, BOB=male, CAROL=female.

> Turn this Q&A transcript into a podcast. The speakers are labelled INTERVIEWER and CANDIDATE in the text — give INTERVIEWER the British male voice and CANDIDATE the American female voice.

If you only say "different voice for each speaker" without naming them, the agent runs `plan --dialogue` with the default `HOST=female, GUEST=male` voice map and prints a non-blocking notice; `tag-dialogue` re-extracts the actual `Label:` speakers from the transcript later, so the placeholder names don't have to match the labels verbatim — only the voice ids (`female`/`male`/Kokoro ids) are carried through to synthesis.

> Generate the cover-text metadata for this article and package the WAV I already have into an M4A.

## Troubleshooting

- **`espeak-ng` not found** — Kokoro needs it for phonemization. `brew install espeak-ng`.
- **`docker` not found** — only needed for the URL → PDF fallback. If `web2txt.py` succeeds, or you already have a PDF or text, it's never used.
- **`ffmpeg` not found** — `brew install ffmpeg`.
- **Page loaded blank in the PDF fallback** — bump `WAIT_DELAY` (e.g. `WAIT_DELAY=15s uv run --script scripts/web2pdf.py …`).
- **Robotic prosody** — try `--voice male` or nudge `--speed` down to `0.95`.
- **Mode 1 `claude` says "Not logged in"** — `--bare` requires `ANTHROPIC_API_KEY`, not an OAuth login. Set the key or switch to `--llm pi` / `--llm opencode`.
- **`verify-expand` rejects the expanded text** — it flags missing content tokens, introduced `Speaker:` labels, or paragraph/sentence-count drops. Re-run `llm-expand` for the failing chunk (one retry, then `human`); if the allowlist is too strict, loosen `assets/expand-allowlist.json`.
- **`tag-dialogue` says `voices.json` not found** — you forgot `--dialogue` on `plan`. Re-run `plan --dialogue [--voice-map ...]`.

The per-step recovery guide lives in [SKILL.md](text-to-podcast/SKILL.md#troubleshooting).

## Acknowledgements

- [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) by hexgrad — the TTS model that does the heavy lifting in `scripts/tts.py`.
- [trafilatura](https://trafilatura.readthedocs.io/) — the article extractor behind `scripts/web2txt.py`.
- [Gotenberg](https://gotenberg.dev/) — the headless Chromium / LibreOffice service that `scripts/web2pdf.py` drives for URL → PDF rendering.

## License

[MIT](LICENSE)