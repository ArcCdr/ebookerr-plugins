"""Voice details for the OpenAI-compatible speech plugin.

A speech server lists voice ids and nothing more, so the read-aloud Cast would have no gender, age
or accent to match a character against. This module fills the gap from three sources, strongest
first: the user's *Voice details* lines, the ``KNOWN_OPENAI`` table of OpenAI's own voices, and the
Kokoro naming scheme (``af_bella`` is an American English female voice).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ebookerr_sdk.spi import AGES, GENDERS, Voice

KNOWN_OPENAI: dict[str, tuple[str, str]] = {
    "alloy": ("neutral", ""),
    "ash": ("male", ""),
    "ballad": ("male", ""),
    "coral": ("female", ""),
    "echo": ("male", ""),
    "fable": ("male", "British"),
    "nova": ("female", ""),
    "onyx": ("male", ""),
    "sage": ("female", ""),
    "shimmer": ("female", ""),
    "verse": ("male", ""),
}
"""OpenAI's voices: id → ``(gender, accent)``."""

_KOKORO_LANGUAGES: dict[str, tuple[str, str]] = {
    "a": ("American English", "en-US"),
    "b": ("British English", "en-GB"),
    "e": ("Spanish", "es"),
    "f": ("French", "fr-FR"),
    "h": ("Hindi", "hi"),
    "i": ("Italian", "it"),
    "j": ("Japanese", "ja"),
    "p": ("Brazilian Portuguese", "pt-BR"),
    "z": ("Mandarin", "zh-CN"),
}
"""A Kokoro id's first letter → ``(accent, BCP 47 language)``."""

_KOKORO_GENDERS = {"f": "female", "m": "male"}
"""A Kokoro id's second letter → gender."""


def kokoro_details(voice_id: str) -> tuple[str, str, str] | None:
    """Read gender, accent and language from a Kokoro-style voice id such as ``af_bella``.

    Args:
        voice_id: The voice's id.

    Returns:
        ``(gender, accent, language)``, or ``None`` when the id does not follow the scheme.
    """
    if len(voice_id) < 4 or voice_id[2] != "_":
        return None
    language = _KOKORO_LANGUAGES.get(voice_id[0])
    gender = _KOKORO_GENDERS.get(voice_id[1])
    if language is None or gender is None:
        return None
    return (gender, language[0], language[1])


def parse_voice_details(text: str) -> dict[str, dict[str, Any]]:
    """Parse the *Voice details* setting: one ``id = gender, age, accent, trait, …`` per line.

    Every part after the id is optional and may be empty (``id = , , British``). A line without
    ``=``, without an id, or with a gender or age outside the SDK's lists is skipped.

    Args:
        text: The setting's text.

    Returns:
        Voice id → the details the line gave (only the non-empty ones).
    """
    parsed: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        voice_id, separator, rest = line.partition("=")
        voice_id = voice_id.strip()
        if not separator or not voice_id:
            continue
        parts = [part.strip() for part in rest.split(",")]
        gender = parts[0]
        age = parts[1] if len(parts) > 1 else ""
        accent = parts[2] if len(parts) > 2 else ""
        traits = tuple(part for part in parts[3:] if part)
        # A value outside the SDK's lists would make the whole Voice invalid: drop the line.
        if (gender and gender not in GENDERS) or (age and age not in AGES):
            continue
        details = {"gender": gender, "age": age, "accent": accent, "traits": traits}
        parsed[voice_id] = {key: value for key, value in details.items() if value}
    return parsed


def voice_with_details(voice_id: str, overrides: Mapping[str, Mapping[str, Any]]) -> Voice:
    """Build one ``Voice`` with the best details known for its id.

    Args:
        voice_id: The voice's id (also its name).
        overrides: The parsed *Voice details* lines; their fields win over the known tables.

    Returns:
        The voice; fields nobody knows stay empty.
    """
    details: dict[str, Any] = {}
    kokoro = kokoro_details(voice_id)
    if voice_id in KNOWN_OPENAI:
        gender, accent = KNOWN_OPENAI[voice_id]
        details = {"gender": gender, "accent": accent}
    elif kokoro is not None:
        details = {"gender": kokoro[0], "accent": kokoro[1], "language": kokoro[2]}
    # The user's own line wins, field by field.
    details.update(overrides.get(voice_id, {}))
    try:
        return Voice(id=voice_id, name=voice_id, **{k: v for k, v in details.items() if v})
    except ValueError:
        # A detail the SDK refuses (an over-long accent, say) must not hide the voice itself.
        return Voice(id=voice_id, name=voice_id)
