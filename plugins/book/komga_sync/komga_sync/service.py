"""Komga sync business rules.

The cross-provider contract is in the core's
``docs/requirements/PLUGIN_ARCHITECTURE_REQUIREMENTS.md`` §5.

Operates on the merged ``BookView`` snapshot: a user's metadata edits are what gets
pushed to Komga (``EDIT-D14``). Local/FanFicFare metadata is master for everything
except *reading* state, which Komga owns. Auth is a per-request ``X-API-Key`` header;
connection checks probe ``GET /actuator/info`` (:meth:`KomgaService._connection_ok`).
Discovery and library-scan calls are scoped to the configured Komga library id
(``find_book_id`` adds it as an ``allOf`` condition; ``trigger_library_scan`` hits
the library-scoped scan endpoint) so books living in other Komga libraries are never
matched or touched; with no library id configured, the scope condition is simply omitted.

The sync, for one freshly-downloaded book (:meth:`KomgaService.sync`):

1. Snapshot Komga read progression first (only if already linked).
2. Ensure the book exists in Komga: re-``analyze`` if known, else find it by
   unique title+author, else trigger a library scan and poll until it appears;
   ask for a library scan when the file changed since the last link attempt
   (``EXT-D24``, EXP-202), then wait for Komga to re-read it — polling ``get_book``
   for a matching ``sizeBytes`` — before trusting anything it reports about the file's
   chapters (:meth:`KomgaService._wait_for_reread`, ``CHC-D12``).
3. Join Komga's reported anchors onto the book's own chapter table
   (:func:`~ebookerr_sdk.providers.anchoring.join_anchors`, ``CHC-D12``). When the join
   is inconsistent — including a re-read that timed out — Komga's chapter table does not
   describe the file on disk, and every read-position operation below (restore, re-anchor,
   capture) is skipped for this sync; metadata, reading state and ids are still synced.
4. Import any Komga-only tags into ``tags``, compose a canonical ordered
   tag list (star tag → categories → other tags A→Z; see :func:`_compose_tags`
   for the exact rule), and push local-mastered metadata, PATCHing only changed
   fields (book: title/summary/releaseDate/authors/tags/links; series:
   genres/status/publisher/Story link). Komga stores tags unordered, so tags
   count as changed only when their CI content differs. Every local field is
   re-sanitised (HTML-tag-strip, entity-decode, trim; :func:`sanitize`)
   immediately before this comparison/push, as defence in depth on top of the
   sanitisation already applied where each field was first persisted.
5. Restore the read progression via one of two independently-maintained layers,
   never both in the same sync: the **raw locator fast path**
   (:meth:`KomgaService._restore_progress_if_lost`) runs when the core's anchor check
   (``RPH-ANC-3``) reports the provider's bookmark still resolves, and protects this sync's
   own in-flight analyse/scan reset using the exact pre-sync snapshot; the
   **semantic restore**
   (:meth:`KomgaService._restore_semantic`) runs instead, only when a
   cross-pull restore marker is pending, and survives the EPUB having been
   replaced entirely (the raw snapshot cannot, since a replaced EPUB gets new
   Komga-internal position ids on re-analyse). Both layers persist the same
   shape in ``external_locator``: the full progression envelope, never the bare
   locator (EXP-123).
6. Read Komga-mastered reading state back: page count, position, completion,
   rating adoption (see :meth:`KomgaService._read_back` and the decision table
   on :meth:`KomgaService._resolve_rating`), stamped with Komga's own readProgress.lastModified
   so the core applies read state newest-first (LIB-D16).
7. Record the Komga ids + sync timestamps.
8. Capture the semantic read position from the just-refreshed book (``RPH-ARCH-3``)
   for the caller to change-gate and store.

The live read-state lane (LIB-D14) uses two read-only calls: read_state_changes(marker) (the
library's books, newest reading change first) and refresh(book) (one stored id; no discovery,
push, scan or write). A reading client's write-through (RDG-D4) is write_position(book, target):
the same stored id, Komga's chapter table checked first, the target placed quietly by the
semantic restore and the book read back as refresh reads it.

The service reports Komga's own fresh finished flag on every sync/enrich, read from the
record refreshed this call, never from the pre-sync merged view (``RPH-SRC-4``), and returns
its capture as ``SyncResult.capture`` for the plugin to place on
``BookPatch.capture`` on every call; it decides nothing about history, backward moves or local
backups — the core owns all three (``RPH-ARCH-3``).

The service makes no DB writes itself: every outcome above is returned as
``SyncResult.fields`` (plus an optional ``SyncResult.capture``) for the
caller to persist. Komga being disabled/unreachable is non-fatal: ``sync``
returns an error result and the caller carries on. An open circuit breaker
(``EXP-269``) answers a later call from memory instead of re-probing a server
already known to be down, across ``sync``, ``sync_batch`` and ``enrich`` alike
(see :meth:`KomgaService._reachable_or_result`). Every significant step logs
an INFO/DEBUG record so a full sync is traceable on the Logs page without
reading source code; a non-2xx response from a mutating call additionally logs
the endpoint, payload and response body at DEBUG with the ``X-API-Key`` header
redacted, then logs an error.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ebookerr_sdk.domain.authors import split_authors
from ebookerr_sdk.domain.dates import parse_datetime
from ebookerr_sdk.domain.metadata import sanitize, sanitize_multiline
from ebookerr_sdk.domain.text_encoding import nfc
from ebookerr_sdk.providers import ProviderAnchor, ProviderBookmark
from ebookerr_sdk.providers.anchoring import (
    REANCHOR_ALREADY,
    REANCHOR_FINISHED,
    REANCHOR_NEWER,
    REANCHOR_NOT_APPLICABLE,
    REANCHOR_REJECTED,
    REANCHOR_RESOLVED,
    REANCHOR_STALE,
    REANCHOR_UNMATCHED,
    REANCHOR_WRITTEN,
    AnchorJoin,
    ReanchorOutcome,
    ServerHasNewerPositionError,
    capture_bookmark,
    join_anchors,
    moved_since,
    reanchor_bookmark,
    restore_to_target,
)
from ebookerr_sdk.providers.capture_warnings import CaptureWarnings
from ebookerr_sdk.providers.connection import ProviderUnreachable
from ebookerr_sdk.providers.link_attempt import file_changed_since_attempt
from ebookerr_sdk.providers.link_refusal import LinkOwnerLookup, LinkRefusal
from ebookerr_sdk.providers.scan_ledger import ScanLedger, file_changed_at
from ebookerr_sdk.providers.urls import deep_link_base
from ebookerr_sdk.spi import (
    BookView,
    Capture,
    CircuitGuard,
    CircuitOpenError,
    ReadPosition,
    ReadStateChanges,
)

from komga_sync.listed_progress import ListedProgress
from komga_sync.protocol import KomgaClient
from komga_sync.pushed_tags import PushedTags

logger = logging.getLogger(__name__)

_CONN_OK_TTL_S = 60.0

_LIVE_PAGE_SIZE = 100
"""Books per reading-change page (``LIB-D14``): one request lists the 100 newest reads."""

_LIVE_MAX_PAGES = 5
"""Reading-change pages one live check reads at most; beyond them the full sync catches up."""

_EPOCH_MARKER = "1970-01-01T00:00:00+00:00"
"""The baseline of a library nobody has read in yet: every later reading change is newer."""

_EBOOKERR_DEVICE_ID = "ebookerr"
"""The device id ebookerr writes its progressions under (``place_bookmark``)."""

_WRITE_STATUSES: Mapping[str, str] = {
    REANCHOR_WRITTEN: "written",
    REANCHOR_ALREADY: "already",
    REANCHOR_NEWER: "newer",
    REANCHOR_STALE: "stale",
    REANCHOR_UNMATCHED: "unmatched",
    REANCHOR_REJECTED: "rejected",
}
"""A write-through's restore outcome as a ``READ_STATE_WRITE_STATUSES`` member (``RDG-D4``)."""


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Outcome of one :meth:`KomgaService.sync` or :meth:`KomgaService.enrich` call.

    Carries no side effects itself — the caller (a provider plugin) wraps
    ``fields``/``capture`` into a ``BookPatch`` for the single apply path
    to persist.

    Attributes:
        ok: Whether the call reached and updated Komga successfully.
        message: Short human-readable outcome, logged by the caller.
        attempted: ``False`` only when Komga is disabled/not configured — not
            treated as an error.
        current_page: Komga read position after the sync, or ``None``.
        total_pages: Komga page count after the sync, or ``None``.
        fields: Column -> value mapping of outcome fields for the caller to
            persist (ids, timestamps, reading state, rating).
        capture: Komga's bookmark, freshly read this call (``RPH-ARCH-3``), or ``None`` when
            the progression was empty/unreliable or the call never reached the book.
        metadata_pushed: Whether a metadata PATCH was sent to Komga during
            this sync; used internally for batch run summaries.
        reanchor_notice: A user-facing sentence when a restore or re-anchor placed the
            bookmark on a facet weaker than key or title (``RPH-ANC-5``); ``None``
            otherwise.
        restore_attempted: ``True`` when the sync reached the book and attempted the restore —
            an accepted write, a rejected write, or no chapter match alike — so the
            one-shot marker is consumed and the history entry stays for a manual retry;
            ``False`` when the sync never reached the book (``EXP-155``).
        restore_landed: ``True`` only when the provider accepted the restore write this call
            carried. A caller must never infer "landed" from the app's own stored position
            (``EXP-191``).
        unreachable: ``True`` when the provider could not be reached — the caller logs the
            per-book line at DEBUG, the service having logged the outage once (``EXP-192``).
        relinked: ``True`` only when this sync corrected a **wrong** stored link — the stored id
            named a different Komga book than this book's own file. A Komga id re-issue for the
            same file leaves it ``False``, because the stored reading history is still this
            book's.
        stale_link_kept: The per-book record when this book's own file is at a provider item
            another library row owns, so the stale link was kept (``F5c``); ``None`` otherwise.
            The sync still reports ``ok``.
        refused: ``True`` when a local ownership check refused the link
            (see :class:`~ebookerr_sdk.providers.link_refusal.LinkRefusal`) — a terminal,
            as-designed outcome the caller reports as a skip, not a failure (``EXP-243``,
            ``SPI 2.19``).
        not_found: ``True`` when Komga has no book matching this one yet — an as-designed
            outcome the caller reports as a skip, not a failure (``DFT-TR-5``): the provider's
            own indexing has not caught up, not a real error, and the deferred lane retries it
            on its own schedule regardless.
    """

    ok: bool
    message: str = ""
    attempted: bool = True
    current_page: int | None = None
    total_pages: int | None = None
    fields: Mapping[str, Any] = field(default_factory=dict)
    capture: Capture | None = None
    metadata_pushed: bool = False
    reanchor_notice: str | None = None
    restore_attempted: bool = False
    restore_landed: bool = False
    unreachable: bool = False
    relinked: bool = False
    stale_link_kept: str | None = None
    refused: bool = False
    not_found: bool = False


def _utc_now() -> datetime:
    """Return the current UTC time (injectable as ``KomgaService``'s ``now``)."""
    return datetime.now(tz=UTC)


def _ci_set(values: Iterable[Any]) -> set[str]:
    """Build a case-insensitive, Unicode-normalised set of string values (``TXE-D3``)."""
    return {nfc(str(value)).casefold() for value in values}


def _dedupe_ci(values: list[str]) -> list[str]:
    """Drop case-insensitive duplicates, keeping the first occurrence's casing/order.

    Folds Unicode form as well as case before comparing (``TXE-D3``).
    """
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        key = nfc(value).casefold()
        if key not in seen:
            seen.add(key)
            out.append(value)
    return out


def _split_csv(value: str | None) -> list[str]:
    """Sanitise and split a ``", "``-joined field into its non-empty parts."""
    return [t for t in (sanitize(value) or "").split(", ") if t]


def _split_marker(marker: str | None) -> tuple[datetime | None, frozenset[str] | None]:
    """Split a read-change marker into its instant and the ids at that instant.

    Args:
        marker: ``"<iso>|<id>,<id>…"``, a plain ISO instant (no ids) or ``None``.

    Returns:
        The instant (``None`` when missing or unreadable) and the ids (``None`` when the marker
        carries none, as every marker before 1.15.1).
    """
    if marker is None:
        return None, None
    stamp, sep, ids = marker.partition("|")
    parsed = parse_datetime(stamp)
    if not sep:
        return parsed, None
    return parsed, frozenset(i for i in ids.split(",") if i)


def _join_marker(stamp: datetime, ids: Iterable[str]) -> str:
    """Build a read-change marker from an instant and the ids carrying it.

    Args:
        stamp: The newest change's instant.
        ids: The ids of every row at that instant (duplicates are dropped, order kept).

    Returns:
        ``"<iso>|<id>,<id>…"``.
    """
    return f"{stamp.isoformat()}|{','.join(dict.fromkeys(ids))}"


def _progress_stamp(row: Mapping[str, Any]) -> datetime | None:
    """The instant Komga last changed *row*'s reading progress, or ``None`` without progress."""
    progress = row.get("readProgress")
    if not isinstance(progress, Mapping):
        return None
    return parse_datetime(progress.get("lastModified"))


def _position_time(
    progression: Mapping[str, Any], komga_book: Mapping[str, Any], now: datetime
) -> str:
    """The move's own time (``RPH-MOD-1``), as UTC ISO-8601.

    The progression's ``modified`` — the writing device's own stamp, so an offline app's upload
    keeps the time the reader really was there — but never after the book's
    ``readProgress.lastModified`` (Komga's receipt) nor *now*; the receipt when the progression
    carries no stamp, and *now* when neither parses.
    """
    read = komga_book.get("readProgress")
    received = parse_datetime(read.get("lastModified")) if isinstance(read, Mapping) else None
    moved = parse_datetime(progression.get("modified"))
    stamps = [stamp for stamp in (moved or received, received, now) if stamp is not None]
    if moved is None and received is None:
        return now.isoformat()
    return min(stamps).astimezone(UTC).isoformat()


_STAR_FULL = "★"  # U+2605 BLACK STAR
_STAR_EMPTY = "☆"  # U+2606 WHITE STAR
_RATING_STARS_RE = re.compile(f"({_STAR_FULL}{{0,5}})({_STAR_EMPTY}{{0,5}})")


def _rating_tag(rating: int) -> str:
    """Canonical star tag for a 1-5 rating, e.g. 3 -> '★★★☆☆'."""
    return _STAR_FULL * rating + _STAR_EMPTY * (5 - rating)


def _rating_from_tag(tag: str) -> int | None:
    """0-5 from one tag — legacy 'rating:n' or star form; None when not a rating tag."""
    if tag.startswith("rating:"):
        try:
            val = int(tag.split(":", 1)[1])
        except ValueError:
            return None
        return val if 0 <= val <= 5 else None
    if not tag:
        return None
    m = _RATING_STARS_RE.fullmatch(tag)
    if m is None:
        return None
    full = len(m.group(1))
    if len(tag) == 5:
        return full
    return full if not m.group(2) and 1 <= full <= 5 else None


def _is_rating_like(tag: str) -> bool:
    """True for any tag the rating machinery manages (legacy prefix or star form)."""
    return tag.startswith("rating:") or _rating_from_tag(tag) is not None


def _compose_tags(category: str | None, tags: str | None, desired_rating: int | None) -> list[str]:
    """Canonical Komga book tag list — the exact ordering rule (behavioural contract).

    1. Star rating tag, only when ``desired_rating`` ∈ 1–5 (see :func:`_rating_tag`;
       ``desired_rating`` itself comes from the rating decision table on
       :meth:`KomgaService._resolve_rating`).
    2. Categories, in ``category``'s own order (lit's casing — Komga lowercases
       tags server-side).
    3. All other tags — the merged erotica list minus any case-insensitive
       category collision — sorted A→Z (``str.lower``).

    Order-preserving, case-insensitive de-duplication applies throughout, folding Unicode
    form as well as case (``TXE-D3``).

    Example:
        ``category="Het, Slash"``, ``tags="Noncon, Supernatural"``,
        ``desired_rating=3`` → ``["★★★☆☆", "Het", "Slash", "Noncon", "Supernatural"]``.

    Args:
        category: The book's local ``category`` field (CSV).
        tags: The book's local ``tags`` field (CSV).
        desired_rating: The rating to encode as a star tag, or ``None``/outside
            1–5 to omit it.

    Returns:
        The composed tag list in canonical order.
    """
    cats = _dedupe_ci(_split_csv(category))
    cats_ci = _ci_set(cats)
    others = sorted(
        (t for t in _dedupe_ci(_split_csv(tags)) if nfc(t).casefold() not in cats_ci),
        key=str.lower,
    )
    out: list[str] = []
    if desired_rating is not None and 1 <= desired_rating <= 5:
        out.append(_rating_tag(desired_rating))
    return _dedupe_ci(out + cats + others)


def _komga_only_tags(
    current_tags: list[Any],
    category: str | None,
    tags: str | None,
    pushed: list[str] | None = None,
) -> list[str]:
    """Import rule (Komga → lit, every sync): Komga tags not already known locally.

    Before composing the outgoing tag list, filters the current Komga tag list
    for tags that are: not rating-like (:func:`_is_rating_like`), not a category
    (case- and Unicode-form-insensitive, ``TXE-D3``), not already in ``tags``
    (same fold), not one this plugin pushed last time, and free of the literal
    ``", "`` CSV separator — such a tag could not round-trip the column encoding.
    The caller appends any surviving tags to
    ``tags`` for the apply path to persist; ``external_progress_at`` is
    **not** bumped by an import (it tracks reading-state changes only).
    :meth:`KomgaService.enrich` remains strictly read-only and never imports.
    The caller patches ``tags`` only — ``category`` is never part of the
    import — and, per ``EDIT-D14``, the core drops the patch when ``tags``
    is user-overridden, so an import lands only once the override is reverted.

    Args:
        current_tags: The book's current tag list as read from Komga.
        category: The book's local ``category`` field (CSV).
        tags: The book's local ``tags`` field (CSV).
        pushed: The tag list this plugin pushed to this book last time (``PushedTags``); a
            Komga tag in it is ebookerr's own echo, never a Komga-only tag (EXP-276).

    Returns:
        Order-preserving, case-insensitively de-duplicated tags to add to
        ``tags``.
    """
    known = _ci_set(_split_csv(category)) | _ci_set(_split_csv(tags)) | _ci_set(pushed or [])
    return _dedupe_ci(
        [
            t
            for t in current_tags
            if isinstance(t, str)
            and ", " not in t
            and not _is_rating_like(t)
            and nfc(t).casefold() not in known
        ]
    )


def _genres(book: BookView) -> list[str]:
    """Sanitised, split ``book.category`` — the value pushed as the Komga series ``genres``."""
    return _split_csv(book.category)


def _format_number(value: float) -> str:
    """The server's book number text: ``2.0`` → ``"2"``, ``2.5`` → ``"2.5"``."""
    text = repr(float(value))
    return text[:-2] if text.endswith(".0") else text


def _patch_series_number(series_index: float | None, current: dict[str, Any]) -> dict[str, Any]:
    """Series number fields (``number`` / ``numberSort``) only when changed."""
    patch: dict[str, Any] = {}
    if series_index is not None:
        number = _format_number(series_index)
        if number != current.get("number"):
            patch["number"] = number
        if float(series_index) != current.get("numberSort"):
            patch["numberSort"] = float(series_index)
    return patch


def _patch_isbn(
    identifiers: str | None, current: dict[str, Any], title: str | None = None
) -> dict[str, Any]:
    """ISBN field only when valid and changed."""
    patch: dict[str, Any] = {}
    isbn_text = _identifier(identifiers, "isbn")
    if isbn_text is not None:
        isbn = _isbn13(isbn_text)
        if isbn is None:
            logger.debug('ISBN %s of "%s" is not valid; not pushed', isbn_text, title)
        elif isbn != current.get("isbn"):
            patch["isbn"] = isbn
    return patch


def _upsert_links(
    current: list[dict[str, Any]], desired: list[dict[str, str]]
) -> tuple[list[dict[str, Any]], bool]:
    """Merge desired links into a copy of the current list, keeping links Komga already holds.

    Update a label's URL in place when it differs, append it when missing. Returns the merged
    list and whether anything changed (so the caller can submit ``links`` only when needed).
    """
    result: list[dict[str, Any]] = [dict(link) for link in current]
    changed = False
    for want in desired:
        match = next((link for link in result if link.get("label") == want["label"]), None)
        if match is None:
            result.append({"label": want["label"], "url": want["url"]})
            changed = True
        elif match.get("url") != want["url"]:
            match["url"] = want["url"]
            changed = True
    return result, changed


def _identifier(text: str | None, scheme: str) -> str | None:
    """The value of the book's ``scheme:value`` identifier for *scheme*, or ``None``."""
    for token in (text or "").split(","):
        name, sep, value = token.strip().partition(":")
        if sep and name.strip().lower() == scheme and value.strip():
            return value.strip()
    return None


def _isbn13(value: str) -> str | None:
    """A valid ISBN-13 from ISBN-13 or ISBN-10 text (spaces and hyphens ignored), else ``None``."""
    digits = re.sub(r"[\s-]", "", value).upper()
    if re.fullmatch(r"\d{13}", digits):
        total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(digits[:12]))
        return digits if (10 - total % 10) % 10 == int(digits[12]) else None
    if re.fullmatch(r"\d{9}[\dX]", digits):
        total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(digits))
        if total % 11:
            return None
        core = "978" + digits[:9]
        check = (10 - sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core)) % 10) % 10
        return f"{core}{check}"
    return None


