"""The OpenAI-compatible speech plugin: reads books aloud through a speech server.

A Book plugin holding ``[roles.speech]`` with the ``design``, ``clone``, ``styles`` and
``styles_with_reference`` capabilities. It offers the voices the
user typed, else the ones the server lists, else six common defaults, each with the gender, age and
accent it knows (see :mod:`speech_openai.voice_details`), and turns one segment of text into audio
with the server's ``/audio/speech`` endpoint. The calls go through the SDK's generation support,
so the server's credentials, circuit and reachability check behave as for every other generation
plugin.
With the *Styles* setting on, a narration style rides along as the request's instructions.
With a *Design model* it designs a voice from a profile (the profile composed as instructions),
and with a *Clone model* it speaks with a saved voice's clip (``ref_audio`` and ``ref_text``).
With a *Word timing URL* it transcribes each segment's audio and aligns the heard words to the
text, so the reader highlights each word as it is spoken; without one, the core estimates. A
transcription that fails is logged once per outage and not asked again for a minute.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from ebookerr_sdk.generation.client import (
    SPEECH_FORMATS,
    GenerationError,
    check_reachable,
    list_models,
    list_voices,
    transcribe_words,
)
from ebookerr_sdk.generation.support import model_options, speak
from ebookerr_sdk.speech import align_marks
from ebookerr_sdk.spi import (
    MAX_SPEECH_MARKS,
    MAX_VOICES,
    STYLE_TAGS,
    PluginContext,
    SettingOptions,
    SpeechAudio,
    SpeechStyle,
    Voice,
    VoiceProfile,
    VoiceReference,
)
from ebookerr_sdk.spi.manifest import package_manifest

from speech_openai.voice_details import parse_voice_details, voice_with_details

logger = logging.getLogger(__name__)

DEFAULT_VOICES = ("alloy", "echo", "fable", "nova", "onyx", "shimmer")
"""The voices offered when the user lists none and the server lists none."""

SYNTHESIZE_TIMEOUT_S = 50.0
"""How long to wait for one segment's audio before treating the server as unreachable."""

TRANSCRIBE_TIMEOUT_S = 20.0
"""How long to wait for one segment's transcription; a longer wait is treated as an outage."""

TIMING_DOWN_S = 600
"""How long an outage of the timing server is remembered, renewed by each failure."""

TIMING_WAIT_S = 60
"""How long no transcription is asked for after one fails."""

TIMING_DOWN_KEY = "timing_down"
"""The state key set while the timing server is failing; its absence means it answers."""

TIMING_WAIT_KEY = "timing_wait"
"""The state key set for ``TIMING_WAIT_S`` after a failure: no transcription is asked for."""

NO_MODEL_MESSAGE = "The speech server has no model installed."
"""The Test's line for a server that lists no model at all."""

DEFAULT_MODEL_NAMES = frozenset({"tts-1", "whisper-1"})
"""Model names servers answer without listing; the Test passes them when any model is listed."""

MODEL_FIELDS = frozenset({"model", "design_model", "clone_model"})
"""The settings whose choices are the models the server lists."""

_OFF_VALUES = frozenset({"", "off", "false", "0"})
"""Setting values that switch a capability off."""


def _flag(ctx: PluginContext, key: str) -> bool:
    """Tell whether a setting is switched on (not empty, ``off``, ``false`` or ``0``)."""
    value = ctx.settings.get(key)
    return str(value if value is not None else "").strip().lower() not in _OFF_VALUES


def _styles_on(ctx: PluginContext) -> bool:
    """Tell whether the *Styles* setting sends styles as instructions."""
    return str(ctx.settings.get("styles") or "off") == "instructions"


def _setting(ctx: PluginContext, key: str) -> str:
    """Read one setting as a trimmed string; ``""`` when it is unset."""
    return str(ctx.settings.get(key) or "").strip()


