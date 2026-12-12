"""The narration analysis: what the model is asked, and how its answer becomes a cast and a script.

One chapter is analysed in pieces of at most ``max_words`` spoken words. For each piece
:func:`build_messages` turns the chapter's speech units into a chat, the model answers one JSON
object shaped like :data:`ANSWER_SCHEMA`, and :func:`parse_answer` turns that object into an
updated :class:`~ebookerr_sdk.speech.Cast` and the fields of a
:class:`~ebookerr_sdk.speech.ChapterScript`. The model's answer is untrusted: every id, enum,
length and number is checked or clamped here, and a line for a unit or a speaker the chapter
does not have is dropped, so what leaves this module always satisfies the narration format.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from ebookerr_sdk.speech import NARRATOR, Cast, CastMember, Direction, Pronunciation, SpeechUnit
from ebookerr_sdk.spi import AGES, GENDERS, STYLE_TAGS, VoiceProfile

DEFAULT_PROMPT = (
    "You direct an audiobook. You receive one part of a chapter as numbered units, one per line "
    'as "<number>: <text>"; a unit marked [quote] is spoken inside quotation marks.\n'
    'For each [quote] unit, say who speaks it: the id of a character, or "narrator" when no '
    "character does. Give its style, one of: "
    + ", ".join(STYLE_TAGS)
    + ". Add short delivery instructions only when they help, and a pause after it in "
    "milliseconds (0 to 3000) only when the story calls for one.\n"
    "List every new character and every known character whose description changes: an id of "
    "lowercase letters, digits and underscores, the name, other names the text uses, gender, "
    "age, accent, traits and how they speak. Reuse the ids of the known characters.\n"
    "Suggest a pronunciation for each invented name or odd word, as the word and how to say it.\n"
    "Write a summary of this part of the chapter in at most 120 words.\n"
    "Answer with JSON only."
)
"""The instructions the model receives with each piece of a chapter (the ``prompt`` setting)."""

_MAX_MEMBERS = 200
_MAX_PRONUNCIATIONS = 100
_MAX_SUMMARY = 1200
_MAX_PAUSE_MS = 3000
_ID_CHARS = re.compile(r"[^a-z0-9_]+")

ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["characters", "lines", "pronunciations", "summary"],
    "properties": {
        "characters": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "id",
                    "name",
                    "aliases",
                    "gender",
                    "age",
                    "accent",
                    "traits",
                    "description",
                ],
                "properties": {
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                    "aliases": {"type": "array", "items": {"type": "string"}},
                    "gender": {"type": "string", "enum": [*GENDERS, ""]},
                    "age": {"type": "string", "enum": [*AGES, ""]},
                    "accent": {"type": "string"},
                    "traits": {"type": "array", "items": {"type": "string"}},
                    "description": {"type": "string"},
                },
            },
        },
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["unit", "speaker", "style", "instructions", "pause_after_ms"],
                "properties": {
                    "unit": {"type": "integer"},
                    "speaker": {"type": "string"},
                    "style": {"type": "string", "enum": list(STYLE_TAGS)},
                    "instructions": {"type": "string"},
                    "pause_after_ms": {"type": "integer"},
                },
            },
        },
        "pronunciations": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["word", "say"],
                "properties": {"word": {"type": "string"}, "say": {"type": "string"}},
            },
        },
        "summary": {"type": "string"},
    },
}
"""The JSON schema of the answer, sent to the model as a strict ``json_schema`` response format."""


def spoken_units(units: Sequence[SpeechUnit]) -> list[SpeechUnit]:
    """Return the units a voice says: those whose spoken text is not empty.

    Args:
        units: A chapter's speech units.

    Returns:
        The units with a non-empty ``say``, in chapter order.
    """
    return [unit for unit in units if unit.say.strip()]


def split_units(units: Sequence[SpeechUnit], max_words: int) -> list[list[SpeechUnit]]:
    """Cut a chapter's spoken units into pieces of at most *max_words* spoken words.

    A sentence is never cut: the units of one sentence stay in one piece, so a piece may exceed
    *max_words* when one sentence alone does.

    Args:
        units: A chapter's speech units.
        max_words: The largest piece, in spoken words; below 1 it is taken as 1.

    Returns:
        The pieces in chapter order; empty when no unit is spoken.
    """
    limit = max(1, max_words)
    pieces: list[list[SpeechUnit]] = []
    current: list[SpeechUnit] = []
    words = 0
    for unit in spoken_units(units):
        size = len(unit.say.split())
        # Open a new piece only at a sentence edge, once the current one would overflow.
        if current and words + size > limit and unit.sentence != current[-1].sentence:
            pieces.append(current)
            current, words = [], 0
        current.append(unit)
        words += size
    if current:
        pieces.append(current)
    return pieces


def _describe(member: CastMember) -> str:
    """Return the one line that tells the model what is known of a character."""
    profile = member.profile
    details = [
        part
        for part in (
            profile.gender,
            profile.age,
            profile.accent,
            ", ".join(profile.traits),
            profile.description,
        )
        if part
    ]
    names = f" (also {', '.join(member.aliases)})" if member.aliases else ""
    suffix = f": {'; '.join(details)}" if details else ""
    return f"- {member.id}: {member.name}{names}{suffix}"


def build_messages(
    prompt: str, cast: Cast, units: Sequence[SpeechUnit], title: str
) -> list[dict[str, str]]:
    """Build the chat the model answers for one piece of a chapter.

    The system message is the *prompt*. The user message names the book, lists the characters
    known so far and then the piece, one unit per line as ``"<id>: <say>"``, a quote unit as
    ``"<id>: [quote] <say>"``.

    Args:
        prompt: The instructions (the ``prompt`` setting).
        cast: The characters known so far.
        units: The piece's units; a unit with no spoken text is left out.
        title: The book's title, or ``""``.

    Returns:
        The messages, ``{"role", "content"}`` each.
    """
    known = "\n".join(_describe(member) for member in cast.members) or "(none yet)"
    lines = [
        f"{unit.id}: [quote] {unit.say}" if unit.quote else f"{unit.id}: {unit.say}"
        for unit in spoken_units(units)
    ]
    user = f"Book: {title or 'untitled'}\n\nKnown characters:\n{known}\n\nUnits:\n" + "\n".join(
        lines
    )
    return [{"role": "system", "content": prompt}, {"role": "user", "content": user}]


def _text(value: Any, limit: int) -> str:
    """Return *value* as stripped text cut to *limit* characters; ``""`` when it is no string."""
    return value.strip()[:limit] if isinstance(value, str) else ""


def _texts(value: Any, count: int, limit: int) -> tuple[str, ...]:
    """Return up to *count* distinct non-empty strings of the list *value*, each cut to *limit*."""
    if not isinstance(value, list):
        return ()
    found: list[str] = []
    for item in value:
        text = _text(item, limit)
        if text and text not in found:
            found.append(text)
    return tuple(found[:count])


def _member_id(value: Any) -> str:
    """Return a character id the format accepts, or ``""`` when *value* gives none."""
    if not isinstance(value, str):
        return ""
    return _ID_CHARS.sub("_", value.strip().lower()).strip("_")[:40]


def _merge_member(known: CastMember | None, row: Mapping[str, Any], member_id: str) -> CastMember:
    """Return the character *row* describes, taking what *row* states over what *known* holds."""
    old = known.profile if known is not None else VoiceProfile()
    gender = row.get("gender")
    age = row.get("age")
    traits = _texts(row.get("traits"), 8, 30)
    profile = VoiceProfile(
        gender=gender if gender in GENDERS else old.gender,
        age=age if age in AGES else old.age,
        accent=_text(row.get("accent"), 40) or old.accent,
        traits=traits or old.traits,
        description=_text(row.get("description"), 500) or old.description,
        language=old.language,
    )
    name = _text(row.get("name"), 100) or (known.name if known is not None else member_id)
    aliases = (known.aliases if known is not None else ()) + _texts(row.get("aliases"), 10, 100)
    merged = tuple(dict.fromkeys(alias for alias in aliases if alias != name))[:10]
    return CastMember(
        id=member_id,
        name=name,
        aliases=merged,
        profile=profile,
        lines=known.lines if known is not None else 0,
    )


def _update_cast(cast: Cast, rows: Any) -> Cast:
    """Return *cast* with the characters of the answer's ``characters`` merged in."""
    members = {member.id: member for member in cast.members}
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            member_id = _member_id(row.get("id"))
            if not member_id or member_id == NARRATOR:
                continue
            # A new character beyond the cast's bound is left out; a known one is always updated.
            if member_id not in members and len(members) >= _MAX_MEMBERS:
                continue
            members[member_id] = _merge_member(members.get(member_id), row, member_id)
    return Cast(members=tuple(members.values()), narrator=cast.narrator)