def _book_patch(
    book: BookView,
    current: dict[str, Any],
    desired_tags: list[str],
    ebookerr_url: str | None = None,
) -> dict[str, Any]:
    """Changed-fields-only ``PATCH /api/v1/books/{id}/metadata`` body.

    Every field is the sanitised local/FanFicFare value (defence in depth on top of
    persistence-time sanitisation), included only when it differs from the current
    Komga value:

    - ``title`` — only when the sanitised local title is non-empty.
    - ``summary`` — the sanitised ``synopsis``, falling back to the sanitised ``description``
      (``""`` when both are unset); unlike ``title`` this can be pushed as an empty string. The
      synopsis is sanitised via :func:`sanitize_multiline` — the multi-line policy,
      idempotent on stored text — so the synopsis is the curated value (user edit,
      sidecar adoption or EPUB backfill), and it is what a reader should see.
    - ``releaseDate`` — ``date_published`` rendered as a date-only ``YYYY-MM-DD``
      string (Komga's own form), only when local is truthy.
    - ``authors`` — one ``{"name": ..., "role": "writer"}`` per name ``split_authors`` reads
      (``LIB-D6``), sanitised, only when there is one.
    - ``number`` / ``numberSort`` — the series number (``"2"``, ``"2.5"`` / ``2.5``),
      only when the book has one.
    - ``isbn`` — the book's ``isbn:`` identifier as a valid ISBN-13 (an ISBN-10 is
      converted); an invalid one is not pushed (DEBUG).
    - ``tags`` — compared as **case-insensitive sets**: Komga stores tags unordered
      (a PATCH's array order is hash-scrambled server-side on storage, measured on
      ``gotson/komga:1.24.4``), so only a *content* change triggers a PATCH — the
      pushed list is still composed in canonical order (:func:`_compose_tags`).
    - ``links`` — upserts (:func:`_upsert_links`) the **"Book"** (= ``section_url``),
      **"Author"** (= ``author_url``) and **"ebookerr"** (``ebookerr_url``, built by
      the caller from ``app_external_url`` + the book id, omitted entirely when
      ``app_external_url`` is unset) links.

    Args:
        book: The merged book view to compare/push.
        current: The book's current Komga metadata (``GET`` response body).
        desired_tags: The canonical tag list from :func:`_compose_tags`.
        ebookerr_url: The "ebookerr" deep link to upsert, or ``None`` to omit it.

    Returns:
        A dict of only the changed fields; empty when nothing differs.
    """
    patch: dict[str, Any] = {}
    title = sanitize(book.title)
    if title and title != current.get("title"):
        patch["title"] = title
    summary = sanitize_multiline(book.synopsis) or sanitize_multiline(book.description) or ""
    if summary != (current.get("summary") or ""):
        patch["summary"] = summary
        logger.debug(
            'Komga summary sourced from %s for "%s"',
            "synopsis" if sanitize_multiline(book.synopsis) else "description",
            book.title,
        )
    # Komga's releaseDate is a date-only "YYYY-MM-DD" string, so the UTC datetime is
    # rendered down to its date before it is compared or pushed — comparing the datetime
    # itself would differ from Komga's string on every sync and patch it forever.
    release_date = book.date_published.date().isoformat() if book.date_published else None
    if release_date and release_date != current.get("releaseDate"):
        patch["releaseDate"] = release_date
    names = [name for name in (sanitize(part) for part in split_authors(book.author)) if name]
    if names:
        desired_authors = [{"name": name, "role": "writer"} for name in names]
        current_authors = [
            {"name": a.get("name"), "role": a.get("role")} for a in current.get("authors") or []
        ]
        if desired_authors != current_authors:
            patch["authors"] = desired_authors
    patch.update(_patch_series_number(book.series_index, current))
    patch.update(_patch_isbn(book.identifiers, current, book.title))
    current_tags = [str(t) for t in current.get("tags") or []]
    if _ci_set(desired_tags) != _ci_set(current_tags):
        patch["tags"] = desired_tags
    desired_links: list[dict[str, str]] = [
        {"label": label, "url": url}
        for label, url in (
            ("Book", book.section_url),
            ("Author", book.author_url),
            ("ebookerr", ebookerr_url),
        )
        if url
    ]
    links, changed = _upsert_links(current.get("links") or [], desired_links)
    if changed:
        patch["links"] = links
    return patch


_STATUS_MAP: dict[str, str] = {"Completed": "ENDED", "In-Progress": "ONGOING"}


def _series_patch(book: BookView, current: dict[str, Any]) -> dict[str, Any]:
    """Changed-fields-only ``PATCH /api/v1/series/{id}/metadata`` body.

    ``current`` is the series' current Komga metadata (``GET /api/v1/series/{id}``,
    read by the caller). Fields, each included only when it differs from ``current``:

    - ``genres`` — :func:`_genres` (sanitised ``category`` split on ``", "``),
      compared case-insensitively as a set; overwritten wholesale when different.
    - ``status`` — ``sanitize(book.status)`` mapped through ``_STATUS_MAP``
      (``"Completed"`` → ``"ENDED"``, ``"In-Progress"`` → ``"ONGOING"``). Any value
      not in the map — ``None``, empty, or an unknown string like ``"Hiatus"`` — is
      omitted entirely (fail-closed; never clobbers manual curation in Komga).
    - ``publisher`` — ``sanitize(book.publisher)``, else ``sanitize(book.site)``; omitted when both
      are falsy.
    - ``links`` — upserts (:func:`_upsert_links`) the **"Story"** link only. The URL
      is ``series_url`` when the book belongs to a series (``book.series`` truthy;
      skipped entirely when ``series_url`` is unset) and ``story_url`` for a
      standalone book — chapter books sharing one Komga series must not fight over
      the series link with their own per-chapter URLs.

    Language is **not** synced (the local ``langcode``/``site_abbrev`` columns were
    dropped by a migration).

    Args:
        book: The merged book view to compare/push.
        current: The series' current Komga metadata (``GET`` response body).

    Returns:
        A dict of only the changed fields; empty when nothing differs.
    """
    patch: dict[str, Any] = {}
    genres = _genres(book)
    if _ci_set(genres) != _ci_set(current.get("genres") or []):
        patch["genres"] = genres
    mapped_status = _STATUS_MAP.get(sanitize(book.status) or "")
    if mapped_status is not None and mapped_status != current.get("status"):
        patch["status"] = mapped_status
    publisher = sanitize(book.publisher) or sanitize(book.site)
    if publisher and publisher != current.get("publisher"):
        patch["publisher"] = publisher
    link_url = book.series_url if book.series else book.story_url
    if link_url:
        links, changed = _upsert_links(
            current.get("links") or [], [{"label": "Story", "url": link_url}]
        )
        if changed:
            patch["links"] = links
    return patch


def _rating_from_tags(tags: list[Any]) -> int | None:
    """Return the first parseable rating (0–5) from tags, or None when absent/invalid.

    Recognises legacy ``rating:n`` and the canonical star form (e.g. ``★★★☆☆``).
    """
    for tag in tags:
        if isinstance(tag, str):
            val = _rating_from_tag(tag)
            if val is not None:
                return val
    return None


def _catalog_from_komga(
    komga_book: dict[str, Any], series: dict[str, Any] | None
) -> tuple[str | None, str | None]:
    """Recover ``(category, tags)`` from Komga — the inverse of the sync's tag push.

    ``category`` is the series genres rejoined (``["Het","Slash"]`` -> ``"Het, Slash"``);
    ``tags`` is the book tags with the genre values and any rating tag (legacy
    ``rating:*`` or star form) removed. The genre-tag comparison is case- and
    Unicode-form-insensitive (``TXE-D3``).

    Args:
        komga_book: The book's current Komga metadata (``GET`` response body).
        series: The book's current Komga series metadata, or ``None``.

    Returns:
        ``(category, tags)``, each ``None`` when empty.
    """
    genres = ((series or {}).get("metadata") or {}).get("genres") or []
    tags = (komga_book.get("metadata") or {}).get("tags") or []
    category = ", ".join(genres) or None
    drop = _ci_set(genres)
    erotica = [
        t
        for t in tags
        if isinstance(t, str) and not _is_rating_like(t) and nfc(t).casefold() not in drop
    ]
    return category, (", ".join(erotica) or None)


def _locations(progression: dict[str, Any]) -> Any:
    """Extract the ``locations`` dict from a Readium progression payload, or ``None``."""
    return (progression.get("locator") or {}).get("locations") if progression else None