def _profile_instructions(profile: VoiceProfile) -> str:
    """Compose a voice profile as the design request's instructions.

    Args:
        profile: The voice the reader described.

    Returns:
        ``"{age} {gender} voice, {accent} accent, {traits}. {description}"`` with the empty parts
        dropped, for example ``"senior male voice, Scottish accent, gruff. slow"``.
    """
    who = " ".join(word for word in (profile.age, profile.gender) if word)
    parts = [f"{who} voice"] if who else []
    if profile.accent:
        parts.append(f"{profile.accent} accent")
    if profile.traits:
        parts.append(", ".join(profile.traits))
    head = ", ".join(parts)
    # The description follows the sentence of details, each dropped when empty.
    return " ".join(part for part in (f"{head}." if head else "", profile.description) if part)


def _model_problem(base_url: str, ctx: PluginContext, fields: Sequence[tuple[str, str]]) -> str:
    """Name the first model a server does not serve, for the Test to report.

    The server's own list is read once. A list that cannot be read is not judged: the synthesis
    reports its own reason when it runs. A server that lists no model fails; so does a named
    model it does not list, unless the name is one servers answer by default.

    Args:
        base_url: The server whose list is read.
        ctx: The test context, for the server's credentials.
        fields: ``(model name, field label)`` pairs to check; an empty name is skipped.

    Returns:
        The line to show, or ``""`` when nothing is wrong.
    """
    try:
        served = list_models("openai", base_url, headers=dict(ctx.auth_headers(base_url)))
    except GenerationError:
        return ""
    if not served:
        return NO_MODEL_MESSAGE
    for name, label in fields:
        if name and name not in DEFAULT_MODEL_NAMES and name not in served:
            return f'The speech server does not serve {label} "{name}".'
    return ""


