"""Unit tests for podcast.py — the deterministic orchestrator.

Pure helpers are exercised directly. Subprocess-backed commands (fetch, verify,
assemble) are driven through an injectable `runner=` fakes so no `uv` or leaf
script ever runs here.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import podcast
import pytest

# ─── classify_input ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "arg,expected",
    [
        ("https://example.com/post", "url"),
        ("http://site.org/a/b/c", "url"),
        ("HTTPS://Mixed.Case/x", "url"),
        ("paper.pdf", "pdf"),
        ("PAPER.PDF", "pdf"),
        ("/tmp/foo.txt", "text"),
        ("some bare title", "text"),
    ],
)
def test_classify_input(arg, expected, tmp_path):
    if expected == "text" and "/" in arg:
        # make the path real so magic-byte sniff doesn't raise
        (tmp_path / "foo.txt").write_text("hello")
        arg = str(tmp_path / "foo.txt")
    assert podcast.classify_input(arg) == expected


def test_classify_pdf_by_magic_bytes(tmp_path):
    f = tmp_path / "weird-name.bin"
    f.write_bytes(b"%PDF-1.4\nstuff")
    assert podcast.classify_input(str(f)) == "pdf"


def test_classify_missing_pdf_treated_as_pdf_by_suffix():
    # suffix wins; we never need to open the file to classify a .pdf
    assert podcast.classify_input("/nonexistent/missing.pdf") == "pdf"


# ─── slugify_source ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "src,expect",
    [
        (
            "https://example.com/posts/the-mythical-agent-month",
            "example-com-posts-the-mythical-agent-month",
        ),
        ("article.pdf", "article"),
        ("My Article Title!", "my-article-title"),
        ("", "podcast"),
    ],
)
def test_slugify_source(src, expect):
    assert podcast.slugify_source(src) == expect


def test_slugify_truncates_long_urls():
    long = "https://example.com/" + "a" * 200
    assert len(podcast.slugify_source(long)) <= 80


# ─── chunk_text ──────────────────────────────────────────────────────────


def test_chunk_text_small_input_single_chunk():
    text = "one paragraph\n\ntwo paragraph"
    assert podcast.chunk_text(text, max_words=2500) == [text]


def test_chunk_text_splits_at_paragraph_boundaries():
    # 10 paragraphs × 1000 words each; max 2500 → 2 paras/chunk → 5 chunks.
    paras = [" ".join([f"w{i}"] * 1000) for i in range(10)]
    text = "\n\n".join(paras)
    chunks = podcast.chunk_text(text, max_words=2500)
    assert len(chunks) == 5
    for c in chunks:
        assert len(c.split()) <= 2500
    # lossless round-trip (chunk boundaries land on paragraph boundaries)
    assert "\n\n".join(chunks) == text


def test_chunk_text_oversize_paragraph_kept_whole():
    big = " ".join(["w"] * 5000)  # one giant paragraph, no blank lines
    assert podcast.chunk_text(big, max_words=2500) == [big]


def test_chunk_text_no_empty_chunks():
    chunks = podcast.chunk_text("a\n\nb\n\nc", max_words=1)
    assert all(c.strip() for c in chunks)
    assert len(chunks) == 3


def test_needs_chunking_threshold():
    assert not podcast.needs_chunking(3000)
    assert podcast.needs_chunking(3001)


# ─── detect_dialogue ─────────────────────────────────────────────────────

DIALOGUE = """
Interviewer: Tell me about a time you led a project.

Candidate: Last year I shipped a platform redesign.

Interviewer: What was the outcome?

