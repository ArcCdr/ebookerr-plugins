"""Tests for the speech plugin's voice design, voice cloning and word timing."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
import responses
from ebookerr_sdk.spi import (
    SpeechAudio,
    SpeechMark,
    SpeechStyle,
    VoiceDesigning,
    VoiceProfile,
    VoiceReference,
)
from ebookerr_sdk.testing import FakeContext
from speech_openai.plugin import SpeechOpenAiPlugin

BASE = "http://speech.test/v1"
TIMING = "http://asr.test/v1"


def _ctx(tmp_path: Path, **overrides: Any) -> FakeContext:
    """Build a FakeContext holding the plugin's settings and a Bearer header for each host."""
    settings: dict[str, Any] = {
        "base_url": BASE,
        "model": "tts-1",
        "voices": "",
        "format": "mp3",
    }
    settings.update(overrides)
    return FakeContext(
        settings=settings,
        library_root=tmp_path,
        auth_by_host={
            "speech.test": {"Authorization": "Bearer secret"},
            "asr.test": {"Authorization": "Bearer asr-secret"},
        },
    )


def _answer_check() -> None:
    """Answer the reachability check every synthesis makes first."""
    responses.add(responses.GET, f"{BASE}/models", json={"data": []})


def test_the_manifest_declares_the_four_speech_capabilities() -> None:
    """The manifest offers design, clone, styles and styles with a reference, each with its setting."""
    roles = SpeechOpenAiPlugin.manifest.roles
    assert roles.speech_capabilities == frozenset(
        {"design", "clone", "styles", "styles_with_reference"}
    )
    assert dict(roles.speech_capability_settings) == {
        "design": "design_model",
        "clone": "clone_model",
        "styles": "styles",
        "styles_with_reference": "styles_with_reference",
    }
    keys = {field.key for field in SpeechOpenAiPlugin.manifest.settings_schema.fields}
    assert {"design_model", "clone_model", "styles_with_reference"} <= keys
    assert {"timing_url", "timing_model"} <= keys


def test_the_plugin_implements_voice_designing() -> None:
    """The plugin satisfies the VoiceDesigning protocol."""
    assert isinstance(SpeechOpenAiPlugin(), VoiceDesigning)


@responses.activate
def test_design_voice_sends_the_design_model_and_the_profile_as_instructions(
    tmp_path: Path,
) -> None:
    """The design request carries the design model, the first voice and the composed instructions."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")
    profile = VoiceProfile(
        gender="male", age="senior", accent="Scottish", traits=("gruff",), description="slow"
    )
    audio = SpeechOpenAiPlugin().design_voice(
        profile, "A sample line.", _ctx(tmp_path, design_model="qwen-design", voices="nova, alloy")
    )
    assert audio == SpeechAudio(b"ID3", "audio/mpeg")
    body = json.loads(responses.calls[-1].request.body)
    assert body["model"] == "qwen-design"
    assert body["voice"] == "nova"
    assert body["input"] == "A sample line."
    assert body["instructions"] == "senior male voice, Scottish accent, gruff. slow"


@responses.activate
def test_design_voice_drops_the_empty_parts_and_defaults_the_voice(tmp_path: Path) -> None:
    """A sparse profile composes only its parts; with no configured voice the voice is "default"."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")
    SpeechOpenAiPlugin().design_voice(
        VoiceProfile(gender="female", description="bright"),
        "Hi.",
        _ctx(tmp_path, design_model="qwen-design", instructions_field="instruct"),
    )
    body = json.loads(responses.calls[-1].request.body)
    assert body["voice"] == "default"
    assert body["instruct"] == "female voice. bright"
    assert "instructions" not in body


def test_design_voice_without_a_design_model_is_refused(tmp_path: Path) -> None:
    """An empty Design model raises a ValueError naming the setting."""
    with pytest.raises(ValueError, match="Design model"):
        SpeechOpenAiPlugin().design_voice(VoiceProfile(gender="male"), "Hi.", _ctx(tmp_path))


