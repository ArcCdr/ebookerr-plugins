"""Tests for Komga holding each mirrored shelf as a read list (HTTP mocked with `responses`)."""

from __future__ import annotations

import json

import pytest
import responses
from ebookerr_sdk.providers.connection import ProviderUnreachable
from ebookerr_sdk.spi import CollectionItem, CollectionSpec, CollectionSyncResult
from ebookerr_sdk.testing import FakeContext
from komga_sync.plugin import KomgaSyncPlugin

BASE = "http://komga.test"
READ_LISTS = f"{BASE}/api/v1/readlists"
ADMIN_REFUSAL = "The Komga account cannot manage read lists (it needs the admin role)."


def _ctx() -> FakeContext:
    """Return a context carrying the Komga connection settings."""
    return FakeContext(settings={"server": BASE, "api_key": "secret-key", "library_id": "LIB"})


def _spec(
    key: str = "3", name: str = "Up next", items: tuple[str, ...] = ("k1", "k2")
) -> CollectionSpec:
    """Return an ordered shelf spec holding *items*."""
    return CollectionSpec(
        key=key,
        name=name,
        description="My queue",
        ordered=True,
        items=tuple(CollectionItem(item_id=i) for i in items),
    )


def _sync(ctx: FakeContext, *specs: CollectionSpec) -> CollectionSyncResult:
    """Run the plugin's ``sync_collections`` for *specs*."""
    return KomgaSyncPlugin().sync_collections(list(specs), ctx)


@responses.activate
def test_a_new_shelf_is_created_as_a_read_list() -> None:
    """An unheld shelf is POSTed with its name, summary, order flag and book ids."""
    responses.add(responses.POST, READ_LISTS, json={"id": "RL1"}, status=200)
    ctx = _ctx()
    result = _sync(ctx, _spec())
    body = json.loads(responses.calls[0].request.body)
    assert body == {
        "name": "Up next",
        "summary": "My queue",
        "ordered": True,
        "bookIds": ["k1", "k2"],
    }
    assert result.created == 1
    assert ctx.state_get("collections:3")["id"] == "RL1"


@responses.activate
def test_a_changed_shelf_patches_its_read_list() -> None:
    """A held shelf whose name changed is PATCHed by the read list's id."""
    responses.add(responses.POST, READ_LISTS, json={"id": "RL1"}, status=200)
    ctx = _ctx()
    _sync(ctx, _spec())
    responses.add(responses.PATCH, f"{READ_LISTS}/RL1", status=204)
    result = _sync(ctx, _spec(name="Renamed"))
    assert responses.calls[1].request.method == "PATCH"
    assert responses.calls[1].request.url == f"{READ_LISTS}/RL1"
    assert json.loads(responses.calls[1].request.body)["name"] == "Renamed"
    assert (result.updated, result.created) == (1, 0)


@responses.activate
def test_a_read_list_deleted_by_hand_is_created_again() -> None:
    """A 404 on the PATCH makes a new POST and counts one creation."""
    responses.add(responses.POST, READ_LISTS, json={"id": "RL1"}, status=200)
    ctx = _ctx()
    _sync(ctx, _spec())
    responses.replace(responses.POST, READ_LISTS, json={"id": "RL2"}, status=200)
    responses.add(responses.PATCH, f"{READ_LISTS}/RL1", status=404)
    result = _sync(ctx, _spec(name="Renamed"))
    assert [c.request.method for c in responses.calls] == ["POST", "PATCH", "POST"]
    assert result.created == 1
    assert ctx.state_get("collections:3")["id"] == "RL2"


@responses.activate
def test_a_400_refuses_the_shelf_with_the_first_violation() -> None:
    """The first violation's message is the refusal reason of that shelf."""
    responses.add(
        responses.POST,
        READ_LISTS,
        json={"violations": [{"fieldName": "name", "message": "name already exists"}]},
        status=400,
    )
    result = _sync(_ctx(), _spec())
    assert result.refused["3"] == "name already exists"
    assert result.created == 0


@responses.activate
def test_a_400_without_violations_names_the_status() -> None:
    """With no violation to quote, the refusal names the HTTP status."""
    responses.add(responses.POST, READ_LISTS, body="nope", status=400)
    result = _sync(_ctx(), _spec())
    assert result.refused["3"] == "Komga refused the list (HTTP 400)"


@responses.activate
@pytest.mark.parametrize("status", [401, 403])
def test_an_account_without_the_admin_role_refuses_every_shelf(status: int) -> None:
    """A 401 or 403 refuses every key with the admin-role sentence."""
    responses.add(responses.POST, READ_LISTS, status=status)
    result = _sync(_ctx(), _spec("3"), _spec("4", name="Other"))
    assert dict(result.refused) == {"3": ADMIN_REFUSAL, "4": ADMIN_REFUSAL}


@responses.activate
def test_an_unreachable_komga_raises() -> None:
    """A 503 is the client's ProviderUnreachable, so the deferred task retries."""
    responses.add(responses.POST, READ_LISTS, status=503)
    with pytest.raises(ProviderUnreachable):
        _sync(_ctx(), _spec())


@responses.activate
def test_a_dropped_shelf_deletes_its_read_list() -> None:
    """A key no longer sent deletes its read list by id."""
    responses.add(responses.POST, READ_LISTS, json={"id": "RL1"}, status=200)
    ctx = _ctx()
    _sync(ctx, _spec())
    responses.add(responses.DELETE, f"{READ_LISTS}/RL1", status=204)
    result = _sync(ctx)
    assert responses.calls[1].request.method == "DELETE"
    assert responses.calls[1].request.url == f"{READ_LISTS}/RL1"
    assert result.deleted == 1
    assert ctx.state_get("collections:3") is None


@responses.activate
def test_deleting_a_read_list_already_gone_is_not_an_error() -> None:
    """A 404 on the DELETE is ignored."""
    responses.add(responses.POST, READ_LISTS, json={"id": "RL1"}, status=200)
    ctx = _ctx()
    _sync(ctx, _spec())
    responses.add(responses.DELETE, f"{READ_LISTS}/RL1", status=404)
    assert _sync(ctx).deleted == 1