def _pause(value: Any) -> int:
    """Return a pause in milliseconds held to ``0..3000``; ``0`` when *value* is no number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return max(0, min(_MAX_PAUSE_MS, int(value)))


def _directions(rows: Any, units: Mapping[int, SpeechUnit], cast: Cast) -> tuple[Direction, ...]:
    """Return the valid directions of the answer's ``lines``, one per unit, in unit order."""
    speakers = {NARRATOR, *(member.id for member in cast.members)}
    found: dict[int, Direction] = {}
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, Mapping):
            continue
        unit = row.get("unit")
        speaker = _member_id(row.get("speaker"))
        # A line for a unit the chapter lacks, or for a speaker nobody declared, is dropped.
        if not isinstance(unit, int) or isinstance(unit, bool) or unit not in units:
            continue
        if speaker not in speakers:
            continue
        if unit in found:
            continue
        style = row.get("style")
        found[unit] = Direction(
            unit=unit,
            speaker=speaker,
            style=style if style in STYLE_TAGS else "neutral",
            instructions=_text(row.get("instructions"), 300),
            pause_after_ms=_pause(row.get("pause_after_ms")),
        )
    return tuple(found[unit] for unit in sorted(found))


def _pronunciations(rows: Any) -> tuple[Pronunciation, ...]:
    """Return the answer's ``pronunciations`` as rules, one per word, at most 100."""
    found: dict[str, Pronunciation] = {}
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, Mapping):
            continue
        word = _text(row.get("word"), 100)
        say = _text(row.get("say"), 200)
        if word and say and word.lower() not in found:
            found[word.lower()] = Pronunciation(match=word, say=say)
    return tuple(found.values())[:_MAX_PRONUNCIATIONS]


