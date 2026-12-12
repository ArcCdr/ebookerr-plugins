"""Cutting a chapter into pieces, and merging what the pieces and chapters find (``FR-TTS-31``).

A chapter longer than the ``max_words`` setting is analysed piece by piece. :func:`pieces` cuts
its spoken units at block boundaries (and, for one block longer than the limit, at sentence
boundaries). The model answers each piece apart, so what it finds has to be merged:
:func:`merge_cast` folds the characters of an answer into the book's cast, whether the cast came
from an earlier piece of the chapter or from an earlier chapter, and :func:`merge_scripts` joins
the pieces' directions, pronunciations and summaries into the one script of the chapter.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from ebookerr_sdk.speech import Cast, CastMember, Direction, Pronunciation, SpeechUnit
from ebookerr_sdk.spi import VoiceProfile

_MAX_MEMBERS = 200
"""The most members a cast holds."""

_MAX_ALIASES = 10
"""The most aliases a member holds."""

_MAX_TRAITS = 8
"""The most traits a voice profile holds."""

_MAX_PRONUNCIATIONS = 100
"""The most pronunciations one chapter script holds."""

_MAX_SUMMARY = 1200
"""The longest summary a chapter script holds, in characters."""

_ID_CHARS = re.compile(r"[^a-z0-9_]+")
"""What an id slug replaces: every run of characters outside ``[a-z0-9_]``."""

_ID_LENGTH = 40
"""The longest member id."""

_SENTENCE_END = re.compile(r"[.!?…][\"'”’»)\]]*(?=\s|$)")
"""A sentence end: terminal punctuation, closing quotes or brackets, then a space or the end."""


def _spoken_words(unit: SpeechUnit) -> int:
    """Return the number of words a voice says for *unit*."""
    return len(unit.say.split())


def _segments(units: Sequence[SpeechUnit], max_words: int) -> list[list[SpeechUnit]]:
    """Return the spoken units as segments: one per block, an over-long block cut by sentences."""
    blocks: list[list[SpeechUnit]] = []
    for unit in units:
        if not unit.say.strip():
            continue
        if blocks and blocks[-1][-1].block == unit.block:
            blocks[-1].append(unit)
        else:
            blocks.append([unit])

    segments: list[list[SpeechUnit]] = []
    for block in blocks:
        if sum(_spoken_words(unit) for unit in block) <= max_words:
            segments.append(block)
            continue
        # One block longer than the limit: cut it at sentence boundaries, never inside one.
        current: list[SpeechUnit] = []
        words = 0
        for unit in block:
            size = _spoken_words(unit)
            if current and words + size > max_words and unit.sentence != current[-1].sentence:
                segments.append(current)
                current, words = [], 0
            current.append(unit)
            words += size
        segments.append(current)
    return segments


def pieces(units: Sequence[SpeechUnit], max_words: int) -> list[list[SpeechUnit]]:
    """Cut a chapter's spoken units into pieces of at most *max_words* spoken words.

    A piece ends at a block boundary. A block longer than *max_words* on its own is cut at
    sentence boundaries instead, and a sentence is never cut: one sentence longer than
    *max_words* is a piece of its own.

    Args:
        units: A chapter's speech units; a unit with no spoken text is left out.
        max_words: The largest piece, in spoken words; below 1 it is taken as 1.

    Returns:
        The pieces in chapter order; empty when no unit is spoken.
    """
    limit = max(1, max_words)
    found: list[list[SpeechUnit]] = []
    current: list[SpeechUnit] = []
    words = 0
    for segment in _segments(units, limit):
        size = sum(_spoken_words(unit) for unit in segment)
        # Open a new piece when the next segment would overflow the current one.
        if current and words + size > limit:
            found.append(current)
            current, words = [], 0
        current.extend(segment)
        words += size
    if current:
        found.append(current)
    return found


def _names(member: CastMember) -> set[str]:
    """Return the lower-cased names a member answers to: its name and its aliases."""
    return {member.name.casefold(), *(alias.casefold() for alias in member.aliases)}


def _slug(name: str) -> str:
    """Return an id slug of *name*: lowercase ``[a-z0-9_]``, at most 40 characters."""
    return _ID_CHARS.sub("_", name.strip().lower()).strip("_")[:_ID_LENGTH] or "character"


def _free_id(name: str, taken: set[str]) -> str:
    """Return the slug of *name*, with ``_2``, ``_3`` … appended while it is taken."""
    base = _slug(name)
    candidate, number = base, 1
    while candidate in taken:
        number += 1
        suffix = f"_{number}"
        candidate = base[: _ID_LENGTH - len(suffix)] + suffix
    return candidate


def _fill(held: VoiceProfile, found: VoiceProfile) -> VoiceProfile:
    """Return *held* with each empty field filled from *found*; a filled field stays."""
    return VoiceProfile(
        gender=held.gender or found.gender,
        age=held.age or found.age,
        accent=held.accent or found.accent,
        traits=held.traits or found.traits[:_MAX_TRAITS],
        description=held.description or found.description,
        language=held.language or found.language,
    )


def _aliases(member: CastMember, found: CastMember) -> tuple[str, ...]:
    """Return *member*'s aliases plus the names *found* adds, none twice, at most 10."""
    known = _names(member)
    aliases = list(member.aliases)
    for name in (found.name, *found.aliases):
        if name.casefold() not in known:
            known.add(name.casefold())
            aliases.append(name)
    return tuple(aliases[:_MAX_ALIASES])


