"""Tests for Kavita holding each mirrored shelf as a reading list (HTTP mocked with `responses`)."""

from __future__ import annotations

import json
from typing import Any

import pytest
import responses
from ebookerr_sdk.providers.connection import ProviderUnreachable
from ebookerr_sdk.spi import CollectionItem, CollectionSpec, CollectionSyncResult
from ebookerr_sdk.testing import FakeContext
from kavita_sync.plugin import KavitaSyncPlugin

BASE = "http://kavita.test"
LISTS = f"{BASE}/api/ReadingList"
ACCOUNT_REFUSAL = "The Kavita account cannot manage reading lists."


def _ctx() -> FakeContext:
    """Return a context carrying the Kavita connection settings."""
    return FakeContext(settings={"server": BASE, "api_key": "secret-key"})


def _spec(
    key: str = "3",
    name: str = "Up next",
    items: tuple[tuple[str, str | None], ...] = (("10", "1"), ("20", "2")),
) -> CollectionSpec:
    """Return an ordered shelf spec holding ``(chapter id, series id)`` items."""
    return CollectionSpec(
        key=key,
        name=name,
        description="My queue",
        ordered=True,
        items=tuple(CollectionItem(item_id=i, collection_id=c) for i, c in items),
    )


def _item(item_id: int, order: int, chapter_id: int) -> dict[str, Any]:
    """Return one reading-list item as Kavita lists it."""
    return {"id": item_id, "order": order, "chapterId": chapter_id, "seriesId": 1}


def _sync(ctx: FakeContext, *specs: CollectionSpec) -> CollectionSyncResult:
    """Run the plugin's ``sync_collections`` for *specs*."""
    return KavitaSyncPlugin().sync_collections(list(specs), ctx)


def _auth() -> None:
    """Answer the token exchange."""
    responses.add(
        responses.POST, f"{BASE}/api/Plugin/authenticate", json={"token": "jwt123"}, status=200
    )


def _calls() -> list[tuple[str, str, Any]]:
    """Return ``(method, path, body)`` of every reading-list call, in order."""
    out: list[tuple[str, str, Any]] = []
    for call in responses.calls:
        if "/api/ReadingList" not in call.request.url:
            continue
        path = call.request.url.removeprefix(BASE)
        body = json.loads(call.request.body) if call.request.body else None
        out.append((call.request.method, path, body))
    return out


@responses.activate
def test_a_new_shelf_creates_a_reading_list_then_fills_it_in_order() -> None:
    """Create, update with the summary, then one update-by-chapter per item, in order."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", json={"id": 7}, status=200)
    responses.add(responses.POST, f"{LISTS}/update", status=200)
    responses.add(responses.GET, f"{LISTS}/items", json=[], status=200)
    responses.add(responses.POST, f"{LISTS}/update-by-chapter", status=200)
    ctx = _ctx()
    result = _sync(ctx, _spec())
    calls = _calls()
    assert calls[0] == ("POST", "/api/ReadingList/create", {"title": "Up next"})
    assert calls[1][1] == "/api/ReadingList/update"
    assert calls[1][2] == {
        "readingListId": 7,
        "title": "Up next",
        "summary": "My queue",
        "promoted": False,
        "coverImageLocked": False,
    }
    adds = [c for c in calls if c[1].endswith("update-by-chapter")]
    assert [c[2] for c in adds] == [
        {"readingListId": 7, "seriesId": 1, "chapterId": 10},
        {"readingListId": 7, "seriesId": 2, "chapterId": 20},
    ]
    assert result.created == 1
    assert ctx.state_get("collections:3")["id"] == "7"


@responses.activate
def test_a_misplaced_item_is_moved_to_its_index() -> None:
    """Items [20, 10] for wanted [10, 20] cost one update-position of item 2 to 0."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", json={"id": 7}, status=200)
    responses.add(responses.POST, f"{LISTS}/update", status=200)
    responses.add(
        responses.GET,
        f"{LISTS}/items",
        json=[_item(1, 0, 20), _item(2, 1, 10)],
        status=200,
    )
    responses.add(responses.POST, f"{LISTS}/update-position", status=200)
    _sync(_ctx(), _spec())
    moves = [c[2] for c in _calls() if c[1].endswith("update-position")]
    assert moves == [
        {"readingListId": 7, "readingListItemId": 2, "fromPosition": 1, "toPosition": 0}
    ]
    assert not [c for c in _calls() if c[1].endswith("update-by-chapter")]


@responses.activate
def test_an_unwanted_chapter_is_deleted_from_the_list() -> None:
    """A chapter no longer on the shelf is removed with delete-item."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", json={"id": 7}, status=200)
    responses.add(responses.POST, f"{LISTS}/update", status=200)
    responses.add(
        responses.GET,
        f"{LISTS}/items",
        json=[_item(1, 0, 99), _item(2, 1, 10)],
        status=200,
    )
    # The second read (after the delete) answers the list without the deleted item.
    responses.add(responses.GET, f"{LISTS}/items", json=[_item(2, 0, 10)], status=200)
    responses.add(responses.POST, f"{LISTS}/delete-item", status=200)
    _sync(_ctx(), _spec(items=(("10", "1"),)))
    deletes = [c[2] for c in _calls() if c[1].endswith("delete-item")]
    assert deletes == [{"readingListId": 7, "readingListItemId": 1}]
    assert not [c for c in _calls() if c[1].endswith("update-position")]


@responses.activate
def test_an_item_without_a_series_is_skipped_and_not_sent() -> None:
    """An item with no collection_id counts as skipped and is never added."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", json={"id": 7}, status=200)
    responses.add(responses.POST, f"{LISTS}/update", status=200)
    responses.add(responses.GET, f"{LISTS}/items", json=[], status=200)
    responses.add(responses.POST, f"{LISTS}/update-by-chapter", status=200)
    result = _sync(_ctx(), _spec(items=(("10", "1"), ("20", None))))
    adds = [c[2] for c in _calls() if c[1].endswith("update-by-chapter")]
    assert adds == [{"readingListId": 7, "seriesId": 1, "chapterId": 10}]
    assert result.skipped == 1