Candidate: We cut latency by 40%.
"""

PROSE = """
This is just an article. It has sentences: like this one.
And another: with colons too. But not speaker labels really.
"""


def test_detect_dialogue_positive():
    info = podcast.detect_dialogue(DIALOGUE)
    assert info["dialogue"] is True
    assert set(info["speakers"]) == {"Interviewer", "Candidate"}
    assert info["turns"] == 4
    assert info["suggested_voices"]["Interviewer"] == "female"
    assert info["suggested_voices"]["Candidate"] == "male"


def test_detect_dialogue_negative_prose():
    info = podcast.detect_dialogue(PROSE)
    assert info["dialogue"] is False


def test_detect_dialogue_single_speaker_not_dialogue():
    text = "Narrator: line one.\n\nNarrator: line two.\n\nNarrator: line three."
    assert podcast.detect_dialogue(text)["dialogue"] is False


def test_detect_dialogue_too_few_turns():
    text = "A: hi\n\nB: hello"
    assert podcast.detect_dialogue(text)["dialogue"] is False


# ─── scan_expansions ──────────────────────────────────────────────────────


def test_scan_expansions_finds_glued_units():
    text = "We hit 190GW and 35ms latency."
    cands = {(c["match"], c["suggestion"]) for c in podcast.scan_expansions(text)}
    assert ("190GW", "190 gigawatts") in cands
    assert ("35ms", "35 milliseconds") in cands


def test_scan_expansions_quarter_initialism():
    cands = {
        (c["match"], c["suggestion"])
        for c in podcast.scan_expansions("Revenue up in Q1 2028.")
    }
    assert ("Q1 2028", "the first quarter of 2028") in cands


def test_scan_expansions_acronym_and_symbols():
    cands = {
        (c["match"], c["suggestion"])
        for c in podcast.scan_expansions("YoY growth, A & B, ±0.5")
    }
    assert ("YoY", "year over year") in cands
    assert ("&", "and") in cands
    assert ("±", "plus or minus") in cands


def test_scan_expansions_line_numbers_increase():
    text = "line one ~50\n\nline two 4TB\n\nline three Q2 2029"
    lines = [c["line"] for c in podcast.scan_expansions(text)]
    assert lines == sorted(lines)


def test_scan_expansions_clean_text_yields_nothing():
    assert podcast.scan_expansions("This is plain prose with nothing tricky.") == []


# ─── pick_tts_source ──────────────────────────────────────────────────────


def test_pick_tts_source_prefers_expansion_file(tmp_path):
    slug = "x"
    (tmp_path / f"{slug}.tts.txt").write_text("expanded")
    (tmp_path / f"{slug}.clean.txt").write_text("clean")
    out = podcast.pick_tts_source(slug, tmp_path)
    assert out["used_expansion_file"] is True
    assert out["source"].endswith("x.tts.txt")


def test_pick_tts_source_falls_back_to_clean(tmp_path):
    slug = "x"
    (tmp_path / f"{slug}.clean.txt").write_text("clean")
    out = podcast.pick_tts_source(slug, tmp_path)
    assert out["used_expansion_file"] is False
    assert out["source"].endswith("x.clean.txt")


# ─── finalize_metadata ───────────────────────────────────────────────────


def test_finalize_metadata_empty_date_becomes_today(tmp_path):
    meta = json.dumps({"title": "T", "artist": "A", "description": "d", "date": ""})
    out = podcast.finalize_metadata(meta, "slug", tmp_path)
    from datetime import date

    assert out["metadata"]["date"] == date.today().isoformat()


def test_finalize_metadata_short_description_inline(tmp_path):
    meta = json.dumps(
        {"title": "T", "artist": "A", "description": "short", "date": "2024-01-01"}
    )
    out = podcast.finalize_metadata(meta, "slug", tmp_path)
    assert out["description_file"] is None
    assert "--description" in out["wav2m4a_argv"]
    assert "--description-file" not in out["wav2m4a_argv"]


def test_finalize_metadata_long_description_writes_file(tmp_path):
    desc = "x" * 600
    meta = json.dumps(
        {"title": "T", "artist": "A", "description": desc, "date": "2024-01-01"}
    )
    out = podcast.finalize_metadata(meta, "slug", tmp_path)
    assert out["description_file"] is not None
    assert Path(out["description_file"]).read_text() == desc
    assert "--description-file" in out["wav2m4a_argv"]
    assert "--description" not in out["wav2m4a_argv"]


def test_finalize_metadata_defaults_title_to_slug(tmp_path):
    meta = json.dumps({"title": "", "artist": "", "description": "", "date": ""})
    out = podcast.finalize_metadata(meta, "myslug", tmp_path)
    assert out["metadata"]["title"] == "myslug"
    assert out["metadata"]["artist"] == "Unknown"


# ─── subprocess wrappers (faked) ──────────────────────────────────────────


class FakeRunner:
    """Records calls and delegates to per-script behaviors."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.behaviors: dict[str, callable] = {}

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        # argv[3] is the script path for our uv invocations.
        name = Path(argv[3]).name if len(argv) > 3 and "uv" in argv[0] else None
        fn = self.behaviors.get(name)
        return fn(argv) if fn else subprocess.CompletedProcess(argv, 0)

    @staticmethod
    def ok(argv):
        return subprocess.CompletedProcess(argv, 0)