def merge_with_ids(cast: Cast, found: Sequence[CastMember]) -> tuple[Cast, dict[str, str]]:
    """Merge the characters of an answer into *cast* and say which member each became.

    The same work as :func:`merge_cast`, plus the map from each found character's id to the id
    of the member it merged into or became, so a direction naming the found id can be pointed at
    the member. A new character beyond the cast's bound is left out of both.

    Args:
        cast: The characters known so far.
        found: The characters an answer names, each with the id the model gave it.

    Returns:
        The merged cast and the map from found id to member id.
    """
    members = list(cast.members)
    ids: dict[str, str] = {}
    for new in found:
        # A match by id wins over a match by a shared name, wherever the member stands.
        index = next((i for i, member in enumerate(members) if member.id == new.id), None)
        if index is None:
            wanted = _names(new)
            index = next(
                (i for i, member in enumerate(members) if not _names(member).isdisjoint(wanted)),
                None,
            )
        if index is not None:
            old = members[index]
            members[index] = CastMember(
                id=old.id,
                name=old.name,
                aliases=_aliases(old, new),
                profile=_fill(old.profile, new.profile),
                lines=old.lines + new.lines,
            )
            ids[new.id] = old.id
            continue
        if len(members) >= _MAX_MEMBERS:
            continue
        member_id = _free_id(new.name, {member.id for member in members})
        members.append(
            CastMember(
                id=member_id,
                name=new.name,
                aliases=tuple(alias for alias in new.aliases if alias != new.name)[:_MAX_ALIASES],
                profile=new.profile,
                lines=new.lines,
            )
        )
        ids[new.id] = member_id
    return Cast(members=tuple(members), narrator=cast.narrator), ids


def merge_cast(cast: Cast, found: Sequence[CastMember]) -> Cast:
    """Merge the characters an answer found into the cast.

    A found character matches a member by id, else by a name or alias they share (case
    ignored). A match keeps the member's id, adds the names it lacks as aliases, fills the
    profile fields that are empty (a filled one is never overwritten) and adds its ``lines``. A
    character that matches nobody becomes a new member whose id is a slug of its name, with
    ``_2``, ``_3`` … when the slug is taken.

    Args:
        cast: The characters known so far, from earlier pieces and chapters.
        found: The characters an answer names.

    Returns:
        The merged cast, with at most 200 members and the same suggested narrator.
    """
    return merge_with_ids(cast, found)[0]


def _cut_summary(text: str) -> str:
    """Return *text* held to 1,200 characters, cut at the last sentence end that fits."""
    if len(text) <= _MAX_SUMMARY:
        return text
    ends = [m.end() for m in _SENTENCE_END.finditer(text[: _MAX_SUMMARY + 1]) if m.end() <= 1200]
    return text[: ends[-1]] if ends else text[:_MAX_SUMMARY].rstrip()


def merge_scripts(parts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Join the pieces of one chapter into the fields of its script.

    Args:
        parts: One mapping per piece, in chapter order, with ``directions``, ``pronunciations``
            and ``summary`` as :func:`~narration_openai.analysis.parse_answer` gives them.

    Returns:
        A dict with ``directions`` (all pieces', in unit order), ``pronunciations`` (unique by
        ``match``, case ignored, the first kept, at most 100) and ``summary`` (the pieces'
        summaries joined by a space, cut to 1,200 characters at a sentence end): the fields of
        a :class:`~ebookerr_sdk.speech.ChapterScript` besides its ``chapter`` and ``digest``.
    """
    directions: list[Direction] = []
    rules: dict[str, Pronunciation] = {}
    summaries: list[str] = []
    for part in parts:
        directions.extend(part["directions"])
        for rule in part["pronunciations"]:
            rules.setdefault(rule.match.casefold(), rule)
        if part["summary"]:
            summaries.append(part["summary"])
    return {
        "directions": tuple(sorted(directions, key=lambda direction: direction.unit)),
        "pronunciations": tuple(rules.values())[:_MAX_PRONUNCIATIONS],
        "summary": _cut_summary(" ".join(summaries)),
    }
