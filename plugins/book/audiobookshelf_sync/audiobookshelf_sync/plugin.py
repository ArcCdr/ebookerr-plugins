"""The Audiobookshelf Sync plugin: publishes the audiobooks ebookerr prepares to Audiobookshelf.

A Book plugin holding ``[roles.audiobook_server]``. It also reads and writes the signed-in user's
listening place (``GET /api/me/progress``, ``PATCH /api/me/progress/<id>``) and removes an audiobook
with its files (``DELETE /api/items/<id>?hard=1``). It lists the server's book libraries and their
folders for the settings (Library and Folder fields), tests the connection, and publishes one
audiobook: a single multipart ``POST /api/upload`` with the book's fields, ``overwrite=1``, the
chapters' MP3 files named ``01 - <title>.mp3``… (the order the server plays them in) and the
cover as ``cover.jpg``. The server answers the upload with a bare ``OK`` — no item id, no scan
triggered (its folder watcher finds the files) — so the plugin looks the item up afterwards: a
title search in the library, then ``GET /api/items/<id>?expanded=1`` for every hit whose
``relPath``/``path`` ends with the folders the server lays the upload out in
(``<author>/<series>/<title>``, each part sanitised like the server does). The item's
``media.tracks[].startOffset`` (seconds) become the start of each track in milliseconds.

Credentials come from ``ctx.auth_headers`` (an API key stored as "API key (Bearer)" for the host);
nothing here reads, logs or quotes the key. The SDK has no generic HTTP helper that takes a
multipart body, so — as ``transcribe_words`` does for its upload — the plugin calls ``requests``
directly and maps every failure onto the SDK's endpoint errors (``EndpointUnreachable``,
``EndpointMisconfigured``, ``EndpointError``, ...) so the endpoint's circuit breaker counts only a
server that did not answer (``guarded_call``).
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import IO, Any

import requests
from ebookerr_sdk.download.availability import (
    NO_ANSWER_ERRORS,
    REQUEST_BUILD_ERRORS,
    is_unavailable_status,
)
from ebookerr_sdk.generation.client import (
    CONNECT_TIMEOUT_S,
    REACHABILITY_TIMEOUT_S,
    EndpointError,
    EndpointMisconfigured,
    EndpointUnreachable,
    GenerationError,
    classify_error,
    endpoint_netloc,
)
from ebookerr_sdk.generation.support import guarded_call, hold_configuration
from ebookerr_sdk.spi import (
    MAX_SETTING_OPTIONS,
    AudiobookPlace,
    AudiobookPublication,
    AudiobookPublished,
    PluginContext,
    SettingOptions,
)
from ebookerr_sdk.spi.manifest import package_manifest

LOOKUP_TRIES = 6
"""How many times the lookup asks the server for the item before it answers without an id."""

LOOKUP_PAUSE_S = 5.0
"""Seconds between two lookup tries: the server's folder watcher needs a moment to list files."""

UPLOAD_TIMEOUT_S = 1500.0
"""Longest wait for the answer to an upload (below the plugin's 1800 s run timeout)."""

_API_TIMEOUT_S = REACHABILITY_TIMEOUT_S
"""Longest wait for the answer to a listing, search or item request."""

_CANCEL_SLICE_S = 1.0
"""The longest sleep between two checks for cancellation while the lookup waits."""

_FORBIDDEN_NAME_CHARS = re.compile(r'[\\/?<>*|":\x00-\x1f]')
"""Characters the server drops from a folder or file name when it lays an upload out."""

_PROBLEM_CHARS = 180
"""Longest reason quoted in a setting's problem sentence."""


def _sanitise(name: str) -> str:
    """Spell *name* as the server does for a folder or file name.

    Args:
        name: An author, series or title.

    Returns:
        *name* without the characters a path cannot hold, trimmed, without trailing dots.
    """
    return _FORBIDDEN_NAME_CHARS.sub("", name).strip().rstrip(". ")


