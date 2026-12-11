"""Real :class:`KomgaClient` over the Komga REST API (``X-API-Key`` auth).

Calls only — no business rules (those live in :mod:`komga_sync.service`).
Endpoints and payload shapes are grounded in the captured fixtures
(``tests/fixtures/README.md``); in particular EPUB read-progress is read/written
via the Readium ``/progression`` endpoint, never the page-based ``/read-progress``.
The HTTP session is injectable so tests mock it without live calls.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import quote

import requests
from ebookerr_sdk.domain.authors import split_authors
from ebookerr_sdk.domain.text_encoding import nfc
from ebookerr_sdk.download.availability import NO_ANSWER_ERRORS, is_unavailable_status
from ebookerr_sdk.providers.anchoring import ServerHasNewerPositionError
from ebookerr_sdk.providers.connection import (
    ConnectionTestResult,
    ProviderUnreachable,
    answered_result,
    unreachable_result,
)

logger = logging.getLogger(__name__)

_REDACTED = "***"
_BODY_CLIP = 200
_OLDER_THAN_EXISTING = "older than existing"


def _is_newer_position_refusal(response: requests.Response) -> bool:
    """True iff a 409 body says the progression is older than the one Komga holds.

    Args:
        response: A non-2xx response from a Komga mutation.

    Returns:
        ``True`` for a 409 carrying the "older than existing" message; ``False`` otherwise,
        including when the body is not JSON.
    """
    if response.status_code != 409:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    message = body.get("message") if isinstance(body, dict) else None
    return isinstance(message, str) and _OLDER_THAN_EXISTING in message


def _clip(text: str | None) -> str:
    """One-line, 200-character-capped copy of a value, so a whole ERROR fits on one log line."""
    if not text:
        return "(empty)"
    flat = " ".join(text.split())
    return flat if len(flat) <= _BODY_CLIP else flat[:_BODY_CLIP] + "..."


def _redact(headers: Mapping[str, str | bytes]) -> dict[str, str | bytes]:
    """Copy headers with the X-API-Key masked, so DEBUG logs never leak the key."""
    return {
        key: (_REDACTED if key.lower() == "x-api-key" else value) for key, value in headers.items()
    }


class RequestsKomgaClient:
    """Thin REST wrapper around a :class:`requests.Session`.

    Implements the provider's client protocol (``KomgaClient`` in ``protocol.py``
    of the same package), making HTTP calls only with no business rules (those
    live in :mod:`komga_sync.service`). Method calls are grouped as: connection
    testing (``test_connection``), book lookups (``find_book_id``, ``get_book``,
    ``book_exists``, ``get_series``), reading state access (``read_progress_changes``,
    ``get_progression``, ``get_positions``), progress and metadata writes
    (``put_progression``, ``patch_book_metadata``, ``patch_series_metadata``),
    library operations (``trigger_analyze``, ``trigger_library_scan``,
    ``scan_library``, ``list_libraries``), deletion (``delete_book_file``, ``empty_trash``,
    ``empty_trash_for``), and bulk listing (``list_library_books``).

    Initialized with a Komga server ``base_url`` (trailing slash stripped),
    ``api_key`` (sent as the ``X-API-Key`` HTTP header), ``library_id`` (UUID for
    library-scoped operations; may be empty), an optional injectable ``session``
    (:class:`requests.Session` for test mocking), and ``timeout`` (per-request
    duration in seconds). The HTTP session is retained across all calls.

    Lifecycle and invariants:
        Transport failures and HTTP 502/503/504 responses raise
        ``ProviderUnreachable`` from :meth:`_request` (see ``DFT-D41``).
        The ``test_connection`` method probes reachability and credentials
        instead, returning ``ConnectionTestResult`` without raising.
        The session is either injected at construction or created once
        and reused for the lifetime of the client instance.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        library_id: str,
        *,
        session: requests.Session | None = None,
        timeout: float = 30.0,
    ) -> None:
        """Store connection settings and prepare the HTTP session.

        Args:
            base_url: Komga server root URL; a trailing slash is stripped.
            api_key: Sent as the ``X-API-Key`` header on every request.
            library_id: UUID of the Komga library scoped for library-wide
                operations (``trigger_library_scan``, ``empty_trash``,
                ``list_library_books``); pass ``""`` if none is configured.
            session: Injected :class:`requests.Session`, e.g. for tests; a
                new session is created when omitted.
            timeout: Per-request timeout, in seconds.
        """
        self._base_url = base_url.rstrip("/")
        self._library_id = library_id
        self._timeout = timeout
        self._session = session or requests.Session()
        self._session.headers["X-API-Key"] = api_key

    def _url(self, path: str) -> str:
        """Join ``path`` onto the configured base URL."""
        return f"{self._base_url}{path}"

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """Send an HTTP request and log the outcome at DEBUG.

        Args:
            method: HTTP verb (``"GET"``, ``"POST"``, ``"PATCH"``, ``"PUT"``,
                ``"DELETE"``).
            path: Request path, joined onto the configured base URL.
            **kwargs: Forwarded to :meth:`requests.Session.request` (e.g.
                ``params``, ``json``).

        Returns:
            The :class:`requests.Response`.

        Raises:
            ProviderUnreachable: On any ``requests.RequestException`` (connection
                refused, timeout) or an answer of HTTP 502, 503 or 504 (``DFT-D41``).
        """
        try:
            response = self._session.request(
                method, self._url(path), timeout=self._timeout, **kwargs
            )
        except NO_ANSWER_ERRORS as exc:
            logger.debug("Komga %s %s -> no response", method, path)
            raise ProviderUnreachable(f"Komga is not reachable: {type(exc).__name__}") from exc
        logger.debug("Komga %s %s -> %s", method, path, response.status_code)
        if is_unavailable_status(response.status_code):
            raise ProviderUnreachable(f"Komga is not available: HTTP {response.status_code}")
        return response

    @staticmethod
    def _json(response: requests.Response) -> dict[str, Any] | None:
        """Parse ``response`` as JSON, or return ``None`` if the body isn't valid JSON."""
        try:
            return cast("dict[str, Any]", response.json())
        except ValueError:
            return None

    def create_read_list(self, body: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        """Create a read list (``POST /api/v1/readlists``).

        Args:
            body: The read list: ``name``, ``summary``, ``ordered`` and ``bookIds``.

        Returns:
            The HTTP status and the parsed answer (``None`` when the body is not JSON); a 4xx is
            returned, not raised.

        Raises:
            ProviderUnreachable: Komga did not answer, or answered 502, 503 or 504.
        """
        response = self._request("POST", "/api/v1/readlists", json=body)
        return response.status_code, self._json(response)

    def update_read_list(
        self, list_id: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any] | None]:
        """Replace a read list's fields and books (``PATCH /api/v1/readlists/{id}``).

        Args:
            list_id: Komga's id of the read list.
            body: The read list: ``name``, ``summary``, ``ordered`` and ``bookIds``.

        Returns:
            The HTTP status and the parsed answer (``None`` when there is no JSON body); a 4xx is
            returned, not raised.

        Raises:
            ProviderUnreachable: Komga did not answer, or answered 502, 503 or 504.
        """
        response = self._request("PATCH", f"/api/v1/readlists/{quote(list_id, safe='')}", json=body)
        return response.status_code, self._json(response)

    def delete_read_list(self, list_id: str) -> int:
        """Delete a read list (``DELETE /api/v1/readlists/{id}``).

        Args:
            list_id: Komga's id of the read list.

        Returns:
            The HTTP status; a 4xx is returned, not raised.

        Raises:
            ProviderUnreachable: Komga did not answer, or answered 502, 503 or 504.
        """
        return self._request("DELETE", f"/api/v1/readlists/{quote(list_id, safe='')}").status_code

    def test_connection(self) -> ConnectionTestResult:
        """Probe the server, the API key and the configured library, in that order.

        ``GET /actuator/info`` validates reachability and the key; when a ``library_id`` is
        configured, a second scoped ``GET /api/v1/libraries/<id>`` proves the id resolves, since
        that id scopes every later scan and book lookup.

        Returns:
            ``ConnectionTestResult`` whose outcome distinguishes an unreachable server, a rejected
            key, a library id that does not resolve, and full success. ``"unreachable"`` is
            returned for no answer or HTTP 502/503/504 (via ``unreachable_result``), and for any
            other unexpected status (via ``answered_result``); ``"rejected"`` for 401/403;
            ``"misconfigured"`` for a library id that does not resolve.
        """
        try:
            response = self._request("GET", "/actuator/info")
        except ProviderUnreachable:
            return unreachable_result("Komga", self._base_url)
        if response.status_code in (401, 403):
            return ConnectionTestResult("rejected", "Komga refused the API key.")
        if response.status_code != 200:
            return answered_result("Komga", response.status_code)
        if not self._library_id:
            return ConnectionTestResult("ok", "Connected.")

        try:
            lib_response = self._request("GET", f"/api/v1/libraries/{self._library_id}")
        except ProviderUnreachable:
            return unreachable_result("Komga", self._base_url)
        if lib_response.status_code == 404:
            return ConnectionTestResult(
                "misconfigured",
                f"No Komga library with id {self._library_id!r}. Check the Library id field.",
            )
        if lib_response.status_code in (401, 403):
            return ConnectionTestResult("rejected", "Komga refused the API key for that library.")
        if lib_response.status_code != 200:
            return answered_result("Komga", lib_response.status_code)
        return ConnectionTestResult("ok", "Connected.")

    def list_libraries(self) -> list[tuple[str, str]] | None:
        """Return the server's libraries as ``(id, name)`` pairs, by name (SPI 3.12).

        ``GET /api/v1/libraries``. ``None`` when Komga refuses the API key (HTTP 401 or 403);
        ``[]`` for any other answer that is not a list of libraries.

        Raises:
            ProviderUnreachable: No answer, or HTTP 502, 503 or 504.
        """
        response = self._request("GET", "/api/v1/libraries")
        if response.status_code in (401, 403):
            return None
        try:
            data = response.json() if response.status_code == 200 else None
        except ValueError:
            data = None
        if not isinstance(data, list):
            return []
        pairs = [
            (str(lib["id"]), str(lib.get("name") or lib["id"]))
            for lib in data
            if isinstance(lib, dict) and lib.get("id")
        ]
        return sorted(pairs, key=lambda pair: pair[1].casefold())

    def find_book_id(self, title: str, author: str | None) -> str | None:
        """Look up a book's Komga id by exact title (and optional author).

        Calls ``POST /api/v1/books/list`` with a title-equality condition,
        scoped to the configured library when one is set, then filters the
        returned page of matches client-side: every author
        :func:`~ebookerr_sdk.domain.authors.split_authors` reads in *author*
        must be among the book's metadata authors (Unicode NFC, ``TXE-D3``), in
        any order.

        Args:
            title: Exact book title to match.
            author: Author text whose every name must appear among the book's
                metadata authors, or ``None`` to skip author filtering. An empty
                string matches nothing.

        Returns:
            The single matching book's id, or ``None`` if there is no match,
            more than one match, or the request returned a non-2xx status.

        Raises:
            ProviderUnreachable: On any transport error.
        """
        conds: list[dict[str, Any]] = [{"title": {"operator": "is", "value": title}}]
        if self._library_id:
            conds.append({"libraryId": {"operator": "is", "value": self._library_id}})
        body = {"condition": {"allOf": conds}}
        response = self._request("POST", "/api/v1/books/list", params={"size": 50}, json=body)
        if not response.ok:
            return None
        payload = self._json(response) or {}
        # The stored author text is one or more names joined by " & "; the SDK parser
        # splits it, and a book matches when all of those names are among its authors.
        wanted = split_authors(author) if author is not None else None
        matches: list[str] = []
        for book in payload.get("content", []):
            authors = book.get("metadata", {}).get("authors", [])
            names = {nfc(a.get("name")) for a in authors if a.get("name")}
            if wanted is None or (wanted and all(nfc(name) in names for name in wanted)):
                matches.append(str(book["id"]))
        return matches[0] if len(matches) == 1 else None

    def read_progress_changes(
        self, library_id: str, *, page: int = 0, size: int = 50
    ) -> list[dict[str, Any]]:
        """List *library_id*'s books, newest reading change first (``LIB-D14``).

        ``POST /api/v1/books/list?page=<page>&size=<size>&sort=readProgress.lastModified,desc``
        with the library condition; books without reading progress sort last.

        Args:
            library_id: The Komga library to list.
            page: The 0-based page.
            size: Books per page.

        Returns:
            The page's ``content`` rows, or ``[]`` on a non-2xx answer.

        Raises:
            ProviderUnreachable: On any transport error or an HTTP 502/503/504 answer.
        """
        body = {"condition": {"libraryId": {"operator": "is", "value": library_id}}}
        response = self._request(
            "POST",
            "/api/v1/books/list",
            params={"page": page, "size": size, "sort": "readProgress.lastModified,desc"},
            json=body,
        )
        if not response.ok:
            logger.debug("Komga reading-change listing answered HTTP %s", response.status_code)
            return []
        payload = self._json(response) or {}
        rows = payload.get("content", [])
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def get_book(self, komga_book_id: str) -> dict[str, Any] | None:
        """Fetch a book's Komga metadata.

        Args:
            komga_book_id: The book's Komga UUID.

        Returns:
            The parsed ``GET /api/v1/books/{id}`` JSON body, or ``None`` if
            the request returned a non-2xx status or the book does not exist.

        Raises:
            ProviderUnreachable: On any transport error.
        """
        response = self._request("GET", f"/api/v1/books/{komga_book_id}")
        if not response.ok:
            return None
        return self._json(response)

    def book_exists(self, komga_book_id: str) -> bool | None:
        """Probe whether a Komga book id still resolves to a book.

        Komga re-issues book ids when it re-indexes a file, so a caller needs to tell
        "this id is gone" from "Komga did not answer" and fail closed on the latter.

        Args:
            komga_book_id: The book's Komga UUID.

        Returns:
            ``True`` when ``GET /api/v1/books/{id}`` returns HTTP 200; ``False`` on HTTP 404
            (the id no longer exists); ``None`` when the answer is indeterminate — any other
            status — so callers keep the current link.

        Raises:
            ProviderUnreachable: On any transport error or an HTTP 502/503/504 answer.
        """
        response = self._request("GET", f"/api/v1/books/{komga_book_id}")
        if response.status_code == 404:
            return False
        if response.ok:
            return True
        return None

    def get_series(self, series_id: str) -> dict[str, Any] | None:
        """Fetch a series' Komga metadata.

        Args:
            series_id: The series' Komga UUID.

        Returns:
            The parsed ``GET /api/v1/series/{id}`` JSON body, or ``None`` if
            the request returned a non-2xx status or the series does not exist.

        Raises:
            ProviderUnreachable: On any transport error.
        """
        response = self._request("GET", f"/api/v1/series/{series_id}")
        if not response.ok:
            return None
        return self._json(response)

    def trigger_analyze(self, komga_book_id: str) -> bool:
        """Ask Komga to re-analyze a book (re-read the file to refresh media metadata).

        Args:
            komga_book_id: The book's Komga UUID.

        Returns:
            True iff ``POST /api/v1/books/{id}/analyze`` returned a 2xx response.

        Raises:
            ProviderUnreachable: On any transport error.
        """
        response = self._request("POST", f"/api/v1/books/{komga_book_id}/analyze")
        return response.ok

    def trigger_library_scan(self) -> bool:
        """Trigger a scan of the configured library.

        Returns:
            True iff ``POST /api/v1/libraries/{id}/scan`` returned a 2xx
            response; False if no library is configured.

        Raises:
            ProviderUnreachable: On any transport error.
        """
        if not self._library_id:
            return False
        response = self._request("POST", f"/api/v1/libraries/{self._library_id}/scan")
        return response.ok

    def scan_library(self, library_id: str) -> bool:
        """Trigger a scan of an arbitrary library.

        Args:
            library_id: The Komga library UUID to scan (unlike
                :meth:`trigger_library_scan`, not limited to the configured one).

        Returns:
            True iff ``POST /api/v1/libraries/{id}/scan`` returned a 2xx response.
        """
        return self._mutate("POST", f"/api/v1/libraries/{library_id}/scan")

    def delete_book_file(self, komga_book_id: str) -> bool:
        """Delete a book's underlying file; Komga removes the EPUB from the shared volume.

        Args:
            komga_book_id: The book's Komga UUID.

        Returns:
            True iff ``DELETE /api/v1/books/{id}/file`` returned a 2xx response.
        """
        return self._mutate("DELETE", f"/api/v1/books/{komga_book_id}/file")

    def empty_trash(self) -> bool:
        """Empty the trash of the configured library (purges entries whose files are gone).

        Returns:
            True iff the request returned a 2xx response; False if no library
            is configured or the request failed.
        """
        if not self._library_id:
            return False
        return self._mutate("POST", f"/api/v1/libraries/{self._library_id}/empty-trash")

    def empty_trash_for(self, library_id: str) -> bool:
        """Empty the trash of an arbitrary library (purges entries whose files are gone).

        Args:
            library_id: The Komga library UUID to empty (unlike
                :meth:`empty_trash`, not limited to the configured one).

        Returns:
            True iff ``POST /api/v1/libraries/{id}/empty-trash`` returned a
            2xx response.
        """
        return self._mutate("POST", f"/api/v1/libraries/{library_id}/empty-trash")

    def patch_book_metadata(self, komga_book_id: str, patch: dict[str, Any]) -> bool:
        """Partially update a book's metadata.

        Args:
            komga_book_id: The book's Komga UUID.
            patch: Fields to merge into the book's metadata (Komga's
                ``BookMetadataUpdateDto`` shape).

        Returns:
            True iff ``PATCH /api/v1/books/{id}/metadata`` returned a 2xx response.
        """
        return self._mutate("PATCH", f"/api/v1/books/{komga_book_id}/metadata", patch)

    def patch_series_metadata(self, series_id: str, patch: dict[str, Any]) -> bool:
        """Partially update a series' metadata.

        Args:
            series_id: The series' Komga UUID.
            patch: Fields to merge into the series' metadata (Komga's
                ``SeriesMetadataUpdateDto`` shape).

        Returns:
            True iff ``PATCH /api/v1/series/{id}/metadata`` returned a 2xx response.
        """
        return self._mutate("PATCH", f"/api/v1/series/{series_id}/metadata", patch)

    def _mutate(self, method: str, path: str, payload: dict[str, Any] | None = None) -> bool:
        """Send a mutation; log the server's explanation and payload on any non-2xx, return False.

        Raises:
            ServerHasNewerPositionError: When Komga answers 409 that the progression is older
                than the one it holds; that is not an error, so nothing is logged.
            ProviderUnreachable: On any transport error.
        """
        kwargs: dict[str, Any] = {}
        if payload is not None:
            kwargs["json"] = payload
        response = self._request(method, path, **kwargs)
        if not response.ok:
            if _is_newer_position_refusal(response):
                raise ServerHasNewerPositionError("Komga already holds a newer reading position")
            logger.debug(
                "Komga %s %s -> HTTP %s headers=%s payload=%s body=%s",
                method,
                path,
                response.status_code,
                _redact(self._session.headers),
                payload,
                response.text,
            )
            logger.error(
                "Komga %s %s returned HTTP %s: %s | payload=%s",
                method,
                path,
                response.status_code,
                _clip(response.text),
                _clip(json.dumps(payload, default=str)) if payload is not None else "-",
            )
            return False
        return True

    def get_progression(self, komga_book_id: str) -> dict[str, Any]:
        """Fetch a book's Readium reading-progression state.

        Args:
            komga_book_id: The book's Komga UUID.

        Returns:
            The parsed ``GET /api/v1/books/{id}/progression`` JSON body
            (a Readium ``Progression``), or ``{}`` if the request returned a non-2xx status.

        Raises:
            ProviderUnreachable: On any transport error.
        """
        response = self._request("GET", f"/api/v1/books/{komga_book_id}/progression")
        if not response.ok:
            return {}
        return self._json(response) or {}

    def get_positions(self, komga_book_id: str) -> list[dict[str, Any]]:
        """R2 positions list for a book (GET /api/v1/books/{id}/positions); [] on HTTP error.

        Raises:
            ProviderUnreachable: On any transport error.
        """
        response = self._request("GET", f"/api/v1/books/{komga_book_id}/positions")
        if not response.ok:
            return []
        payload = self._json(response) or {}
        positions = payload.get("positions")
        return positions if isinstance(positions, list) else []

    def put_progression(self, komga_book_id: str, progression: dict[str, Any]) -> bool:
        """Write a book's Readium reading-progression state.

        Args:
            komga_book_id: The book's Komga UUID.
            progression: The Readium ``Progression`` body to store.

        Returns:
            True iff ``PUT /api/v1/books/{id}/progression`` returned a 2xx response.
        """
        return self._mutate("PUT", f"/api/v1/books/{komga_book_id}/progression", progression)

    def list_library_books(self) -> list[tuple[str, str]]:
        """Return ``[(id, url)]`` for all books in the configured library (T7).

        Books Komga has marked ``deleted`` (file gone, entry pending trash) are excluded: a
        trashed entry must never win a path match.

        Used for client-side path matching in :meth:`KomgaService.enrich`.
        Returns ``[]`` when no library is configured or on any HTTP error.

        Raises:
            ProviderUnreachable: On any transport error.
        """
        if not self._library_id:
            return []
        response = self._request(
            "GET",
            "/api/v1/books",
            params={"library_id": self._library_id, "unpaged": "true"},
        )
        if not response.ok:
            return []
        payload = self._json(response) or {}
        books = [
            book
            for book in payload.get("content", [])
            if "id" in book and "url" in book and not book.get("deleted")
        ]
        skipped = len(payload.get("content", [])) - len(books)
        if skipped:
            logger.debug("Komga library listing skipped %d book(s) marked deleted", skipped)
        return [(str(book["id"]), str(book["url"])) for book in books]
