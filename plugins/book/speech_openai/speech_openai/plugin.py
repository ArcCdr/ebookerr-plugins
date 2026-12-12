"""The OpenAI-compatible speech plugin: reads books aloud through a speech server.

A Book plugin holding ``[roles.speech]`` with the ``styles`` capability. It offers the voices the
user typed, else the ones the server lists, else six common defaults, each with the gender, age and
accent it knows (see :mod:`speech_openai.voice_details`), and turns one segment of text into audio
with the server's ``/audio/speech`` endpoint. The calls go through the SDK's generation support,
so the server's credentials, circuit and reachability check behave as for every other generation
plugin.
With the *Styles* setting on, a narration style rides along as the request's instructions.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ebookerr_sdk.generation.client import (
    SPEECH_FORMATS,
    GenerationError,
    check_reachable,
    list_voices,
)
from ebookerr_sdk.generation.support import model_options, speak
from ebookerr_sdk.spi import (
    MAX_VOICES,
    STYLE_TAGS,
    PluginContext,
    SettingOptions,
    SpeechAudio,
    SpeechStyle,
    Voice,
    VoiceReference,
)
from ebookerr_sdk.spi.manifest import package_manifest

from speech_openai.voice_details import parse_voice_details, voice_with_details

DEFAULT_VOICES = ("alloy", "echo", "fable", "nova", "onyx", "shimmer")
"""The voices offered when the user lists none and the server lists none."""

SYNTHESIZE_TIMEOUT_S = 50.0
"""How long to wait for one segment's audio before treating the server as unreachable."""


def _styles_on(ctx: PluginContext) -> bool:
    """Tell whether the *Styles* setting sends styles as instructions."""
    return str(ctx.settings.get("styles") or "off") == "instructions"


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
            ctx: The call's context; reads ``base_url``, ``model``, ``format``, ``styles`` and
                ``instructions_field``.
            style: The narration style; sent as instructions (``tag`` or ``tag: instructions``)
                when *Styles* is ``instructions`` and the style is not neutral.
            reference: Unused: this plugin declares no ``clone`` capability.

        Returns:
            The segment's audio.

        Raises:
            ValueError: The Base URL or the Model is not set.
        """
        base_url = str(ctx.settings.get("base_url") or "").strip()
        model = str(ctx.settings.get("model") or "").strip()
        if not base_url or not model:
            raise ValueError("set the server's Base URL and Model")
        audio_format = str(ctx.settings.get("format") or "")
        instructions = ""
        if style is not None and style.tag != "neutral" and _styles_on(ctx):
            instructions = style.tag + (f": {style.instructions}" if style.instructions else "")
        field = str(ctx.settings.get("instructions_field") or "instructions")
        return speak(
            ctx,
            base_url=base_url,
            model=model,
            voice=voice,
            text=text,
            speed=rate,
            response_format=audio_format if audio_format in SPEECH_FORMATS else "mp3",
            timeout_s=SYNTHESIZE_TIMEOUT_S,
            instructions=instructions,
            instructions_field=field,
        )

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
        """List the models the server serves, for the Model field.

        Args:
            key: The field asked about.
            values: The current Base URL (``base_url``).
            ctx: The plugin's context, for the server's credentials.

        Returns:
            The server's models, or why none could be listed.
        """
        if key != "model":
            return SettingOptions(problem="This field lists no choices.")
        return model_options("openai", str(values.get("base_url") or ""), ctx)
