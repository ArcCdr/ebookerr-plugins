"""Tests for the OpenAI-compatible speech plugin: manifest, voices, synthesis, test and options."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import requests
import responses
from ebookerr_sdk.generation.client import EndpointUnreachable
from ebookerr_sdk.spi import PluginType, SettingOptions, SpeechAudio
from ebookerr_sdk.testing import FakeContext
from speech_openai import plugin
from speech_openai.plugin import DEFAULT_VOICES, SpeechOpenAiPlugin

BASE = "http://speech.test/v1"


def _ctx(tmp_path: Path, **overrides: Any) -> FakeContext:
    """Build a FakeContext holding the plugin's settings and a Bearer header for the host."""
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
        auth_by_host={"speech.test": {"Authorization": "Bearer secret"}},
    )


def _answer_check() -> None:
    """Answer the reachability check every synthesis makes first."""
    responses.add(responses.GET, f"{BASE}/models", json={"data": []})


def test_manifest_declares_a_speech_book_plugin() -> None:
    """The manifest parses as a book plugin holding the speech role."""
    manifest = SpeechOpenAiPlugin.manifest
    assert manifest.id == "speech_openai"
    assert manifest.plugin_type is PluginType.BOOK
    assert manifest.roles.speech is True
    assert manifest.spi_version == "4.4"
    assert manifest.version == "1.1.0"


@responses.activate
def test_voices_from_the_setting_need_no_request(tmp_path: Path) -> None:
    """A voices setting is split, trimmed and de-duplicated without asking the server."""
    voices = SpeechOpenAiPlugin().voices(_ctx(tmp_path, voices="nova, alloy, nova"))
    assert [v.id for v in voices] == ["nova", "alloy"]
    assert [v.name for v in voices] == ["nova", "alloy"]
    assert len(responses.calls) == 0


@responses.activate
def test_voices_from_the_server_list(tmp_path: Path) -> None:
    """An empty setting lists the voices the server offers."""
    responses.add(responses.GET, f"{BASE}/audio/voices", json={"voices": ["af_bella", "am_adam"]})
    voices = SpeechOpenAiPlugin().voices(_ctx(tmp_path))
    assert [v.id for v in voices] == ["af_bella", "am_adam"]
    assert responses.calls[0].request.headers["Authorization"] == "Bearer secret"


@responses.activate
def test_voices_fall_back_to_the_defaults_when_the_server_lists_none(tmp_path: Path) -> None:
    """A server answering 404 offers the six default voices."""
    responses.add(responses.GET, f"{BASE}/audio/voices", status=404)
    voices = SpeechOpenAiPlugin().voices(_ctx(tmp_path))
    assert tuple(v.id for v in voices) == DEFAULT_VOICES
    assert len(voices) == 6


@responses.activate
def test_synthesize_posts_the_request_and_returns_the_audio(tmp_path: Path) -> None:
    """Synthesis posts the OpenAI body with the chosen format and returns the audio."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"OggS", content_type="audio/ogg")
    audio = SpeechOpenAiPlugin().synthesize(
        "Hello there.", "nova", 1.25, _ctx(tmp_path, format="opus")
    )
    assert audio == SpeechAudio(b"OggS", "audio/ogg")
    post = responses.calls[-1].request
    assert json.loads(post.body) == {
        "model": "tts-1",
        "voice": "nova",
        "input": "Hello there.",
        "speed": 1.25,
        "response_format": "opus",
    }
    assert post.headers["Authorization"] == "Bearer secret"


@responses.activate
def test_an_unknown_format_setting_synthesizes_mp3(tmp_path: Path) -> None:
    """A format outside the supported three falls back to MP3."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")
    audio = SpeechOpenAiPlugin().synthesize("Hi.", "nova", 1.0, _ctx(tmp_path, format="flac"))
    assert audio.media_type == "audio/mpeg"
    assert json.loads(responses.calls[-1].request.body)["response_format"] == "mp3"


@responses.activate
def test_an_unreachable_server_raises_and_counts_a_failure(tmp_path: Path) -> None:
    """A dead server raises EndpointUnreachable and the circuit records a failure."""
    responses.add(responses.GET, f"{BASE}/models", body=requests.ConnectionError("down"))
    ctx = _ctx(tmp_path)
    with pytest.raises(EndpointUnreachable):
        SpeechOpenAiPlugin().synthesize("Hi.", "nova", 1.0, ctx)
    assert ctx.circuit.failed