def test_fetch_fast_path(tmp_path):
    slug = "art"
    runner = FakeRunner()

    def web2txt(argv):
        # web2txt.py  <url> <out>  → write the raw file
        Path(argv[5]).write_text("a " * 500, encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0)

    runner.behaviors["web2txt.py"] = web2txt

    out = podcast.fetch("https://ex.com/a", slug, tmp_path, runner=runner)
    assert out["stage"] == "raw"
    assert out["source"] == "web"
    assert out["word_count"] == 500
    assert out["needs_chunking"] is False
    assert out["next"]["action"] == "llm-reformat"
    assert len(runner.calls) == 1


def test_fetch_falls_back_to_pdf(tmp_path):
    slug = "art"
    runner = FakeRunner()
    raw = tmp_path / f"{slug}.raw.txt"
    pdf = tmp_path / f"{slug}.pdf"

    def web2txt(argv):
        return subprocess.CompletedProcess(argv, 1)  # fail fast path

    def web2pdf(argv):
        pdf.write_bytes(b"%PDF-1.4")
        return subprocess.CompletedProcess(argv, 0)

    def pdf2txt(argv):
        # argv = [..., pdf2txt.py, in.pdf, out.txt]
        raw.write_text("extracted text from pdf", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0)

    runner.behaviors = {
        "web2txt.py": web2txt,
        "web2pdf.py": web2pdf,
        "pdf2txt.py": pdf2txt,
    }

    out = podcast.fetch("https://ex.com/js-heavy", slug, tmp_path, runner=runner)
    assert out["source"] == "pdf-fallback"
    assert raw.exists()
    names = [Path(c[3]).name for c in runner.calls]
    assert names == ["web2txt.py", "web2pdf.py", "pdf2txt.py"]


def test_fetch_both_paths_fail(tmp_path):
    runner = FakeRunner()
    runner.behaviors = {
        "web2txt.py": lambda a: subprocess.CompletedProcess(a, 1),
        "web2pdf.py": lambda a: subprocess.CompletedProcess(a, 1),
    }
    out = podcast.fetch("https://ex.com/x", "s", tmp_path, runner=runner)
    assert out["ok"] is False
    assert out["next"]["action"] == "human"


def test_ingest_text_copies(tmp_path):
    src = tmp_path / "in.txt"
    src.write_text("plain text here", encoding="utf-8")
    out = podcast.ingest(str(src), "slug", tmp_path)
    assert out["source"] == "text-input"
    assert (tmp_path / "slug.raw.txt").read_text() == "plain text here"


def test_verify_ok_advances_to_apply_expansions():
    runner = FakeRunner()
    runner.behaviors["checkclean.py"] = FakeRunner.ok
    out = podcast.verify("a.raw.txt", "a.clean.txt", slug="a", runner=runner)
    assert out["ok"] is True
    assert out["next"]["action"] == "cli"
    assert "apply-expansions" in out["next"]["command"]


def test_verify_derives_slug_from_clean_when_none():
    runner = FakeRunner()
    runner.behaviors["checkclean.py"] = FakeRunner.ok
    out = podcast.verify("a.raw.txt", "a.clean.txt", runner=runner)
    assert out["slug"] == "a"
    assert "apply-expansions a" in out["next"]["command"]


def test_verify_fail_points_back_to_reformat():
    runner = FakeRunner()
    runner.behaviors["checkclean.py"] = lambda a: subprocess.CompletedProcess(
        a, 1, stderr="FAIL: novel words"
    )
    out = podcast.verify("a.raw.txt", "a.clean.txt", slug="a", runner=runner)
    assert out["ok"] is False
    assert out["next"]["action"] == "llm-reformat"


# ─── chunk / merge round-trip ─────────────────────────────────────────────