def parse_answer(
    answer: Mapping[str, Any], units: Sequence[SpeechUnit], cast: Cast
) -> tuple[Cast, dict[str, Any]]:
    """Turn one model answer into an updated cast and the fields of a chapter script.

    Args:
        answer: The model's JSON object (untrusted).
        units: The speech units of the piece that was analysed; a line for another unit is
            dropped.
        cast: The characters known before this answer.

    Returns:
        The cast with the answer's characters merged in, each attributed quote unit counted into
        its member's ``lines``; and a dict with ``directions``, ``pronunciations`` and
        ``summary``, the fields of a :class:`~ebookerr_sdk.speech.ChapterScript` besides its
        ``chapter`` and ``digest``.
    """
    updated = _update_cast(cast, answer.get("characters"))
    by_id = {unit.id: unit for unit in units}
    directions = _directions(answer.get("lines"), by_id, updated)

    # Count each attributed quote unit once into its character's line total.
    counts: dict[str, int] = {}
    for direction in directions:
        if direction.speaker != NARRATOR and by_id[direction.unit].quote:
            counts[direction.speaker] = counts.get(direction.speaker, 0) + 1
    members = tuple(
        CastMember(
            id=member.id,
            name=member.name,
            aliases=member.aliases,
            profile=member.profile,
            lines=member.lines + counts.get(member.id, 0),
        )
        for member in updated.members
    )
    fields = {
        "directions": directions,
        "pronunciations": _pronunciations(answer.get("pronunciations")),
        "summary": _text(answer.get("summary"), _MAX_SUMMARY),
    }
    return Cast(members=members, narrator=updated.narrator), fields