@responses.activate
def test_an_add_answered_4xx_counts_as_skipped() -> None:
    """A chapter Kavita refuses to add is skipped; the list is still held."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", json={"id": 7}, status=200)
    responses.add(responses.POST, f"{LISTS}/update", status=200)
    responses.add(responses.GET, f"{LISTS}/items", json=[], status=200)
    responses.add(responses.POST, f"{LISTS}/update-by-chapter", status=400)
    result = _sync(_ctx(), _spec(items=(("10", "1"),)))
    assert result.skipped == 1
    assert result.created == 1


@responses.activate
@pytest.mark.parametrize("status", [401, 403])
def test_an_account_that_cannot_manage_lists_refuses_every_shelf(status: int) -> None:
    """A 401 or 403 refuses every key with the account sentence."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", status=status)
    result = _sync(_ctx(), _spec("3"), _spec("4", name="Other"))
    assert dict(result.refused) == {"3": ACCOUNT_REFUSAL, "4": ACCOUNT_REFUSAL}


@responses.activate
def test_a_400_on_create_refuses_the_shelf_with_the_answers_message() -> None:
    """The answer's message is the refusal reason of that shelf."""
    _auth()
    responses.add(
        responses.POST, f"{LISTS}/create", json={"message": "name already exists"}, status=400
    )
    result = _sync(_ctx(), _spec())
    assert result.refused["3"] == "name already exists"
    assert result.created == 0


@responses.activate
def test_a_400_without_a_message_names_the_status() -> None:
    """With no message to quote, the refusal names the HTTP status."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", body="", status=400)
    result = _sync(_ctx(), _spec())
    assert result.refused["3"] == "Kavita refused the list (HTTP 400)"


@responses.activate
def test_an_unreachable_kavita_raises() -> None:
    """A 503 is the client's ProviderUnreachable, so the deferred task retries."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", status=503)
    with pytest.raises(ProviderUnreachable):
        _sync(_ctx(), _spec())


@responses.activate
def test_a_dropped_shelf_deletes_its_reading_list() -> None:
    """A key no longer sent deletes its list by id and drops the state."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", json={"id": 7}, status=200)
    responses.add(responses.POST, f"{LISTS}/update", status=200)
    responses.add(responses.GET, f"{LISTS}/items", json=[], status=200)
    responses.add(responses.POST, f"{LISTS}/update-by-chapter", status=200)
    ctx = _ctx()
    _sync(ctx, _spec())
    responses.add(responses.DELETE, LISTS, status=200)
    result = _sync(ctx)
    last = responses.calls[-1].request
    assert last.method == "DELETE"
    assert last.url == f"{LISTS}?readingListId=7"
    assert result.deleted == 1
    assert ctx.state_get("collections:3") is None


@responses.activate
def test_deleting_a_list_already_gone_is_not_an_error() -> None:
    """A 404 on the DELETE is ignored."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", json={"id": 7}, status=200)
    responses.add(responses.POST, f"{LISTS}/update", status=200)
    responses.add(responses.GET, f"{LISTS}/items", json=[], status=200)
    responses.add(responses.POST, f"{LISTS}/update-by-chapter", status=200)
    ctx = _ctx()
    _sync(ctx, _spec())
    responses.add(responses.DELETE, LISTS, status=404)
    assert _sync(ctx).deleted == 1


@responses.activate
def test_a_list_deleted_by_hand_is_created_again() -> None:
    """A 404 on the update makes a new create and counts one creation."""
    _auth()
    responses.add(responses.POST, f"{LISTS}/create", json={"id": 7}, status=200)
    responses.add(responses.POST, f"{LISTS}/update", status=200)
    responses.add(responses.GET, f"{LISTS}/items", json=[], status=200)
    responses.add(responses.POST, f"{LISTS}/update-by-chapter", status=200)
    ctx = _ctx()
    _sync(ctx, _spec())
    answers = iter([(404, {}, ""), (200, {}, "")])
    responses.replace(responses.POST, f"{LISTS}/create", json={"id": 8}, status=200)
    responses.remove(responses.POST, f"{LISTS}/update")
    responses.add_callback(responses.POST, f"{LISTS}/update", callback=lambda _r: next(answers))
    before = len(responses.calls)
    result = _sync(ctx, _spec(name="Renamed"))
    paths = [c[1] for c in _calls()[before - 2 :]]
    assert "/api/ReadingList/create" in paths
    assert result.created == 1
    assert ctx.state_get("collections:3")["id"] == "8"