def _href_basename(href: object) -> str | None:
    """Return a chapter href's basename, or ``None``."""
    if not isinstance(href, str) or not href:
        return None
    return href.rsplit("/", 1)[-1]


def _has_progress(progression: dict[str, Any]) -> bool:
    """True when a progression carries meaningful (non-zero) reading positions."""
    locations = _locations(progression) or {}
    return any(locations.get(key) for key in ("position", "progression", "totalProgression"))


def _chapter_table(
    positions: list[dict[str, Any]],
) -> tuple[list[str], list[str | None]]:
    """Ordered distinct hrefs (by locations.position) and each href's first non-empty title."""
    sorted_pos = sorted(positions, key=lambda p: (p.get("locations") or {}).get("position") or 0)
    hrefs: list[str] = []
    titles: dict[str, str | None] = {}
    for locator in sorted_pos:
        href = locator.get("href")
        if href and href not in hrefs:
            hrefs.append(href)
            title = locator.get("title")
            titles[href] = title if title else None
        elif href and href in hrefs and (href not in titles or not titles[href]):
            title = locator.get("title")
            if title:
                titles[href] = title
    return hrefs, [titles.get(h) for h in hrefs]


def _position_covers(
    chapter: Sequence[Mapping[str, Any]], progression: float
) -> tuple[float, float] | None:
    """The in-chapter progress range a write puts on the position nearest *progression*.

    ``place_bookmark`` writes the chapter's position whose progression is nearest the requested
    one, so every progress closer to that position than to its neighbours lands on it
    (``RPH-SRC-5``).

    Args:
        chapter: The chapter's entries of Komga's positions table.
        progression: The stored progress in the chapter.

    Returns:
        ``(low, high)``, both ends included, or ``None`` when the chapter has no position.
    """
    marks = sorted(float((loc.get("locations") or {}).get("progression") or 0.0) for loc in chapter)
    if not marks:
        return None
    at = min(range(len(marks)), key=lambda i: abs(marks[i] - progression))
    low = 0.0 if at == 0 else (marks[at - 1] + marks[at]) / 2
    high = 1.0 if at == len(marks) - 1 else (marks[at] + marks[at + 1]) / 2
    return low, high