def _layout(publication: AudiobookPublication) -> str:
    """Name the folders the server lays the upload out in, below the library folder.

    Args:
        publication: The book being published.

    Returns:
        ``<author>/<series>/<title>`` with every empty part left out.
    """
    parts = (publication.author, publication.series, publication.title)
    return "/".join(clean for clean in (_sanitise(part) for part in parts) if clean)


def _ends_with_layout(path: object, layout: str) -> bool:
    """Tell whether an item's ``relPath`` or ``path`` is the folder *layout*.

    Args:
        path: The item's ``relPath`` or ``path``; anything but a string never matches.
        layout: The expected ``<author>/<series>/<title>``.

    Returns:
        ``True`` when *path* equals *layout* or ends with it after a ``/``.
    """
    if not isinstance(path, str) or not layout:
        return False
    normal = path.replace("\\", "/").rstrip("/")
    return normal == layout or normal.endswith("/" + layout)


def _item_matches(item: Mapping[str, Any], layout: str) -> bool:
    """Tell whether a library item lives in the folders *layout* names.

    Args:
        item: A library item as the server describes it.
        layout: The expected ``<author>/<series>/<title>``.

    Returns:
        ``True`` when its ``relPath`` or its ``path`` ends with *layout*.
    """
    return _ends_with_layout(item.get("relPath"), layout) or _ends_with_layout(
        item.get("path"), layout
    )


def _setting(ctx: PluginContext, key: str) -> str:
    """Read one setting as a trimmed string; ``""`` when it is unset."""
    return str(ctx.settings.get(key) or "").strip()


class _Server:
    """One Audiobookshelf server: its base URL, credentials and the requests made to it.

    Every failure leaves as one of the SDK's endpoint errors, with a plain reason that never
    holds a header value.
    """

    def __init__(self, base_url: str, headers: Mapping[str, str]) -> None:
        """Remember the server's address and credentials.

        Args:
            base_url: The server address; it may carry a sub-path and a trailing slash.
            headers: The request headers (credentials included); never logged.

        Raises:
            EndpointMisconfigured: *base_url* has no host.
        """
        self.base = base_url.rstrip("/")
        self.netloc = endpoint_netloc(base_url)
        if not self.netloc:
            raise EndpointMisconfigured(f"the server address {base_url!r} is not a valid address")
        self._headers = dict(headers)

    def _transport_error(self, exc: requests.RequestException) -> GenerationError:
        """Map a transport failure to the SDK's endpoint error.

        Only the exception's type decides: its message can quote a header value.

        Args:
            exc: The exception ``requests`` raised.

        Returns:
            ``EndpointMisconfigured`` for a request that could not be built (an unusable address
            or header), else ``EndpointUnreachable``.
        """
        if isinstance(exc, REQUEST_BUILD_ERRORS):
            return EndpointMisconfigured(
                "the request could not be built — check the server address and the site credentials"
            )
        return EndpointUnreachable(f"{self.netloc} is not reachable")

    def request(
        self,
        method: str,
        path: str,
        *,
        timeout_s: float = _API_TIMEOUT_S,
        allow_missing: bool = False,
        **kwargs: Any,
    ) -> requests.Response:
        """Send one request and raise the SDK's error for a failure.

        Args:
            method: The HTTP method.
            path: The API path, starting with ``/api``.
            timeout_s: Longest wait for the answer.
            allow_missing: Return a 404 answer instead of raising for it.
            **kwargs: ``params``, ``data`` or ``files`` for ``requests``.

        Returns:
            The successful (or, with *allow_missing*, the 404) response.

        Raises:
            EndpointMisconfigured: The request could not be built, or the server refused the key
                or does not know the address or library (HTTP 401, 403, 404).
            EndpointUnreachable: No connection or no answer in time.
            GenerationError: The error ``classify_error`` names for any other status of 400 or more.
        """
        try:
            response = requests.request(
                method,
                self.base + path,
                headers=self._headers,
                timeout=(CONNECT_TIMEOUT_S, timeout_s),
                **kwargs,
            )
        except NO_ANSWER_ERRORS as exc:
            raise self._transport_error(exc) from exc
        if response.status_code == 404 and allow_missing:
            return response
        if response.status_code == 404:
            raise EndpointMisconfigured(
                "Audiobookshelf does not know this address or library — check the server "
                "address and the library setting"
            )
        if response.status_code >= 400:
            raise classify_error(response.status_code, _body(response), response.headers)
        return response

    def ping(self) -> None:
        """Ask the cheap question that proves something answers (the breaker's trial).

        Raises:
            EndpointUnreachable: No connection or no answer in time.
            EndpointError: The server answered HTTP 502, 503 or 504.
        """
        try:
            response = requests.get(
                self.base + "/api/libraries",
                headers=self._headers,
                timeout=(CONNECT_TIMEOUT_S, REACHABILITY_TIMEOUT_S),
            )
        except NO_ANSWER_ERRORS as exc:
            raise self._transport_error(exc) from exc
        if is_unavailable_status(response.status_code):
            raise EndpointError(
                f"the server answered HTTP {response.status_code}", response.status_code
            )

    def json(self, response: requests.Response) -> dict[str, Any]:
        """Decode a response as one JSON object.

        Args:
            response: A successful response.

        Returns:
            The decoded object.

        Raises:
            EndpointError: The body is not a JSON object.
        """
        body = _body(response)
        if not isinstance(body, dict):
            raise EndpointError(
                "Audiobookshelf answered something unexpected", response.status_code
            )
        return body

    def book_libraries(self) -> list[dict[str, Any]]:
        """List the server's book libraries (``GET /api/libraries``).

        Returns:
            The library objects whose ``mediaType`` is ``book``, in the server's order.
        """
        answer = self.json(self.request("GET", "/api/libraries"))
        libraries = answer.get("libraries")
        if not isinstance(libraries, list):
            return []
        return [
            lib for lib in libraries if isinstance(lib, dict) and lib.get("mediaType") == "book"
        ]


