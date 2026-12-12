"""Tests for the Audiobookshelf Sync plugin: manifest, options, connection and publishing."""

from __future__ import annotations

import logging
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from typing import Any

import pytest
import requests
import responses
from audiobookshelf_sync import plugin
from audiobookshelf_sync.plugin import AudiobookshelfSyncPlugin
from ebookerr_sdk.generation.client import EndpointError, EndpointUnreachable
from ebookerr_sdk.generation.support import GenerationHeld
from ebookerr_sdk.spi import (
    AudiobookPublication,
    AudiobookPublished,
    AudiobookTrack,
    PluginType,
    SettingOptions,
)
from ebookerr_sdk.testing import FakeContext

BASE = "http://abs.test"
KEY = "abs-secret-key"  # gitleaks:allow
LIBRARIES = {
    "libraries": [
        {
            "id": "lib-books",
            "name": "Books",
            "mediaType": "book",
            "folders": [{"id": "fol-1", "fullPath": "/audiobooks"}],
        },
        {
            "id": "lib-pods",
            "name": "Podcasts",
            "mediaType": "podcast",
            "folders": [{"id": "fol-2", "fullPath": "/podcasts"}],
        },
        {
            "id": "lib-more",
            "name": "More books",
            "mediaType": "book",
            "folders": [
                {"id": "fol-3", "fullPath": "/more"},
                {"id": "fol-4", "fullPath": "/more/extra"},
            ],
        },
    ]
}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the lookup's pause between tries instant."""
    monkeypatch.setattr(plugin, "LOOKUP_PAUSE_S", 0.0)


def _ctx(tmp_path: Path, base_url: str = BASE, **overrides: Any) -> FakeContext:
    """Build a FakeContext holding the plugin's settings and a Bearer header for the host."""
    settings: dict[str, Any] = {"base_url": base_url, "library": "lib-books", "folder": "fol-1"}
    settings.update(overrides)
    return FakeContext(
        settings=settings,
        library_root=tmp_path,
        auth_by_host={"abs.test": {"Authorization": f"Bearer {KEY}"}},
    )


def _publication(tmp_path: Path, **overrides: Any) -> AudiobookPublication:
    """Build a two-track publication whose files exist in *tmp_path*."""
    first = tmp_path / "t1.mp3"
    second = tmp_path / "t2.mp3"
    first.write_bytes(b"ID3-first")
    second.write_bytes(b"ID3-second")
    cover = tmp_path / "cover.png"
    cover.write_bytes(b"cover-bytes")
    fields: dict[str, Any] = {
        "book_id": "b1",
        "title": "Title",
        "author": "Author",
        "series": "Series",
        "cover_path": str(cover),
        "tracks": (
            AudiobookTrack(path=str(first), title="One", duration_ms=600_000),
            AudiobookTrack(path=str(second), title="Two", duration_ms=300_000),
        ),
    }
    fields.update(overrides)
    return AudiobookPublication(**fields)


def _answer_check() -> None:
    """Answer the reachability check a guarded call makes first."""
    responses.add(responses.GET, f"{BASE}/api/libraries", json=LIBRARIES)


def _answer_upload() -> None:
    """Answer the upload with the bare ``200 OK`` Audiobookshelf sends."""
    responses.add(responses.POST, f"{BASE}/api/upload", body="OK", status=200)


def _hit(item_id: str, rel_path: str) -> dict[str, Any]:
    """One search hit as ``/api/libraries/<id>/search`` lists it."""
    return {"libraryItem": {"id": item_id, "relPath": rel_path}, "matchKey": "title"}


def _answer_search(
    *hits: dict[str, Any], url: str = f"{BASE}/api/libraries/lib-books/search"
) -> None:
    """Answer one title search with the given book hits."""
    responses.add(
        responses.GET,
        url,
        json={"book": list(hits), "podcast": [], "authors": [], "series": []},
    )


def _answer_item(item_id: str, rel_path: str, starts: tuple[float, ...]) -> None:
    """Answer ``GET /api/items/<id>?expanded=1`` with the item's tracks."""
    responses.add(
        responses.GET,
        f"{BASE}/api/items/{item_id}",
        json={
            "id": item_id,
            "relPath": rel_path,
            "path": f"/audiobooks/{rel_path}",
            "media": {
                "tracks": [
                    {"index": index + 1, "startOffset": start} for index, start in enumerate(starts)
                ]
            },
        },
    )


