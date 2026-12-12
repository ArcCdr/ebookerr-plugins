"""Tests for the Audiobookshelf Sync plugin's places: read, write and remove an audiobook."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import responses
from audiobookshelf_sync.plugin import AudiobookshelfSyncPlugin
from ebookerr_sdk.generation.client import EndpointMisconfigured
from ebookerr_sdk.generation.support import GenerationHeld
from ebookerr_sdk.spi import AudiobookPlace
from ebookerr_sdk.testing import FakeContext

BASE = "http://abs.test"
KEY = "abs-secret-key"  # gitleaks:allow
PROGRESS = f"{BASE}/api/me/progress"


def _ctx(tmp_path: Path, **overrides: Any) -> FakeContext:
    """Build a FakeContext holding the plugin's settings and a Bearer header for the host."""
    settings: dict[str, Any] = {"base_url": BASE, "library": "lib-books", "folder": "fol-1"}
    settings.update(overrides)
    return FakeContext(
        settings=settings,
        library_root=tmp_path,
        auth_by_host={"abs.test": {"Authorization": f"Bearer {KEY}"}},
    )


def _answer_check() -> None:
    """Answer the reachability check a guarded call makes first."""
    responses.add(responses.GET, f"{BASE}/api/libraries", json={"libraries": []})


def _record(item_id: str, seconds: float, *, finished: bool, updated: int) -> dict[str, Any]:
    """One progress record as ``GET /api/me/progress`` lists it."""
    return {
        "libraryItemId": item_id,
        "currentTime": seconds,
        "duration": 3600.0,
        "progress": seconds / 3600.0,
        "isFinished": finished,
        "lastUpdate": updated,
    }


@responses.activate
def test_places_of_two_items_out_of_three_records(tmp_path: Path) -> None:
    """Only the asked items' records come back, as places in milliseconds, in one request."""
    _answer_check()
    responses.add(
        responses.GET,
        PROGRESS,
        json=[
            _record("li-a", 12.3456, finished=False, updated=1_700_000_000_000),
            _record("li-other", 99.0, finished=False, updated=1_700_000_000_001),
            _record("li-b", 3600.0, finished=True, updated=1_700_000_000_002),
        ],
    )
    places = AudiobookshelfSyncPlugin().audiobook_places(["li-a", "li-b"], _ctx(tmp_path))
    assert places == [
        AudiobookPlace("li-a", 12346, False, 1_700_000_000_000),
        AudiobookPlace("li-b", 3_600_000, True, 1_700_000_000_002),
    ]
    progress_calls = [c for c in responses.calls if c.request.url == PROGRESS]
    assert len(progress_calls) == 1
    assert progress_calls[0].request.headers["Authorization"] == f"Bearer {KEY}"


@responses.activate
def test_places_without_items_ask_nothing(tmp_path: Path) -> None:
    """No item ids means no request at all."""
    assert AudiobookshelfSyncPlugin().audiobook_places([], _ctx(tmp_path)) == []
    assert len(responses.calls) == 0


@responses.activate
def test_set_place_patches_the_progress_in_seconds(tmp_path: Path) -> None:
    """The PATCH carries the position in seconds and the place's update time, never isFinished."""
    _answer_check()
    responses.add(responses.PATCH, f"{PROGRESS}/li-a", status=200)
    AudiobookshelfSyncPlugin().set_audiobook_place(
        AudiobookPlace("li-a", 12_500, False, 1_700_000_000_000), _ctx(tmp_path)
    )
    patch = [c.request for c in responses.calls if c.request.method == "PATCH"]
    assert len(patch) == 1
    assert patch[0].body is not None
    assert json.loads(patch[0].body) == {"currentTime": 12.5, "lastUpdate": 1_700_000_000_000}
    assert patch[0].headers["Authorization"] == f"Bearer {KEY}"


@responses.activate
def test_remove_deletes_the_item_and_its_files(tmp_path: Path) -> None:
    """The DELETE asks for ``hard=1``."""
    _answer_check()
    responses.add(responses.DELETE, f"{BASE}/api/items/li-a", status=200)
    AudiobookshelfSyncPlugin().remove_audiobook("li-a", _ctx(tmp_path))
    deletes = [c.request for c in responses.calls if c.request.method == "DELETE"]
    assert len(deletes) == 1
    assert deletes[0].url == f"{BASE}/api/items/li-a?hard=1"


@responses.activate
def test_remove_of_an_item_the_server_does_not_know_is_done(tmp_path: Path) -> None:
    """A 404 on remove is no error: the audiobook is gone either way."""
    _answer_check()
    responses.add(responses.DELETE, f"{BASE}/api/items/li-gone", status=404)
    AudiobookshelfSyncPlugin().remove_audiobook("li-gone", _ctx(tmp_path))


@responses.activate
def test_remove_of_a_refused_key_is_an_error(tmp_path: Path) -> None:
    """Any other refusal still raises: a 401 is not 'done'."""
    _answer_check()
    responses.add(responses.DELETE, f"{BASE}/api/items/li-a", status=401, json={"error": "no"})
    with pytest.raises((EndpointMisconfigured, GenerationHeld)):
        AudiobookshelfSyncPlugin().remove_audiobook("li-a", _ctx(tmp_path))


def _read_places(ctx: FakeContext) -> object:
    """Call ``audiobook_places`` with one item."""
    return AudiobookshelfSyncPlugin().audiobook_places(["li-a"], ctx)


def _write_place(ctx: FakeContext) -> object:
    """Call ``set_audiobook_place`` with one place."""
    return AudiobookshelfSyncPlugin().set_audiobook_place(AudiobookPlace("li-a", 1, False, 2), ctx)


def _remove(ctx: FakeContext) -> object:
    """Call ``remove_audiobook`` with one item."""
    return AudiobookshelfSyncPlugin().remove_audiobook("li-a", ctx)


@pytest.mark.parametrize("operation", [_read_places, _write_place, _remove])
@responses.activate
def test_a_missing_address_holds_the_endpoint(
    tmp_path: Path, operation: Callable[[FakeContext], object]
) -> None:
    """Without a server address each operation asks for it and sends nothing."""
    with pytest.raises(GenerationHeld):
        operation(_ctx(tmp_path, base_url=""))
    assert len(responses.calls) == 0
