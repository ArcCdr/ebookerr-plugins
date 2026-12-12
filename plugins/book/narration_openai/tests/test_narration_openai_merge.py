"""Tests for the narration merge: chapter pieces, the cast across pieces and chapters, the script."""

from __future__ import annotations

from typing import Any

from ebookerr_sdk.speech import (
    Cast,
    CastMember,
    Direction,
    Pronunciation,
    SpeechUnit,
)
from ebookerr_sdk.spi import VoiceProfile
from narration_openai.analysis import parse_answer
from narration_openai.cast_merge import merge_cast, merge_scripts, pieces


def _unit(
    unit_id: int, block: int, sentence: int, words: int, *, quote: bool = False
) -> SpeechUnit:
    """Return a unit of *words* spoken words in *block* and *sentence*."""
    return SpeechUnit(
        id=unit_id,
        sentence=sentence,
        block=block,
        quote=quote,
        raw_start=0,
        raw_end=0,
        say=" ".join(["word"] * words),
        words=(),
    )


def _chapter(blocks: int, words_per_block: int, sentences_per_block: int = 1) -> list[SpeechUnit]:
    """Return a chapter of *blocks* blocks, each of *sentences_per_block* equal sentences."""
    units: list[SpeechUnit] = []
    for block in range(blocks):
        for part in range(sentences_per_block):
            units.append(
                _unit(
                    len(units),
                    block,
                    block * sentences_per_block + part,
                    words_per_block // sentences_per_block,
                )
            )
    return units


def _words(units: list[SpeechUnit]) -> int:
    """Return the spoken words of *units*."""
    return sum(len(unit.say.split()) for unit in units)


def test_a_long_chapter_is_cut_into_pieces_at_block_boundaries() -> None:
    """15,000 words at 6,000 a piece: three pieces, none of them cutting a block."""
    units = _chapter(blocks=15, words_per_block=1000)

    found = pieces(units, 6000)

    assert [_words(piece) for piece in found] == [6000, 6000, 3000]
    assert [unit.id for piece in found for unit in piece] == [unit.id for unit in units]
    assert {unit.block for unit in found[0]}.isdisjoint({unit.block for unit in found[1]})
    assert {unit.block for unit in found[1]}.isdisjoint({unit.block for unit in found[2]})


def test_a_chapter_within_the_limit_is_one_piece() -> None:
    """A chapter that fits is analysed in one piece; one with no spoken unit gives none."""
    units = _chapter(blocks=3, words_per_block=100)

    assert pieces(units, 6000) == [units]
    assert pieces([_unit(0, 0, 0, 0)], 6000) == []


def test_a_block_longer_than_the_limit_is_cut_at_sentence_boundaries() -> None:
    """One block of 10 sentences of 100 words at 400: pieces of four sentences, none cut."""
    units = _chapter(blocks=1, words_per_block=1000, sentences_per_block=10)

    found = pieces(units, 400)

    assert [_words(piece) for piece in found] == [400, 400, 200]
    for piece in found:
        # A sentence is whole: no sentence index appears in two pieces.
        assert len({unit.sentence for unit in piece}) == len(piece)
    assert {unit.sentence for unit in found[0]}.isdisjoint({unit.sentence for unit in found[1]})


def test_a_sentence_longer_than_the_limit_stays_in_one_piece() -> None:
    """A single sentence above the limit is not cut: it is a piece of its own."""
    units = [_unit(0, 0, 0, 50), _unit(1, 0, 0, 50), _unit(2, 0, 1, 10)]

    found = pieces(units, 60)

    assert [[unit.id for unit in piece] for piece in found] == [[0, 1], [2]]


def _member(
    member_id: str,
    name: str,
    aliases: tuple[str, ...] = (),
    profile: VoiceProfile | None = None,
    lines: int = 0,
) -> CastMember:
    """Return a cast member."""
    return CastMember(
        id=member_id, name=name, aliases=aliases, profile=profile or VoiceProfile(), lines=lines
    )


def test_a_character_found_by_another_name_of_a_member_is_merged_not_duplicated() -> None:
    """ "Mr. Hale" found anew, with the alias "Hale" a member holds: one member, alias added."""
    cast = Cast(members=(_member("hale", "Edward Hale", aliases=("Hale",)),))
    found = (_member("mr_hale", "Mr. Hale", aliases=("hale",)),)

    merged = merge_cast(cast, found)

    (member,) = merged.members
    assert member.id == "hale"
    assert member.name == "Edward Hale"
    assert member.aliases == ("Hale", "Mr. Hale")


def test_a_character_is_matched_by_id_first() -> None:
    """The same id is the same member whatever name the found one carries."""
    cast = Cast(members=(_member("ann", "Ann Marsh"),))

    merged = merge_cast(cast, (_member("ann", "Annie"),))

    (member,) = merged.members
    assert (member.id, member.name, member.aliases) == ("ann", "Ann Marsh", ("Annie",))


def test_a_match_fills_empty_profile_fields_and_never_overwrites_filled_ones() -> None:
    """A found profile completes what is empty and leaves what the member already has."""
    held = VoiceProfile(gender="female", accent="Scottish", description="")
    cast = Cast(members=(_member("ann", "Ann", profile=held, lines=2),))
    found = _member(
        "ann",
        "Ann",
        profile=VoiceProfile(
            gender="male",
            age="adult",
            accent="Irish",
            traits=("brisk",),
            description="dry",
            language="en-GB",
        ),
        lines=3,
    )

    (member,) = merge_cast(cast, (found,)).members

    assert member.profile == VoiceProfile(
        gender="female",
        age="adult",
        accent="Scottish",
        traits=("brisk",),
        description="dry",
        language="en-GB",
    )
    assert member.lines == 5


