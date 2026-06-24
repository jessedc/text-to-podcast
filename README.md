# Text to Podcast Agent Skill

An agent skill and workflow that generates high quality, mastered `.m4a` podcast episodes with embeded date, title, artist and description meta data from URLs, PDFs or plain text files.

## Where Files Live

The skill itself lives in the [`text-to-podcast/`](text-to-podcast/) subdirectory of this repo, which contains **7 Python scripts** in `text-to-podcast/scripts/` and **2 LLM prompts** in `text-to-podcast/assets/`:

| Directory | Contents |
|-----------|----------|
| `text-to-podcast/scripts/` | `web2txt.py` (URL→text), `web2pdf.py` (URL→PDF fallback), `pdf2txt.py` (PDF→text), `checkclean.py` (reformat verification), `tts.py` (text→speech), `tts_multivoice.py` (dialogue→speech), `wav2m4a.py` (WAV→M4A) |
| `text-to-podcast/assets/` | `reformat-prompt.md` (chrome removal rules), `metadata-prompt.md` (metadata extraction rules) |
| `text-to-podcast/SKILL.md` | The agent skill instructions (frontmatter + pipeline steps) |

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

## Using this skill

The skill is called Text to Podcast, and can be triggered in Claude Code:

> /text-to-podcast

The skill walks the agent through a six-step pipeline:

1. **URL → raw text** — Extracts the article straight from the HTML (fast path). Falls back to rendering the page with a throwaway Gotenberg container (1b) plus PDF text extraction (2) for paywalled or JS-heavy pages
2. **PDF → raw text** — Extracts text from the PDF
3. **LLM reformat** — Strips page chrome and rejoins column-wrap line breaks while preserving body prose verbatim, then verifies the result mechanically with `checkclean.py`
4. **Text → WAV** — Synthesises speech with Kokoro-82M; dialogue transcripts can be rendered with a distinct voice per speaker
5. **LLM metadata extraction** — Pulls a `{title, artist, description, date}` JSON object from the cleaned text
6. **WAV → M4A** — Masters the audio to podcast loudness and packages it with metadata for podcast players

If you already have a PDF, start at step 2. If you already have plain text, start at step 3.

You can also trigger the skill using natural language:

> Use the Text to Podcast skill to turn this article into a podcast episode.

## How It Works

Seven Python scripts (run with `uv`, dependencies declared inline via PEP 723), all under `text-to-podcast/scripts/`:

- **`text-to-podcast/scripts/web2txt.py`** — Extracts an article from a URL straight to text with [trafilatura](https://trafilatura.readthedocs.io/), prepending the discovered title, byline, and date. Exits 1 on paywalled or JS-rendered pages so the agent falls back to the PDF route.
- **`text-to-podcast/scripts/web2pdf.py`** — Renders a URL to PDF using a throwaway [Gotenberg](https://gotenberg.dev/) docker container. Supports a `WAIT_DELAY` env var for slow / JS-heavy pages.
- **`text-to-podcast/scripts/pdf2txt.py`** — Extracts plain text from a PDF.
- **`text-to-podcast/scripts/checkclean.py`** — Verifies the LLM reformat: fails if the cleaned text contains words absent from the raw text (rewriting) or retains too little of it (silent truncation).
- **`text-to-podcast/scripts/tts.py`** — Synthesises speech with the [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) TTS model. Streams audio to disk paragraph by paragraph and pauses longer before section headings.
- **`text-to-podcast/scripts/tts_multivoice.py`** — Renders dialogue transcripts (`[HOST]` / `[GUEST]`-tagged paragraphs) with a distinct voice per speaker.
- **`text-to-podcast/scripts/wav2m4a.py`** — Masters the audio (voice EQ, compression, two-pass loudness normalization to −16 LUFS) and encodes WAV to M4A with `ffmpeg`, embedding title, artist, album, date, description, and genre metadata.

The two LLM-driven steps (reformat and metadata extraction) are handled by the agent itself, using the prompts in `text-to-podcast/assets/`:

- **`text-to-podcast/assets/reformat-prompt.md`** — Rules for removing page chrome and rejoining PDF column-wrap line breaks without paraphrasing or reordering body content.
- **`text-to-podcast/assets/metadata-prompt.md`** — Rules for extracting `title`, `artist`, `description`, and `date` as a single JSON object.

## Example prompts

> Turn this Simon Willison post into an M4A I can listen to in my podcast app: https://simonwillison.net/2026/feb/14/the-mythical-agent-month/

> I have a PDF of a long research paper, can you produce a podcast version with proper metadata?

> Convert the cleaned-up article in `article.clean.txt` to speech using the male voice.

> Turn this interview transcript into a podcast with a different voice for each speaker.

> Generate the cover-text metadata for this article and package the WAV I already have into an M4A.

## Troubleshooting

- **`espeak-ng` not found** — Kokoro needs it for phonemization. `brew install espeak-ng`.
- **`docker` not found** — only needed for the URL → PDF fallback. If `web2txt.py` succeeds, or you already have a PDF or text, it's never used.
- **`ffmpeg` not found** — `brew install ffmpeg`.
- **Page loaded blank in the PDF fallback** — bump `WAIT_DELAY` (e.g. `WAIT_DELAY=15s uv run --script scripts/web2pdf.py …`).
- **Robotic prosody** — try `--voice male` or nudge `--speed` down to `0.95`.

The per-step recovery guide lives in [SKILL.md](text-to-podcast/SKILL.md#troubleshooting).

## Acknowledgements

- [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) by hexgrad — the TTS model that does the heavy lifting in `scripts/tts.py`.
- [trafilatura](https://trafilatura.readthedocs.io/) — the article extractor behind `scripts/web2txt.py`.
- [Gotenberg](https://gotenberg.dev/) — the headless Chromium / LibreOffice service that `scripts/web2pdf.py` drives for URL → PDF rendering.

## License

[MIT](LICENSE)