def _body(response: requests.Response) -> Any:
    """Decode a response body as JSON, else as up to 1000 characters of text."""
    text = response.content.decode("utf-8", errors="replace")
    try:
        return response.json()
    except ValueError:
        return text[:1000]


def _pause(ctx: PluginContext, seconds: float) -> None:
    """Wait *seconds*, checking for cancellation at least every second.

    Args:
        ctx: The run's context.
        seconds: How long to wait.
    """
    remaining = seconds
    while remaining > 0:
        ctx.check_cancelled()
        step = min(_CANCEL_SLICE_S, remaining)
        time.sleep(step)
        remaining -= step


class AudiobookshelfSyncPlugin:
    """Publishes audiobooks to an Audiobookshelf server, syncs places and removes audiobooks."""

    manifest = package_manifest(__file__)

    def setting_options(
        self, key: str, values: Mapping[str, Any], ctx: PluginContext
    ) -> SettingOptions:
        """List the choices of the Library and Folder fields.

        Args:
            key: The field asked about: ``library`` or ``folder``.
            values: The current ``base_url`` and, for the folder, the chosen ``library`` id.
            ctx: The plugin's context, for the server's credentials.

        Returns:
            The server's book libraries (value = id, label = name), or the chosen library's
            folders (value = id, label = path), or a ``problem`` saying why there are none.
        """
        if key not in ("library", "folder"):
            return SettingOptions(problem="This field lists no choices.")
        base_url = str(values.get("base_url") or "").strip()
        if not base_url:
            return SettingOptions(problem="Enter the server address first.")
        library_id = str(values.get("library") or "").strip()
        if key == "folder" and not library_id:
            return SettingOptions(problem="Pick the library first.")
        try:
            server = _Server(base_url, ctx.auth_headers(base_url))
            libraries = server.book_libraries()
        except GenerationError as err:
            reason = str(err).splitlines()[0][:_PROBLEM_CHARS]
            return SettingOptions(problem=f"Could not list the libraries: {reason}")
        if not libraries:
            return SettingOptions(problem="The server has no book library.")
        if key == "library":
            pairs = [(str(lib.get("id") or ""), str(lib.get("name") or "")) for lib in libraries]
        else:
            chosen = next((lib for lib in libraries if lib.get("id") == library_id), None)
            if chosen is None:
                return SettingOptions(problem="That library is not on the server.")
            folders = [f for f in chosen.get("folders") or [] if isinstance(f, dict)]
            pairs = [(str(f.get("id") or ""), str(f.get("fullPath") or "")) for f in folders]
        pairs = [(value, label or value) for value, label in pairs if value]
        if not pairs:
            return SettingOptions(problem="The library has no folder.")
        pairs = pairs[:MAX_SETTING_OPTIONS]
        return SettingOptions(
            options=tuple(value for value, _ in pairs), labels=tuple(label for _, label in pairs)
        )

    def test_connection(self, ctx: PluginContext) -> tuple[bool, str]:
        """Check the server answers, accepts the API key and has a book library.

        Args:
            ctx: The test context; reads ``base_url`` from ``ctx.settings``.

        Returns:
            ``(ok, message)``, one line naming the result.
        """
        base_url = _setting(ctx, "base_url")
        if not base_url:
            return (False, "Audiobookshelf: set the server address first")
        try:
            server = _Server(base_url, ctx.auth_headers(base_url))
            libraries = server.book_libraries()
        except GenerationError as err:
            return (False, f"Audiobookshelf: {err}")
        if not libraries:
            return (False, "Audiobookshelf: the server answers but has no book library")
        count = len(libraries)
        noun = "library" if count == 1 else "libraries"
        return (True, f"Audiobookshelf: reachable, {count} book {noun}")

    def publish_audiobook(
        self, publication: AudiobookPublication, ctx: PluginContext
    ) -> AudiobookPublished:
        """Upload the audiobook (unless ``upload`` is off), then look its item up.

        Args:
            publication: The book's metadata and tracks.
            ctx: The call's context; reads ``base_url``, ``library`` and ``folder``.

        Returns:
            The server's item id (``""`` while it does not list the item) and the start of each
            track in milliseconds from the start of the audiobook.

        Raises:
            GenerationHeld: A setting is missing, the server refused the key or the address, or
                it is rate limiting; the endpoint is held until settings change or the time passes.
            EndpointUnreachable: The server did not answer.
            EndpointError: The server answered an error.
        """
        base_url = _setting(ctx, "base_url")
        library = _setting(ctx, "library")
        folder = _setting(ctx, "folder")
        manifest = self.manifest
        for value, name in ((base_url, "server address"), (library, "library")) + (
            ((folder, "folder"),) if publication.upload else ()
        ):
            if not value:
                raise hold_configuration(
                    ctx, manifest.id, manifest.name, f"set the Audiobookshelf {name} first"
                )
        try:
            server = _Server(base_url, ctx.auth_headers(base_url))
        except EndpointMisconfigured as err:
            raise hold_configuration(ctx, manifest.id, manifest.name, err.reason) from err

        def publish() -> AudiobookPublished:
            """Upload when asked, then look the item up."""
            if publication.upload:
                _upload(server, publication, library, folder, ctx)
            return _look_up(server, publication, library, ctx)

        return guarded_call(ctx, base_url, publish, check=server.ping)

    def audiobook_places(self, item_ids: Sequence[str], ctx: PluginContext) -> list[AudiobookPlace]:
        """Read the signed-in user's place in each given item (one ``GET /api/me/progress``).

        Args:
            item_ids: The server's item ids of the published audiobooks.
            ctx: The call's context; reads ``base_url``.

        Returns:
            One place per given item the server holds progress for, in the server's order; the
            position is ``currentTime`` in milliseconds and ``updated_ms`` is ``lastUpdate``.

        Raises:
            GenerationHeld: The address is missing, or the server refused the key or the address.
            EndpointUnreachable: The server did not answer.
            EndpointError: The server answered an error.
        """
        if not item_ids:
            return []
        server, base_url = self._connect(ctx)
        wanted = set(item_ids)

        def read() -> list[AudiobookPlace]:
            """Keep the progress records of the wanted items."""
            answer = _body(server.request("GET", "/api/me/progress"))
            records = answer if isinstance(answer, list) else []
            return [
                AudiobookPlace(
                    item_id=record["libraryItemId"],
                    position_ms=round(float(record.get("currentTime") or 0) * 1000),
                    finished=bool(record.get("isFinished")),
                    updated_ms=int(record.get("lastUpdate") or 0),
                )
                for record in records
                if isinstance(record, dict) and record.get("libraryItemId") in wanted
            ]

        return guarded_call(ctx, base_url, read, check=server.ping)

    def set_audiobook_place(self, place: AudiobookPlace, ctx: PluginContext) -> None:
        """Write the user's place in one item (``PATCH /api/me/progress/<id>``).

        The body holds ``currentTime`` (seconds) and ``lastUpdate`` only: ``isFinished: false``
        would reset the server's time, so it is never sent.

        Args:
            place: The item's id, the position in milliseconds and the time of the change.
            ctx: The call's context; reads ``base_url``.

        Raises:
            GenerationHeld: The address is missing, or the server refused the key or the address.
            EndpointUnreachable: The server did not answer.
            EndpointError: The server answered an error.
        """
        server, base_url = self._connect(ctx)
        body = {"currentTime": place.position_ms / 1000, "lastUpdate": place.updated_ms}
        guarded_call(
            ctx,
            base_url,
            lambda: server.request("PATCH", f"/api/me/progress/{place.item_id}", json=body),
            check=server.ping,
        )

    def remove_audiobook(self, item_id: str, ctx: PluginContext) -> None:
        """Delete the item and its files from the server (``DELETE /api/items/<id>?hard=1``).

        Args:
            item_id: The server's item id.
            ctx: The call's context; reads ``base_url``.

        Raises:
            GenerationHeld: The address is missing, or the server refused the key or the address.
            EndpointUnreachable: The server did not answer.
            EndpointError: The server answered an error. An item the server does not know (404)
                counts as removed.
        """
        server, base_url = self._connect(ctx)
        guarded_call(
            ctx,
            base_url,
            lambda: server.request(
                "DELETE", f"/api/items/{item_id}", params={"hard": "1"}, allow_missing=True
            ),
            check=server.ping,
        )
        ctx.logger.info("Audiobook removed from Audiobookshelf (item_id=%s)", item_id)

    def _connect(self, ctx: PluginContext) -> tuple[_Server, str]:
        """Open the server named by ``base_url``, holding the endpoint when it cannot be used.

        Args:
            ctx: The call's context.

        Returns:
            The server and its address.

        Raises:
            GenerationHeld: The address is missing or has no host.
        """
        base_url = _setting(ctx, "base_url")
        manifest = self.manifest
        if not base_url:
            raise hold_configuration(
                ctx, manifest.id, manifest.name, "set the Audiobookshelf server address first"
            )
        try:
            return _Server(base_url, ctx.auth_headers(base_url)), base_url
        except EndpointMisconfigured as err:
            raise hold_configuration(ctx, manifest.id, manifest.name, err.reason) from err


