"""Tests for the OpenAI-compatible speech plugin's voice details and style instructions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import responses
from ebookerr_sdk.spi import STYLE_TAGS, SpeechStyle
from ebookerr_sdk.testing import FakeContext
from speech_openai.plugin import SpeechOpenAiPlugin
from speech_openai.voice_details import (
    KNOWN_OPENAI,
    kokoro_details,
    parse_voice_details,
    voice_with_details,
)

BASE = "http://speech.test/v1"


def _ctx(tmp_path: Path, **overrides: Any) -> FakeContext:
    """Build a FakeContext holding the plugin's settings."""
    settings: dict[str, Any] = {
        "base_url": BASE,
        "model": "tts-1",
        "voices": "",
        "format": "mp3",
        "styles": "off",
        "instructions_field": "instructions",
        "voice_details": "",
    }
    settings.update(overrides)
    return FakeContext(settings=settings, library_root=tmp_path)


def _answer_speech() -> None:
    """Answer the reachability check and the speech request."""
    responses.add(responses.GET, f"{BASE}/models", json={"data": []})
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")


def test_manifest_declares_the_styles_capability() -> None:
    """The manifest speaks SPI 4.4 and offers styles through the Styles setting."""
    manifest = SpeechOpenAiPlugin.manifest
    assert manifest.spi_version == "4.4"
    assert manifest.roles.speech_capabilities == frozenset(
        {"design", "clone", "styles", "styles_with_reference"}
    )
    assert dict(manifest.roles.speech_capability_settings) == {
        "design": "design_model",
        "clone": "clone_model",
        "styles": "styles",
        "styles_with_reference": "styles_with_reference",
    }


@pytest.mark.parametrize(
    ("voice_id", "expected"),
    [
        ("af_bella", ("female", "American English", "en-US")),
        ("bm_george", ("male", "British English", "en-GB")),
        ("zf_xiaobei", ("female", "Mandarin", "zh-CN")),
        ("xx", None),
        ("alloy", None),
    ],
)
def test_kokoro_details_read_the_id(voice_id: str, expected: tuple[str, str, str] | None) -> None:
    """A Kokoro id gives gender, accent and language; any other id gives none."""
    assert kokoro_details(voice_id) == expected


def test_parse_voice_details_skips_bad_lines() -> None:
    """Valid lines parse; a line without id, with a bad gender or without ``=`` is skipped."""
    parsed = parse_voice_details(
        "bella = female, young_adult, American, warm, calm\n"
        "no equals sign\n"
        " = female\n"
        "odd = robot\n"
        "george = male\n"
    )
    assert parsed == {
        "bella": {
            "gender": "female",
            "age": "young_adult",
            "accent": "American",
            "traits": ("warm", "calm"),
        },
        "george": {"gender": "male"},
    }


def test_voice_with_details_overrides_known_values() -> None:
    """The user's line wins over the known table, field by field."""
    assert KNOWN_OPENAI["fable"] == ("male", "British")
    voice = voice_with_details("fable", {"fable": {"gender": "female", "age": "senior"}})
    assert (voice.gender, voice.age, voice.accent) == ("female", "senior", "British")
    assert voice_with_details("fable", {}).gender == "male"
    assert voice_with_details("af_bella", {}).language == "en-US"
    assert voice_with_details("unknown", {}).gender == ""


@responses.activate
def test_voices_carry_details_and_styles(tmp_path: Path) -> None:
    """Voices answer details (overrides first) and every style tag while Styles is on."""
    voices = SpeechOpenAiPlugin().voices(
        _ctx(
            tmp_path,
            voices="nova, bella",
            styles="instructions",
            voice_details="bella = female, young_adult, American, warm",
        )
    )
    by_id = {v.id: v for v in voices}
    assert by_id["nova"].gender == "female"
    assert by_id["bella"].age == "young_adult"
    assert by_id["bella"].traits == ("warm",)
    assert by_id["nova"].styles == STYLE_TAGS


@responses.activate
def test_voices_without_styles_list_none(tmp_path: Path) -> None:
    """With Styles off no voice claims a style."""
    voices = SpeechOpenAiPlugin().voices(_ctx(tmp_path, voices="nova"))
    assert voices[0].styles == ()


@responses.activate
def test_synthesize_sends_the_style_as_instructions(tmp_path: Path) -> None:
    """Styles ``instructions`` sends ``tag: instructions`` under the configured field."""
    _answer_speech()
    SpeechOpenAiPlugin().synthesize(
        "Hi.",
        "nova",
        1.0,
        _ctx(tmp_path, styles="instructions"),
        style=SpeechStyle("whisper", "tense"),
    )
    assert json.loads(responses.calls[-1].request.body)["instructions"] == "whisper: tense"


@responses.activate
def test_synthesize_sends_the_tag_alone_under_the_chosen_field(tmp_path: Path) -> None:
    """A style without instructions sends its tag; the field name follows the setting."""
    _answer_speech()
    SpeechOpenAiPlugin().synthesize(
        "Hi.",
        "nova",
        1.0,
        _ctx(tmp_path, styles="instructions", instructions_field="instruct"),
        style=SpeechStyle("sad"),
    )
    body = json.loads(responses.calls[-1].request.body)
    assert body["instruct"] == "sad"
    assert "instructions" not in body


@pytest.mark.parametrize(
    ("styles", "style"),
    [
        ("off", SpeechStyle("whisper", "tense")),
        ("instructions", SpeechStyle("neutral")),
        ("instructions", None),
    ],
)
@responses.activate
def test_synthesize_sends_no_instructions_otherwise(
    tmp_path: Path, styles: str, style: SpeechStyle | None
) -> None:
    """Styles off, a neutral style or no style sends no instructions."""
    _answer_speech()
    SpeechOpenAiPlugin().synthesize("Hi.", "nova", 1.0, _ctx(tmp_path, styles=styles), style=style)
    body = json.loads(responses.calls[-1].request.body)
    assert "instructions" not in body
    assert "instruct" not in body
