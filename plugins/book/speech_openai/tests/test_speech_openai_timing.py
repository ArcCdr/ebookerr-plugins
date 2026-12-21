"""Tests for the speech plugin's word timing: the language it sends and the outage back-off."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import responses
from ebookerr_sdk.spi import SpeechAudio
from ebookerr_sdk.testing import FakeContext
from speech_openai import plugin
from speech_openai.plugin import SpeechOpenAiPlugin

BASE = "http://speech.test/v1"
TIMING = "http://asr.test/v1"
PLUGIN_LOGGER = "speech_openai.plugin"
HEARD = {"words": [{"word": "Hello", "start": 0.0, "end": 0.4}]}


def _ctx(
    tmp_path: Path, clock: Callable[[], float] | None = None, **overrides: Any
) -> FakeContext:
    """Build a FakeContext with a Speech and a Word timing server, and an optional clock."""
    settings: dict[str, Any] = {
        "base_url": BASE,
        "model": "tts-1",
        "voices": "",
        "format": "mp3",
        "timing_url": TIMING,
    }
    settings.update(overrides)
    kwargs: dict[str, Any] = {} if clock is None else {"clock": clock}
    return FakeContext(settings=settings, library_root=tmp_path, **kwargs)


def _answer_speech() -> None:
    """Answer the speech server's reachability check and one synthesized clip."""
    responses.add(responses.GET, f"{BASE}/models", json={"data": []})
    responses.add(responses.POST, f"{BASE}/audio/speech", body=b"ID3", content_type="audio/mpeg")


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the plugin's WARNING records so far."""
    return [
        record
        for record in caplog.records
        if record.name == PLUGIN_LOGGER and record.levelno == logging.WARNING
    ]


def _asks(url_part: str = "/audio/transcriptions") -> int:
    """Count the transcription requests the test has made."""
    return sum(1 for call in responses.calls if url_part in call.request.url)


@pytest.mark.parametrize(
    ("voice", "timing_language", "expected"),
    [
        pytest.param("af_bella", "fr", "en-US", id="a-kokoro-voice-keeps-its-own-language"),
        pytest.param("saved:7", "fr", "fr", id="a-saved-voice-takes-the-setting"),
        pytest.param("saved:7", "", "", id="both-empty-sends-nothing"),
    ],
)
@responses.activate
def test_a_saved_voice_is_timed_in_the_language_of_the_setting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    voice: str,
    timing_language: str,
    expected: str,
) -> None:
    """A voice's own language wins; a voice with none takes the Word timing language setting.

    The spy passes each call through to the SDK, so the request still goes over HTTP.
    """
    _answer_speech()
    responses.add(responses.POST, f"{TIMING}/audio/transcriptions", json=HEARD)
    sent: list[str] = []
    real_transcribe = plugin.transcribe_words

    def spy(*args: Any, **kwargs: Any) -> Any:
        """Record the language the plugin asked for, then answer as the SDK does."""
        sent.append(kwargs["language"])
        return real_transcribe(*args, **kwargs)

    monkeypatch.setattr(plugin, "transcribe_words", spy)
    ctx = _ctx(tmp_path, timing_language=timing_language)
    SpeechOpenAiPlugin().synthesize("Hello world.", voice, 1.0, ctx)
    assert sent == [expected]


@responses.activate
def test_an_outage_is_one_warning_and_a_minute_without_asking(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """One WARNING for the outage, no request for a minute, and an INFO when the server answers.

    The four parts: the first fails (one request, one WARNING); the next, inside the minute,
    asks nothing; the one after the minute fails again (one more request, no second WARNING);
    the one after that answers (INFO, the outage state gone).
    """
    caplog.set_level(logging.DEBUG, logger=PLUGIN_LOGGER)
    now = [0.0]
    ctx = _ctx(tmp_path, clock=lambda: now[0])
    _answer_speech()
    responses.add(responses.POST, f"{TIMING}/audio/transcriptions", status=500, json={})
    responses.add(responses.POST, f"{TIMING}/audio/transcriptions", status=500, json={})
    responses.add(responses.POST, f"{TIMING}/audio/transcriptions", json=HEARD)
    speaker = SpeechOpenAiPlugin()

    speaker.synthesize("Hello world.", "nova", 1.0, ctx)
    assert _asks() == 1
    assert len(_warnings(caplog)) == 1

    now[0] = 10.0
    speaker.synthesize("Hello world.", "nova", 1.0, ctx)
    assert _asks() == 1
    assert len(_warnings(caplog)) == 1

    now[0] = 61.0
    speaker.synthesize("Hello world.", "nova", 1.0, ctx)
    assert _asks() == 2
    assert len(_warnings(caplog)) == 1

    now[0] = 122.0
    speaker.synthesize("Hello world.", "nova", 1.0, ctx)
    assert _asks() == 3
    assert len(_warnings(caplog)) == 1
    answered = [r for r in caplog.records if r.getMessage() == "Word timing answers again"]
    assert [r.levelno for r in answered] == [logging.INFO]
    assert ctx.state_get("timing_down") is None


@responses.activate
def test_a_transcription_of_other_words_leaves_the_estimate(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Words that are not the text's leave the audio without marks, and no WARNING."""
    caplog.set_level(logging.DEBUG, logger=PLUGIN_LOGGER)
    _answer_speech()
    responses.add(
        responses.POST,
        f"{TIMING}/audio/transcriptions",
        json={
            "words": [
                {"word": "completely", "start": 0.0, "end": 0.5},
                {"word": "different", "start": 0.6, "end": 1.0},
            ]
        },
    )
    audio = SpeechOpenAiPlugin().synthesize("Hello world.", "nova", 1.0, _ctx(tmp_path))
    assert audio == SpeechAudio(b"ID3", "audio/mpeg")
    assert audio.marks == ()
    assert _warnings(caplog) == []