@responses.activate
def test_a_reference_synthesizes_with_the_clone_model(tmp_path: Path) -> None:
    """A saved voice's clip rides as ref_audio and ref_text on the clone model, with no instructions."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")
    reference = VoiceReference(data=b"clip", media_type="audio/wav", text="Hello there")
    SpeechOpenAiPlugin().synthesize(
        "Some words.",
        "nova",
        1.0,
        _ctx(tmp_path, clone_model="qwen-base", styles="instructions"),
        style=_style("whisper"),
        reference=reference,
    )
    body = json.loads(responses.calls[-1].request.body)
    assert body["model"] == "qwen-base"
    assert body["ref_audio"] == "data:audio/wav;base64,Y2xpcA=="
    assert body["ref_text"] == "Hello there"
    assert "instructions" not in body


@responses.activate
def test_a_reference_carries_instructions_when_the_setting_is_on(tmp_path: Path) -> None:
    """With Styles with saved voices on, a style rides as instructions beside the reference."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")
    SpeechOpenAiPlugin().synthesize(
        "Some words.",
        "nova",
        1.0,
        _ctx(tmp_path, clone_model="cosy", styles="instructions", styles_with_reference=True),
        style=_style("whisper"),
        reference=VoiceReference(data=b"clip", media_type="audio/wav", text="Hello there"),
    )
    body = json.loads(responses.calls[-1].request.body)
    assert body["model"] == "cosy"
    assert body["instructions"] == "whisper"


@responses.activate
def test_no_reference_keeps_the_main_model(tmp_path: Path) -> None:
    """Without a reference the request uses the model setting and carries no ref fields."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")
    SpeechOpenAiPlugin().synthesize("Hi.", "nova", 1.0, _ctx(tmp_path, clone_model="qwen-base"))
    body = json.loads(responses.calls[-1].request.body)
    assert body["model"] == "tts-1"
    assert "ref_audio" not in body
    assert "ref_text" not in body


@responses.activate
def test_marks_come_from_the_aligned_transcription(tmp_path: Path) -> None:
    """With a timing URL, the audio is transcribed and its marks align the heard words to the text."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")
    responses.add(
        responses.POST,
        f"{TIMING}/audio/transcriptions",
        json={
            "words": [
                {"word": "Hello", "start": 0.0, "end": 0.4},
                {"word": "world", "start": 0.5, "end": 0.9},
            ]
        },
    )
    audio = SpeechOpenAiPlugin().synthesize(
        "Hello world.",
        "af_bella",
        1.0,
        _ctx(tmp_path, timing_url=TIMING, timing_model="whisper-x"),
    )
    assert audio.data == b"ID3"
    assert audio.marks == (SpeechMark(0, 5, 0), SpeechMark(6, 11, 500))
    asr = responses.calls[-1].request
    assert asr.headers["Authorization"] == "Bearer asr-secret"
    assert b"whisper-x" in asr.body
    assert b'name="language"' in asr.body
    assert b"en-US" in asr.body


@responses.activate
def test_a_failing_transcription_answers_audio_without_marks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A transcription error is logged at WARNING and the audio comes back with no marks."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")
    responses.add(responses.POST, f"{TIMING}/audio/transcriptions", status=500, json={})
    ctx = _ctx(tmp_path, timing_url=TIMING)
    with caplog.at_level(logging.WARNING, logger=ctx.logger.name):
        audio = SpeechOpenAiPlugin().synthesize("Hello world.", "nova", 1.0, ctx)
    assert audio == SpeechAudio(b"ID3", "audio/mpeg")
    assert audio.marks == ()
    assert any(record.levelno == logging.WARNING for record in caplog.records)
    assert "asr-secret" not in caplog.text


@responses.activate
def test_no_timing_url_makes_no_transcription_request(tmp_path: Path) -> None:
    """Without a timing URL the core estimates: no transcription call, no marks."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")
    audio = SpeechOpenAiPlugin().synthesize("Hello world.", "nova", 1.0, _ctx(tmp_path))
    assert audio.marks == ()
    assert all("transcriptions" not in call.request.url for call in responses.calls)


def _style(tag: str) -> SpeechStyle:
    """Build a SpeechStyle of the given tag."""
    return SpeechStyle(tag=tag)