def _multipart(request: requests.PreparedRequest) -> list[tuple[str, str | None, bytes]]:
    """Parse a prepared multipart request into ``(field name, file name, content)`` parts."""
    body = request.body
    assert isinstance(body, bytes)
    header = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
    message = BytesParser(policy=default).parsebytes(header + body)
    parts: list[tuple[str, str | None, bytes]] = []
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        assert isinstance(name, str)
        payload = part.get_payload(decode=True)
        assert isinstance(payload, bytes)
        parts.append((name, part.get_filename(), payload))
    return parts


def _calls(method: str, path: str) -> list[requests.PreparedRequest]:
    """The recorded requests with *method* whose URL path is *path*."""
    return [
        call.request
        for call in responses.calls
        if call.request.method == method and requests.utils.urlparse(call.request.url).path == path
    ]


def test_manifest_declares_an_audiobook_server_book_plugin() -> None:
    """The manifest parses as a book plugin holding the audiobook server role."""
    manifest = AudiobookshelfSyncPlugin.manifest
    assert manifest.id == "audiobookshelf_sync"
    assert manifest.plugin_type is PluginType.BOOK
    assert manifest.roles.audiobook_server is True
    assert manifest.spi_version == "4.4"
    assert manifest.version == "1.0.0"


@responses.activate
def test_library_options_list_book_libraries_only(tmp_path: Path) -> None:
    """The Library field lists each book library by name with its id as the value."""
    responses.add(responses.GET, f"{BASE}/api/libraries", json=LIBRARIES)
    result = AudiobookshelfSyncPlugin().setting_options(
        "library", {"base_url": BASE}, _ctx(tmp_path)
    )
    assert result == SettingOptions(
        options=("lib-books", "lib-more"), labels=("Books", "More books")
    )
    assert responses.calls[0].request.headers["Authorization"] == f"Bearer {KEY}"


@responses.activate
def test_folder_options_list_the_chosen_librarys_folders(tmp_path: Path) -> None:
    """The Folder field lists the chosen library's folders by path with their ids as values."""
    responses.add(responses.GET, f"{BASE}/api/libraries", json=LIBRARIES)
    result = AudiobookshelfSyncPlugin().setting_options(
        "folder", {"base_url": BASE, "library": "lib-more"}, _ctx(tmp_path)
    )
    assert result == SettingOptions(options=("fol-3", "fol-4"), labels=("/more", "/more/extra"))


@responses.activate
def test_options_without_an_address_ask_for_it(tmp_path: Path) -> None:
    """A blank address lists nothing and asks for the address without any request."""
    result = AudiobookshelfSyncPlugin().setting_options("library", {"base_url": ""}, _ctx(tmp_path))
    assert result.options == ()
    assert result.problem
    assert len(responses.calls) == 0


@responses.activate
def test_a_refused_key_is_said_in_the_options_problem(tmp_path: Path) -> None:
    """A 401 answer says the API key was refused, without quoting it."""
    responses.add(responses.GET, f"{BASE}/api/libraries", status=401)
    result = AudiobookshelfSyncPlugin().setting_options(
        "library", {"base_url": BASE}, _ctx(tmp_path)
    )
    assert result.options == ()
    assert "API key" in result.problem
    assert KEY not in result.problem


@responses.activate
def test_connection_names_the_book_libraries(tmp_path: Path) -> None:
    """A reachable server passes the connection test."""
    responses.add(responses.GET, f"{BASE}/api/libraries", json=LIBRARIES)
    ok, message = AudiobookshelfSyncPlugin().test_connection(_ctx(tmp_path))
    assert ok is True
    assert "2" in message
    assert KEY not in message


@responses.activate
def test_connection_reports_an_unreachable_server(tmp_path: Path) -> None:
    """A refused connection fails the test in one plain line."""
    responses.add(responses.GET, f"{BASE}/api/libraries", body=requests.ConnectionError("down"))
    ok, message = AudiobookshelfSyncPlugin().test_connection(_ctx(tmp_path))
    assert ok is False
    assert "abs.test" in message


@responses.activate
def test_an_upload_posts_the_fields_and_the_files_with_overwrite(tmp_path: Path) -> None:
    """The upload carries the book's fields, ``overwrite=1``, the tracks in order and the cover."""
    _answer_check()
    _answer_upload()
    _answer_search(_hit("it1", "Author/Series/Title"))
    _answer_item("it1", "Author/Series/Title", (0.0, 600.0))
    result = AudiobookshelfSyncPlugin().publish_audiobook(_publication(tmp_path), _ctx(tmp_path))
    posts = _calls("POST", "/api/upload")
    assert len(posts) == 1
    assert posts[0].headers["Authorization"] == f"Bearer {KEY}"
    parts = _multipart(posts[0])
    fields = {name: content.decode() for name, filename, content in parts if filename is None}
    assert fields == {
        "library": "lib-books",
        "folder": "fol-1",
        "title": "Title",
        "author": "Author",
        "series": "Series",
        "overwrite": "1",
    }
    files = [(filename, content) for _, filename, content in parts if filename is not None]
    assert files == [
        ("01 - Title.mp3", b"ID3-first"),
        ("02 - Title.mp3", b"ID3-second"),
        ("cover.jpg", b"cover-bytes"),
    ]
    assert result == AudiobookPublished("it1", (0, 600_000))