@pytest.mark.parametrize("setting", [{"base_url": ""}, {"model": ""}])
def test_synthesize_without_a_server_or_model_is_refused(
    tmp_path: Path, setting: dict[str, str]
) -> None:
    """An empty Base URL or Model raises a ValueError naming both settings."""
    with pytest.raises(ValueError, match="set the server's Base URL and Model"):
        SpeechOpenAiPlugin().synthesize("Hi.", "nova", 1.0, _ctx(tmp_path, **setting))


@responses.activate
def test_test_connection_reports_the_voice_count(tmp_path: Path) -> None:
    """A live server answers the success line with its voice count."""
    responses.add(responses.GET, f"{BASE}/models", json={"data": [{"id": "tts-1"}]})
    responses.add(responses.GET, f"{BASE}/audio/voices", json={"voices": ["af_bella", "am_adam"]})
    ok, message = SpeechOpenAiPlugin().test_connection(_ctx(tmp_path))
    assert (ok, message) == (True, "The speech server answers and offers 2 voice(s).")


TIMING = "http://asr.test/v1"
PASSING = (True, "The speech server answers and offers 2 voice(s).")


@pytest.mark.parametrize(
    ("served", "settings", "timing_served", "expected"),
    [
        pytest.param(
            [],
            {},
            None,
            (False, "The speech server has no model installed."),
            id="no-model-listed",
        ),
        pytest.param(
            ["af_bella"],
            {"model": "kokoro-82m"},
            None,
            (False, 'The speech server does not serve Model "kokoro-82m".'),
            id="model-missing",
        ),
        pytest.param(
            ["tts-1"],
            {"clone_model": "qwen-base"},
            None,
            (False, 'The speech server does not serve Clone model "qwen-base".'),
            id="clone-model-missing",
        ),
        pytest.param(
            ["tts-1"],
            {"timing_url": TIMING},
            [],
            (False, "The speech server has no model installed."),
            id="timing-server-without-its-model",
        ),
        pytest.param(
            ["kokoro"],
            {},
            None,
            PASSING,
            id="tts-1-passes-on-a-server-with-one-model",
        ),
        pytest.param(
            None,
            {"model": "kokoro-82m"},
            None,
            PASSING,
            id="an-unreadable-list-is-not-judged",
        ),
    ],
)
@responses.activate
def test_test_connection_judges_the_models_the_settings_name(
    tmp_path: Path,
    served: list[str] | None,
    settings: dict[str, Any],
    timing_served: list[str] | None,
    expected: tuple[bool, str],
) -> None:
    """Test fails by name when a set model is not served; a list that cannot be read passes.

    ``served`` None answers the model list with HTTP 500, which the reachability check accepts
    but the listing cannot read.
    """
    if served is None:
        responses.add(responses.GET, f"{BASE}/models", status=500)
    else:
        responses.add(
            responses.GET, f"{BASE}/models", json={"data": [{"id": m} for m in served]}
        )
    if timing_served is not None:
        responses.add(
            responses.GET,
            f"{TIMING}/models",
            json={"data": [{"id": m} for m in timing_served]},
        )
    ctx = _ctx(tmp_path, voices="nova, alloy", **settings)
    assert SpeechOpenAiPlugin().test_connection(ctx) == expected


@responses.activate
def test_test_connection_reports_a_dead_server(tmp_path: Path) -> None:
    """A dead server answers False with the did-not-answer line."""
    responses.add(responses.GET, f"{BASE}/models", body=requests.ConnectionError("down"))
    ok, message = SpeechOpenAiPlugin().test_connection(_ctx(tmp_path))
    assert ok is False
    assert "The speech server did not answer" in message


def test_test_connection_without_a_base_url_is_refused(tmp_path: Path) -> None:
    """An empty Base URL is reported as a failed test, not raised."""
    ok, message = SpeechOpenAiPlugin().test_connection(_ctx(tmp_path, base_url=""))
    assert ok is False
    assert "The speech server did not answer" in message


def test_the_model_field_lists_the_servers_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The Model field lists the server's models through model_options."""
    ctx = _ctx(tmp_path)
    seen: list[tuple[str, str, Any]] = []

    def fake_model_options(api: str, base_url: str, ctx_: Any) -> SettingOptions:
        seen.append((api, base_url, ctx_))
        return SettingOptions(options=("kokoro", "tts-1"))

    monkeypatch.setattr(plugin, "model_options", fake_model_options)
    result = SpeechOpenAiPlugin().setting_options("model", {"base_url": BASE}, ctx)
    assert result == SettingOptions(options=("kokoro", "tts-1"))
    assert seen == [("openai", BASE, ctx)]


def test_another_field_lists_nothing(tmp_path: Path) -> None:
    """A field other than Model lists no choices."""
    result = SpeechOpenAiPlugin().setting_options("voices", {}, _ctx(tmp_path))
    assert result.problem == "This field lists no choices."
