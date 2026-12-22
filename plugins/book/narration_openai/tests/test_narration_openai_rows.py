"""Tests for the OpenAI-compatible narration plugin: one chapter is analysed per deferred row."""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import pytest
import responses
from ebookerr_sdk.epub import EpubDocument
from ebookerr_sdk.epub.chapters import spine_document_hrefs
from ebookerr_sdk.generation.client import MalformedAnswerError
from ebookerr_sdk.speech import (
    ASSET_KIND_CAST,
    ASSET_KIND_CHAPTER,
    Cast,
    CastMember,
    SpeechMap,
    chapter_key_for,
    decode_cast,
    decode_chapter_script,
    encode_cast,
    speech_map,
)
from ebookerr_sdk.spi import (
    AssetView,
    AssetWrite,
    BookPatch,
    BookView,
    ExternalLink,
    ExternalProgress,
    PluginType,
    VoiceProfile,
)
from ebookerr_sdk.testing import FakeContext
from narration_openai import plugin
from narration_openai.analysis import ANSWER_SCHEMA, DEFAULT_PROMPT
from narration_openai.plugin import NarrationOpenAiPlugin

BASE = "http://llm.test/v1"
PLUGIN_ID = "narration_openai"

CHAPTER_ONE = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>One</title></head><body>'
    "<p>The door opened. “Who is there?” asked Anna.</p></body></html>"
)
CHAPTER_TWO = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Two</title></head><body>'
    "<p>Morning came. “Stay close,” said Boris.</p></body></html>"
)

_CONTAINER = (
    '<?xml version="1.0"?><container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
    '<rootfile full-path="content.opf" media-type="application/oebps-package+xml"/>'
    "</rootfiles></container>"
)
_OPF = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<package version="2.0" xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid">'
    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    '<dc:identifier id="uid">narration-test</dc:identifier><dc:title>Two Chapters</dc:title>'
    "<dc:creator>Author</dc:creator><dc:language>en</dc:language></metadata><manifest>"
    '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
    '<item id="c1" href="OEBPS/c1.xhtml" media-type="application/xhtml+xml"/>'
    '<item id="c2" href="OEBPS/c2.xhtml" media-type="application/xhtml+xml"/>'
    '</manifest><spine toc="ncx"><itemref idref="c1"/><itemref idref="c2"/></spine></package>'
)
_NCX = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<ncx version="2005-1" xmlns="http://www.daisy.org/z3986/2005/ncx/"><head>'
    '<meta name="dtb:uid" content="narration-test"/></head><docTitle><text>T</text></docTitle>'
    '<navMap><navPoint id="n1" playOrder="1"><navLabel><text>One</text></navLabel>'
    '<content src="OEBPS/c1.xhtml"/></navPoint>'
    '<navPoint id="n2" playOrder="2"><navLabel><text>Two</text></navLabel>'
    '<content src="OEBPS/c2.xhtml"/></navPoint></navMap></ncx>'
)


def _build_epub(root: Path) -> Path:
    """Write the two-chapter EPUB the tests narrate and return its path."""
    path = root / "book.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", _CONTAINER)
        archive.writestr("content.opf", _OPF)
        archive.writestr("toc.ncx", _NCX)
        archive.writestr("OEBPS/c1.xhtml", CHAPTER_ONE)
        archive.writestr("OEBPS/c2.xhtml", CHAPTER_TWO)
    return path


class Book:
    """The built EPUB with each chapter's key and speech map, computed apart from the plugin."""

    def __init__(self, root: Path) -> None:
        """Build the EPUB under *root* and read its two chapters' keys and maps."""
        self.path = _build_epub(root)
        doc = EpubDocument.open(self.path)
        hrefs = spine_document_hrefs(doc)
        self.keys = [chapter_key_for(doc, href) for href in hrefs]
        self.maps: list[SpeechMap] = [
            speech_map(xhtml, language="en") for xhtml in (CHAPTER_ONE, CHAPTER_TWO)
        ]

    def quote_unit(self, chapter: int) -> int:
        """Return the id of the one quote unit of a chapter (0-based)."""
        return next(unit.id for unit in self.maps[chapter].units if unit.quote)


@pytest.fixture
def book(tmp_path: Path) -> Book:
    """The two-chapter book under ``tmp_path``."""
    return Book(tmp_path)


@pytest.fixture
def ctx(tmp_path: Path, book: Book) -> FakeContext:
    """A context holding the plugin's settings, with the library under ``tmp_path``."""
    return FakeContext(
        settings={"base_url": BASE, "model": "qwen3:14b", "max_words": 6000},
        library_root=tmp_path,
    )