class SpeechOpenAiPlugin:
    """Speaks one segment of text at a time through an OpenAI-compatible speech server."""

    manifest = package_manifest(__file__)

    def voices(self, ctx: PluginContext) -> list[Voice]:
        """List the voices to offer in the Voice menu.

        The ``voices`` setting wins (split at commas, trimmed, first occurrence kept); when it is
        empty the server's list is used, and ``DEFAULT_VOICES`` when the server lists none.

        Args:
            ctx: The call's context; reads ``base_url`` and ``voices`` from ``ctx.settings``.

        Returns:
            At most ``MAX_VOICES`` voices, each named by its id, with the details known for it
            and, while *Styles* is ``instructions``, every style tag.
        """
        names = list(
            dict.fromkeys(
                part.strip()
                for part in str(ctx.settings.get("voices") or "").split(",")
                if part.strip()
            )
        )
        if not names:
            base_url = str(ctx.settings.get("base_url") or "").strip()
            # The server's own list, when it has one; otherwise the common OpenAI voices.
            listed = list_voices(base_url, headers=dict(ctx.auth_headers(base_url)))
            names = list(listed) if listed else list(DEFAULT_VOICES)
        overrides = parse_voice_details(str(ctx.settings.get("voice_details") or ""))
        voices = [voice_with_details(name, overrides) for name in names[:MAX_VOICES]]
        if _styles_on(ctx):
            # The server follows free-text instructions, so it can render every tag.
            voices = [replace(voice, styles=STYLE_TAGS) for voice in voices]
        return voices

    def design_voice(
        self, profile: VoiceProfile, sample_text: str, ctx: PluginContext
    ) -> SpeechAudio:
        """Make a clip of the sample text in a new voice fitting the profile.

        The request goes to the *Design model* with the first configured voice (``default`` when
        none is set) and the profile composed as the instructions.

        Args:
            profile: The voice the reader described.
            sample_text: The text the clip speaks.
            ctx: The call's context; reads ``base_url``, ``design_model``, ``voices``,
                ``format`` and ``instructions_field``.

        Returns:
            The clip.

        Raises:
            ValueError: The Base URL or the Design model is not set.
        """
        base_url = _setting(ctx, "base_url")
        design_model = _setting(ctx, "design_model")
        if not base_url or not design_model:
            raise ValueError("set the server's Base URL and Design model")
        configured = [part.strip() for part in _setting(ctx, "voices").split(",") if part.strip()]
        return self._speak(
            ctx,
            model=design_model,
            voice=configured[0] if configured else "default",
            text=sample_text,
            rate=1.0,
            instructions=_profile_instructions(profile),
        )

    def synthesize(
        self,
        text: str,
        voice: str,
        rate: float,
        ctx: PluginContext,
        *,
        style: SpeechStyle | None = None,
        reference: VoiceReference | None = None,
    ) -> SpeechAudio:
        """Turn one segment of text into audio with the chosen voice.

        Args:
            text: One segment's text.
            voice: The ``Voice.id`` the user picked.
            rate: The speed multiplier (0.75–2.0).
            ctx: The call's context; reads ``base_url``, ``model``, ``format``, ``styles``,
                ``instructions_field``, ``clone_model``, ``styles_with_reference``,
                ``timing_url``, ``timing_model`` and ``timing_language``.
            style: The narration style; sent as instructions (``tag`` or ``tag: instructions``)
                when *Styles* is ``instructions`` and the style is not neutral; with a
                reference, only while *Styles with saved voices* is on.
            reference: A saved voice's clip: the request then goes to the *Clone model* with the
                clip as ``ref_audio`` and its words as ``ref_text``.

        Returns:
            The segment's audio; with a *Word timing URL*, its marks come from the aligned
            transcription, and none when the transcription fails (the core estimates).

        Raises:
            ValueError: The Base URL or the Model is not set, or a reference came without a
                Clone model.
        """
        base_url = _setting(ctx, "base_url")
        model = _setting(ctx, "model")
        if not base_url or not model:
            raise ValueError("set the server's Base URL and Model")
        clip: tuple[bytes, str, str] | None = None
        if reference is not None:
            model = _setting(ctx, "clone_model")
            if not model:
                raise ValueError("set the server's Clone model")
            clip = (reference.data, reference.media_type, reference.text)
        instructions = ""
        styled = reference is None or _flag(ctx, "styles_with_reference")
        if style is not None and style.tag != "neutral" and styled and _styles_on(ctx):
            instructions = style.tag + (f": {style.instructions}" if style.instructions else "")
        audio = self._speak(
            ctx,
            model=model,
            voice=voice,
            text=text,
            rate=rate,
            instructions=instructions,
            reference=clip,
        )
        return self._with_marks(audio, text, voice, ctx)

    def _speak(
        self,
        ctx: PluginContext,
        *,
        model: str,
        voice: str,
        text: str,
        rate: float,
        instructions: str,
        reference: tuple[bytes, str, str] | None = None,
    ) -> SpeechAudio:
        """Send one ``/audio/speech`` request with the configured server, format and field."""
        audio_format = str(ctx.settings.get("format") or "")
        return speak(
            ctx,
            base_url=_setting(ctx, "base_url"),
            model=model,
            voice=voice,
            text=text,
            speed=rate,
            response_format=audio_format if audio_format in SPEECH_FORMATS else "mp3",
            timeout_s=SYNTHESIZE_TIMEOUT_S,
            instructions=instructions,
            instructions_field=str(ctx.settings.get("instructions_field") or "instructions"),
            reference=reference,
        )

    def _with_marks(
        self, audio: SpeechAudio, text: str, voice: str, ctx: PluginContext
    ) -> SpeechAudio:
        """Add word marks to the audio from a transcription, when a timing URL is set.

        A failed transcription starts an outage: one WARNING is logged for it, and no
        transcription is asked for during ``TIMING_WAIT_S``. A transcription that answers ends
        the outage with an INFO line.

        Args:
            audio: The segment's audio.
            text: The text that was spoken.
            voice: The voice id; a voice with a language of its own (a Kokoro id) is timed in
                it, otherwise in the *Word timing language* setting.
            ctx: The call's context; reads ``timing_url``, ``timing_model``, ``timing_language``
                and ``voice_details``, and keeps the outage state.

        Returns:
            The audio with the aligned marks; the audio unchanged when no timing URL is set,
            when the server is in its wait, or when the transcription fails (the core estimates).
        """
        timing_url = _setting(ctx, "timing_url")
        if not timing_url:
            return audio
        if ctx.state_get(TIMING_WAIT_KEY):
            logger.debug("Word timing is paused after a failure, the words are estimated.")
            return audio
        overrides = parse_voice_details(str(ctx.settings.get("voice_details") or ""))
        language = voice_with_details(voice, overrides).language or _setting(ctx, "timing_language")
        try:
            heard = transcribe_words(
                timing_url,
                model=_setting(ctx, "timing_model") or "whisper-1",
                audio=audio.data,
                media_type=audio.media_type,
                language=language,
                headers=dict(ctx.auth_headers(timing_url)),
                timeout_s=TRANSCRIBE_TIMEOUT_S,
            )
        except GenerationError as exc:
            # The first failure of an outage is the one WARNING; the rest of it are DEBUG.
            message = "Word timing failed, the words are estimated: %s"
            if ctx.state_get(TIMING_DOWN_KEY) is None:
                logger.warning(message, exc)
            else:
                logger.debug(message, exc)
            ctx.state_set(TIMING_DOWN_KEY, True, ttl_s=TIMING_DOWN_S)
            ctx.state_set(TIMING_WAIT_KEY, True, ttl_s=TIMING_WAIT_S)
            # A failed timing must not lose the audio: the core estimates the marks instead.
            return audio
        # The server answered, so an outage, if there was one, is over.
        if ctx.state_get(TIMING_DOWN_KEY):
            ctx.state_delete(TIMING_DOWN_KEY)
            logger.info("Word timing answers again")
        # An empty result (too few of the words heard) leaves the audio without marks.
        marks = align_marks(text, heard)[:MAX_SPEECH_MARKS]
        return replace(audio, marks=marks)

    def test_connection(self, ctx: PluginContext) -> tuple[bool, str]:
        """Check the speech server answers, serves the models the settings name, and count voices.

        The Model, Design model and Clone model (when set) must be listed by the speech server;
        the Word timing model must be listed by the timing server when a Word timing URL is set.
        A server that lists no model fails; a list that cannot be read is not judged.

        Args:
            ctx: The test context; reads the settings from ``ctx.settings``.

        Returns:
            ``(ok, message)``, one line.
        """
        base_url = str(ctx.settings.get("base_url") or "").strip()
        try:
            check_reachable("openai", base_url, headers=dict(ctx.auth_headers(base_url)))
        except (GenerationError, ValueError) as exc:
            return (False, f"The speech server did not answer: {exc}")
        speech_fields = [
            (_setting(ctx, key), label)
            for key, label in (
                ("model", "Model"),
                ("design_model", "Design model"),
                ("clone_model", "Clone model"),
            )
        ]
        problem = _model_problem(base_url, ctx, speech_fields)
        if problem:
            return (False, problem)
        timing_url = _setting(ctx, "timing_url")
        if timing_url:
            timing_model = _setting(ctx, "timing_model") or "whisper-1"
            problem = _model_problem(timing_url, ctx, [(timing_model, "Word timing model")])
            if problem:
                return (False, problem)
        try:
            count = len(self.voices(ctx))
        except (GenerationError, ValueError) as exc:
            return (False, f"The speech server did not answer: {exc}")
        return (True, f"The speech server answers and offers {count} voice(s).")

    def setting_options(
        self, key: str, values: Mapping[str, Any], ctx: PluginContext
    ) -> SettingOptions:
        """List the models the server serves, for the Model, Design model and Clone model fields.

        Args:
            key: The field asked about.
            values: The current Base URL (``base_url``).
            ctx: The plugin's context, for the server's credentials.

        Returns:
            The server's models, or why none could be listed.
        """
        if key not in MODEL_FIELDS:
            return SettingOptions(problem="This field lists no choices.")
        return model_options("openai", str(values.get("base_url") or ""), ctx)