def _upload(
    server: _Server,
    publication: AudiobookPublication,
    library: str,
    folder: str,
    ctx: PluginContext,
) -> None:
    """Post the audiobook's files and fields in one multipart upload (``POST /api/upload``).

    The tracks are named ``<NN> - <title>.mp3`` so the server orders them as the chapters are;
    the cover, when the book has one, is ``cover.jpg``. ``overwrite=1`` replaces an earlier upload
    of the same book.

    Args:
        server: The server to post to.
        publication: The book's metadata and tracks.
        library: The library id.
        folder: The library folder id.
        ctx: The call's context, for the log.
    """
    title = _sanitise(publication.title) or "audiobook"
    width = max(2, len(str(len(publication.tracks))))
    data = {
        "library": library,
        "folder": folder,
        "title": publication.title,
        "author": publication.author,
        "series": publication.series,
        "overwrite": "1",
    }
    with ExitStack() as stack:
        files: list[tuple[str, tuple[str, IO[bytes], str]]] = []
        for index, track in enumerate(publication.tracks, start=1):
            handle = stack.enter_context(Path(track.path).open("rb"))
            files.append((str(index), (f"{index:0{width}d} - {title}.mp3", handle, "audio/mpeg")))
        if publication.cover_path:
            cover = stack.enter_context(Path(publication.cover_path).open("rb"))
            files.append(("cover", ("cover.jpg", cover, "image/jpeg")))
        server.request("POST", "/api/upload", timeout_s=UPLOAD_TIMEOUT_S, data=data, files=files)
    ctx.logger.info(
        'Audiobook uploaded to Audiobookshelf: "%s" (book_id=%s, %d file(s))',
        publication.title,
        publication.book_id,
        len(files),
    )