def _view(assets: tuple[AssetView, ...] = ()) -> BookView:
    """A minimal book view of ``book.epub`` carrying *assets*."""
    return BookView(
        book_id="b1",
        title="Two Chapters",
        author="Author",
        story_url=None,
        output_filename="book.epub",
        num_chapters=2,
        status=None,
        rating=None,
        cover_ref=None,
        external=ExternalLink(),
        progress=ExternalProgress(),
        custom_values={},
        language="English",
        assets=assets,
    )


def _answer(unit: int, **line: Any) -> dict[str, Any]:
    """A model answer: one character, one line for *unit* (overridable) and a summary."""
    row = {
        "unit": unit,
        "speaker": "anna",
        "style": "whisper",
        "instructions": "softly",
        "pause_after_ms": 400,
    }
    row.update(line)
    return {
        "characters": [
            {
                "id": "anna",
                "name": "Anna",
                "aliases": [],
                "gender": "female",
                "age": "young_adult",
                "accent": "",
                "traits": ["curious"],
                "description": "light and quick",
            }
        ],
        "lines": [row],
        "pronunciations": [],
        "summary": "Anna asks who is there.",
    }


class Model:
    """A stand-in for ``chat_json`` that answers from a list and records each call."""

    def __init__(self, *answers: dict[str, Any] | Exception) -> None:
        """Queue the answers (or exceptions) returned call by call."""
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, base_url: str, **kwargs: Any) -> dict[str, Any]:
        """Record the call and answer the next queued answer."""
        self.calls.append({"base_url": base_url, **kwargs})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _run(
    monkeypatch: pytest.MonkeyPatch,
    ctx: FakeContext,
    model: Model,
    view: BookView,
) -> list[BookPatch]:
    """Run the plugin on *view* with ``chat_json`` replaced by *model* and the endpoint up."""
    monkeypatch.setattr(plugin, "chat_json", model)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add(responses.GET, f"{BASE}/models", json={"data": []})
        return NarrationOpenAiPlugin().enrich((view,), ctx)


def _asset(patch: BookPatch, kind: str) -> AssetWrite:
    """The one asset of *kind* in *patch*."""
    (found,) = [asset for asset in patch.assets if asset.kind == kind]
    return found


def _stored(tmp_path: Path, name: str, data: bytes, **view: Any) -> AssetView:
    """Write *data* as a core-stored file and return the asset row that names it."""
    path = tmp_path / f"stored-{name.replace(':', '_').replace('/', '_')}"
    path.write_bytes(data)
    return AssetView(kind=view.pop("kind"), name=name, path=str(path), storage="store", **view)


def test_manifest_declares_a_deferred_narration_book_plugin() -> None:
    """The manifest parses as a long-running book plugin holding the narration role."""
    manifest = NarrationOpenAiPlugin.manifest
    assert manifest.id == PLUGIN_ID
    assert manifest.plugin_type is PluginType.BOOK
    assert manifest.roles.narration is True
    assert manifest.deferred is True
    assert manifest.long_running is True
    assert manifest.run_timeout_s == 1800
    assert manifest.spi_version == "4.4"
    assert manifest.version == "1.1.0"
    assert manifest.affinity == (
        ("chapter", ("base_url", "model")),
        ("", ("base_url", "model")),
    )
    assert [(a.kind, a.label, a.filterable) for a in manifest.asset_kinds] == [
        (ASSET_KIND_CAST, "Narration cast", False),
        (ASSET_KIND_CHAPTER, "Narration script", False),
    ]
    assert [(t.scope, t.label) for t in manifest.ui_triggers] == [
        ("book_selection_action", "Prepare narration")
    ]


def test_the_prompt_setting_defaults_to_the_analysis_prompt() -> None:
    """The settings schema's prompt default is the analysis module's ``DEFAULT_PROMPT``."""
    fields = {f.key: f for f in NarrationOpenAiPlugin.manifest.settings_schema.fields}
    assert fields["prompt"].type == "textarea"
    assert fields["prompt"].default == DEFAULT_PROMPT
    assert fields["max_words"].default == 6000
    assert fields["base_url"].credential is True
    assert fields["model"].options_from == ("base_url",)