class KomgaService:
    """Business rules of the Komga sync for one book and one library server.

    ``sync`` finds the book in Komga (asking for a library scan when it is not there yet), pushes
    the local-mastered metadata, restores or re-anchors the read position and reads the reading
    state back; ``sync_batch`` runs it over several books and logs one summary. ``enrich`` is the
    read-only lookup that finds the book and reads its ids, reading state, rating and catalog
    back, ``read_state_changes`` and ``refresh`` are the read-only calls of the live read-state
    lane (``LIB-D14``), and ``write_position`` puts a reading client's position at Komga and
    reads the book back (``RDG-D4``). ``list_anchors``, ``read_bookmark`` and ``place_bookmark``
    list the book's chapter anchors, read Komga's stored bookmark and write a bookmark to an
    anchor, which is the provider half of the core's read-position anchoring (``SPI 2.19``).
    ``delete_remote_book`` removes a deleted book from Komga: its file, then a library scan and
    an emptied trash. The module docstring is the reference for the provider rules and for the
    numbered sequence of one sync; this docstring describes the class as a whole.

    ``__init__`` receives the client behind the ``KomgaClient`` protocol, the ``enabled`` switch,
    the scan poll budget (``scan_retry_max``, ``scan_retry_delay``) and the settings that address
    the work: ``server_url`` and ``external_url`` build the link to the book in Komga,
    ``app_external_url`` the link back to ebookerr, ``library_id`` limits discovery and scans to
    one Komga library and ``library_folder`` is where the EPUBs live. The core supplies
    ``link_owner`` (which book already holds a Komga id), ``circuit`` (the shared circuit
    breakers) and ``scan_requests`` (the ledger of scans already asked for), and ``sleep``,
    ``now`` and ``monotonic`` are the injectable time functions tests replace. The class owns no
    HTTP of its own: every request goes through the injected client, the SDK's anchoring
    primitives (``join_anchors``, ``reanchor_bookmark``, ``restore_to_target``,
    ``capture_bookmark``) decide where a reader belongs, and the module-level ``_book_patch`` and
    ``_series_patch`` decide what is pushed.

    Lifecycle and invariants:
        - ``sync``, ``enrich`` and ``refresh`` never raise for a disabled service or an
          unreachable server: they return a non-``ok`` result, with ``unreachable=True`` for an
          outage, which is logged once per instance (``EXP-192``). An open circuit breaker
          answers without a probe (``EXP-269``). ``read_state_changes`` and ``write_position``
          raise ``ProviderUnreachable`` instead, and ``delete_remote_book`` logs the outage and
          stops.
        - ``enrich``, ``refresh`` and ``read_state_changes`` write nothing to Komga. The only
          writes of ``sync`` are a PATCH of the book and series fields whose sanitised local
          value differs from Komga's, a library-scan request and a progression to restore,
          re-anchor or repair the reader's position. Reading state is otherwise Komga's and is
          only read back.
        - Nothing here writes to the app's database: the caller persists ``SyncResult.fields``
          and ``SyncResult.capture``.
        - A book without a stored id is discovered by file path, then by title and author; a
          linked one is only checked, and re-linked when the stored id no longer names its own
          file. A scan is asked for only when the book cannot be found (and ``allow_scan`` is
          true) or its file changed, and for a changed file it is skipped when the
          ``scan_requests`` ledger already holds a request covering the change (``DFT-D21``).
        - The instance keeps state between calls: the connection probe cache (a success is
          remembered for 60 s, a failure never), the once-only outage flag, the library URL
          index (fetched on first use, refetched on each discovery-scan poll) and the set of
          series already pushed, so only the first book of a series sends the series PATCH.
          Three per-call memos (positions, progression, the envelope last written) are cleared
          at the start of every ``sync``, ``enrich``, ``refresh`` and ``write_position`` that
          reaches Komga. The plugin builds a new instance for each entry-point call, so all of
          this spans one batch of books; what outlives an instance is held by its
          collaborators: the shared circuit breakers and the ``scan_requests`` ledger, which
          lives in the plugin's own state.
    """

    def __init__(
        self,
        client: KomgaClient,
        *,
        server_url: str,
        enabled: bool,
        scan_retry_max: int,
        scan_retry_delay: float,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = _utc_now,
        external_url: str | None = None,
        app_external_url: str | None = None,
        library_id: str | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        library_folder: Path | None = None,
        link_owner: LinkOwnerLookup | None = None,
        circuit: CircuitGuard | None = None,
        scan_requests: ScanLedger | None = None,
        pushed_tags: PushedTags | None = None,
        capture_warnings: CaptureWarnings | None = None,
        listed_progress: ListedProgress | None = None,
    ) -> None:
        """Wire the Komga client and sync configuration.

        Args:
            client: The Komga REST client (``KomgaClient`` protocol).
            server_url: Komga base URL (docker-internal or localhost when not exposed).
            enabled: Whether Komga sync is turned on; ``sync``/``enrich`` short-circuit
                with a non-``ok`` result when ``False``.
            scan_retry_max: Maximum library-scan poll attempts when discovering a book.
            scan_retry_delay: Seconds between scan polls; a non-positive value floors
                to 2.0.
            sleep: Injectable sleep function (tests pass a no-op).
            now: Injectable UTC-now function (tests pass a fixed clock).
            external_url: Optional browser-facing Komga URL, used to build book deep links;
                when unset, falls back to ``server_url`` (``EXP-197``).
            app_external_url: This app's externally reachable base URL, used to build
                the "ebookerr" Komga link; ``None`` disables that link.
            library_id: The configured Komga library id, used to scope discovery/scan
                calls; ``None`` leaves them unscoped.
            monotonic: Injectable monotonic-clock function backing the connection-check
                TTL cache (tests pass a fake clock).
            library_folder: The library root EPUBs live under, used by :meth:`_epub_path_for`/
                :meth:`_document_hrefs` to open the book's own EPUB and build the anchor
                join's chapter table (``CHC-D12``); ``None`` leaves that document list
                unavailable and the join fails closed instead of fabricating one.
            link_owner: Answers "which book already holds this Komga id?" (``SPI 2.13``
                ``ctx.provider_link_owner``). ``None`` disables the exclusivity check. The
                service passes its own provider name, so a row linked to the other provider
                can never refuse this one.
            circuit: The app's shared circuit breakers (``SPI 2.21``). ``None`` keeps the
                pre-2.18.29 behaviour — a probe per call — and is only for a test that is not
                about reachability.
            scan_requests: The run's scan-request ledger, kept in the plugin's state
                (``DFT-D21``, ``PMG-D32``); ``None`` requests a scan for every changed file,
                as before.
            pushed_tags: Per-book memory of the tags this plugin last pushed (``PushedTags``,
                plugin state, EXP-276); ``None`` keeps no memory, so a tag pushed last time
                can be imported back, as before.
            capture_warnings: The per-item memory that makes a capture failure a WARNING once
                (``CaptureWarnings``, SPI 3.5); ``None`` warns every time.
            listed_progress: The memory of what the last minute check listed with progress
                (``ListedProgress``, plugin state, EXP-344); ``None`` notices no book marked
                unread.
        """
        self._client = client
        self._server_url = server_url
        self._external_url = external_url
        self._enabled = enabled
        self._scan_retry_max = scan_retry_max
        self._scan_retry_delay = scan_retry_delay if scan_retry_delay > 0 else 2.0
        self._sleep = sleep
        self._now = now
        self._app_external_url = app_external_url
        self._library_id = library_id
        self._monotonic = monotonic
        self._library_folder = library_folder
        self._link_owner = link_owner
        self._circuit = circuit
        self._scan_requests = scan_requests
        self._pushed_tags = pushed_tags
        self._capture_warnings = capture_warnings
        self._listed_progress = listed_progress
        self._circuit_key = "provider:komga"
        self._circuit_label = "Komga"
        self._url_index: dict[str, str] | None = None  # url -> external_item_id; None = not fetched
        self._conn_ok_until: float = 0.0
        self._outage_logged = False
        self._pushed_series: set[str] = set()
        # Per-call memos, cleared at the top of _sync_reachable/_enrich_reachable. They exist so the
        # SPI 2.19 anchoring primitives cost no extra Komga round trip and so the semantic restore
        # can hand back the exact envelope it wrote.
        self._positions_cache: dict[str, list[dict[str, Any]]] = {}
        self._progression_cache: dict[str, dict[str, Any]] = {}
        self._written_progression: dict[str, dict[str, Any]] = {}
        self._received: dict[str, str | None] = {}

    def _connection_ok(self) -> bool:
        """test_connection() with a 60s success cache (per service instance).

        Failures are never cached, so an unreachable server is re-probed each call.
        """
        now = self._monotonic()
        if now < self._conn_ok_until:
            return True
        ok = self._client.test_connection().ok
        if ok:
            self._conn_ok_until = now + _CONN_OK_TTL_S
        return ok

    def _reachable_or_result(self, book: BookView) -> SyncResult | None:
        """Return an unreachable result when the provider is known to be down, else ``None``.

        A breaker that is already open answers from memory: no probe, no timeout, no
        network (``EXP-269``). The probe itself runs **inside** the guard, so a failing
        probe is the failure that opens the breaker.

        Args:
            book: The book about to be synced or enriched.

        Returns:
            A ``SyncResult`` to return immediately, or ``None`` when the call may proceed.
        """
        if self._circuit is not None and self._circuit.is_open(self._circuit_key):
            logger.debug(
                'Komga circuit is open — "%s" reported unreachable without a probe',
                book.title,
            )
            return self._unreachable_result(book, "circuit open", attempted=False)
        try:
            with self._guard():
                if not self._connection_ok():
                    raise ProviderUnreachable("connection probe failed")
        except CircuitOpenError:
            return self._unreachable_result(book, "circuit open", attempted=False)
        except ProviderUnreachable as exc:
            return self._unreachable_result(book, str(exc))
        return None

    def _guard(self) -> AbstractContextManager[None]:
        """The breaker around one provider call, or a no-op when none was injected."""
        if self._circuit is None:
            return nullcontext()
        return self._circuit.guard(self._circuit_key, label=self._circuit_label)

    def _unreachable_result(
        self, book: BookView, detail: str, *, attempted: bool = True
    ) -> SyncResult:
        """Drop cache, log outage once per instance, and report unreachable (``EXP-192``).

        Args:
            book: The book for which the provider is unreachable (used for logging).
            detail: The error detail to log (e.g., "connection probe failed").
            attempted: Whether to report ``attempted=True`` in the result (default True).

        Returns:
            A :class:`SyncResult` with ``ok=False``, ``unreachable=True``, and
            ``attempted`` set as specified.
        """
        self._conn_ok_until = 0.0
        if not self._outage_logged:
            self._outage_logged = True
            logger.warning(
                'Komga is not reachable (%s) — sync skipped for "%s"; every later book in this '
                "batch is reported unreachable, not missing",
                detail,
                book.title,
            )
        else:
            logger.debug('Komga still not reachable — sync skipped for "%s"', book.title)
        return SyncResult(
            False,
            "Komga is not reachable",
            attempted=attempted,
            unreachable=True,
            fields={"external_chapter_count": None},
        )

    def _restore_semantic(
        self,
        komga_book_id: str,
        book: BookView,
        target: ReadPosition,
        join: AnchorJoin,
        provider_finished: bool,
        *,
        quiet: bool = False,
        since: str | None = None,
    ) -> tuple[dict[str, Any], ReanchorOutcome]:
        """Deliver a pending semantic restore through the core anchoring orchestrator.

        The durable, cross-pull restore layer (``RPH-ANC-6``) — survives the EPUB
        having been replaced entirely, unlike the raw locator fast path
        (:meth:`_restore_progress_if_lost`), since a replaced EPUB gets new
        Komga-internal position ids on re-analyse. Runs instead of the raw path, for
        one sync, whenever :meth:`sync` receives a pending restore marker and the
        caller's join (built once in :meth:`_sync_reachable`, ``CHC-D12``) is consistent.

        The match, the fail-closed rule, the compare-first check and the candidate/re-anchor
        log lines belong to :func:`~ebookerr_sdk.providers.anchoring.restore_to_target`
        (``RPH-ANC-3``, ``RPH-REST-5``) — this method's job is to hand it this service's
        ``place_bookmark`` primitive (``SPI 2.19``) through the pre-built join and the fresh
        finished flag, turn a written outcome back into the ``external_locator`` field the
        caller persists, and log the persisted envelope at DEBUG for anyone diffing what
        actually landed.

        Args:
            komga_book_id: The Komga book id to restore the position onto.
            book: The merged book view being restored (title, output filename, whether it
                reads as finished locally).
            target: The stored position to restore.
            join: The anchor join, already computed from the provider's anchors and the
                book's chapter table (``CHC-D12``); the caller only reaches this method
                when ``join.consistent`` is ``True``.
            provider_finished: The provider's finished flag read during this sync
                (``RPH-SRC-4``), forwarded to :func:`restore_to_target` so a restore whose
                target the bookmark already stands at is not rewritten (``RPH-REST-5``).
            quiet: Passed to :func:`restore_to_target`: ``True`` logs its success lines at DEBUG — a
                reading client writing through (``RDG-D4``).
            since: The restore marker's ``set_at`` (``BookView.restore_since``), passed to
                :func:`restore_to_target`: a bookmark someone else stored after it is left in
                place and the outcome says ``moved_on`` (``RPH-ARCH-4``).

        Returns:
            A tuple of the fields to persist and the raw ``ReanchorOutcome``:
            ``({"external_locator": <JSON of the progression envelope just written —
            modified, device, locator>}, outcome)`` when the restore wrote a new envelope,
            or ``({}, outcome)`` when nothing was written — no chapter matched, Komga
            rejected the write, the bookmark already stood at the target, or it moved after *since*.
        """
        outcome = restore_to_target(
            self,
            komga_book_id,
            target=target,
            join=join,
            provider_finished=provider_finished,
            book_read=book.progress.completed,
            book_title=book.title,
            provider_name="Komga",
            quiet=quiet,
            since=since,
        )
        if not outcome.written:
            return {}, outcome
        written = self._written_progression.get(komga_book_id)
        if written is None:
            return {}, outcome
        logger.debug(
            'Persisted the restored progression envelope for "%s": href=%s, modified=%s',
            book.title,
            (written.get("locator") or {}).get("href"),
            written.get("modified"),
        )
        return {"external_locator": json.dumps(written)}, outcome

    def sync(  # noqa: C901
        self,
        book: BookView,
        *,
        allow_scan: bool = True,
        restore_target: ReadPosition | None = None,
    ) -> SyncResult:
        """Push local-mastered metadata to Komga and read reading state back.

        See the module docstring for the full numbered sequence. Makes no DB write
        itself — the caller persists ``SyncResult.fields``/``read_position``.

        Args:
            book: The merged book view to sync.
            allow_scan: When ``False``, an unlinked/undiscoverable book returns a
                not-``ok`` result instead of triggering a library scan (the batch
                sync path).
            restore_target: A pending cross-pull restore marker. When set, the
                semantic restore layer runs instead of the raw locator fast path for
                this sync (see :meth:`_restore_semantic`).

        Returns:
            A :class:`SyncResult`. ``ok`` is ``False`` (never raises) when Komga is
            disabled/unreachable, the book has no title, or it never appears in
            Komga; the caller logs ``message`` and carries on. ``attempted`` is
            ``False`` for a disabled provider or when an open circuit breaker
            (``EXP-269``) skips the call from memory; ``True`` for every other
            outcome, including a probe or call that itself failed.
            ``restore_attempted`` is ``True`` only when a semantic restore was
            performed against the resolved Komga book; a caller consumes the
            one-shot restore marker on that flag, never on the marker's mere
            presence (``EXP-155``).
        """
        if not self._enabled:
            return SyncResult(False, "Komga sync is disabled", attempted=False)
        blocked = self._reachable_or_result(book)
        if blocked is not None:
            return blocked
        try:
            with self._guard():
                return self._sync_reachable(
                    book, allow_scan=allow_scan, restore_target=restore_target
                )
        except CircuitOpenError:
            return self._unreachable_result(book, "circuit open", attempted=False)
        except ProviderUnreachable as exc:
            return self._unreachable_result(book, str(exc))

    def _sync_reachable(  # noqa: C901
        self,
        book: BookView,
        *,
        allow_scan: bool = True,
        restore_target: ReadPosition | None = None,
    ) -> SyncResult:
        """Sync when provider is reachable (``EXP-192``).

        An already-linked book's stored id is re-validated against its own
        ``output_filename`` on every sync; a mismatch re-links and additionally clears
        ``external_locator``, because that locator was captured from the other book.

        With no pending restore marker, the core anchor check (``RPH-ANC-3``) runs first on
        every sync; the raw locator fast path (``RPH-ANC-6``) runs only when the core
        reports the bookmark still resolves or had nothing to decide. A finished book whose
        stored locator no longer resolves has that locator cleared (``RPH-ANC-3``) once, rather
        than being replayed or warned about on every sync. All of that — restore, re-anchor,
        raw fast path and capture alike — is skipped for this sync when Komga's chapter table
        does not describe the file on disk: a file-changed re-read that timed out, or an
        anchor join that is inconsistent outright (``CHC-D12``).

        Args:
            book: The merged book view to sync.
            allow_scan: When ``False``, return a not-ok result on discovery failure.
            restore_target: A pending cross-pull restore marker.

        Returns:
            A :class:`SyncResult`.
        """
        logger.debug(
            'Komga sync started for "%s" (book_id=%s, external_item_id=%s, allow_scan=%s)',
            book.title,
            book.book_id,
            book.external.item_id,
            allow_scan,
        )

        self._positions_cache.clear()
        self._progression_cache.clear()
        self._written_progression.clear()
        self._received.clear()

        snapshot = (
            self._client.get_progression(book.external.item_id) if book.external.item_id else {}
        )

        resolved = self._ensure_present(book, allow_scan=allow_scan)
        if isinstance(resolved, LinkRefusal):
            return SyncResult(False, resolved.message, refused=True)
        if resolved is None:
            if not allow_scan:
                msg = "book not found in Komga (scan skipped)"
            elif not book.output_filename:
                msg = "the book has no file to find in Komga"
            else:
                msg = "book did not appear in Komga"
            return SyncResult(False, msg, not_found=True)
        komga_book_id = resolved

        self._progression_cache[komga_book_id] = snapshot

        # The stored id only proves Komga still has *a* book under it (``book_exists`` answers
        # HTTP 200, not "this file"), so re-check it against this book's own path every sync.
        revalidated: str | LinkRefusal | None = None
        if book.external.item_id and komga_book_id == book.external.item_id:
            revalidated = self._revalidated_link(book)
        path_mismatch = isinstance(revalidated, str)
        stale_link_kept = (
            revalidated.stale_link_message if isinstance(revalidated, LinkRefusal) else None
        )
        if isinstance(revalidated, str):
            komga_book_id = revalidated

        relinked = bool(book.external.item_id) and komga_book_id != book.external.item_id
        if relinked:
            logger.info(
                'Komga id changed for "%s" (book_id=%s): %s -> %s',
                book.title,
                book.book_id,
                book.external.item_id,
                komga_book_id,
            )

        komga_book = self._client.get_book(komga_book_id)
        if komga_book is None:
            return SyncResult(False, "could not load the Komga book")
        self._remember_received(komga_book_id, komga_book)
        series_id = komga_book.get("seriesId")

        stale = False
        if book.external.item_id and not relinked:
            nudged = self._nudge_if_file_changed(book)
            if nudged:
                info = self._wait_for_reread(
                    komga_book_id, book.file_size, book.title or "(unknown title)"
                )
                stale = info is None
                komga_book = info or komga_book

        provider_finished = bool((komga_book.get("readProgress") or {}).get("completed"))

        fields: dict[str, Any] = {}
        current_tags = (komga_book.get("metadata") or {}).get("tags") or []
        komga_tag = _rating_from_tags(current_tags)
        local = book.rating
        desired_rating, adopt_n, do_clear = self._resolve_rating(local, komga_tag)

        pushed = self._pushed_tags.recall(book.book_id) if self._pushed_tags else []
        imported = _komga_only_tags(current_tags, book.category, book.tags, pushed)
        erotica = book.tags
        if imported:
            erotica = ", ".join(_split_csv(book.tags) + imported) or None
            fields["tags"] = erotica
            logger.debug(
                'Imported %d Komga tag(s) into "%s": %s',
                len(imported),
                book.title,
                ", ".join(imported),
            )
            logger.debug(
                'Komga tag import for "%s" patches tags only (category is never imported)',
                book.title,
            )
        desired_tags = _compose_tags(book.category, erotica, desired_rating)
        ebookerr_url = (
            f"{self._app_external_url.rstrip('/')}/books/{book.book_id}"
            if self._app_external_url
            else None
        )
        if ebookerr_url is None:
            logger.debug(
                "app_external_url not set; skipping the ebookerr link for %s", book.book_id
            )
        metadata_pushed = self._push_book_metadata(
            komga_book_id, book, komga_book, desired_tags, ebookerr_url
        )
        if self._pushed_tags is not None:
            self._pushed_tags.remember(book.book_id, desired_tags)
        if series_id:
            self._push_series_metadata(series_id, book)

        if adopt_n is not None:
            logger.info('Adopted Komga rating %d for "%s"', adopt_n, book.title)
            fields["rating"] = adopt_n
            fields["external_progress_at"] = self._now()
        elif do_clear:
            fields["rating"] = None

        # Built once (CHC-D12): the restore/re-anchor branch below, the raw fast path's gate
        # and the joined chapter count all read this same join, so they can never disagree on
        # which of Komga's anchors is which of the book's own chapters.
        join = self._build_join(book, komga_book_id)
        # An empty anchor list is "nothing to check this run", not "stale" — reanchor_bookmark
        # and capture_bookmark each already have their own not-applicable/no-anchors branch for
        # it (their own ladders' earlier step), so only a genuinely inconsistent non-empty join
        # skips read-position work here.
        stale = stale or (bool(join.anchors) and not join.consistent)
        if stale:
            # Repeats each sync until Komga re-reads the file: warn once per file size.
            first = self._capture_warnings is None or self._capture_warnings.first_time(
                komga_book_id, f"stale-table:{book.file_size}"
            )
            logger.log(
                logging.WARNING if first else logging.DEBUG,
                'Read-position capture, re-anchor and restore skipped for "%s" (book_id=%s): '
                "Komga's chapter table does not describe the file on disk (%d anchor(s) name no "
                "document, %d chapter(s) have no anchor)",
                book.title,
                book.book_id,
                len(join.unknown_refs),
                len(join.unanchored_ordinals),
            )

        if path_mismatch:
            fields["external_locator"] = None
            logger.info(
                'Cleared the Komga locator for "%s" (book_id=%s): it was captured from book '
                "%s, which is not %r",
                book.title,
                book.book_id,
                book.external.item_id,
                book.output_filename,
            )
        restore_attempted = False
        restore_landed = False
        restore_written = False
        reanchor_written = False
        reanchor_notice: str | None = None
        if stale:
            pass  # restore_attempted stays False so the one-shot marker survives (EXP-155).
        elif restore_target is not None:
            # Two-layer restore (RPH-ANC-6): the semantic restore (durable, cross-pull) replaces
            # the raw-locator fast path below for this run; the raw path still covers ordinary
            # syncs where an analyze wiped a position mid-sync.
            restored, outcome = self._restore_semantic(
                komga_book_id,
                book,
                restore_target,
                join,
                provider_finished=provider_finished,
                since=book.restore_since,
            )
            fields.update(restored)
            restore_attempted = True
            # A bookmark the server moved after the marker was set is left in place: the marker
            # is consumed (attempted) but nothing was delivered (RPH-ARCH-4).
            restore_landed = (
                outcome.action in (REANCHOR_WRITTEN, REANCHOR_ALREADY) and not outcome.moved_on
            )
            # Only a restore that wrote a new envelope counts here: an "already" restore wrote
            # nothing, so Komga's page may still be reset and the repair below must run.
            restore_written = outcome.action == REANCHOR_WRITTEN and not outcome.moved_on
            reanchor_notice = outcome.notice
        else:
            outcome = reanchor_bookmark(
                self,
                komga_book_id,
                book=book,
                stored=book.read_position,
                join=join,
                book_title=book.title,
                provider_name="Komga",
                provider_finished=provider_finished,
            )
            reanchor_notice = outcome.notice
            reanchor_written = outcome.written
            if outcome.written:
                written = self._written_progression.get(komga_book_id)
                if written is not None:
                    fields["external_locator"] = json.dumps(written)
            elif (
                outcome.action == REANCHOR_FINISHED
                and not outcome.resolves
                and book.progress.locator
            ):
                # RPH-ANC-3: finished book is never re-anchored (reader not moved), but locator
                # names nothing the provider still has. Replaying/warning is noise. Forget once.

                fields["external_locator"] = None
                logger.info(
                    'Forgot the dead read-position locator for "%s" (book_id=%s): the book '
                    "reads as finished and the locator names nothing in the provider",
                    book.title,
                    book.book_id,
                )
            elif outcome.action in (REANCHOR_RESOLVED, REANCHOR_NOT_APPLICABLE):
                # The raw locator fast path (RPH-ANC-6) is kept, only gated: it runs when the
                # bookmark still resolves, or when the core had nothing to decide. It must never
                # run after the core wrote a correct bookmark, nor when the core has proven the
                # bookmark dead and unmatchable — replaying it is a guaranteed HTTP 400.
                snapshot = self._snapshot_with_db_fallback(
                    book, komga_book_id, snapshot, relinked=relinked and not path_mismatch
                )
                fields.update(self._restore_progress_if_lost(komga_book_id, snapshot, book))
        refreshed = self._client.get_book(komga_book_id) or komga_book
        # Repair Komga's page reset (RPH-ANC-6): when the re-anchor branch found nothing to write
        # and no semantic restore wrote a new envelope, check if Komga reset the page to 1 while
        # keeping the locator — re-PUT it with a fresh modified timestamp so Komga recomputes
        # the page. A restore that found the place "already" there wrote nothing, so its reset
        # page still needs this repair.
        if not stale and not restore_written and not reanchor_written:
            refreshed = self._repair_page_reset(komga_book_id, refreshed, book)
        read_back_fields = self._read_back(book, refreshed)
        fields.update(read_back_fields)

        fields["external_item_id"] = komga_book_id
        fields["external_collection_id"] = series_id
        fields["external_provider"] = "komga"
        fields["external_library_id"] = self._library_id
        fields["external_synced_at"] = self._now()
        base = deep_link_base(self._server_url, self._external_url)
        fields["external_item_url"] = f"{base}/book/{komga_book_id}"

        fields["external_chapter_count"] = join.chapter_anchor_count
        logger.debug(
            'Komga reports %d chapter(s) for "%s" (item_id=%s); ebookerr packages %s',
            join.chapter_anchor_count,
            book.title,
            komga_book_id,
            book.num_chapters,
        )

        if stale:
            capture: Capture | None = None
        else:
            capture, _ = self._semantic_position(komga_book_id, refreshed, book, join)
        return SyncResult(
            True,
            "synced",
            current_page=read_back_fields["external_read_position"],
            total_pages=read_back_fields["external_read_total"],
            fields=fields,
            capture=capture,
            metadata_pushed=metadata_pushed,
            reanchor_notice=reanchor_notice,
            restore_attempted=restore_attempted,
            restore_landed=restore_landed,
            relinked=path_mismatch,
            stale_link_kept=stale_link_kept,
        )

    def _nudge_if_file_changed(self, book: BookView) -> bool:
        """Ask Komga to scan the book's library when its file changed since the last link attempt.

        Komga never re-reads a rewritten file on its own (a library with scans disabled serves the
        old chapters forever), so the sync that observes the size mismatch asks for the scan; a
        caller that gets ``True`` back waits for it to land (:meth:`_wait_for_reread`, ``EXP-202``,
        ``CHC-D12``).

        Args:
            book: The linked book being synced.

        Returns:
            ``True`` only when the file changed, a Komga library id was on record, and either
            a previous scan request already covers the change or Komga accepted a new scan
            request — the one outcome worth waiting on. ``False`` otherwise (nothing changed,
            no library id to scan, or Komga refused the request) (``DFT-D21``).
        """
        if not file_changed_since_attempt(
            link_attempted_at=book.external.link_attempted_at,
            link_attempt_size=book.external.link_attempt_size,
            file_size=book.file_size,
        ):
            return False
        library_id = book.external.library_id or self._library_id
        if not library_id:
            logger.debug(
                'Library-scan nudge skipped for "%s" (book_id=%s): no Komga library id on record',
                book.title,
                book.book_id,
            )
            return False
        ledger_key = f"{self._server_url}|library:{library_id}"
        changed_at = (
            file_changed_at(self._library_folder / book.output_filename)
            if self._library_folder is not None and book.output_filename
            else None
        )
        if (
            self._scan_requests is not None
            and changed_at is not None
            and self._scan_requests.covers(ledger_key, changed_at)
        ):
            logger.debug(
                'Library-scan nudge skipped for "%s" (book_id=%s): library %s was already asked to '
                "scan after the file changed",
                book.title,
                book.book_id,
                library_id,
            )
            return True
        requested_at = self._scan_requests.now() if self._scan_requests is not None else 0.0
        if self._client.scan_library(str(library_id)):
            if self._scan_requests is not None:
                self._scan_requests.record(ledger_key, requested_at)
            logger.info(
                'Asked Komga to scan library %s for "%s" (file changed)',
                library_id,
                book.title,
            )
            return True
        logger.warning(
            'Komga did not accept the library scan %s for "%s"',
            library_id,
            book.title,
        )
        return False

    def _wait_for_reread(
        self, komga_book_id: str, expected_size: int | None, title: str
    ) -> dict[str, Any] | None:
        """Poll Komga until it reports having re-read a just-nudged file (``EXP-202``, ``CHC-D12``).

        Called only right after a scan was requested for a file-size change; a re-read Komga has
        not yet applied still serves the old chapters, so read-position work against it would
        name the wrong chapter, or overwrite a live bookmark with a write aimed at the wrong one.

        Args:
            komga_book_id: The Komga book id to poll.
            expected_size: The library's freshly-measured file size (``BookView.file_size``), or
                ``None`` when the library has never measured it.
            title: The book's user-facing title, used only in log lines.

        Returns:
            The fresh ``get_book`` payload once its ``sizeBytes`` matches ``expected_size``, having
            cleared this instance's per-call position/progression memos for ``komga_book_id`` so
            the rest of the sync reads them fresh; ``None`` when ``expected_size`` is unknown, or
            the poll budget (``scan_retry_max`` polls, ``scan_retry_delay`` apart) is exhausted
            first.
        """
        if expected_size is None:
            logger.debug('No file size on record for "%s"; not waiting for Komga', title)
            return None
        for poll in range(1, self._scan_retry_max + 1):
            self._sleep(self._scan_retry_delay)
            info = self._client.get_book(komga_book_id)
            if info is not None and int(info.get("sizeBytes") or -1) == expected_size:
                logger.info(
                    'Komga re-read "%s" (item_id=%s) after %d poll(s)', title, komga_book_id, poll
                )
                self._positions_cache.pop(komga_book_id, None)
                self._progression_cache.pop(komga_book_id, None)
                return info
        logger.warning(
            'Komga has not re-read "%s" (item_id=%s) after %d poll(s); read-position work waits '
            "for the next sync",
            title,
            komga_book_id,
            self._scan_retry_max,
        )
        return None

    def _document_hrefs(self, book: BookView) -> tuple[str, ...] | None:
        """The book's current EPUB reading-order document hrefs, for the anchor join (``CHC-D12``).

        Args:
            book: The merged book view whose EPUB to read.

        Returns:
            :func:`~ebookerr_sdk.epub.chapters.spine_document_hrefs`, or ``None`` when the
            library path is unknown or the EPUB cannot be opened — :func:`join_anchors` then
            fails closed on any anchor that does not name one of the book's own chapters,
            rather than guessing it is a harmless non-chapter document.
        """
        from ebookerr_sdk.epub.chapters import spine_document_hrefs
        from ebookerr_sdk.epub.document import EpubDocument

        path = self._epub_path_for(book)
        if path is None:
            logger.debug(
                'No EPUB path on record for "%s"; the anchor join cannot verify non-chapter '
                "documents",
                book.title,
            )
            return None
        try:
            return spine_document_hrefs(EpubDocument.open(path))
        except Exception:  # noqa: BLE001 — fail soft: an unreadable EPUB must not fail the sync
            logger.debug(
                'Could not read the EPUB for "%s" at %s; the anchor join cannot verify '
                "non-chapter documents",
                book.title,
                path,
            )
            return None

    def _build_join(self, book: BookView, komga_book_id: str) -> AnchorJoin:
        """Join Komga's anchors onto the book's own chapter table (``CHC-D12``).

        The one place :func:`~ebookerr_sdk.providers.anchoring.join_anchors` is called —
        :meth:`_sync_reachable`'s read-position work and :meth:`_enrich_reachable`'s read-only
        capture both join the same way, so they can never disagree on which of Komga's anchors
        is which of the book's own chapters.

        Args:
            book: The merged book view whose chapter table and EPUB to join against.
            komga_book_id: The Komga book id whose anchors to list.

        Returns:
            The computed ``AnchorJoin``.
        """
        return join_anchors(
            self.list_anchors(komga_book_id),
            book.chapter_table,
            self._document_hrefs(book),
            book_title=book.title,
        )

    def sync_batch(
        self,
        books: list[BookView],
        *,
        allow_scan: bool = True,
    ) -> list[SyncResult]:
        """Sync multiple books and log a summary of the run.

        Processes each book via :meth:`sync`, maintaining counters for updated
        (books whose metadata was PATCHed), unchanged (books with no differences),
        and failed (books whose sync did not complete). Logs a single INFO summary
        at the end with all counts and the elapsed wall-clock time.

        Args:
            books: The books to sync.
            allow_scan: When ``False``, unlinked/undiscoverable books return a
                not-``ok`` result instead of triggering a library scan.

        Returns:
            One ``SyncResult`` per input book, in the same order.
        """
        start = time.monotonic()
        total = len(books)
        updated = 0
        unchanged = 0
        failed = 0
        results: list[SyncResult] = []

        for book in books:
            result = self.sync(book, allow_scan=allow_scan)
            results.append(result)

            if not result.ok:
                failed += 1
            elif result.metadata_pushed:
                updated += 1
            else:
                unchanged += 1

        logger.info(
            "Komga sync finished: %d book(s) — %d updated, %d unchanged, %d failed in %.1fs",
            total,
            updated,
            unchanged,
            failed,
            time.monotonic() - start,
        )

        return results

    @staticmethod
    def _resolve_rating(
        local: int | None, komga_tag: int | None
    ) -> tuple[int | None, int | None, bool]:
        """Rating decision table (behavioural contract): ebookerr wins conflicts.

        ``local`` = ``books.rating``; ``komga_tag`` = :func:`_rating_from_tags` on the
        book's current Komga tags. Tag format: a **five-character star string** — n
        ``★`` (U+2605) followed by (5−n) ``☆`` (U+2606), e.g. ``★★★☆☆`` for 3.
        ``NULL``/``0`` = no tag (removed on push). Three read forms are recognised:
        (1) the canonical 5-char star string; (2) 1–5 ``★`` alone (hand-typed
        tolerance, e.g. ``★★★`` → 3); (3) legacy ``rating:n`` (n ∈ 0–5), replaced by
        the star form on the next push. ``NULL`` = unrated, ``0`` = cleared (pending
        deletion), 1–5 = score.

        | local | Komga tag | desired_rating | outcome |
        | --- | --- | --- | --- |
        | NULL | none | None | never create |
        | NULL | 1–5 (n) | n | adopt: DB rating <- n, bumps external_progress_at |
        | NULL | 0 | None | strips the tag on Komga; no DB change |
        | 0 | any/none | None | clear: DB rating <- NULL |
        | 1–5 | any/none | local | local wins — overwrites a differing Komga tag |

        The ``0``-clear is applied by the caller only *after* the metadata push
        (:meth:`sync` sends the tags PATCH stripping the star tag before acting on
        ``do_clear``); if Komga is unreachable, ``sync`` returns before any of this
        runs, so a pending clear survives untouched for the next attempt. Rating
        adoption counts as a reading-state change and bumps ``external_progress_at``.

        Args:
            local: The book's current local rating (``books.rating``): ``None``
                (unrated), ``0`` (pending clear), or 1–5.
            komga_tag: The rating parsed from Komga's current tags, or ``None``.

        Returns:
            ``(desired_rating, adopt_n, do_clear)`` — ``desired_rating`` is the value
            for :func:`_compose_tags` (1–5 → star tag, ``None`` → omitted); ``adopt_n``
            is the rating to write to the DB from Komga (adopt path only); ``do_clear``
            is ``True`` when ``local == 0`` and the pending clear must flip to ``NULL``
            after the push.
        """
        if local is None:
            if komga_tag is not None and 1 <= komga_tag <= 5:
                return komga_tag, komga_tag, False  # adopt: keep tag, write to DB
            return None, None, False  # no-create (komga_tag is None or 0)
        if local == 0:
            return None, None, True  # clear: strip tag, flip DB to NULL after push
        return local, None, False  # push 1–5: lit wins

    def enrich(self, book: BookView) -> SyncResult:
        """Read-only Komga lookup for a scanned book (F11): ids + reading state + catalog.

        Tries path-first (T7): suffix-match ``output_filename`` against the library URL index;
        falls back to ``find_book_id(title, author)`` on a miss. No metadata push, no
        scan/analyze, no progression write. Returns a not-``ok`` result when Komga is
        disabled/unreachable or the book is not found in Komga. ``attempted`` is ``True``
        for every outcome except when Komga is disabled or an open circuit breaker
        (``EXP-269``) answers unreachable from memory instead of probing.
        A book another row already owns is refused with its owner named (``EXP-187``).
        Never attempts a restore, so its result always reports ``restore_attempted=False``.
        """
        if not self._enabled:
            return SyncResult(False, "Komga sync is disabled", attempted=False)
        blocked = self._reachable_or_result(book)
        if blocked is not None:
            return blocked
        try:
            with self._guard():
                return self._enrich_reachable(book)
        except CircuitOpenError:
            return self._unreachable_result(book, "circuit open", attempted=False)
        except ProviderUnreachable as exc:
            return self._unreachable_result(book, str(exc))

    def _enrich_reachable(self, book: BookView) -> SyncResult:
        """Read-only lookup when provider is reachable (``EXP-192``).

        Args:
            book: The merged book view to look up.

        Returns:
            A :class:`SyncResult`.
        """
        self._positions_cache.clear()
        self._progression_cache.clear()
        self._written_progression.clear()
        self._received.clear()

        komga_book_id = self._find_by_path(book.output_filename)
        by_path = komga_book_id is not None
        if not komga_book_id:
            if not book.title:
                return SyncResult(False, "no title", attempted=True)
            komga_book_id = self._client.find_book_id(book.title, book.author)
        if not komga_book_id:
            return SyncResult(False, "book not found in Komga", attempted=True, not_found=True)
        refusal = self._refusal_for(komga_book_id, book, "path" if by_path else "title")
        if refusal is not None:
            return SyncResult(False, refusal.message, attempted=True, refused=True)
        komga_book = self._client.get_book(komga_book_id)
        if komga_book is None:
            return SyncResult(False, "could not load the Komga book", attempted=True)
        series_id = komga_book.get("seriesId")
        series = self._client.get_series(series_id) if series_id else None
        category, tags = _catalog_from_komga(komga_book, series)
        fields = self._read_back(book, komga_book)
        # T8: title-page catalog (T4) is authoritative; only fill when the book lacks it.
        if (category is not None or tags is not None) and (
            book.category is None and book.tags is None
        ):
            fields["category"] = category
            fields["tags"] = tags
        # Adopt rating from Komga only when the local rating is unset (read-only toward Komga).
        if book.rating is None:
            current_tags = (komga_book.get("metadata") or {}).get("tags") or []
            komga_tag = _rating_from_tags(current_tags)
            if komga_tag is not None and 1 <= komga_tag <= 5:
                fields["rating"] = komga_tag
        fields["external_item_id"] = komga_book_id
        fields["external_collection_id"] = series_id
        fields["external_provider"] = "komga"
        fields["external_library_id"] = self._library_id
        fields["external_synced_at"] = self._now()
        join = self._build_join(book, komga_book_id)
        capture, _ = self._semantic_position(komga_book_id, komga_book, book, join)
        return SyncResult(True, "enriched", fields=fields, capture=capture)

    def read_state_changes(self, marker: str | None) -> ReadStateChanges:
        """Report the books whose reading state changed since *marker* (``LIB-D14``).

        Reads the configured library's books newest reading change first and walks them until a
        book has no progress or a change older than *marker*. A book the previous check listed
        with progress and Komga now shows unread (a mark-unread deletes the progress,
        ``ListedProgress``) is reported too. The marker is ``"<iso>|<id>,<id>…"``: the newest
        change's instant (UTC ISO-8601) plus the ids of every book carrying exactly that
        instant. Komga's stamps have a one-second resolution, so a change made in the marker's
        own second, after the scan, would tie with it and be lost; a row at the marker's instant
        is therefore reported unless its id is listed. A marker without ``|`` (every marker
        before 1.15.1) reads as its instant with no ids and treats rows at that instant as seen,
        and the next marker gains the ids. The next marker never moves back: it is *marker*
        unless a change is newer, or the newest change shares the marker's second. Without a
        marker (or with an unreadable one) the call only records the baseline: the newest
        change, or ``_EPOCH_MARKER`` when nobody has read anything yet, so the
        library's first reading change is reported rather than taken as a new baseline.
        At most ``_LIVE_MAX_PAGES`` pages of ``_LIVE_PAGE_SIZE`` are read, and ``more``
        is never set: a newest-first listing cannot resume from a marker, and beyond those pages
        the full sync catches up. Read-only: no push, scan, analyze or progression write.

        Args:
            marker: The marker returned last time, or ``None``.

        Returns:
            The changed Komga book ids and the next marker.

        Raises:
            ProviderUnreachable: Komga did not answer, or its circuit breaker is open.
        """
        if not self._enabled or not self._library_id:
            logger.debug("Komga live read state: not configured; nothing reported")
            return ReadStateChanges(marker=marker)
        previous, seen = _split_marker(marker)
        newest, items, listed, newest_ids = self._scan_progress_changes(
            previous, self._library_id, seen
        )
        reset = self._marked_unread(self._library_id, listed)
        if previous is None:
            if marker is not None:
                logger.debug(
                    "Komga live read state: a marker of %d character(s) is unreadable; "
                    "new baseline",
                    len(marker),
                )
            baseline = _join_marker(newest, newest_ids) if newest is not None else _EPOCH_MARKER
            return ReadStateChanges(marker=baseline)
        next_marker: str | None
        if newest is not None and newest > previous:
            next_marker = _join_marker(newest, newest_ids)
        elif newest == previous and seen is not None:
            # Same second as before: keep every id already seen, add the ones this scan met.
            next_marker = _join_marker(newest, [*sorted(seen), *newest_ids])
        elif newest == previous:
            # A marker without ids (every marker before 1.15.1) gains the ids of its second.
            next_marker = _join_marker(newest, newest_ids)
        else:
            next_marker = marker
        logger.debug(
            "Komga live read state: %d book(s) changed since %s (%d id(s) at that instant)",
            len(items),
            previous.isoformat(),
            len(seen or ()),
        )
        return ReadStateChanges(
            items=tuple(items + [book_id for book_id in reset if book_id not in items]),
            marker=next_marker,
        )

    def refresh(self, book: BookView) -> SyncResult:
        """Read one linked book's reading state back by its stored Komga id (``LIB-D14``).

        The live read-state lane's read-back: no discovery, no metadata push, no scan or
        analyze, no progression write, no restore. The fields are :meth:`_read_back`'s
        (reading state plus ``external_progress_modified``), and the semantic read position
        is captured as ``enrich`` captures it.

        Args:
            book: A book linked to Komga (``external.item_id`` set).

        Returns:
            ``ok`` with the fields and read position; ``not_found`` when Komga no longer has
            the id; ``unreachable`` when Komga did not answer or its breaker is open;
            ``attempted`` ``False`` when Komga is disabled or the book has no stored id.
        """
        if not self._enabled:
            return SyncResult(False, "Komga sync is disabled", attempted=False)
        item_id = book.external.item_id
        if not item_id:
            return SyncResult(False, "no Komga id on record", attempted=False)
        blocked = self._reachable_or_result(book)
        if blocked is not None:
            return blocked
        try:
            with self._guard():
                return self._refresh_reachable(book, item_id)
        except CircuitOpenError:
            return self._unreachable_result(book, "circuit open", attempted=False)
        except ProviderUnreachable as exc:
            return self._unreachable_result(book, str(exc))

    def _refresh_reachable(self, book: BookView, item_id: str) -> SyncResult:
        """The read-only refresh once Komga answered its probe (see :meth:`refresh`)."""
        self._positions_cache.clear()
        self._progression_cache.clear()
        self._written_progression.clear()
        self._received.clear()
        komga_book = self._client.get_book(item_id)
        if komga_book is None:
            return SyncResult(False, "not found", not_found=True)
        fields = self._read_back(book, komga_book)
        join = self._build_join(book, item_id)
        capture, _ = self._semantic_position(item_id, komga_book, book, join)
        logger.debug(
            'Komga refresh of "%s" (item_id=%s): position %s, completed %s',
            book.title,
            item_id,
            fields["external_read_position"],
            fields["external_read_completed"],
        )
        return SyncResult(True, "refreshed", fields=fields, capture=capture)

    def write_position(
        self, book: BookView, target: ReadPosition, *, expected: str | None = None
    ) -> tuple[str, SyncResult | None]:
        """Put Komga's reading position at *target*, then read the book back (``RDG-D4``).

        The write-through of one of ebookerr's reading clients. It uses the stored Komga id
        only, like :meth:`refresh`: no discovery, metadata push, scan or analyze. Komga's
        chapter table must describe the file on disk; the target is then placed by
        :meth:`_restore_semantic` (``quiet``: a reader saves every few seconds) and the book
        is read back by :meth:`_refresh_reachable`. A failed probe or an open breaker raises
        without this service's batch outage warning: the core reports an outage once.

        Args:
            book: A book linked to Komga (``external.item_id`` set).
            target: Where the reader is, in the book's current chapter table.
            expected: The Komga stamp (``external_progress_modified``) ebookerr last read, or
                ``None`` to write over whatever Komga holds. The write is refused while the
                bookmark was stored after it by anyone but ebookerr.

        Returns:
            The status (one of ``READ_STATE_WRITE_STATUSES``) and, for ``written``, ``already``
            or ``newer``, the read-back — its ``capture`` is Komga's bookmark, and after a
            write its ``fields`` also carry ``external_locator``, the progression envelope just
            written; ``None`` otherwise. ``newer`` also when Komga's own conflict answer refused
            the stamp. ``rejected`` without a stored id or when Komga no longer has it;
            ``stale`` when Komga's chapter table does not describe the file on disk.

        Raises:
            ProviderUnreachable: Komga is not configured, did not answer its probe, or its
                breaker is open.
        """
        if not self._enabled:
            raise ProviderUnreachable("Komga is not configured")
        item_id = book.external.item_id
        if not item_id:
            status: str = "rejected"
            result: SyncResult | None = None
        else:
            if self._circuit is not None and self._circuit.is_open(self._circuit_key):
                raise ProviderUnreachable("circuit open")
            try:
                with self._guard():
                    if not self._connection_ok():
                        raise ProviderUnreachable("connection probe failed")
                    status, result = self._write_reachable(book, item_id, target, expected)
            except CircuitOpenError as exc:
                raise ProviderUnreachable("circuit open") from exc
        logger.debug('Komga write-through for "%s": %s', book.title, status)
        return status, result

    def _write_reachable(
        self, book: BookView, item_id: str, target: ReadPosition, expected: str | None
    ) -> tuple[str, SyncResult | None]:
        """The write-through once Komga answered its probe (see :meth:`write_position`)."""
        self._positions_cache.clear()
        self._progression_cache.clear()
        self._written_progression.clear()
        self._received.clear()
        komga_book = self._client.get_book(item_id)
        if komga_book is None:
            return "rejected", None
        self._remember_received(item_id, komga_book)
        join = self._build_join(book, item_id)
        if not join.consistent:
            return "stale", None
        provider_finished = bool((komga_book.get("readProgress") or {}).get("completed"))
        # One read of the bookmark serves the "moved since" check, the compare-first check and
        # place_bookmark's clock floor.
        self._progression_cache[item_id] = self._client.get_progression(item_id)
        restored: dict[str, Any] = {}
        if moved_since(self.read_bookmark(item_id), expected):
            logger.debug(
                'Komga write-through for "%s" refused: the bookmark moved after the expected '
                "stamp %s",
                book.title,
                expected,
            )
            status = "newer"
        else:
            restored, outcome = self._restore_semantic(
                item_id, book, target, join, provider_finished=provider_finished, quiet=True
            )
            status = _WRITE_STATUSES[outcome.action]
        if status not in ("written", "already", "newer"):
            return status, None
        read_back = self._refresh_reachable(book, item_id)
        if not read_back.ok:
            return status, None
        return status, replace(read_back, fields={**read_back.fields, **restored})

    def _scan_progress_changes(
        self, previous: datetime | None, library_id: str, seen: frozenset[str] | None = None
    ) -> tuple[datetime | None, list[str], list[str], list[str]]:
        """Scan and collect books with reading changes after *previous* (``LIB-D14``).

        Returns the newest change's timestamp, the list of book ids changed since *previous*,
        the ids the first page listed with progress (``listed``, EXP-344) and the ids of every
        row carrying the newest timestamp.

        Args:
            previous: The marker's timestamp, or ``None`` for a baseline scan.
            library_id: The Komga library id.
            seen: The marker's ids at *previous*; ``None`` for a marker without ids.

        Returns:
            A tuple of (newest timestamp, changed book ids, listed book ids with progress,
            ids at the newest timestamp).

        Raises:
            ProviderUnreachable: Komga did not answer, or its circuit breaker is open.
        """
        newest: datetime | None = None
        items: list[str] = []
        listed: list[str] = []
        newest_ids: list[str] = []
        try:
            with self._guard():
                for page in range(_LIVE_MAX_PAGES):
                    rows = self._client.read_progress_changes(
                        library_id, page=page, size=_LIVE_PAGE_SIZE
                    )
                    if not rows:
                        break
                    if page == 0:
                        # The first page is what the next check remembers as "listed with progress".
                        listed = [
                            str(row["id"]) for row in rows if _progress_stamp(row) is not None
                        ]
                    done, first_ts = self._process_progress_rows(
                        rows, previous, items, seen, newest, newest_ids
                    )
                    if newest is None and first_ts is not None:
                        newest = first_ts
                    if done or len(rows) < _LIVE_PAGE_SIZE:
                        break
                else:
                    logger.debug(
                        "Komga reported more than %d reading changes; the rest are left to the "
                        "full sync",
                        _LIVE_MAX_PAGES * _LIVE_PAGE_SIZE,
                    )
        except CircuitOpenError as exc:
            raise ProviderUnreachable("circuit open") from exc
        return newest, items, listed, newest_ids

    def _marked_unread(self, library_id: str, listed: list[str]) -> list[str]:
        """The books the last check listed with progress that Komga now shows unread (EXP-344).

        A remembered book missing from *listed* is looked up; it is returned when Komga shows it
        with no progress (a book only pushed down the listing by newer reading still has progress
        and is not returned). *listed* is remembered for the next check once every lookup
        answered, so an unreachable Komga loses no remembered book.

        Args:
            library_id: The Komga library id.
            listed: The ids the first listing page showed with progress.

        Returns:
            The ids Komga now shows unread, in the order they were remembered.

        Raises:
            ProviderUnreachable: Komga did not answer, or its circuit breaker is open.
        """
        if self._listed_progress is None:
            return []
        still = set(listed)
        reset: list[str] = []
        try:
            with self._guard():
                for book_id in self._listed_progress.recall(library_id):
                    if book_id in still:
                        continue
                    found = self._client.get_book(book_id)
                    if found is not None and _progress_stamp(found) is None:
                        reset.append(book_id)
        except CircuitOpenError as exc:
            raise ProviderUnreachable("circuit open") from exc
        self._listed_progress.remember(library_id, listed)
        if reset:
            logger.info(
                "Komga live read state: %d book(s) marked unread since the last check", len(reset)
            )
        return reset

    def _process_progress_rows(
        self,
        rows: list[dict[str, Any]],
        previous: datetime | None,
        items: list[str],
        seen: frozenset[str] | None = None,
        newest: datetime | None = None,
        newest_ids: list[str] | None = None,
    ) -> tuple[bool, datetime | None]:
        """Process one page of progress rows and collect newer ids.

        Stamps have a one-second resolution, so a row at the marker's own instant is new unless
        its id is in *seen* (the ids the marker lists); with ``seen`` ``None`` (a marker without
        ids) such a row counts as seen. A baseline scan (*previous* ``None``) only gathers the
        ids at the newest instant. The scan stops at the first older row.

        Args:
            rows: The Komga progress rows to scan.
            previous: The marker's timestamp, or ``None`` for baseline.
            items: The list to append newer book ids to.
            seen: The marker's ids at *previous*, or ``None`` when it lists none.
            newest: The newest timestamp of the earlier pages, or ``None`` on the first.
            newest_ids: The list collecting the ids at the newest timestamp.

        Returns:
            (True to stop scanning, first row's timestamp or None).
        """
        first_ts: datetime | None = None
        for row in rows:
            stamp = _progress_stamp(row)
            if stamp is None:
                return True, first_ts
            if first_ts is None:
                first_ts = stamp
            top = newest if newest is not None else first_ts
            if stamp == top and newest_ids is not None:
                newest_ids.append(str(row["id"]))
            if previous is None:
                if stamp != top:
                    return True, first_ts
                continue
            if stamp < previous:
                return True, first_ts
            if stamp == previous and (seen is None or str(row["id"]) in seen):
                continue
            items.append(str(row["id"]))
        return False, first_ts

    def _find_by_path(self, output_filename: str | None) -> str | None:
        """Locate a Komga book by URL suffix-match against ``output_filename``.

        Both sides are compared in Unicode Normalization Form C, so a decomposed Komga
        url (macOS/SMB) matches a composed ``output_filename`` (``TXE-D3``). Returns
        ``None`` when nothing matches or more than one book does.
        """
        if not output_filename:
            return None
        index = self._ensure_url_index()
        suffix = "/" + nfc(output_filename)
        matches = [bid for url, bid in index.items() if nfc(url).endswith(suffix)]
        if len(matches) > 1:
            logger.warning(
                "Komga path %r matches %d books (%s) — refusing to guess; "
                "resolve the duplicate in Komga",
                output_filename,
                len(matches),
                ", ".join(sorted(matches)),
            )
            return None
        return matches[0] if matches else None

    def _revalidated_link(self, book: BookView) -> str | LinkRefusal | None:
        """The Komga id this book's own file is at, when it differs from the stored one.

        Answers ``None`` — keep the stored link — for every uncertain case: the book has no
        ``output_filename``, the library URL index is empty (no library id configured, or the
        listing failed), the index does not list that path, or the index agrees with the
        stored id. Only a positive, different answer re-links, and only when no other library
        row owns it (``EXP-149``).

        Args:
            book: The linked book being synced.

        Returns:
            The differing Komga book id; a :class:`LinkRefusal` when that id belongs to
            another library row, in which case the caller keeps the stale link; or ``None``
            to keep the stored link.
        """
        if not book.output_filename:
            return None
        index = self._ensure_url_index()
        if not index:
            return None
        found = self._find_by_path(book.output_filename)
        if found is None:
            logger.debug(
                'Komga path re-validation kept the stored link for "%s": %r is not in the '
                "Komga library index (%d book(s))",
                book.title,
                book.output_filename,
                len(index),
            )
            return None
        if found == book.external.item_id:
            return None
        if self._link_owner is not None:
            owner = self._link_owner(found, provider="komga")
            if owner is not None and owner != book.book_id:
                logger.warning(
                    'Komga link for "%s" (book_id=%s) should move to book %s (%r), but '
                    "book_id=%s already owns it — keeping the stale link %s",
                    book.title,
                    book.book_id,
                    found,
                    book.output_filename,
                    owner,
                    book.external.item_id,
                )
                return LinkRefusal(
                    provider="Komga", noun="book", item_id=found, owner_book_id=owner
                )
        logger.warning(
            'Komga link for "%s" (book_id=%s) pointed at book %s, but %r is Komga book %s '
            "— re-linking",
            book.title,
            book.book_id,
            book.external.item_id,
            book.output_filename,
            found,
        )
        return found

    def _ensure_url_index(self) -> dict[str, str]:
        """Lazily build and cache the url -> book_id index from the Komga library (T7).

        Logs the resulting size once per build.
        """
        if self._url_index is None:
            pairs = self._client.list_library_books()
            self._url_index = {url: bid for bid, url in pairs}
            logger.debug("Built the Komga library URL index: %d book(s)", len(self._url_index))
        return self._url_index

    def _refusal_for(self, komga_book_id: str, book: BookView, how: str) -> LinkRefusal | None:
        """Return the refusal when another row owns ``komga_book_id`` (``EXP-149``, ``EXP-187``).

        Args:
            komga_book_id: The id discovery just resolved.
            book: The book trying to claim it.
            how: How it was resolved (``"title"`` or ``"path"``), for the log line.

        Returns:
            ``None`` when the id is unclaimed or already this book's; a :class:`LinkRefusal`
            when a different book owns it, having logged one WARNING naming both.
        """
        if self._link_owner is None:
            return None
        owner = self._link_owner(komga_book_id, provider="komga")
        if owner is None or owner == book.book_id:
            return None
        logger.warning(
            'Refused to link "%s" (book_id=%s) to Komga book %s found by %s: '
            "book_id=%s already owns it — leaving this book unlinked",
            book.title,
            book.book_id,
            komga_book_id,
            how,
            owner,
        )
        return LinkRefusal(
            provider="Komga", noun="book", item_id=komga_book_id, owner_book_id=owner
        )

    def _ensure_present(  # noqa: C901
        self, book: BookView, *, allow_scan: bool = True, analyze: bool = False
    ) -> str | LinkRefusal | None:
        """Resolve the book's Komga id, discovering and scanning if necessary.

        Already linked -> return the known id, optionally triggering ``analyze``, unless
        ``book_exists`` returns ``False`` (HTTP 404), in which case fall through to
        rediscovery. An indeterminate ``None`` (server down / 5xx) deliberately keeps
        the current link. Otherwise, discovery is **path-first**: (1)
        ``_find_by_path(output_filename)`` — the file path is correct the moment a scan
        finishes; (2) ``find_book_id(title, author)`` — the fallback for a book whose
        file Komga has not indexed under the expected path, which needs Komga's
        asynchronously-populated author metadata. If still not found and ``allow_scan``
        is ``True`` and the book has an ``output_filename`` (a book with no file can never
        appear after a scan, so it gets neither scan nor poll), trigger a **library scan** and
        poll up to ``scan_retry_max`` times (``scan_retry_delay`` apart), invalidating the cached
        URL index each attempt and retrying path-then-title.

        Analyze is off by default because Komga's ``analyze`` re-imports the EPUB's
        ``dc:description`` metadata into the book's ``summary``, which would cause
        every sync to detect a summary change and push it back, overwriting the local
        value repeatedly.

        Args:
            book: The merged book view to locate in Komga.
            allow_scan: When ``False``, return ``None`` immediately on a miss instead
                of scanning (the batch-sync path).
            analyze: When ``True``, trigger Komga's analyze for an already-linked book.
                Defaults to ``False`` to avoid the metadata reimport cycle described above.

        Returns:
            The Komga book id, or ``None`` when the book is not found — the path index
            does not list its ``output_filename``, and it has no title to fall back on
            or the title lookup missed, and scanning is disallowed or exhausts its retries.
            A :class:`LinkRefusal` the moment a discovered id turns out to be owned by
            another row — returned **before** any library scan or poll, so the refusal
            is logged exactly once per sync (``EXP-187``).
            Title+author is kept as the second key for the cases path cannot serve: no Komga
            library id configured (the URL index is then permanently empty), and the window
            between an EPUB rename and Komga's next scan.
        """
        if book.external.item_id:
            if self._client.book_exists(book.external.item_id) is False:
                # Komga re-issues ids when it re-indexes a file; fall through to rediscovery.
                # A None answer (server down / 5xx) deliberately keeps the current link.
                logger.warning(
                    'Komga book id %s for "%s" no longer exists — re-resolving the link',
                    book.external.item_id,
                    book.title,
                )
            else:
                if analyze:
                    logger.debug(
                        'Komga book already linked for "%s"; triggering analyze', book.title
                    )
                    self._client.trigger_analyze(book.external.item_id)
                else:
                    logger.debug('Komga book already linked for "%s"', book.title)
                return book.external.item_id
        found = self._find_by_path(book.output_filename)
        if found:
            refusal = self._refusal_for(found, book, "path")
            if refusal is not None:
                return refusal
            logger.debug('Found "%s" in Komga by path', book.title)
            return found
        # Komga's file paths are correct the moment a scan finishes; its author metadata is
        # populated asynchronously, so title+author is the weaker, second key.
        if not book.title:
            return None
        logger.debug(
            'Komga path lookup missed for "%s" (%r); falling back to title+author',
            book.title,
            book.output_filename,
        )
        found = self._client.find_book_id(book.title, book.author)
        if found:
            refusal = self._refusal_for(found, book, "title")
            if refusal is not None:
                return refusal
            logger.debug('Found "%s" in Komga by title', book.title)
            return found
        if not allow_scan:
            return None
        if not book.output_filename:
            logger.debug('Komga scan skipped for "%s": the book has no file', book.title)
            return None
        logger.info('Triggering Komga library scan to locate "%s"', book.title)
        self._client.trigger_library_scan()
        for _poll in range(self._scan_retry_max):
            self._sleep(self._scan_retry_delay)
            self._url_index = None  # force index rebuild; path is reliable before author metadata
            found = self._find_by_path(book.output_filename)
            if found:
                refusal = self._refusal_for(found, book, "path")
                if refusal is not None:
                    return refusal
                return found
            found = self._client.find_book_id(book.title, book.author)
            if found:
                refusal = self._refusal_for(found, book, "title")
                if refusal is not None:
                    return refusal
                return found
        logger.warning(
            '"%s" did not appear in Komga after %d scan poll(s)', book.title, self._scan_retry_max
        )
        return None

    def delete_remote_book(self, external_item_id: str) -> None:
        """Remove a book from Komga: delete its file, then scan and empty the trash.

        Called from ``KomgaSyncPlugin.enrich`` on a ``BookDeleted`` event, once per
        deleted book in that event's batch, after the local delete has already
        happened. Best-effort and **never raises** — a Komga-side failure must not
        surface as an app error:

        1. ``get_book`` — if Komga already has no record, log and return (nothing to
           delete).
        2. Read ``library_id`` off **that book's own** ``libraryId`` (not the globally
           configured library setting — the book may live in a different library) and
           ``delete_book_file`` to remove it from the shared volume.
        3. No resolvable ``library_id`` -> log a warning and stop (scan/empty-trash
           both need one).
        4. ``scan_library``, then poll ``get_book`` (up to ``scan_retry_max`` times,
           ``scan_retry_delay`` apart) until it returns ``None``; still present after
           every retry logs a warning but the flow proceeds anyway — a stuck scan
           shouldn't block trash cleanup.
        5. ``empty_trash_for`` — purges the now-orphaned entry so it disappears from
           Komga entirely instead of lingering as a "missing file" placeholder.

        Each step logs ``ok``/``FAILED`` at INFO/WARNING, so a partial failure is
        visible on the Logs page without blocking the rest of the chain. The whole
        sequence runs inside the shared circuit breaker (``EXP-269``): once it is
        open, a later book in the same delete batch is skipped without a probe
        instead of paying its own timeout.

        Args:
            external_item_id: The Komga book id to delete.
        """
        try:
            with self._guard():
                book = self._client.get_book(external_item_id)
                if book is None:
                    logger.info(
                        "Komga book %s already absent — nothing to delete", external_item_id
                    )
                    return
                library_id = str(book.get("libraryId") or "")
                deleted = self._client.delete_book_file(external_item_id)
                logger.info(
                    "Komga delete requested for book %s (library=%s): %s",
                    external_item_id,
                    library_id or "unknown",
                    "ok" if deleted else "FAILED",
                )
                if not library_id:
                    logger.warning(
                        "Komga book %s has no libraryId — cannot scan/empty trash",
                        external_item_id,
                    )
                    return
                self._client.scan_library(library_id)
                for _ in range(self._scan_retry_max):
                    if self._client.get_book(external_item_id) is None:
                        break
                    time.sleep(self._scan_retry_delay)
                else:
                    logger.warning(
                        "Komga book %s still present after %d poll(s) — emptying trash anyway",
                        external_item_id,
                        self._scan_retry_max,
                    )
                emptied = self._client.empty_trash_for(library_id)
                logger.info(
                    "Komga trash emptied for library %s: %s",
                    library_id,
                    "ok" if emptied else "FAILED",
                )
        except CircuitOpenError:
            logger.debug(
                "Komga circuit is open — delete skipped for book %s without a probe",
                external_item_id,
            )
        except ProviderUnreachable as exc:
            logger.warning(
                "Komga is not reachable (%s) — could not delete book %s", exc, external_item_id
            )

    def _push_book_metadata(
        self,
        komga_book_id: str,
        book: BookView,
        komga_book: dict[str, Any],
        desired_tags: list[str],
        ebookerr_url: str | None = None,
    ) -> bool:
        """Build and push the book's changed-fields-only metadata PATCH.

        See :func:`_book_patch` for the field rules. No-op (DEBUG log only) when
        nothing differs.

        Args:
            komga_book_id: The Komga book id to PATCH.
            book: The merged book view to compare/push.
            komga_book: The book's current Komga record (``GET`` response body).
            desired_tags: The canonical tag list from :func:`_compose_tags`.
            ebookerr_url: The "ebookerr" deep link to upsert, or ``None`` to omit it.

        Returns:
            ``True`` when a PATCH was sent, ``False`` when nothing differed.
        """
        patch = _book_patch(book, komga_book.get("metadata") or {}, desired_tags, ebookerr_url)
        if patch:
            logger.debug(
                'Pushing Komga book metadata for "%s": %s',
                book.title,
                ", ".join(sorted(patch)),
            )
            self._client.patch_book_metadata(komga_book_id, patch)
            return True
        else:
            logger.debug('Komga book metadata unchanged for "%s"', book.title)
            return False

    def _push_series_metadata(self, series_id: str, book: BookView) -> None:
        """Build and push the series' changed-fields-only metadata PATCH.

        See :func:`_series_patch` for the field rules. Convergence guard: pushes at
        most once per ``series_id`` per ``KomgaService`` instance
        (``_pushed_series`` — first sibling book in a batched run wins; the set spans
        one batched call and resets when the service is rebuilt). No-op when the
        series can't be loaded or nothing differs.

        Args:
            series_id: The Komga series id to PATCH.
            book: The merged book view whose series-level fields to push.
        """
        if series_id in self._pushed_series:
            logger.debug('Komga series metadata already handled this run for "%s"', book.title)
            return
        self._pushed_series.add(series_id)
        series = self._client.get_series(series_id)
        if series is None:
            return
        patch = _series_patch(book, series.get("metadata") or {})
        if patch:
            logger.debug(
                'Pushing Komga series metadata for "%s": %s',
                book.title,
                ", ".join(sorted(patch)),
            )
            self._client.patch_series_metadata(series_id, patch)
        else:
            logger.debug('Komga series metadata unchanged for "%s"', book.title)

    def _read_back(self, book: BookView, komga_book: dict[str, Any]) -> dict[str, Any]:
        """Read Komga-mastered reading state back: page count, position, completion.

        ``external_progress_at`` is stamped when the read position or completion changed,
        or when the page total changed and Komga reported the previous total
        (``external_provider == "komga"``). A changed page total from another provider or on
        first link is re-baselined silently (``EXP-195``). It tracks *changes* to the
        Komga-mastered reading state (rating adoption also bumps it, see :meth:`sync`).
        It is DB-internal only; never shown in the UI.

        Args:
            book: The merged book view, for its current read-progress values.
            komga_book: The book's current Komga record (``GET`` response body).

        Returns:
            ``external_read_total``/``_position``/``_completed``/``_percent``, plus
            ``external_progress_at`` when something changed, ``read_completed_at``
            when Komga reports a completion with a valid date, plus ``external_progress_modified``
            (Komga's ``readProgress.lastModified``, UTC ISO-8601) whenever Komga reports
            reading progress.
        """
        media = komga_book.get("media") or {}
        progress = komga_book.get("readProgress") or {}
        page_count = int(media.get("pagesCount") or 0)
        read_position = int(progress.get("page") or 0)
        completed = 1 if progress.get("completed") else 0
        read_percent = read_position / page_count if page_count > 0 else 0.0
        fields: dict[str, Any] = {
            "external_read_total": page_count,
            "external_read_position": read_position,
            "external_read_completed": completed,
            "external_read_percent": read_percent,
        }
        # Komga's own stamp of this reading state, so the core applies read state newest-first
        # from every lane (LIB-D16).
        stamp = parse_datetime(progress.get("lastModified"))
        if stamp is not None:
            fields["external_progress_modified"] = stamp.isoformat()
        # Komga knows when the book was actually finished; ebookerr would otherwise record
        # "when it noticed" (plugin_runtime falls back to now()). Written on every sync, so a
        # library whose dates were approximated by migration 42 repairs itself on the next one.
        if completed:
            read_date = parse_datetime(progress.get("readDate"))
            if read_date is not None:
                fields["read_completed_at"] = read_date
            else:
                logger.debug(
                    'Komga reported "%s" completed with no usable readDate (%r)',
                    book.title,
                    progress.get("readDate"),
                )
        same_provider = book.external.provider == "komga"
        if (
            read_position != book.progress.position
            or completed != book.progress.completed
            or (same_provider and page_count != book.progress.total)
        ):
            fields["external_progress_at"] = self._now()
        return fields

    def _positions_for(self, item_id: str) -> list[dict[str, Any]]:
        """This call's Komga positions table, fetched at most once per sync or enrich."""
        cached = self._positions_cache.get(item_id)
        if cached is None:
            cached = self._client.get_positions(item_id)
            self._positions_cache[item_id] = cached
        return cached

    def list_anchors(self, item_id: str) -> list[ProviderAnchor]:
        """List resolvable chapter anchors for a book (``SPI 2.19`` ``ReadPositionAnchoring``).

        Implements the anchoring contract. Each anchor's ``ref`` is the position table's
        full href (e.g., ``"OEBPS/chapter_01_cookie.xhtml"``).

        Args:
            item_id: The Komga book id.

        Returns:
            List of ``ProviderAnchor`` ordered by position, one per distinct href.
        """
        hrefs, titles = _chapter_table(self._positions_for(item_id))
        return [
            ProviderAnchor(ref=href, title=title, ordinal=ordinal)
            for ordinal, (href, title) in enumerate(zip(hrefs, titles, strict=True))
        ]

    def read_bookmark(self, item_id: str) -> ProviderBookmark | None:
        """Read the provider's stored bookmark (``SPI 2.19`` ``ReadPositionAnchoring``).

        Implements the anchoring contract. Returns the parsed bookmark, or ``None``
        when Komga's progression carries no locator href at all. A bookmark whose
        ``ref`` the current anchor list no longer contains is a *dead* bookmark and
        is returned normally. ``covers`` is the progress range a write would put on
        the same position (``RPH-SRC-5``); ``moved_at`` is Komga's own stamp of storing it
        (``readProgress.lastModified`` of the book, the stamp reported as
        ``external_progress_modified``); ``device_id`` / ``device_name`` come from the
        progression's ``device`` and ``by_ebookerr`` says it is ebookerr's own write.

        Args:
            item_id: The Komga book id.

        Returns:
            The parsed ``ProviderBookmark``, or ``None`` when no href is available.
        """
        progression = self._progression_cache.get(item_id)
        if progression is None:
            progression = self._client.get_progression(item_id)
        device = progression.get("device")
        device = device if isinstance(device, Mapping) else {}
        device_id = device.get("id")
        device_name = device.get("name")
        locator = progression.get("locator") or {}
        href = locator.get("href")
        if not isinstance(href, str) or not href:
            return None
        locations = locator.get("locations") or {}
        title = locator.get("title")
        progress = float(locations.get("progression") or 0.0)
        moved_at = self._received.get(item_id)
        return ProviderBookmark(
            ref=href,
            title=title if isinstance(title, str) and title else None,
            progression=progress,
            raw=progression,
            covers=_position_covers(
                [loc for loc in self._positions_for(item_id) if loc.get("href") == href],
                progress,
            ),
            moved_at=moved_at,
            device_id=device_id if isinstance(device_id, str) and device_id else None,
            device_name=device_name if isinstance(device_name, str) and device_name else None,
            by_ebookerr=device_id == _EBOOKERR_DEVICE_ID,
        )

    def _remember_received(self, item_id: str, komga_book: Mapping[str, Any]) -> None:
        """Remember Komga's own stamp of storing *item_id*'s bookmark, for :meth:`read_bookmark`.

        The book's ``readProgress.lastModified`` — the stamp the plugin reports as
        ``external_progress_modified`` — taken from a record already fetched this call, so a
        bookmark read costs no request of its own.

        Args:
            item_id: The Komga book id.
            komga_book: The Komga book record freshly read this call.
        """
        stamp = _progress_stamp(komga_book)
        self._received[item_id] = stamp.astimezone(UTC).isoformat() if stamp is not None else None

    def place_bookmark(
        self, item_id: str, anchor: ProviderAnchor, bookmark: ProviderBookmark
    ) -> bool:
        """Write a bookmark to a chapter anchor (``SPI 2.19`` ``ReadPositionAnchoring``).

        Implements the anchoring contract. Returns ``False`` when the anchor's ``ref``
        is not in the positions table or when Komga rejects the write.

        Args:
            item_id: The Komga book id.
            anchor: The target anchor (from ``list_anchors``).
            bookmark: The bookmark to place.

        Returns:
            ``True`` when Komga accepted the write, ``False`` otherwise.
        """
        chapter = [loc for loc in self._positions_for(item_id) if loc.get("href") == anchor.ref]
        if not chapter:
            return False
        chapter.sort(key=lambda loc: (loc.get("locations") or {}).get("position") or 0)
        want = bookmark.progression

        def distance_to_progression(loc: dict[str, Any]) -> float:
            """Absolute distance from a locator's progression to the requested value."""
            progression = float((loc.get("locations") or {}).get("progression") or 0.0)
            return abs(progression - want)

        chosen = min(chapter, key=distance_to_progression)
        # EXP-009: Komga's positions carry no titles, so a locator written without one makes the
        # *next* capture title-less. Write the title we are placing, so it round-trips.
        if bookmark.title:
            locator = {**chosen, "title": bookmark.title}
        else:
            locator = {k: v for k, v in chosen.items() if k != "title"}
        payload = {
            "modified": self._write_stamp(item_id),
            "device": {"id": _EBOOKERR_DEVICE_ID, "name": "ebookerr"},
            "locator": locator,
        }
        logger.debug("Chosen Komga locator for restore: %s", locator)
        if not self._client.put_progression(item_id, payload):
            return False
        self._written_progression[item_id] = payload
        return True

    def _write_stamp(self, item_id: str) -> str:
        """The ``modified`` a progression written now carries, as UTC ISO-8601.

        Komga answers 409 to a stamp that is not newer than the one it holds, so a device clock
        ahead of ebookerr's must not lock ebookerr out: the stamp is now, or one millisecond
        past the stored progression's ``modified`` when that is not behind it.

        Args:
            item_id: The Komga book id; its progression as read this call sets the floor.

        Returns:
            The stamp for the payload.
        """
        stamp = self._now()
        stored = parse_datetime((self._progression_cache.get(item_id) or {}).get("modified"))
        if stored is not None:
            stamp = max(stamp, stored + timedelta(milliseconds=1))
        return stamp.astimezone(UTC).isoformat()

    def _epub_path_for(self, book: BookView | None) -> Path | None:
        """The book's EPUB in the library, or ``None`` when either half is unknown.

        Used by :meth:`_document_hrefs` to build the anchor join's non-chapter-document list
        (``CHC-D12``); a ``None`` here is why that join falls back to fail-closed.

        Args:
            book: The merged book view, or ``None``.

        Returns:
            The path, or ``None`` when there is no library folder or no output filename.
        """
        if book is None or not self._library_folder or not book.output_filename:
            return None
        return self._library_folder / book.output_filename

    def _semantic_position(
        self,
        komga_book_id: str,
        komga_book: dict[str, Any],
        book: BookView | None,
        join: AnchorJoin,
    ) -> tuple[Capture | None, dict[str, Any]]:
        """Capture Komga's bookmark as one read-position event (``RPH-ARCH-3``).

        Returns the :class:`~ebookerr_sdk.spi.Capture` — the place, the range Komga stores for
        it, the device Komga names and whether the move was ebookerr's own write — and the raw
        progression dict. Nothing is compared with the stored position: the core decides.
        Refreshes ``_progression_cache`` with this fetch: on
        a first link, the pre-discovery snapshot cached at the top of ``_sync_reachable`` is
        an unconditional ``{}`` (there is no id to query yet), and leaving it in place would
        make :meth:`read_bookmark`'s cache lookup see a permanently-empty bookmark instead of
        Komga's real one.

        The capture is dated with the move's own time (``_position_time``).

        Passes ``komga_book``'s own ``readProgress.completed`` as ``capture_bookmark``'s
        ``provider_finished`` (``RPH-SRC-4``): the caller passes the just-refreshed record,
        never the pre-sync ``book`` view, so a book Komga reports complete on this very sync
        is captured as finished immediately, and a finished book that later grows a chapter
        keeps the real bookmark instead of jumping to the new last chapter.

        Args:
            komga_book_id: The Komga book id.
            komga_book: The current Komga book metadata dict, freshly read this sync.
            book: The merged book view, or ``None``.
            join: The anchor join, already computed from the provider's anchors and the
                book's chapter table (``CHC-D12``); ``capture_bookmark`` fails closed on its
                own when this join is inconsistent.

        Returns:
            A tuple of (``Capture`` or ``None``, raw progression dict).
        """
        progression = self._client.get_progression(komga_book_id)
        self._progression_cache[komga_book_id] = progression
        self._remember_received(komga_book_id, komga_book)
        provider_finished = bool((komga_book.get("readProgress") or {}).get("completed"))
        result = (
            capture_bookmark(
                self,
                komga_book_id,
                join=join,
                captured_at=_position_time(progression, komga_book, self._now()),
                provider_name="Komga",
                book_title=book.title,
                provider_finished=provider_finished,
                warnings=self._capture_warnings,
            )
            if book is not None
            else None
        )
        if result is not None:
            device = progression.get("device") or {}
            logger.debug(
                'Komga progression for "%s": href=%s, progression=%.3f, device=%s/%s, modified=%s',
                komga_book.get("title"),
                (progression.get("locator") or {}).get("href"),
                result.position.chapter_progress,
                device.get("id"),
                device.get("name"),
                progression.get("modified"),
            )
        return result, progression

    def _snapshot_with_db_fallback(
        self,
        book: BookView,
        komga_book_id: str,
        snapshot: dict[str, Any],
        *,
        relinked: bool = False,
    ) -> dict[str, Any]:
        """DB-fallback restore for the sync-start snapshot.

        Reuses the persisted locator (``book.progress.locator``) when the live
        snapshot is empty and the book is still linked to the same Komga book.
        A locator older than the newest read-position record is not replayed
        **unless that record stands at the locator's own chapter** (it was captured
        from this locator), so a restore is never undone by the capture it produced (EXP-123).

        ``relinked`` marks a sync where `_ensure_present` re-resolved a
        vanished Komga id for the same file, in which case the id mismatch is
        expected and the persisted locator still applies. Only a re-link that resolved
        the *same file* under a new id sets it; a re-link that corrected a wrong stored
        id does not, because the persisted locator then describes a different book.
        """
        if _has_progress(snapshot) or not book.progress.locator:
            return snapshot
        # A re-link points at the same physical book under a new Komga id, so the persisted
        # locator is still the reader's position; any other id mismatch is a different book.
        if book.external.item_id != komga_book_id and not relinked:
            return snapshot
        try:
            parsed: dict[str, Any] = json.loads(book.progress.locator)
        except (json.JSONDecodeError, TypeError):
            logger.warning('Corrupt persisted locator for "%s"; skipping restore', book.title)
            return snapshot
        # Guard (EXP-123): never replay a locator that predates a *different* position the app has
        # since recorded. A record captured from this very locator is not newer progress — the
        # capture that read a restore back carries that restore's own `modified` — so a
        # same-chapter record never vetoes the replay. Timestamps are compared as aware datetimes:
        # Komga stamps `modified` in its own offset, the app stamps `captured_at` in UTC.
        newest = book.read_position
        stamp = parse_datetime(parsed.get("modified"))
        newest_at = parse_datetime(newest.captured_at) if newest is not None else None
        locator_href = _href_basename((parsed.get("locator") or {}).get("href"))
        newest_href = _href_basename(newest.chapter_href) if newest is not None else None
        if (
            newest is not None
            and stamp is not None
            and newest_at is not None
            and stamp < newest_at
            and locator_href != newest_href
        ):
            logger.warning(
                'Persisted locator for "%s" is older than the newest read-position record and at a '
                "different chapter (locator modified=%s href=%s, newest captured_at=%s href=%s); "
                "not replaying it",
                book.title,
                parsed.get("modified"),
                locator_href,
                newest.captured_at,
                newest_href,
            )
            return snapshot
        if newest is not None and stamp is not None and newest_at is not None and stamp < newest_at:
            logger.debug(
                'Persisted locator for "%s" predates the newest record but stands at its chapter '
                "(href=%s); replaying it",
                book.title,
                locator_href,
            )
        return parsed

    def _repair_page_reset(
        self, komga_book_id: str, komga_book: dict[str, Any], book: BookView
    ) -> dict[str, Any]:
        """Re-write a surviving locator whose page Komga reset to 1 (``RPH-ANC-6``).

        Komga keeps the R2 locator across a re-analysis but resets ``readProgress.page`` to 1;
        re-PUTting the same locator with a fresh ``modified`` makes it recompute the page. Never
        moves the reader (same locator); returns the refreshed book record, or *komga_book* when
        nothing was written.

        Args:
            komga_book_id: The Komga book id to repair.
            komga_book: The book's current Komga record (``GET`` response body).
            book: The merged book view (for logging title).

        Returns:
            The refreshed book record after a successful repair, or *komga_book* unchanged.
        """
        media = komga_book.get("media") or {}
        read_progress = komga_book.get("readProgress") or {}

        pages = int(media.get("pagesCount") or 0)
        if pages <= 1:
            return komga_book

        page = int(read_progress.get("page") or 0)
        if page > 1:
            return komga_book

        if read_progress.get("completed"):
            return komga_book

        # Reuse cached progression from the re-anchor branch if available
        current = self._progression_cache.get(komga_book_id)
        if current is None:
            current = self._client.get_progression(komga_book_id)
        if not _has_progress(current):
            return komga_book

        locations = _locations(current) or {}
        total_progression = float(locations.get("totalProgression") or 0.0)
        if total_progression * pages <= 1.5:
            return komga_book

        # All conditions met: re-write the locator with a fresh modified timestamp
        payload = {**current, "modified": self._now().isoformat()}
        try:
            rewritten = self._client.put_progression(komga_book_id, payload)
        except ServerHasNewerPositionError:
            logger.debug(
                'Komga already holds a newer progression for "%s" (item_id=%s); '
                "leaving its page as reported",
                book.title,
                komga_book_id,
            )
            return komga_book
        if not rewritten:
            logger.debug(
                'Komga refused the progression re-write for "%s" (item_id=%s); '
                "leaving its page as reported",
                book.title,
                komga_book_id,
            )
            return komga_book

        self._progression_cache[komga_book_id] = payload
        after = self._client.get_book(komga_book_id) or komga_book
        after_page = int((after.get("readProgress") or {}).get("page") or 0)
        logger.info(
            'Re-wrote the Komga progression for "%s" (item_id=%s) so its page is recomputed: '
            "page %d -> %d of %d",
            book.title,
            komga_book_id,
            page,
            after_page,
            pages,
        )
        return after

    def _restore_progress_if_lost(
        self, komga_book_id: str, snapshot: dict[str, Any], book: BookView | None = None
    ) -> dict[str, Any]:
        """Raw locator fast path (``RPH-ANC-6``): restore the pre-sync snapshot if lost.

        Protects **this sync's own** in-flight analyse/scan reset using the exact
        pre-sync ``R2Progression`` snapshot — runs on every sync where no semantic restore
        is pending **and** the core's anchor check reported the provider's bookmark still
        resolves (or had nothing to decide) (:meth:`_restore_semantic` is the separate,
        durable, cross-pull layer built on top of this one; the two never run in the
        same sync, see :meth:`sync`). No-op when the snapshot itself carried no
        meaningful progress.

        Args:
            komga_book_id: The Komga book id to check/restore progression for.
            snapshot: The progression captured at sync-start, before the EPUB/analyse
                could reset it.
            book: The merged book view (for logging title), or None.

        Returns:
            ``{"external_locator": ...}`` (the progression to persist, JSON-encoded)
            on either outcome that has one to record; ``{}`` when there was nothing to
            protect, the restore write failed, or Komga already held a newer progression.
        """
        if not _has_progress(snapshot):
            return {}  # nothing meaningful to protect
        current = self._client.get_progression(komga_book_id)
        if _has_progress(current):
            # Komga retained progress (possibly recomputed for the re-analyzed file);
            # reading state is Komga-mastered, so the snapshot defers to it.
            logger.debug(
                "Komga kept read progression for book %s; the pre-sync snapshot defers to it",
                komga_book_id,
            )
            return {"external_locator": json.dumps(current)}
        # Komga rejects progressions that are not strictly newer than its record,
        # so the snapshot is written back under a fresh `modified` timestamp.
        restored = {**snapshot, "modified": self._now().isoformat()}
        if book is not None and book.read_position is not None:
            logger.warning(
                'Replaying a pre-sync read progression for "%s" over the provider\'s empty state '
                "(newest app record: chapter_index=%d at %s) — verify it in your reader",
                book.title,
                book.read_position.chapter_index,
                book.read_position.captured_at,
            )
        try:
            written = self._client.put_progression(komga_book_id, restored)
        except ServerHasNewerPositionError:
            # Komga's record is newer than the snapshot: it keeps it, and nothing is lost.
            logger.debug(
                "Komga already holds a newer progression for book %s; the pre-sync snapshot was "
                "not written back",
                komga_book_id,
            )
            return {}
        if written:
            title = book.title if book is not None else None
            logger.info(
                'Restored read progression for "%s" (komga_book_id=%s)',
                title or "(unknown title)",
                komga_book_id,
            )
            return {"external_locator": json.dumps(snapshot)}
        logger.warning(
            "Komga read-progression restore failed for book %s; "
            "the pre-sync snapshot could not be written back",
            komga_book_id,
        )
        return {}