def test_chunk_then_merge_roundtrips(tmp_path):
    # 5 paragraphs × 1200 words; max 2500 → 2 paras/chunk → 3 chunks.
    paras = [" ".join([f"para{i}"] * 1200) for i in range(5)]
    text = "\n\n".join(paras)
    raw = tmp_path / "art.raw.txt"
    raw.write_text(text, encoding="utf-8")

    chunked = podcast.chunk_command(str(raw), max_words=2500, dir_=tmp_path)
    assert chunked["stage"] == "chunked"
    assert chunked["chunks"] == 3
    assert all(Path(c).exists() for c in chunked["produced"])

    # simulate the LLM reformat: copy each raw chunk to its clean counterpart
    p = podcast.paths("art", tmp_path)
    for i in range(1, chunked["chunks"] + 1):
        p.clean_chunk(i).write_text(p.raw_chunk(i).read_text(), encoding="utf-8")

    merged = podcast.merge_chunks("art", tmp_path)
    assert merged["stage"] == "clean"
    assert p.clean.exists()
    assert p.clean.read_text().strip() == text


def test_merge_chunks_none_found(tmp_path):
    out = podcast.merge_chunks("missing", tmp_path)
    assert out["ok"] is False


# ─── detect-dialogue command ─────────────────────────────────────────────


def test_detect_dialogue_command_negative(tmp_path):
    clean = tmp_path / "x.clean.txt"
    clean.write_text("Just an ordinary article.\n\nWith two paragraphs.")
    out = podcast.detect_dialogue_command(str(clean))
    assert out["dialogue"] is False
    assert out["next"]["action"] == "cli"


def test_detect_dialogue_command_positive(tmp_path):
    clean = tmp_path / "x.clean.txt"
    clean.write_text(DIALOGUE)
    out = podcast.detect_dialogue_command(str(clean))
    assert out["dialogue"] is True
    assert out["next"]["action"] == "human"


# ─── assemble ─────────────────────────────────────────────────────────────


def _setup_assemble_inputs(slug, tmp_path):
    (tmp_path / f"{slug}.wav").write_bytes(b"WAV")
    meta = {"title": "T", "artist": "A", "description": "short", "date": "2024-05-01"}
    (tmp_path / f"{slug}.meta.json").write_text(json.dumps(meta))


def test_assemble_success_and_cleanup(tmp_path):
    slug = "ep"
    _setup_assemble_inputs(slug, tmp_path)
    runner = FakeRunner()
    runner.behaviors["wav2m4a.py"] = lambda a: subprocess.CompletedProcess(a, 0)

    out = podcast.assemble(slug, dir_=tmp_path, runner=runner)
    assert out["stage"] == "done"
    assert out["next"]["action"] == "done"
    assert not (tmp_path / f"{slug}.wav").exists()
    assert not (tmp_path / f"{slug}.meta.json").exists()


def test_assemble_keep_preserves_intermediates(tmp_path):
    slug = "ep"
    _setup_assemble_inputs(slug, tmp_path)
    runner = FakeRunner()
    runner.behaviors["wav2m4a.py"] = lambda a: subprocess.CompletedProcess(a, 0)

    out = podcast.assemble(slug, keep=True, dir_=tmp_path, runner=runner)
    assert out["kept_intermediates"] is True
    assert (tmp_path / f"{slug}.wav").exists()


def test_assemble_missing_meta_fails(tmp_path):
    slug = "ep"
    (tmp_path / f"{slug}.wav").write_bytes(b"WAV")
    out = podcast.assemble(slug, dir_=tmp_path)
    assert out["ok"] is False
    assert "metadata not found" in out["reason"]


def test_assemble_missing_wav_fails(tmp_path):
    slug = "ep"
    (tmp_path / f"{slug}.meta.json").write_text(
        json.dumps({"title": "T", "date": "2024-01-01"})
    )
    out = podcast.assemble(slug, dir_=tmp_path)
    assert out["ok"] is False
    assert "WAV not found" in out["reason"]


def test_assemble_long_description_routes_to_file(tmp_path):
    slug = "ep"
    (tmp_path / f"{slug}.wav").write_bytes(b"WAV")
    meta = {"title": "T", "artist": "A", "description": "y" * 600, "date": ""}
    (tmp_path / f"{slug}.meta.json").write_text(json.dumps(meta))
    runner = FakeRunner()
    runner.behaviors["wav2m4a.py"] = lambda a: subprocess.CompletedProcess(a, 0)

    out = podcast.assemble(slug, dir_=tmp_path, runner=runner)
    assert out["stage"] == "done"
    argv_seen = runner.calls[-1]
    assert "--description-file" in argv_seen
    assert "--description" not in argv_seen
    # today's date substituted for empty
    from datetime import date

    assert "--date" in argv_seen
    assert date.today().isoformat() in argv_seen