def _look_up(
    server: _Server, publication: AudiobookPublication, library: str, ctx: PluginContext
) -> AudiobookPublished:
    """Find the published item and read its track starts, trying up to ``LOOKUP_TRIES`` times.

    Each try searches the library for the title, then reads (``?expanded=1``) every hit whose path
    ends with the book's ``<author>/<series>/<title>`` folders; a hit that lists its path and does
    not match is not read. The server lists the item only after its folder watcher ran, hence the
    pause between tries (``LOOKUP_PAUSE_S``), which checks for cancellation.

    Args:
        server: The server to ask.
        publication: The book being looked up.
        library: The library id.
        ctx: The call's context.

    Returns:
        ``AudiobookPublished`` with the item's id and ``media.tracks[].startOffset`` in
        milliseconds, or an empty id when no try found the item.
    """
    layout = _layout(publication)
    for attempt in range(1, LOOKUP_TRIES + 1):
        ctx.check_cancelled()
        item = _find_item(server, publication.title, library, layout)
        if item is not None:
            starts = _track_starts(item)
            ctx.logger.info(
                'Audiobookshelf lists "%s" (book_id=%s, item_id=%s, %d track(s))',
                publication.title,
                publication.book_id,
                item["id"],
                len(starts),
            )
            return AudiobookPublished(str(item["id"]), starts)
        if attempt < LOOKUP_TRIES:
            _pause(ctx, LOOKUP_PAUSE_S)
    ctx.logger.info(
        'Audiobookshelf does not list "%s" (book_id=%s) after %d tries; looked up again later',
        publication.title,
        publication.book_id,
        LOOKUP_TRIES,
    )
    return AudiobookPublished("", ())


