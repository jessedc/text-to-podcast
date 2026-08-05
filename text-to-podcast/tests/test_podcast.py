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
    paras = [" ".join([f"w{i}"] * 1000) for i in range(10)]
    text = "\n\n".join(paras)
    chunks = podcast.chunk_text(text, max_words=2500)
    assert len(chunks) == 5
    for c in chunks:
        assert len(c.split()) <= 2500
    assert "\n\n".join(chunks) == text


def test_chunk_text_oversize_paragraph_kept_whole():
    big = " ".join(["w"] * 5000)
    assert podcast.chunk_text(big, max_words=2500) == [big]


def test_chunk_text_no_empty_chunks():
    chunks = podcast.chunk_text("a\n\nb\n\nc", max_words=1)
    assert all(c.strip() for c in chunks)
    assert len(chunks) == 3


def test_needs_chunking_threshold():
    assert not podcast.needs_chunking(3000)
    assert podcast.needs_chunking(3001)


# ─── _extract_speakers / parse_voice_map ─────────────────────────────────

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


def test_extract_speakers_distinct_first_seen_order():
    assert podcast._extract_speakers(DIALOGUE) == ["Interviewer", "Candidate"]


def test_extract_speakers_no_labels_empty():
    assert podcast._extract_speakers(PROSE) == []


def test_extract_speakers_repeated_label_not_duplicated():
    text = "Al: one\n\nAl: two\n\nBo: three"
    assert podcast._extract_speakers(text) == ["Al", "Bo"]


def test_parse_voice_map_basic():
    assert podcast.parse_voice_map("HOST=female,GUEST=male") == {
        "HOST": "female",
        "GUEST": "male",
    }


def test_parse_voice_map_none_or_empty():
    assert podcast.parse_voice_map(None) is None
    assert podcast.parse_voice_map("") is None