@responses.activate
def test_a_book_without_a_cover_uploads_only_its_tracks(tmp_path: Path) -> None:
    """An empty ``cover_path`` sends no cover file."""
    _answer_check()
    _answer_upload()
    _answer_search()
    AudiobookshelfSyncPlugin().publish_audiobook(
        _publication(tmp_path, cover_path=""), _ctx(tmp_path)
    )
    files = [f for _, f, _ in _multipart(_calls("POST", "/api/upload")[0]) if f is not None]
    assert files == ["01 - Title.mp3", "02 - Title.mp3"]


@responses.activate
def test_the_lookup_matches_the_item_whose_path_ends_with_author_series_title(
    tmp_path: Path,
) -> None:
    """Among several hits, the item at ``Author/Series/Title`` answers its track starts in ms."""
    _answer_check()
    _answer_upload()
    _answer_search(
        _hit("other", "Someone/Series/Title"),
        _hit("it2", "Author/Series/Title"),
    )
    _answer_item("other", "Someone/Series/Title", (0.0,))
    _answer_item("it2", "Author/Series/Title", (0.0, 600.25, 900.5))
    result = AudiobookshelfSyncPlugin().publish_audiobook(_publication(tmp_path), _ctx(tmp_path))
    assert result == AudiobookPublished("it2", (0, 600_250, 900_500))
    search = _calls("GET", "/api/libraries/lib-books/search")[0]
    assert requests.utils.urlparse(search.url).query == "q=Title"
    expanded = _calls("GET", "/api/items/it2")[0]
    assert requests.utils.urlparse(expanded.url).query == "expanded=1"


@responses.activate
def test_the_lookup_sanitises_the_names_as_the_server_lays_them_out(tmp_path: Path) -> None:
    """A title with characters a folder name cannot hold matches its sanitised folder."""
    _answer_check()
    _answer_upload()
    _answer_search(_hit("it3", "Author/Series/Who is Who"))
    _answer_item("it3", "Author/Series/Who is Who", (0.0,))
    result = AudiobookshelfSyncPlugin().publish_audiobook(
        _publication(tmp_path, title="Who is Who?"), _ctx(tmp_path)
    )
    assert result.item_id == "it3"


@responses.activate
def test_a_book_without_a_series_is_found_at_author_title(tmp_path: Path) -> None:
    """An empty series leaves its folder out of the path."""
    _answer_check()
    _answer_upload()
    _answer_search(_hit("it4", "Author/Title"))
    _answer_item("it4", "Author/Title", (0.0, 10.0))
    result = AudiobookshelfSyncPlugin().publish_audiobook(
        _publication(tmp_path, series=""), _ctx(tmp_path)
    )
    assert result == AudiobookPublished("it4", (0, 10_000))


@responses.activate
def test_an_item_not_found_after_the_tries_answers_an_empty_item_id(tmp_path: Path) -> None:
    """Six empty searches, a check for cancellation between them, then ``item_id == ""``."""
    _answer_check()
    _answer_upload()
    _answer_search()
    ctx = _ctx(tmp_path)
    result = AudiobookshelfSyncPlugin().publish_audiobook(_publication(tmp_path), ctx)
    assert result == AudiobookPublished("", ())
    assert len(_calls("GET", "/api/libraries/lib-books/search")) == plugin.LOOKUP_TRIES == 6
    assert ctx.cancel_checks >= 6


@responses.activate
def test_a_lookup_stops_when_the_item_appears(tmp_path: Path) -> None:
    """The server lists the item on the third try: no more searches follow."""
    _answer_check()
    _answer_upload()
    url = f"{BASE}/api/libraries/lib-books/search"
    _answer_search(url=url)
    _answer_search(url=url)
    _answer_search(_hit("it5", "Author/Series/Title"), url=url)
    _answer_item("it5", "Author/Series/Title", (0.0, 5.0))
    result = AudiobookshelfSyncPlugin().publish_audiobook(_publication(tmp_path), _ctx(tmp_path))
    assert result == AudiobookPublished("it5", (0, 5_000))
    assert len(_calls("GET", "/api/libraries/lib-books/search")) == 3