def test_a_new_character_gets_an_id_from_its_name_and_a_suffix_on_collision() -> None:
    """A new "Ann" when `ann` exists is `ann_2`; a third is `ann_3`; the id is a slug of the name."""
    cast = Cast(members=(_member("ann", "Ann Marsh"),))
    found = (
        _member("new_one", "Ann"),
        _member("new_two", "Ann"),
        _member("new_three", "Dr. Ünal-Smith"),
    )

    merged = merge_cast(cast, found)

    # "Ann" twice in one answer is one character: the second matches the first by name.
    assert [member.id for member in merged.members] == ["ann", "ann_2", "dr_nal_smith"]
    assert merged.members[1].name == "Ann"


def test_new_characters_with_one_slug_are_numbered_from_two() -> None:
    """Two different new names that slug alike get `_2`, then `_3`."""
    found = (_member("a1", "Ann!"), _member("a2", "Ann?"), _member("a3", "Ann."))

    merged = merge_cast(Cast(members=()), found)

    assert [member.id for member in merged.members] == ["ann", "ann_2", "ann_3"]


def test_the_cast_is_bounded_and_keeps_its_narrator() -> None:
    """A new character beyond 200 members is left out; a known one is still updated."""
    members = tuple(_member(f"m{index}", f"Member {index}") for index in range(200))
    narrator = VoiceProfile(gender="male")
    cast = Cast(members=members, narrator=narrator)

    merged = merge_cast(cast, (_member("extra", "Extra"), _member("m0", "Zero")))

    assert len(merged.members) == 200
    assert merged.narrator == narrator
    assert merged.members[0].aliases == ("Zero",)


def _direction(unit: int) -> Direction:
    """Return a direction for *unit*."""
    return Direction(unit=unit, speaker="narrator")


def test_the_directions_of_two_pieces_keep_unit_order() -> None:
    """Directions of all pieces are concatenated in unit order."""
    first = {"directions": (_direction(3), _direction(1)), "pronunciations": (), "summary": ""}
    second = {"directions": (_direction(7), _direction(5)), "pronunciations": (), "summary": ""}

    merged = merge_scripts([first, second])

    assert [d.unit for d in merged["directions"]] == [1, 3, 5, 7]


def test_pronunciations_are_unique_by_match() -> None:
    """The first rule of a word wins; a later piece's rule for the same word is dropped."""
    first = {
        "directions": (),
        "pronunciations": (Pronunciation("Hale", "hayl"),),
        "summary": "",
    }
    second = {
        "directions": (),
        "pronunciations": (Pronunciation("hale", "hall"), Pronunciation("Zed", "zed")),
        "summary": "",
    }

    merged = merge_scripts([first, second])

    assert merged["pronunciations"] == (Pronunciation("Hale", "hayl"), Pronunciation("Zed", "zed"))


def test_the_summary_is_joined_and_cut_at_a_sentence_end_within_1200_characters() -> None:
    """Summaries join with a space; past 1,200 characters the text ends at a sentence end."""
    sentence = "The story goes on and on for a while. "
    parts = [
        {"directions": (), "pronunciations": (), "summary": (sentence * 20).strip()}
        for _ in range(3)
    ]

    merged = merge_scripts(parts)

    summary = merged["summary"]
    assert 0 < len(summary) <= 1200
    assert summary.endswith("a while.")
    assert summary == (sentence * (len(summary) // len(sentence) + 1)).strip()[: len(summary)]


def test_a_short_summary_is_kept_whole_and_one_without_a_sentence_end_is_cut_hard() -> None:
    """Under the limit nothing is cut; with no sentence end the cut is at 1,200 characters."""
    short = merge_scripts(
        [
            {"directions": (), "pronunciations": (), "summary": "One."},
            {"directions": (), "pronunciations": (), "summary": "Two."},
        ]
    )
    unbroken = merge_scripts([{"directions": (), "pronunciations": (), "summary": "x" * 2000}])

    assert short["summary"] == "One. Two."
    assert len(unbroken["summary"]) == 1200


def _answer(characters: list[dict[str, Any]], lines: list[dict[str, Any]]) -> dict[str, Any]:
    """Return a model answer with *characters* and *lines*."""
    return {"characters": characters, "lines": lines, "pronunciations": [], "summary": ""}


def _row(character_id: str, name: str, aliases: list[str] | None = None) -> dict[str, Any]:
    """Return a character row of a model answer."""
    return {
        "id": character_id,
        "name": name,
        "aliases": aliases or [],
        "gender": "",
        "age": "",
        "accent": "",
        "traits": [],
        "description": "",
    }


def test_an_answer_naming_a_known_character_anew_attributes_its_lines_to_the_member() -> None:
    """The model's id for a character the cast knows by name is mapped to the member's id."""
    cast = Cast(members=(_member("hale", "Edward Hale", aliases=("Hale",)),))
    units = [_unit(0, 0, 0, 3, quote=True)]
    answer = _answer(
        [_row("mr_hale", "Mr. Hale", ["Hale"]), _row("ann", "Ann")],
        [
            {
                "unit": 0,
                "speaker": "mr_hale",
                "style": "neutral",
                "instructions": "",
                "pause_after_ms": 0,
            }
        ],
    )

    updated, fields = parse_answer(answer, units, cast)

    assert [(member.id, member.lines) for member in updated.members] == [("hale", 1), ("ann", 0)]
    assert [(d.unit, d.speaker) for d in fields["directions"]] == [(0, "hale")]