def _find_item(server: _Server, title: str, library: str, layout: str) -> dict[str, Any] | None:
    """Search the library for *title* and return the expanded item stored at *layout*.

    Args:
        server: The server to ask.
        title: The book's title, the search term.
        library: The library id.
        layout: The expected ``<author>/<series>/<title>``.

    Returns:
        The expanded item (it has a string ``id``), or ``None`` when no hit matches.
    """
    answer = server.json(
        server.request("GET", f"/api/libraries/{library}/search", params={"q": title})
    )
    hits = answer.get("book")
    for hit in hits if isinstance(hits, list) else []:
        listed = hit.get("libraryItem") if isinstance(hit, dict) else None
        item_id = listed.get("id") if isinstance(listed, dict) else None
        if not isinstance(listed, dict) or not isinstance(item_id, str) or not item_id:
            continue
        # A hit that tells its path and is somewhere else is not read.
        if ("relPath" in listed or "path" in listed) and not _item_matches(listed, layout):
            continue
        response = server.request(
            "GET", f"/api/items/{item_id}", params={"expanded": "1"}, allow_missing=True
        )
        if response.status_code == 404:
            continue
        item = server.json(response)
        if _item_matches(item, layout):
            item["id"] = str(item.get("id") or item_id)
            return item
    return None


def _track_starts(item: Mapping[str, Any]) -> tuple[int, ...]:
    """Read each track's start, in milliseconds, from an expanded item.

    Args:
        item: The expanded item; its ``media.tracks[].startOffset`` are in seconds.

    Returns:
        One start per track in the server's order; a track without a numeric start is skipped.
    """
    media = item.get("media")
    tracks = media.get("tracks") if isinstance(media, dict) else None
    starts: list[int] = []
    for track in tracks if isinstance(tracks, list) else []:
        offset = track.get("startOffset") if isinstance(track, dict) else None
        if isinstance(offset, (int, float)) and not isinstance(offset, bool):
            starts.append(round(float(offset) * 1000))
    return tuple(starts)