def test_the_first_chapter_is_analysed_and_the_next_one_deferred(
    monkeypatch: pytest.MonkeyPatch, ctx: FakeContext, book: Book
) -> None:
    """A fresh book: chapter one's script and the cast are written, a follow-up row is queued."""
    model = Model(_answer(book.quote_unit(0)))

    patches = _run(monkeypatch, ctx, model, _view())

    assert len(patches) == 1
    patch = patches[0]
    assert patch.book_id == "b1"
    assert len(patch.assets) == 2
    chapter = _asset(patch, ASSET_KIND_CHAPTER)
    assert chapter.name == book.keys[0]
    assert chapter.media_type == "application/json"
    assert chapter.meta == {"digest": book.maps[0].digest}
    assert chapter.data is not None
    script = decode_chapter_script(chapter.data)
    assert script.digest == book.maps[0].digest
    (direction,) = script.directions
    assert (direction.unit, direction.speaker, direction.style) == (
        book.quote_unit(0),
        "anna",
        "whisper",
    )
    assert direction.pause_after_ms == 400
    assert script.summary == "Anna asks who is there."
    cast = _asset(patch, ASSET_KIND_CAST)
    assert cast.name == "cast"
    assert cast.data is not None
    (member,) = decode_cast(cast.data).members
    assert (member.id, member.name, member.lines) == ("anna", "Anna", 1)
    assert member.profile.gender == "female"
    assert ctx.deferrals == [("b1", "chapter")]
    assert ctx.failures == []
    (call,) = model.calls
    assert call["base_url"] == BASE
    assert call["model"] == "qwen3:14b"
    assert call["schema"] == ANSWER_SCHEMA
    assert call["schema_name"] == "narration"
    assert "Who is there?" in call["messages"][-1]["content"]


def test_a_current_first_chapter_leaves_the_second_to_analyse_and_nothing_to_defer(
    monkeypatch: pytest.MonkeyPatch, ctx: FakeContext, book: Book, tmp_path: Path
) -> None:
    """With chapter one current, chapter two is analysed with the known cast; nothing is queued."""
    known = Cast(
        members=(
            CastMember(id="anna", name="Anna", profile=VoiceProfile(gender="female"), lines=1),
        )
    )
    assets = (
        _stored(
            tmp_path,
            book.keys[0],
            b"{}",
            kind=ASSET_KIND_CHAPTER,
            namespace=PLUGIN_ID,
            meta={"digest": book.maps[0].digest},
        ),
        _stored(tmp_path, "cast", encode_cast(known), kind=ASSET_KIND_CAST, namespace=PLUGIN_ID),
    )
    model = Model(_answer(book.quote_unit(1), speaker="anna", style="shout"))

    patches = _run(monkeypatch, ctx, model, _view(assets))

    (patch,) = patches
    chapter = _asset(patch, ASSET_KIND_CHAPTER)
    assert chapter.name == book.keys[1]
    assert chapter.meta == {"digest": book.maps[1].digest}
    assert chapter.data is not None
    assert decode_chapter_script(chapter.data).directions[0].style == "shout"
    cast = _asset(patch, ASSET_KIND_CAST)
    assert cast.data is not None
    (member,) = decode_cast(cast.data).members
    assert member.lines == 2
    assert ctx.deferrals == []
    (call,) = model.calls
    sent = call["messages"][-1]["content"]
    assert "Stay close" in sent
    assert "Who is there?" not in sent
    assert "anna" in sent


def test_a_chapter_asset_with_another_digest_is_analysed_again(
    monkeypatch: pytest.MonkeyPatch, ctx: FakeContext, book: Book, tmp_path: Path
) -> None:
    """A first chapter written for other text is analysed again, and the second still waits."""
    stale = _stored(
        tmp_path,
        book.keys[0],
        b"{}",
        kind=ASSET_KIND_CHAPTER,
        namespace=PLUGIN_ID,
        meta={"digest": "0" * 64},
    )
    model = Model(_answer(book.quote_unit(0)))

    patches = _run(monkeypatch, ctx, model, _view((stale,)))

    assert _asset(patches[0], ASSET_KIND_CHAPTER).name == book.keys[0]
    assert ctx.deferrals == [("b1", "chapter")]


def test_a_line_naming_an_unknown_unit_is_dropped(
    monkeypatch: pytest.MonkeyPatch, ctx: FakeContext, book: Book
) -> None:
    """A direction for a unit the chapter does not have, or an unknown speaker, is not kept."""
    answer = _answer(book.quote_unit(0))
    answer["lines"] += [
        {
            "unit": 999,
            "speaker": "anna",
            "style": "neutral",
            "instructions": "",
            "pause_after_ms": 0,
        },
        {
            "unit": 0,
            "speaker": "nobody",
            "style": "neutral",
            "instructions": "",
            "pause_after_ms": 0,
        },
    ]

    patches = _run(monkeypatch, ctx, Model(answer), _view())

    chapter = _asset(patches[0], ASSET_KIND_CHAPTER)
    assert chapter.data is not None
    assert [d.unit for d in decode_chapter_script(chapter.data).directions] == [book.quote_unit(0)]


