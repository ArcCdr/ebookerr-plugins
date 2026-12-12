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
text, so the reader highlights each word as it is spoken; without one, the core estimates.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ebookerr_sdk.generation.client import (
    SPEECH_FORMATS,
    GenerationError,
    check_reachable,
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

TRANSCRIBE_TIMEOUT_S = 60.0
"""How long to wait for one segment's transcription, which answers only when it is done."""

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
                ``timing_url`` and ``timing_model``.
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

        Args:
            audio: The segment's audio.
            text: The text that was spoken.
            voice: The voice id, whose language (when known) hints the transcription.
            ctx: The call's context; reads ``timing_url`` and ``timing_model``.

        Returns:
            The audio with the aligned marks; the audio unchanged when no timing URL is set or
            the transcription fails (a WARNING is logged and the core estimates).
        """
        timing_url = _setting(ctx, "timing_url")
        if not timing_url:
            return audio
        overrides = parse_voice_details(str(ctx.settings.get("voice_details") or ""))
        language = voice_with_details(voice, overrides).language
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
            # A failed timing must not lose the audio: the core estimates the marks instead.
            logger.warning("Word timing failed, the words are estimated: %s", exc)
            return audio
        marks = align_marks(text, heard)[:MAX_SPEECH_MARKS]
        return replace(audio, marks=marks)

    def test_connection(self, ctx: PluginContext) -> tuple[bool, str]:
        """Check the speech server answers and count the voices it offers.

        Args:
            ctx: The test context; reads the settings from ``ctx.settings``.

        Returns:
            ``(ok, message)``, one line.
        """
        base_url = str(ctx.settings.get("base_url") or "").strip()
        try:
            check_reachable("openai", base_url, headers=dict(ctx.auth_headers(base_url)))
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