# ─── prerequisites ──────────────────────────────────────────────────────


def _which_factory(available: set[str]):
    """Return a shutil.which replacement that resolves only `available` tools."""

    def _which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in available else None

    return _which


_ALL_TOOLS = {"uv", "ffmpeg", "espeak-ng", "docker"}


def test_check_prerequisites_all_present(monkeypatch):
    monkeypatch.setattr(podcast.shutil, "which", _which_factory(_ALL_TOOLS))
    out = podcast.check_prerequisites("url")
    assert out["ok"] is True
    assert set(out["present"]) == _ALL_TOOLS
    assert out["missing_required"] == [] and out["missing_optional"] == []


def test_check_prerequisites_missing_required_blocks(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory({"uv", "espeak-ng", "docker"})
    )
    out = podcast.check_prerequisites("url")
    assert out["ok"] is False
    assert [m["tool"] for m in out["missing_required"]] == ["ffmpeg"]
    assert out["hint"] == "brew install ffmpeg"


def test_check_prerequisites_docker_optional_for_url(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory({"uv", "ffmpeg", "espeak-ng"})
    )
    out = podcast.check_prerequisites("url")
    assert out["ok"] is True  # docker is optional, not required
    assert [m["tool"] for m in out["missing_optional"]] == ["docker"]


def test_check_prerequisites_docker_omitted_for_pdf(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory({"uv", "ffmpeg", "espeak-ng"})
    )
    out = podcast.check_prerequisites("pdf")
    # docker isn't relevant for PDF inputs → not in any list
    assert "docker" not in out["present"]
    assert out["missing_optional"] == []
    assert out["missing_required"] == []
    assert out["ok"] is True


def test_check_prerequisites_no_input_includes_docker_optional(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory({"uv", "ffmpeg", "espeak-ng"})
    )
    out = podcast.check_prerequisites(None)
    assert out["ok"] is True
    assert [m["tool"] for m in out["missing_optional"]] == ["docker"]


# ─── plan ─────────────────────────────────────────────────────────────────


def test_plan_url_input(monkeypatch):
    monkeypatch.setattr(podcast.shutil, "which", _which_factory(_ALL_TOOLS))
    out = podcast.plan("https://example.com/post")
    assert out["input_type"] == "url"
    assert out["slug"]
    assert out["prerequisites"]["ok"] is True
    names = [s["name"] for s in out["stages"]]
    assert names == [
        "fetch-or-ingest",
        "reformat",
        "verify",
        "expand",
        "expand-verify",
        "detect-dialogue",
        "tts",
        "metadata",
        "assemble",
    ]
    assert out["stages"][1]["kind"] == "llm"
    assert out["stages"][2]["kind"] == "cli"
    assert out["stages"][3]["name"] == "expand"
    assert out["stages"][3]["kind"] == "cli"  # expansion is deterministic now
    assert out["stages"][3]["then"] == "podcast.py verify-expansions " + out["slug"]
    assert out["stages"][7]["kind"] == "llm"  # metadata
    assert out["next"]["action"] == "cli"
    assert "fetch" in out["next"]["command"]


def test_plan_pdf_input_routes_to_ingest(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory({"uv", "ffmpeg", "espeak-ng"})
    )
    out = podcast.plan("paper.pdf")
    assert out["input_type"] == "pdf"
    assert out["prerequisites"]["ok"] is True  # docker not required for PDF
    assert out["next"]["action"] == "cli"
    assert "ingest" in out["next"]["command"]


def test_plan_blocks_on_missing_required(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory({"uv", "espeak-ng", "docker"})
    )
    out = podcast.plan("https://example.com/post")
    assert out.get("ok") is False
    assert out["prerequisites"]["ok"] is False
    assert out["next"]["action"] == "human"
    assert "brew install ffmpeg" in out["next"]["hint"]
    # stages still listed for inspection even when blocked
    assert out["stages"]


def test_plan_proceeds_when_only_docker_missing(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory({"uv", "ffmpeg", "espeak-ng"})
    )
    out = podcast.plan("https://example.com/post")
    assert out.get("ok", True) is True
    assert out["next"]["action"] == "cli"  # docker optional → not blocked


