"""Kavita's reading lists as the list operations a mirrored shelf needs.

ebookerr mirrors each shelf as one Kavita *reading list*. ``kavita_list_ops`` maps the SDK's list
operations onto the reading-list endpoints of ``RequestsKavitaClient``; the SDK's ``sync_lists``
does the reconciling and keeps the plugin's state. Kavita has no "replace the books" call, so
an update is a sequence: set the title and summary, delete the items whose chapter is no longer
wanted, add the missing chapters, then move each misplaced item to its index. An item with no
series id, or one Kavita refuses to add, is counted as skipped. List ids travel as ``str`` in the
plugin's state and as ``int`` on the wire.

The core's shelf-mirroring requirement (``FR-SHF-21``) says the same in plain words: each shelf
becomes a reading list, and an account Kavita refuses has every list refused with that reason.
"""

from __future__ import annotations

from typing import Any, Protocol

from ebookerr_sdk.providers.collections_sync import (
    AccountRefused,
    ListGone,
    ListOps,
    ListRefused,
)
from ebookerr_sdk.spi import CollectionSpec

_ACCOUNT_REFUSAL = "The Kavita account cannot manage reading lists."
"""The reason every list is refused when Kavita rejects the account (HTTP 401 or 403)."""


class ReadingListClient(Protocol):
    """The reading-list calls of a Kavita client; each returns the status, never raises on 4xx."""

    def create_reading_list(self, title: str) -> tuple[int, dict[str, Any] | None]:
        """Create a reading list; return the HTTP status and the parsed answer."""
        ...

    def update_reading_list(self, body: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        """Update a reading list's title and summary; return the status and the answer."""
        ...

    def reading_list_items(self, list_id: int) -> tuple[int, list[dict[str, Any]]]:
        """List a reading list's items in order; return the HTTP status and the items."""
        ...

    def add_reading_list_chapter(self, list_id: int, series_id: int, chapter_id: int) -> int:
        """Append a chapter to a reading list; return the HTTP status."""
        ...

    def move_reading_list_item(self, list_id: int, item_id: int, from_pos: int, to_pos: int) -> int:
        """Move an item inside a reading list; return the HTTP status."""
        ...

    def delete_reading_list_item(self, list_id: int, item_id: int) -> int:
        """Remove an item from a reading list; return the HTTP status."""
        ...

    def delete_reading_list(self, list_id: int) -> int:
        """Delete a reading list; return the HTTP status."""
        ...


def _int(value: str | None) -> int | None:
    """Return *value* as an int, or ``None`` when it is missing or not a whole number."""
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _check(status: int, answer: dict[str, Any] | None = None) -> None:
    """Turn a refusing status into the matching exception; return for a success.

    Args:
        status: The HTTP status Kavita answered.
        answer: The parsed answer, which may carry a ``message`` (or ``detail`` / ``title``).

    Raises:
        AccountRefused: Kavita answered 401 or 403.
        ListRefused: Kavita answered another 4xx; the reason is the answer's message, or names
            the status.
    """
    if status in (401, 403):
        raise AccountRefused(_ACCOUNT_REFUSAL)
    if 400 <= status < 500:
        if isinstance(answer, dict):
            for key in ("message", "detail", "title"):
                message = answer.get(key)
                if isinstance(message, str) and message.strip():
                    raise ListRefused(message.strip()[:200])
        raise ListRefused(f"Kavita refused the list (HTTP {status})")


def _item_ids(items: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """Return ``(list item id, chapter id)`` for each listed item, in Kavita's order."""
    ordered = sorted(items, key=lambda item: item.get("order", 0))
    return [
        (item["id"], item["chapterId"])
        for item in ordered
        if isinstance(item.get("id"), int) and isinstance(item.get("chapterId"), int)
    ]


def _wanted(spec: CollectionSpec) -> tuple[list[tuple[int, int]], int]:
    """Return the spec's ``(chapter id, series id)`` pairs in order, and the items skipped.

    An item without a numeric chapter and series id cannot be added, and a chapter repeated on
    the shelf is kept once.
    """
    wanted: list[tuple[int, int]] = []
    skipped = 0
    for item in spec.items:
        chapter, series = _int(item.item_id), _int(item.collection_id)
        if chapter is None or series is None:
            skipped += 1
        elif chapter not in [c for c, _ in wanted]:
            wanted.append((chapter, series))
    return wanted, skipped


def _read_items(client: ReadingListClient, list_id: int) -> list[tuple[int, int]]:
    """Read the list's items as ``(item id, chapter id)`` in order.

    Raises:
        ListGone: Kavita answered 404.
        AccountRefused: Kavita answered 401 or 403.
        ListRefused: Kavita answered another 4xx.
    """
    status, listed = client.reading_list_items(list_id)
    if status == 404:
        raise ListGone(str(list_id))
    _check(status)
    return _item_ids(listed)


def _prune(
    client: ReadingListClient,
    list_id: int,
    listed: list[tuple[int, int]],
    wanted_chapters: set[int],
) -> set[int]:
    """Delete the items whose chapter is unwanted or repeated; return the chapters kept."""
    kept: set[int] = set()
    for item_id, chapter in listed:
        if chapter in wanted_chapters and chapter not in kept:
            kept.add(chapter)
        else:
            _check(client.delete_reading_list_item(list_id, item_id))
    return kept


def _add_missing(
    client: ReadingListClient,
    list_id: int,
    wanted: list[tuple[int, int]],
    kept: set[int],
) -> set[int]:
    """Append the wanted chapters not yet on the list; return the chapters Kavita refused."""
    refused: set[int] = set()
    for chapter, series in wanted:
        if chapter in kept:
            continue
        status = client.add_reading_list_chapter(list_id, series, chapter)
        if status in (401, 403):
            _check(status)
        if 400 <= status < 500:
            refused.add(chapter)
    return refused


def _reorder(
    client: ReadingListClient,
    list_id: int,
    current: list[tuple[int, int]],
    order: list[int],
) -> None:
    """Move each misplaced item to its index in *order*, tracking positions locally."""
    for index, chapter in enumerate(order):
        if index < len(current) and current[index][1] == chapter:
            continue
        position = next((p for p, (_, c) in enumerate(current) if c == chapter), None)
        if position is None:
            continue
        _check(client.move_reading_list_item(list_id, current[position][0], position, index))
        current.insert(index, current.pop(position))


def _fill(client: ReadingListClient, list_id: int, spec: CollectionSpec) -> int:
    """Make the list hold the spec's chapters in order; return the items skipped."""
    wanted, skipped = _wanted(spec)
    kept = _prune(client, list_id, _read_items(client, list_id), {c for c, _ in wanted})
    refused = _add_missing(client, list_id, wanted, kept)
    # Read again after the adds and deletes, then order the list.
    order = [chapter for chapter, _ in wanted if chapter not in refused]
    _reorder(client, list_id, _read_items(client, list_id), order)
    return skipped + len(refused)


def _update_steps(client: ReadingListClient, list_id: int, spec: CollectionSpec) -> int:
    """Set the list's title and summary, then fill it; return the items skipped."""
    body = {
        "readingListId": list_id,
        "title": spec.name,
        "summary": spec.description,
        "promoted": False,
        "coverImageLocked": False,
    }
    status, answer = client.update_reading_list(body)
    if status == 404:
        raise ListGone(str(list_id))
    _check(status, answer)
    return _fill(client, list_id, spec)


def kavita_list_ops(client: ReadingListClient) -> ListOps:
    """Return the list operations that hold a shelf as a Kavita reading list.

    Args:
        client: The Kavita client making the reading-list calls.

    Returns:
        ``ListOps`` whose ``create`` and ``update`` send the shelf as a reading list, and whose
        ``delete`` removes it. ``update`` raises ``ListGone`` on a 404; ``delete`` ignores one.
        A transport failure is the client's ``ProviderUnreachable`` and propagates.
    """

    def create(spec: CollectionSpec) -> tuple[str, int]:
        """Create the shelf's reading list and fill it; return its id and the items skipped."""
        status, answer = client.create_reading_list(spec.name)
        _check(status, answer)
        list_id = answer.get("id") if isinstance(answer, dict) else None
        if not isinstance(list_id, int):
            raise ListRefused(f"Kavita refused the list (HTTP {status})")
        try:
            return str(list_id), _update_steps(client, list_id, spec)
        except (ListRefused, ListGone):
            # The list was made but could not be filled: do not leave it behind untracked.
            client.delete_reading_list(list_id)
            raise

    def update(list_id: str, spec: CollectionSpec) -> int:
        """Update the held reading list; return the items skipped."""
        wire_id = _int(list_id)
        if wire_id is None:
            raise ListGone(list_id)
        return _update_steps(client, wire_id, spec)

    def delete(list_id: str) -> None:
        """Delete the held reading list; one already gone is not an error."""
        wire_id = _int(list_id)
        if wire_id is None:
            return
        status = client.delete_reading_list(wire_id)
        if status != 404:
            _check(status)

    return ListOps(create=create, update=update, delete=delete)