def test_an_invalid_style_becomes_neutral_and_a_pause_is_clamped(
    monkeypatch: pytest.MonkeyPatch, ctx: FakeContext, book: Book
) -> None:
    """A style outside the tags is neutral; a pause is held to 0..3000 ms."""
    answer = _answer(book.quote_unit(0), style="gloomy", pause_after_ms=99999)

    patches = _run(monkeypatch, ctx, Model(answer), _view())

    chapter = _asset(patches[0], ASSET_KIND_CHAPTER)
    assert chapter.data is not None
    (direction,) = decode_chapter_script(chapter.data).directions
    assert direction.style == "neutral"
    assert direction.pause_after_ms == 3000


def test_a_malformed_answer_is_a_retryable_failure_of_that_book(
    monkeypatch: pytest.MonkeyPatch, ctx: FakeContext
) -> None:
    """A model that never answers JSON fails the row and writes nothing."""
    model = Model(MalformedAnswerError("the model did not answer JSON"))

    patches = _run(monkeypatch, ctx, model, _view())

    assert patches == []
    assert ctx.failures == [("b1", "the model did not answer JSON", True)]
    assert ctx.deferrals == []


def test_missing_settings_hold_the_plugin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Without a model the run holds its configuration and calls nothing."""
    ctx = FakeContext(settings={"base_url": BASE, "model": ""}, library_root=tmp_path)
    model = Model()

    patches = _run(monkeypatch, ctx, model, _view())

    assert patches == []
    assert model.calls == []
    assert ctx.skips
    assert ctx.circuit.holds


def test_a_row_for_one_chapter_analyses_that_chapter_only(
    monkeypatch: pytest.MonkeyPatch, ctx: FakeContext, book: Book
) -> None:
    """A ``chapter:2`` row analyses chapter two alone: its script and the cast, no follow-up row."""
    ctx.ui_context = {"stage": "chapter:2"}
    mapped: list[str] = []
    real_speech_map = plugin.speech_map

    def recording_speech_map(xhtml: str, **kwargs: Any) -> SpeechMap:
        """Record each document the plugin maps, then map it as the plugin does."""
        mapped.append(xhtml)
        return real_speech_map(xhtml, **kwargs)

    monkeypatch.setattr(plugin, "speech_map", recording_speech_map)
    model = Model(_answer(book.quote_unit(1), speaker="anna", style="shout"))

    patches = _run(monkeypatch, ctx, model, _view())

    (patch,) = patches
    assert [asset.kind for asset in patch.assets] == [ASSET_KIND_CHAPTER, ASSET_KIND_CAST]
    chapter = _asset(patch, ASSET_KIND_CHAPTER)
    assert chapter.name == book.keys[1]
    assert chapter.meta == {"digest": book.maps[1].digest}
    assert mapped == [CHAPTER_TWO]
    assert ctx.deferrals == []
    (call,) = model.calls
    assert "Stay close" in call["messages"][-1]["content"]


@pytest.mark.parametrize(
    ("stage", "reason"),
    [
        ("chapter:1", "the narration is up to date"),
        ("chapter:9", "the book has no such chapter"),
    ],
)
def test_a_row_for_a_current_or_missing_chapter_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
    ctx: FakeContext,
    book: Book,
    tmp_path: Path,
    stage: str,
    reason: str,
) -> None:
    """A row for a chapter whose script is current, or for no chapter, asks the model nothing."""
    ctx.ui_context = {"stage": stage}
    current = _stored(
        tmp_path,
        book.keys[0],
        b"{}",
        kind=ASSET_KIND_CHAPTER,
        namespace=PLUGIN_ID,
        meta={"digest": book.maps[0].digest},
    )
    model = Model()

    patches = _run(monkeypatch, ctx, model, _view((current,)))

    assert patches == []
    assert ctx.skips == [("b1", reason)]
    assert model.calls == []
    assert ctx.deferrals == []


def test_a_row_for_an_unreadable_chapter_says_so(
    monkeypatch: pytest.MonkeyPatch, ctx: FakeContext, book: Book
) -> None:
    """A row for a chapter document that cannot be read is not reported as up to date."""
    ctx.ui_context = {"stage": "chapter:2"}
    real = EpubDocument.member_bytes

    def member_bytes(doc: EpubDocument, name: str) -> bytes | None:
        """Answer the second chapter's bytes as no UTF-8 text."""
        return b"\xff\xfe\xfa" if name.endswith("c2.xhtml") else real(doc, name)

    monkeypatch.setattr(EpubDocument, "member_bytes", member_bytes)
    model = Model()

    patches = _run(monkeypatch, ctx, model, _view())

    assert patches == []
    assert ctx.skips == [("b1", "the chapter is unreadable")]
    assert model.calls == []
    assert ctx.deferrals == []