# ─── scan_expansions offsets ─────────────────────────────────────────────


def test_scan_expansions_emits_offsets_for_apply():
    text = "We hit 190GW and 35ms."
    cands = podcast.scan_expansions(text)
    by_match = {c["match"]: c for c in cands}
    assert by_match["190GW"]["start"] == text.index("190GW")
    assert by_match["190GW"]["end"] == text.index("190GW") + len("190GW")
    assert by_match["35ms"]["start"] == text.index("35ms")


# ─── Paths.tagged / tags_json ─────────────────────────────────────────────


def test_paths_tagged_and_tags_json():
    p = podcast.paths("x", "/tmp")
    assert p.tags_json.name == "x.tags.json"
    assert p.tagged.name == "x.tagged.txt"


# ─── apply_expansions ────────────────────────────────────────────────────


def test_apply_expansions_applies_all_candidates(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("We hit 190GW and 35ms.")
    out = podcast.apply_expansions("x", tmp_path)
    assert out["stage"] == "tts"
    assert out["applied"] == 2
    assert p.tts.read_text() == "We hit 190 gigawatts and 35 milliseconds."
    assert out["next"]["command"] == "podcast.py verify-expansions x"


def test_apply_expansions_no_candidates_writes_verbatim_copy(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("Plain prose, nothing tricky.")
    out = podcast.apply_expansions("x", tmp_path)
    assert out["applied"] == 0
    assert p.tts.read_text() == "Plain prose, nothing tricky."


def test_apply_expansions_missing_clean_fails(tmp_path):
    out = podcast.apply_expansions("x", tmp_path)
    assert out["ok"] is False
    assert "not found" in out["reason"]


# ─── verify_expansions ──────────────────────────────────────────────────────


def test_verify_expansions_pass_when_match(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("190GW and Q1 2028.")
    podcast.apply_expansions("x", tmp_path)
    out = podcast.verify_expansions("x", tmp_path)
    assert out["ok"] is True
    assert "detect-dialogue" in out["next"]["command"]


def test_verify_expansions_fail_when_tts_diverges(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("190GW here.")
    podcast.apply_expansions("x", tmp_path)
    # tamper
    p.tts.write_text("Someone edited this.")
    out = podcast.verify_expansions("x", tmp_path)
    assert out["ok"] is False
    assert "diverges" in out["reason"]
    assert "apply-expansions" in out["next"]["hint"]


def test_verify_expansions_missing_files_fail(tmp_path):
    out = podcast.verify_expansions("x", tmp_path)
    assert out["ok"] is False


# ─── tag_dialogue ──────────────────────────────────────────────────────────


ALL_LABELED = (
    "Interviewer: Q1?\n\n"
    "Candidate: A1.\n\n"
    "Interviewer: Q2?\n\n"
    "Candidate: A2.\n\n"
    "Interviewer: Q3?\n\n"
    "Candidate: A3."
)


WITH_HOLES = (
    "Interviewer: Q1?\n\n"
    "Candidate: A1.\n\n"
    "An unlabeled paragraph — this becomes a hole.\n\n"
    "Interviewer: Q2?\n\n"
    "Candidate: A2."
)


def test_tag_dialogue_no_holes_when_all_labeled(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text(ALL_LABELED)
    out = podcast.tag_dialogue("x", tmp_path)
    assert out["dialogue"] is True
    assert out["holes"] == []
    assert out["next"]["action"] == "cli"
    assert out["next"]["command"] == "podcast.py merge-tags x"
    payload = json.loads(p.tags_json.read_text())
    assert payload["speakers"] == ["Interviewer", "Candidate"]
    assert all(a["speaker"] != "?" for a in payload["assignments"])


def test_tag_dialogue_records_holes_for_unlabeled_paragraphs(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text(WITH_HOLES)
    out = podcast.tag_dialogue("x", tmp_path)
    assert out["dialogue"] is True
    assert out["holes"] == [2]
    assert out["next"]["action"] == "llm-tag-dialogue"
    assert out["next"]["then"] == "podcast.py merge-tags x"
    payload = json.loads(p.tags_json.read_text())
    assert payload["assignments"][2]["speaker"] == "?"
    assert "text_preview" in payload["assignments"][2]


def test_tag_dialogue_fails_when_not_dialogue(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("Just an article, nothing to tag here.")
    out = podcast.tag_dialogue("x", tmp_path)
    assert out["ok"] is False
    assert "not dialogue" in out["reason"]


def test_tag_dialogue_prefers_tts_txt_as_source(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.tts.write_text(ALL_LABELED)  # expanded source
    podcast.tag_dialogue("x", tmp_path)
    payload = json.loads(p.tags_json.read_text())
    assert payload["source"].endswith("x.tts.txt")


def test_tag_dialogue_missing_source_fails(tmp_path):
    out = podcast.tag_dialogue("x", tmp_path)
    assert out["ok"] is False


# ─── merge_tags ─────────────────────────────────────────────────────────────


def test_merge_tags_writes_tagged_file_with_known_speakers(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text(ALL_LABELED)
    podcast.tag_dialogue("x", tmp_path)
    out = podcast.merge_tags("x", tmp_path)
    assert out["produced"] == [str(p.tagged)]
    text = p.tagged.read_text()
    # Every paragraph begins with a [SPEAKER] tag; no `Speaker:` labels remain.
    for para in text.split("\n\n"):
        if not para.strip():
            continue
        assert para.startswith("[")
        assert not podcast._SPEAKER_RE.match(para)
    assert "[Interviewer] Q1?" in text
    assert "[Candidate] A1." in text


def test_merge_tags_fails_when_holes_unfilled(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text(WITH_HOLES)
    podcast.tag_dialogue("x", tmp_path)  # leaves index 2 as "?"
    out = podcast.merge_tags("x", tmp_path)
    assert out["ok"] is False
    assert "?" in out["reason"]
    assert "fill every" in out["next"]["hint"]


def test_merge_tags_fills_after_llm_assigns_holes(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text(WITH_HOLES)
    podcast.tag_dialogue("x", tmp_path)
    # simulate the LLM filling the single hole
    payload = json.loads(p.tags_json.read_text())
    payload["assignments"][2]["speaker"] = "Interviewer"
    p.tags_json.write_text(json.dumps(payload), encoding="utf-8")
    out = podcast.merge_tags("x", tmp_path)
    assert out.get("ok", True) is True
    assert "[Interviewer] An unlabeled" in p.tagged.read_text()


def test_merge_tags_missing_tags_json_fails(tmp_path):
    out = podcast.merge_tags("x", tmp_path)
    assert out["ok"] is False


# ─── verify_tags ──────────────────────────────────────────────────────────


def test_verify_tags_emits_multivoice_argv(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text(ALL_LABELED)
    podcast.tag_dialogue("x", tmp_path)
    podcast.merge_tags("x", tmp_path)
    out = podcast.verify_tags("x", tmp_path)
    assert out["ok"] is True
    cmd = out["next"]["command"]
    assert "tts_multivoice.py" in cmd
    assert "--voice Interviewer=female" in cmd
    assert "--voice Candidate=male" in cmd
    assert str(p.tagged) in cmd
    assert str(p.wav) in cmd


def test_verify_tags_rejects_unknown_speaker(tmp_path):
    p = podcast.paths("x", tmp_path)
    # Build a tags.json + tagged.txt by hand where tagged.txt uses a speaker
    # not in the known speakers set. (merge_tags would refuse to write this,
    # so we simulate the bad state directly.)
    p.tags_json.write_text(
        json.dumps(
            {
                "speakers": ["Interviewer", "Candidate"],
                "suggested_voices": {"Interviewer": "female", "Candidate": "male"},
                "source": str(p.clean),
                "assignments": [{"index": 0, "speaker": "Interviewer"}],
            }
        )
    )
    p.tagged.write_text("[Ghost] this speaker is not in the known set.\n")
    out = podcast.verify_tags("x", tmp_path)
    assert out["ok"] is False
    assert "unknown speaker" in out["reason"]


def test_verify_tags_rejects_residual_label(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text(ALL_LABELED)
    podcast.tag_dialogue("x", tmp_path)
    podcast.merge_tags("x", tmp_path)
    # hand-edit the tagged file to reintroduce a Speaker: label
    p.tagged.write_text("[Interviewer] Interviewer: still labelled here")
    out = podcast.verify_tags("x", tmp_path)
    assert out["ok"] is False


def test_verify_tags_missing_tagged_fails(tmp_path):
    out = podcast.verify_tags("x", tmp_path)
    assert out["ok"] is False
