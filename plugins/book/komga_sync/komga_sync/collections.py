"""Komga's read lists as the list operations a mirrored shelf needs.

ebookerr mirrors each shelf as one Komga *read list*: an ordered list of books that Komga lets only
an account with the admin role manage. ``komga_list_ops`` maps the SDK's list operations onto the
three read-list endpoints of ``RequestsKomgaClient``; the SDK's ``sync_lists`` does the
reconciling and keeps the plugin's state. A shelf's description is the read list's summary, and
Komga answers 400 for a book it does not know, so no item is ever counted as skipped here — the
list is refused instead.

The core's shelf-mirroring requirement (``FR-SHF-21``) says the same in plain words: each shelf
becomes a read list, and an account without the admin role has every list refused with that reason.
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

_ACCOUNT_REFUSAL = "The Komga account cannot manage read lists (it needs the admin role)."
"""The reason every list is refused when Komga rejects the account (HTTP 401 or 403)."""


class ReadListClient(Protocol):
    """The three read-list calls of a Komga client; each returns the status, never raises on 4xx."""

    def create_read_list(self, body: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        """Create a read list; return the HTTP status and the parsed answer."""
        ...

    def update_read_list(
        self, list_id: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any] | None]:
        """Update a read list; return the HTTP status and the parsed answer."""
        ...

    def delete_read_list(self, list_id: str) -> int:
        """Delete a read list; return the HTTP status."""
        ...


def _body(spec: CollectionSpec) -> dict[str, Any]:
    """Return the read-list request body for a shelf spec.

    Args:
        spec: The shelf to hold.

    Returns:
        The name, the summary (the spec's description), the order flag and the book ids in order.
    """
    return {
        "name": spec.name,
        "summary": spec.description,
        "ordered": spec.ordered,
        "bookIds": [item.item_id for item in spec.items],
    }


def _check(status: int, answer: dict[str, Any] | None) -> None:
    """Turn a refusing status into the matching exception; return for a success.

    Args:
        status: The HTTP status Komga answered.
        answer: The parsed answer, which may carry ``violations``.

    Raises:
        AccountRefused: Komga answered 401 or 403 (the account lacks the admin role).
        ListRefused: Komga answered another 4xx; the reason is the first violation's message, or
            names the status.
    """
    if status in (401, 403):
        raise AccountRefused(_ACCOUNT_REFUSAL)
    if 400 <= status < 500:
        violations = answer.get("violations") if isinstance(answer, dict) else None
        if isinstance(violations, list) and violations and isinstance(violations[0], dict):
            message = violations[0].get("message")
            if isinstance(message, str) and message:
                raise ListRefused(message[:200])
        raise ListRefused(f"Komga refused the list (HTTP {status})")


def komga_list_ops(client: ReadListClient) -> ListOps:
    """Return the list operations that hold a shelf as a Komga read list.

    Args:
        client: The Komga client making the read-list calls.

    Returns:
        ``ListOps`` whose ``create`` and ``update`` send the shelf as a read list, and whose
        ``delete`` removes it. ``update`` raises ``ListGone`` on a 404; ``delete`` ignores one.
        A transport failure is the client's ``ProviderUnreachable`` and propagates.
    """

    def create(spec: CollectionSpec) -> tuple[str, int]:
        """Create the shelf's read list; return its id and 0 skipped items."""
        status, answer = client.create_read_list(_body(spec))
        _check(status, answer)
        list_id = answer.get("id") if isinstance(answer, dict) else None
        if not isinstance(list_id, str) or not list_id:
            raise ListRefused(f"Komga refused the list (HTTP {status})")
        return list_id, 0

    def update(list_id: str, spec: CollectionSpec) -> int:
        """Update the held read list; return 0 skipped items."""
        status, answer = client.update_read_list(list_id, _body(spec))
        if status == 404:
            raise ListGone(list_id)
        _check(status, answer)
        return 0

    def delete(list_id: str) -> None:
        """Delete the held read list; one already gone is not an error."""
        status = client.delete_read_list(list_id)
        if status == 404:
            return
        _check(status, None)

    return ListOps(create=create, update=update, delete=delete)