def test_parse_voice_map_malformed_raises():
    with pytest.raises(ValueError):
        podcast.parse_voice_map("HOST-female")
    with pytest.raises(ValueError):
        podcast.parse_voice_map("=female")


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

    runner.behaviors = {
        "web2txt.py": lambda a: subprocess.CompletedProcess(a, 1),
        "web2pdf.py": lambda a: (pdf.write_bytes(b"%PDF-1.4"), subprocess.CompletedProcess(a, 0))[1],
        "pdf2txt.py": lambda a: (raw.write_text("extracted text from pdf", encoding="utf-8"), subprocess.CompletedProcess(a, 0))[1],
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


def test_verify_ok_advances_to_expand():
    runner = FakeRunner()
    runner.behaviors["checkclean.py"] = FakeRunner.ok
    out = podcast.verify("a.raw.txt", "a.clean.txt", slug="a", runner=runner)
    assert out["ok"] is True
    assert out["next"]["action"] == "cli"
    assert "expand" in out["next"]["command"]  # not apply-expansions


def test_verify_derives_slug_from_clean_when_none():
    runner = FakeRunner()
    runner.behaviors["checkclean.py"] = FakeRunner.ok
    out = podcast.verify("a.raw.txt", "a.clean.txt", runner=runner)
    assert out["slug"] == "a"
    assert "expand a" in out["next"]["command"]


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
    paras = [" ".join([f"para{i}"] * 1200) for i in range(5)]
    text = "\n\n".join(paras)
    raw = tmp_path / "art.raw.txt"
    raw.write_text(text, encoding="utf-8")

    chunked = podcast.chunk_command(str(raw), max_words=2500, dir_=tmp_path)
    assert chunked["stage"] == "chunked"
    assert chunked["chunks"] == 3
    assert all(Path(c).exists() for c in chunked["produced"])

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


# ─── expand / merge-expand / verify-expand ───────────────────────────────


def test_expand_single_shot_emits_llm_expand(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("We hit 190GW and 35ms latency.")
    out = podcast.expand("x", tmp_path)
    assert out["next"]["action"] == "llm-expand"
    assert out["next"]["prompt"] == "assets/expand-prompt.md"
    assert out["next"]["inputs"] == [str(p.clean)]
    assert out["next"]["output"] == str(p.tts)
    assert out["next"]["then"] == "podcast.py verify-expand x"
    assert out["chunked"] is False


def test_expand_missing_clean_fails(tmp_path):
    out = podcast.expand("x", tmp_path)
    assert out["ok"] is False
    assert "not found" in out["reason"]


def test_expand_reuses_existing_clean_chunks(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("whole clean text")
    # simulate the chunked reformat path: clean.NNN exist
    p.clean_chunk(1).write_text("chunk one")
    p.clean_chunk(2).write_text("chunk two")
    out = podcast.expand("x", tmp_path)
    assert out["chunked"] is True
    assert out["chunks"] == 2
    assert out["next"]["inputs"] == [str(p.clean_chunk(1)), str(p.clean_chunk(2))]
    assert out["next"]["outputs"] == [str(p.tts_chunk(1)), str(p.tts_chunk(2))]
    assert out["next"]["then"] == "podcast.py merge-expand x"


def test_expand_chunks_large_clean_when_no_existing_chunks(tmp_path):
    p = podcast.paths("x", tmp_path)
    paras = [" ".join([f"w{i}"] * 1000) for i in range(5)]
    p.clean.write_text("\n\n".join(paras), encoding="utf-8")  # 5000 words
    out = podcast.expand("x", tmp_path)
    assert out["chunked"] is True
    assert p.existing_clean_chunks()  # expand created the clean.NNN files


def test_merge_expand_concatenates_and_routes_to_verify(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.tts_chunk(1).write_text("first expanded")
    p.tts_chunk(2).write_text("second expanded")
    out = podcast.merge_expand("x", tmp_path)
    assert out["stage"] == "tts"
    assert p.tts.exists()
    assert p.tts.read_text().strip() == "first expanded\n\nsecond expanded"
    assert out["next"]["command"] == "podcast.py verify-expand x"


def test_merge_expand_no_chunks_fails(tmp_path):
    out = podcast.merge_expand("x", tmp_path)
    assert out["ok"] is False


def _write_clean_and_tts(tmp_path, clean, tts):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text(clean)
    p.tts.write_text(tts)
    return p


def test_verify_expand_happy_path_allowlist_explained(tmp_path):
    clean = "We generated 190GW and a 35ms latency budget."
    tts = "We generated 190 gigawatts and a 35 milliseconds latency budget."
    _write_clean_and_tts(tmp_path, clean, tts)
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is True
    assert out["next"]["action"] == "cli"
    # single-voice: routes to pick-tts-source (no voices.json)
    assert "pick-tts-source" in out["next"]["command"]


def test_verify_expand_missing_content_token_fails(tmp_path):
    clean = "The quick brown fox jumps over the lazy dog repeatedly."
    tts = "The quick brown fox jumps over the lazy dog."  # "repeatedly" dropped
    _write_clean_and_tts(tmp_path, clean, tts)
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is False
    assert "repeatedly" in out["reason"]
    assert out["next"]["action"] == "llm-expand"
    assert out["next"]["retry_count"] == 1
    assert out["next"]["then"].startswith("podcast.py verify-expand x --retry-count 1")


def test_verify_expand_introduced_speaker_label_fails(tmp_path):
    clean = "An ordinary paragraph with no speaker labels here."
    tts = "Host: An ordinary paragraph with no speaker labels here."
    _write_clean_and_tts(tmp_path, clean, tts)
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is False
    assert "introduced Speaker: label" in out["reason"]


def test_verify_expand_paragraph_count_drop_fails(tmp_path):
    clean = "Para one.\n\nPara two.\n\nPara three.\n\nPara four."
    tts = "Para one two three four."  # collapsed to one paragraph
    _write_clean_and_tts(tmp_path, clean, tts)
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is False
    assert "paragraph count dropped" in out["reason"]


def test_verify_expand_allowlist_to_form_present_passes(tmp_path):
    # "GW" no longer appears verbatim in tts, but "gigawatts" does → explained.
    clean = "Output was 190GW today."
    tts = "Output was 190 gigawatts today."
    _write_clean_and_tts(tmp_path, clean, tts)
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is True


def test_verify_expand_second_failure_routes_to_human(tmp_path):
    clean = "The quick brown fox jumps over the lazy dog repeatedly."
    tts = "The quick brown fox jumps over the lazy dog."
    _write_clean_and_tts(tmp_path, clean, tts)
    out = podcast.verify_expand("x", retry_count=1, dir_=tmp_path)
    assert out["ok"] is False
    assert out["next"]["action"] == "human"
    assert out["next"]["hint"]


def test_verify_expand_missing_tts_fails(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("some clean text")
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is False


def test_verify_expand_per_chunk_failure_narrows_to_chunk(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean_chunk(1).write_text("First chunk keeps uniquetoken here.")
    p.clean_chunk(2).write_text("Second chunk is fine and ordinary.")
    p.tts_chunk(1).write_text("First chunk keeps here.")  # dropped uniquetoken
    p.tts_chunk(2).write_text("Second chunk is fine and ordinary.")
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is False
    assert "uniquetoken" in out["reason"]
    assert out["next"]["inputs"] == [str(p.clean_chunk(1))]
    assert out["next"]["output"] == str(p.tts_chunk(1))


def test_verify_expand_short_unit_suffix_does_not_explain_real_words(tmp_path):
    # Regression: "systems" and "problems" both end in "ms". With bare endswith
    # matching, the ms→milliseconds entry explained their deletion outright.
    clean = "Our systems handle problems at 35ms latency.\n\nA second paragraph of text."
    tts = "Our handle at 35 milliseconds latency.\n\nA second paragraph of text."
    _write_clean_and_tts(tmp_path, clean, tts)
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is False
    assert "systems" in out["reason"] or "problems" in out["reason"]


def test_verify_expand_glued_unit_still_explained(tmp_path):
    # The shape the endswith rule exists for must keep working.
    clean = "Draw 190GW, store 4TB, respond in 35ms.\n\nA second paragraph of text."
    tts = (
        "Draw 190 gigawatts, store 4 terabytes, respond in 35 milliseconds."
        "\n\nA second paragraph of text."
    )
    _write_clean_and_tts(tmp_path, clean, tts)
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is True


def test_verify_expand_plural_of_initialism_still_explained(tmp_path):
    clean = "Presigned URLs served from CDNs.\n\nA second paragraph of text."
    tts = "Presigned u.r.l.s served from c.d.n.s.\n\nA second paragraph of text."
    _write_clean_and_tts(tmp_path, clean, tts)
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is True


def test_allowlist_relates_shapes():
    assert podcast._allowlist_relates("190gw", "gw")      # numeric-glued unit
    assert podcast._allowlist_relates("35ms", "ms")
    assert podcast._allowlist_relates("urls", "url")      # plural
    assert podcast._allowlist_relates("https", "http")
    assert podcast._allowlist_relates("fifo", "fifo")     # identity
    # the collisions that made the gate fail open
    assert not podcast._allowlist_relates("systems", "ms")
    assert not podcast._allowlist_relates("problems", "ms")
    assert not podcast._allowlist_relates("algorithms", "ms")
    assert not podcast._allowlist_relates("uses", "us")   # short-from plural
    assert not podcast._allowlist_relates("identify", "id")


def test_load_expand_allowlist_malformed_raises(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(RuntimeError):
        podcast.load_expand_allowlist(bad)


def test_verify_expand_routes_to_tag_dialogue_when_voices_present(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("Host: hello.\n\nGuest: hi there.")
    p.tts.write_text("Host: hello.\n\nGuest: hi there.")
    p.voices.write_text(json.dumps({"dialogue": True, "voice_map": {"Host": "female", "Guest": "male"}}))
    out = podcast.verify_expand("x", dir_=tmp_path)
    assert out["ok"] is True
    assert "tag-dialogue" in out["next"]["command"]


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
    from datetime import date

    assert "--date" in argv_seen
    assert date.today().isoformat() in argv_seen


def test_assemble_cleans_up_voices_json(tmp_path):
    slug = "ep"
    _setup_assemble_inputs(slug, tmp_path)
    (tmp_path / f"{slug}.voices.json").write_text("{}")
    runner = FakeRunner()
    runner.behaviors["wav2m4a.py"] = lambda a: subprocess.CompletedProcess(a, 0)
    podcast.assemble(slug, dir_=tmp_path, runner=runner)
    assert not (tmp_path / f"{slug}.voices.json").exists()


# ─── prerequisites ──────────────────────────────────────────────────────


def _which_factory(available: set[str]):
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
    assert out["ok"] is True
    assert [m["tool"] for m in out["missing_optional"]] == ["docker"]


def test_check_prerequisites_docker_omitted_for_pdf(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory({"uv", "ffmpeg", "espeak-ng"})
    )
    out = podcast.check_prerequisites("pdf")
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


def test_check_prerequisites_recommends_hf_token_when_unset(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory(_ALL_TOOLS)
    )
    for v in podcast._HF_TOKEN_VARS:
        monkeypatch.delenv(v, raising=False)
    out = podcast.check_prerequisites("url")
    recs = [r for r in out["recommendations"] if r.get("env") == "HF_TOKEN"]
    assert recs, "expected an HF_TOKEN recommendation when no token is set"
    assert recs[0]["hint"]
    # it's a recommendation, not a missing tool — must not block or noise up the tool lists
    assert out["ok"] is True
    assert out["missing_required"] == []
    assert "HF_TOKEN" not in [m["tool"] for m in out["missing_optional"]]


def test_check_prerequisites_no_hf_token_recommendation_when_set(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory(_ALL_TOOLS)
    )
    monkeypatch.setenv("HF_TOKEN", "hf_xxx")
    out = podcast.check_prerequisites("url")
    assert not [r for r in out["recommendations"] if r.get("env") == "HF_TOKEN"]



# ─── plan ─────────────────────────────────────────────────────────────────


def test_plan_single_voice_stage_list(monkeypatch):
    monkeypatch.setattr(podcast.shutil, "which", _which_factory(_ALL_TOOLS))
    out = podcast.plan("https://example.com/post")
    assert out["input_type"] == "url"
    assert out["slug"]
    assert out["dialogue"] is False
    assert out["prerequisites"]["ok"] is True
    names = [s["name"] for s in out["stages"]]
    assert names == [
        "fetch-or-ingest",
        "reformat",
        "verify",
        "expand",
        "verify-expand",
        "tts",
        "metadata",
        "assemble",
    ]
    assert out["stages"][1]["kind"] == "llm"  # reformat
    assert out["stages"][3]["name"] == "expand"
    assert out["stages"][3]["kind"] == "llm"  # expand is now an LLM slot
    assert out["stages"][3]["prompt"] == "assets/expand-prompt.md"
    assert out["stages"][6]["kind"] == "llm"  # metadata
    assert out["next"]["action"] == "cli"
    assert "fetch" in out["next"]["command"]
    # no voices.json written for single-voice
    assert not (Path(".") / f"{out['slug']}.voices.json").exists()


def test_plan_dialogue_writes_voices_json_and_branches(monkeypatch, tmp_path):
    monkeypatch.setattr(podcast.shutil, "which", _which_factory(_ALL_TOOLS))
    out = podcast.plan(
        "https://example.com/interview",
        tmp_path,
        dialogue=True,
        voice_map={"HOST": "female", "GUEST": "male"},
    )
    assert out["dialogue"] is True
    voices = json.loads((tmp_path / f"{out['slug']}.voices.json").read_text())
    assert voices == {
        "dialogue": True,
        "voice_map": {"HOST": "female", "GUEST": "male"},
        "defaulted": False,
    }
    names = [s["name"] for s in out["stages"]]
    assert names == [
        "fetch-or-ingest",
        "reformat",
        "verify",
        "expand",
        "verify-expand",
        "tag-dialogue",
        "tag-holes",
        "merge-tags",
        "verify-tags",
        "tts_multivoice",
        "metadata",
        "assemble",
    ]


def test_plan_dialogue_without_voice_map_defaults_and_notices(monkeypatch, tmp_path):
    monkeypatch.setattr(podcast.shutil, "which", _which_factory(_ALL_TOOLS))
    out = podcast.plan("https://example.com/interview", tmp_path, dialogue=True)
    assert out["dialogue"] is True
    voices = json.loads((tmp_path / f"{out['slug']}.voices.json").read_text())
    assert voices["defaulted"] is True
    assert voices["voice_map"] == {"HOST": "female", "GUEST": "male"}
    assert out["notices"]  # non-blocking notice, not a human gate
    assert out["next"]["action"] == "cli"  # not blocked


def test_plan_pdf_input_routes_to_ingest(monkeypatch):
    monkeypatch.setattr(
        podcast.shutil, "which", _which_factory({"uv", "ffmpeg", "espeak-ng"})
    )
    out = podcast.plan("paper.pdf")
    assert out["input_type"] == "pdf"
    assert out["prerequisites"]["ok"] is True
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
    assert out["stages"]


# ─── Paths ─────────────────────────────────────────────────────────────────


def test_paths_voices_and_tts_chunk():
    p = podcast.paths("x", "/tmp")
    assert p.voices.name == "x.voices.json"
    assert p.tts_chunk(3).name == "x.tts.003.txt"


# ─── tag-dialogue / merge-tags / verify-tags (with voices.json) ─────────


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


def _write_voices(p, speakers_voices):
    p.voices.write_text(
        json.dumps({"dialogue": True, "voice_map": speakers_voices}), encoding="utf-8"
    )


def test_tag_dialogue_no_holes_when_all_labeled(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.tts.write_text(ALL_LABELED)
    _write_voices(p, {"Interviewer": "female", "Candidate": "male"})
    out = podcast.tag_dialogue("x", tmp_path)
    assert out["dialogue"] is True
    assert out["holes"] == []
    assert out["next"]["action"] == "cli"
    assert out["next"]["command"] == "podcast.py merge-tags x"
    payload = json.loads(p.tags_json.read_text())
    assert payload["speakers"] == ["Interviewer", "Candidate"]
    assert payload["voice_map"] == {"Interviewer": "female", "Candidate": "male"}
    assert all(a["speaker"] != "?" for a in payload["assignments"])


def test_tag_dialogue_records_holes_for_unlabeled_paragraphs(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.tts.write_text(WITH_HOLES)
    _write_voices(p, {"Interviewer": "female", "Candidate": "male"})
    out = podcast.tag_dialogue("x", tmp_path)
    assert out["dialogue"] is True
    assert out["holes"] == [2]
    assert out["next"]["action"] == "llm-tag-dialogue"
    assert out["next"]["then"] == "podcast.py merge-tags x"
    payload = json.loads(p.tags_json.read_text())
    assert payload["assignments"][2]["speaker"] == "?"
    assert "text_preview" in payload["assignments"][2]


def test_tag_dialogue_fails_fast_without_voices_json(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.tts.write_text(ALL_LABELED)
    out = podcast.tag_dialogue("x", tmp_path)
    assert out["ok"] is False
    assert out["next"]["action"] == "human"
    assert "--dialogue" in out["next"]["hint"]


def test_tag_dialogue_missing_source_fails(tmp_path):
    p = podcast.paths("x", tmp_path)
    _write_voices(p, {"Interviewer": "female"})
    out = podcast.tag_dialogue("x", tmp_path)
    assert out["ok"] is False


def test_merge_tags_writes_tagged_file_with_known_speakers(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.tts.write_text(ALL_LABELED)
    _write_voices(p, {"Interviewer": "female", "Candidate": "male"})
    podcast.tag_dialogue("x", tmp_path)
    out = podcast.merge_tags("x", tmp_path)
    assert out["produced"] == [str(p.tagged)]
    text = p.tagged.read_text()
    for para in text.split("\n\n"):
        if not para.strip():
            continue
        assert para.startswith("[")
        assert not podcast._SPEAKER_RE.match(para)
    assert "[Interviewer] Q1?" in text
    assert "[Candidate] A1." in text


def test_merge_tags_fails_when_holes_unfilled(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.tts.write_text(WITH_HOLES)
    _write_voices(p, {"Interviewer": "female", "Candidate": "male"})
    podcast.tag_dialogue("x", tmp_path)  # leaves index 2 as "?"
    out = podcast.merge_tags("x", tmp_path)
    assert out["ok"] is False
    assert "?" in out["reason"]
    assert "fill every" in out["next"]["hint"]


def test_merge_tags_fills_after_llm_assigns_holes(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.tts.write_text(WITH_HOLES)
    _write_voices(p, {"Interviewer": "female", "Candidate": "male"})
    podcast.tag_dialogue("x", tmp_path)
    payload = json.loads(p.tags_json.read_text())
    payload["assignments"][2]["speaker"] = "Interviewer"
    p.tags_json.write_text(json.dumps(payload), encoding="utf-8")
    out = podcast.merge_tags("x", tmp_path)
    assert out.get("ok", True) is True
    assert "[Interviewer] An unlabeled" in p.tagged.read_text()


def test_merge_tags_missing_tags_json_fails(tmp_path):
    out = podcast.merge_tags("x", tmp_path)
    assert out["ok"] is False


def test_verify_tags_emits_multivoice_argv(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.tts.write_text(ALL_LABELED)
    _write_voices(p, {"Interviewer": "female", "Candidate": "male"})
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
    p.tags_json.write_text(
        json.dumps(
            {
                "speakers": ["Interviewer", "Candidate"],
                "voice_map": {"Interviewer": "female", "Candidate": "male"},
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
    p.tts.write_text(ALL_LABELED)
    _write_voices(p, {"Interviewer": "female", "Candidate": "male"})
    podcast.tag_dialogue("x", tmp_path)
    podcast.merge_tags("x", tmp_path)
    p.tagged.write_text("[Interviewer] Interviewer: still labelled here")
    out = podcast.verify_tags("x", tmp_path)
    assert out["ok"] is False


def test_verify_tags_missing_tagged_fails(tmp_path):
    out = podcast.verify_tags("x", tmp_path)
    assert out["ok"] is False


# ─── Phase 2: next.llm, persistence, retry, metadata ────────────────────


def test_expand_populates_next_llm_claude_default(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("We hit 190GW and 35ms latency.")
    out = podcast.expand("x", tmp_path)  # default harness = claude
    block = out["next"]["llm"]
    assert block["harness"] == "claude"
    argv = block["argv"]
    assert argv[0] == "claude"
    assert "--system-prompt-file" in argv
    assert "--bare" in argv
    assert "--output-format" in argv and "json" in argv


def test_expand_populates_next_llm_pi(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("We hit 190GW and 35ms latency.")
    # pi renderer reads the prompt file; expand-prompt.md exists in assets.
    out = podcast.expand("x", tmp_path, harness="pi")
    block = out["next"]["llm"]
    assert block["harness"] == "pi"
    assert block["argv"][0] == "pi"
    assert "--system-prompt" in block["argv"]
    assert any(a.startswith("@") for a in block["argv"])


def test_chunked_reformat_llm_block_marks_chunked(tmp_path):
    paras = [" ".join([f"w{i}"] * 1200) for i in range(5)]
    raw = tmp_path / "art.raw.txt"
    raw.write_text("\n\n".join(paras), encoding="utf-8")
    out = podcast.chunk_command(str(raw), max_words=2500, dir_=tmp_path)
    block = out["next"]["llm"]
    assert block["chunked"] is True
    assert block["argv"] is not None  # representative first-chunk render


def test_metadata_subcommand_emits_llm_metadata(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("An article body.")
    out = podcast.metadata("x", tmp_path)
    nxt = out["next"]
    assert nxt["action"] == "llm-metadata"
    assert nxt["prompt"] == "assets/metadata-prompt.md"
    assert nxt["output"] == str(p.meta)
    assert nxt["then"] == "podcast.py assemble x"
    assert nxt["llm"]["harness"] == "claude"


def test_verify_expand_failure_retry_emits_llm_block(tmp_path):
    p = podcast.paths("x", tmp_path)
    p.clean.write_text("The quick brown fox jumps over the lazy dog repeatedly.")
    p.tts.write_text("The quick brown fox jumps over the lazy dog.")
    out = podcast.verify_expand("x", dir_=tmp_path, harness="claude")
    assert out["next"]["action"] == "llm-expand"
    assert out["next"]["retry_count"] == 1
    assert out["next"]["llm"]["harness"] == "claude"
    assert out["next"]["llm"]["argv"] is not None


def test_main_persists_log_jsonl(tmp_path, monkeypatch):
    monkeypatch.setattr(podcast.shutil, "which", _which_factory(_ALL_TOOLS))
    rc = podcast.main(["plan", "https://example.com/post", "--dir", str(tmp_path)])
    assert rc == 0
    log = tmp_path / "example-com-post.log.jsonl"
    assert log.exists()
    lines = log.read_text().strip().splitlines()
    assert len(lines) == 1
    import json as _json
    entry = _json.loads(lines[0])
    assert entry["cmd"] == "plan"
    assert entry["envelope"]["slug"] == "example-com-post"
    assert "ts" in entry


def test_assemble_cleans_log_jsonl_unless_keep(tmp_path, monkeypatch):
    slug = "ep"
    _setup_assemble_inputs(slug, tmp_path)
    (tmp_path / f"{slug}.log.jsonl").write_text("{}\n")
    runner = FakeRunner()
    runner.behaviors["wav2m4a.py"] = lambda a: subprocess.CompletedProcess(a, 0)
    podcast.assemble(slug, dir_=tmp_path, runner=runner)
    assert not (tmp_path / f"{slug}.log.jsonl").exists()
    # --keep preserves it
    (tmp_path / f"{slug}.log.jsonl").write_text("{}\n")
    podcast.assemble(slug, keep=True, dir_=tmp_path, runner=runner)
    assert (tmp_path / f"{slug}.log.jsonl").exists()


def test_verify_failure_retry_then_human(monkeypatch):
    runner = FakeRunner()
    runner.behaviors["checkclean.py"] = lambda a: subprocess.CompletedProcess(
        a, 1, stderr="FAIL: novel words"
    )
    # first failure → llm-reformat with retry_count 1
    out = podcast.verify("a.raw.txt", "a.clean.txt", slug="a", runner=runner)
    assert out["next"]["action"] == "llm-reformat"
    assert out["next"]["retry_count"] == 1
    # second failure (retry_count=1) → human
    out2 = podcast.verify(
        "a.raw.txt", "a.clean.txt", slug="a", runner=runner, retry_count=1
    )
    assert out2["next"]["action"] == "human"