@responses.activate
def test_without_upload_only_the_lookup_runs(tmp_path: Path) -> None:
    """``upload=False`` posts nothing and looks the item up."""
    _answer_check()
    _answer_search(_hit("it6", "Author/Series/Title"))
    _answer_item("it6", "Author/Series/Title", (0.0, 7.0))
    result = AudiobookshelfSyncPlugin().publish_audiobook(
        _publication(tmp_path, upload=False), _ctx(tmp_path)
    )
    assert _calls("POST", "/api/upload") == []
    assert result == AudiobookPublished("it6", (0, 7_000))


@responses.activate
def test_a_base_url_with_a_sub_path_and_a_trailing_slash_is_honoured(tmp_path: Path) -> None:
    """Every request goes under the sub-path, with no double slash."""
    base = "http://abs.test/audio"
    responses.add(responses.GET, f"{base}/api/libraries", json=LIBRARIES)
    responses.add(responses.POST, f"{base}/api/upload", body="OK")
    responses.add(
        responses.GET,
        f"{base}/api/libraries/lib-books/search",
        json={"book": [_hit("it7", "Author/Series/Title")]},
    )
    responses.add(
        responses.GET,
        f"{base}/api/items/it7",
        json={"id": "it7", "relPath": "Author/Series/Title", "media": {"tracks": []}},
    )
    result = AudiobookshelfSyncPlugin().publish_audiobook(
        _publication(tmp_path), _ctx(tmp_path, base_url=f"{base}/")
    )
    assert result.item_id == "it7"
    assert all("//api" not in call.request.url for call in responses.calls)


@responses.activate
def test_a_server_error_on_upload_is_an_endpoint_error_with_a_plain_message(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """HTTP 500 names the status, quotes no secret, and logs no key."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/api/upload", status=500, body="boom")
    caplog.set_level(logging.DEBUG)
    with pytest.raises(EndpointError) as caught:
        AudiobookshelfSyncPlugin().publish_audiobook(_publication(tmp_path), _ctx(tmp_path))
    assert "500" in str(caught.value)
    assert KEY not in str(caught.value)
    assert KEY not in caplog.text


@responses.activate
def test_a_refused_key_on_upload_holds_the_endpoint(tmp_path: Path) -> None:
    """HTTP 401 holds the endpoint until the credentials are fixed."""
    _answer_check()
    responses.add(responses.POST, f"{BASE}/api/upload", status=401)
    ctx = _ctx(tmp_path)
    with pytest.raises(GenerationHeld) as caught:
        AudiobookshelfSyncPlugin().publish_audiobook(_publication(tmp_path), ctx)
    assert "API key" in caught.value.reason
    assert ctx.circuit.holds


@responses.activate
def test_an_unreachable_server_is_an_endpoint_unreachable(tmp_path: Path) -> None:
    """No answer to the first request raises ``EndpointUnreachable`` for the breaker to count."""
    responses.add(responses.GET, f"{BASE}/api/libraries", body=requests.ConnectionError("down"))
    ctx = _ctx(tmp_path)
    with pytest.raises(EndpointUnreachable):
        AudiobookshelfSyncPlugin().publish_audiobook(_publication(tmp_path), ctx)
    assert ctx.circuit.failed == ["host:abs.test"]


@responses.activate
def test_a_publication_says_what_it_uploaded_and_found(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The upload and the lookup each leave one INFO line naming the book."""
    _answer_check()
    _answer_upload()
    _answer_search(_hit("it8", "Author/Series/Title"))
    _answer_item("it8", "Author/Series/Title", (0.0, 600.0))
    caplog.set_level(logging.INFO)
    AudiobookshelfSyncPlugin().publish_audiobook(_publication(tmp_path), _ctx(tmp_path))
    lines = [(r.levelno, r.getMessage()) for r in caplog.records]
    assert (
        logging.INFO,
        'Audiobook uploaded to Audiobookshelf: "Title" (book_id=b1, 3 file(s))',
    ) in lines
    assert (
        logging.INFO,
        'Audiobookshelf lists "Title" (book_id=b1, item_id=it8, 2 track(s))',
    ) in lines
    assert KEY not in caplog.text


@responses.activate
def test_an_item_not_listed_yet_says_why_the_result_is_empty(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An empty lookup explains itself at INFO, naming the book and the number of tries."""
    _answer_check()
    _answer_search()
    caplog.set_level(logging.INFO)
    AudiobookshelfSyncPlugin().publish_audiobook(
        _publication(tmp_path, upload=False), _ctx(tmp_path)
    )
    assert any(
        r.levelno == logging.INFO
        and r.getMessage()
        == 'Audiobookshelf does not list "Title" (book_id=b1) after 6 tries; looked up again later'
        for r in caplog.records
    )
