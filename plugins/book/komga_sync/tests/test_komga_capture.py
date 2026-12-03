"""Komga's capture of its bookmark: device, ebookerr's echo, move time, and guarded writes.

The service reports every read as ``SyncResult.capture`` (``RPH-ARCH-3``) and writes a reading
client's place only over a bookmark nobody else moved since the stamp ebookerr read (``RDG-D4``).
Fakes and builders come from ``test_komga_service``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from ebookerr_sdk.spi import BookView, ExternalLink, ReadPosition
from ebookerr_sdk.testing import make_book_view
from test_komga_service import (
    MATCHING_BOOK_METADATA,
    MATCHING_SERIES_METADATA,
    FakeKomga,
    _chapters,
    komga_book,
    service,
)

_TABLE = _chapters(
    ("file0001.xhtml", "Sample Beta - Ch 1"), ("file0002.xhtml", "Sample Beta - Ch 2")
)
_TARGET = ReadPosition(
    captured_at="2026-12-03T12:00:00+00:00",
    chapter_index=2,
    chapter_progress=0.5,
    chapter_title="Sample Beta - Ch 2",
    chapter_href="file0002.xhtml",
    total_chapters=2,
    chapter_key="file0002.xhtml",
)
_NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


class _StoredKomga(FakeKomga):
    """A Komga that keeps one progression: every read returns it, every PUT replaces it."""

    def __init__(self, stored: dict[str, Any]) -> None:
        """Hold *stored* as the book's bookmark."""
        super().__init__()
        self.stored = stored

    def get_progression(self, komga_book_id: str) -> dict[str, Any]:
        """Return the stored progression."""
        self.get_progression_call_count += 1
        return self.stored

    def put_progression(self, komga_book_id: str, progression: dict[str, Any]) -> bool:
        """Record the PUT and, when accepted, make it the stored progression."""
        ok = super().put_progression(komga_book_id, progression)
        if ok:
            self.stored = progression
        return ok


def _progression(
    href: str = "OEBPS/file0002.xhtml",
    *,
    modified: str = "2026-12-03T09:00:00Z",
    device: dict[str, Any] | None = None,
    progression: float = 0.5,
) -> dict[str, Any]:
    """A Komga progression envelope at *href*, written by *device* at *modified*."""
    envelope: dict[str, Any] = {
        "modified": modified,
        "locator": {"href": href, "locations": {"progression": progression}},
    }
    if device is not None:
        envelope["device"] = device
    return envelope


def _client(stored: dict[str, Any], *, last_modified: str = "2026-12-03T09:00:00Z") -> _StoredKomga:
    """A linked Komga book read at *last_modified*, holding *stored* as its bookmark."""
    client = _StoredKomga(stored)
    client.book = komga_book(
        pages=14, read={"page": 5, "completed": False, "lastModified": last_modified}
    )
    return client


def _view(**overrides: Any) -> BookView:
    """A book linked to Komga item KB1 whose chapter table matches POSITIONS_FIXTURE."""
    fields: dict[str, Any] = {
        "book_id": "b1",
        "title": "Sample Beta",
        "external": ExternalLink(provider="komga", item_id="KB1"),
        "chapter_table": _TABLE,
    }
    fields.update(overrides)
    return make_book_view(**fields)


def test_a_progression_written_by_ebookerr_is_flagged() -> None:
    """A progression whose device id is ``ebookerr`` is ebookerr's own echo: ``by_ebookerr``."""
    client = _client(_progression(device={"id": "ebookerr", "name": "ebookerr"}))

    result = service(client).refresh(_view())

    assert result.capture is not None
    assert result.capture.by_ebookerr is True
    assert result.capture.device_id == "ebookerr"


def test_the_capture_names_komgas_device() -> None:
    """The progression's device id and name travel on the capture; it is not ebookerr's."""
    client = _client(_progression(device={"id": "d9", "name": "iPad"}))

    result = service(client).refresh(_view())

    assert result.capture is not None
    assert result.capture.device_id == "d9"
    assert result.capture.device_name == "iPad"
    assert result.capture.by_ebookerr is False


@pytest.mark.parametrize(
    ("modified", "last_modified", "expected"),
    [
        ("2026-12-01T20:00:00Z", "2026-12-03T08:00:00Z", "2026-12-01T20:00:00+00:00"),
        ("2026-12-03T09:30:00Z", "2026-12-03T08:00:00Z", "2026-12-03T08:00:00+00:00"),
    ],
    ids=["offline-upload-keeps-its-own-time", "modified-after-receipt-is-capped"],
)
def test_an_offline_upload_keeps_its_move_time(
    modified: str, last_modified: str, expected: str
) -> None:
    """The move's time is the progression's ``modified``, never after Komga's receipt."""
    client = _client(
        _progression(modified=modified, device={"id": "d9", "name": "iPad"}),
        last_modified=last_modified,
    )

    result = service(client, now=lambda: _NOW).refresh(_view())

    assert result.capture is not None
    assert result.capture.position.captured_at == expected


@pytest.mark.parametrize(
    ("device_id", "status", "puts"),
    [("d9", "newer", 0), ("ebookerr", "written", 1)],
    ids=["moved-by-another-device", "moved-only-by-ebookerr"],
)
def test_write_through_refuses_a_bookmark_moved_since_expected(
    device_id: str, status: str, puts: int
) -> None:
    """A bookmark stored after ``expected`` by someone else is left alone and read back."""
    client = _client(
        _progression("OEBPS/file0001.xhtml", device={"id": device_id, "name": device_id}),
        last_modified="2026-12-03T09:00:00Z",
    )

    answer, result = service(client, now=lambda: _NOW).write_position(
        _view(), _TARGET, expected="2026-12-03T08:00:00Z"
    )

    assert answer == status
    assert len(client.put_progressions) == puts
    assert result is not None
    assert result.capture is not None
    assert "external_progress_modified" in result.fields
    if puts == 0:
        assert result.capture.position.chapter_index == 1
        assert result.capture.device_id == "d9"


def test_a_write_stamps_after_a_clock_that_runs_ahead() -> None:
    """A stored ``modified`` ahead of ebookerr's clock is passed by one millisecond, not 409'd."""
    ahead = _NOW + timedelta(minutes=5)
    client = _client(
        _progression(
            "OEBPS/file0001.xhtml",
            modified=ahead.isoformat(),
            device={"id": "ebookerr", "name": "ebookerr"},
        ),
        last_modified="2026-12-03T09:00:00Z",
    )

    status, _ = service(client, now=lambda: _NOW).write_position(_view(), _TARGET)

    assert status == "written"
    _, payload = client.put_progressions[0]
    stamped = datetime.fromisoformat(payload["modified"])
    assert stamped == ahead + timedelta(milliseconds=1)
    assert stamped.utcoffset() == timedelta(0)


def test_a_marker_set_before_a_newer_server_move_is_not_placed() -> None:
    """``restore_since`` 10:00, Komga moved at 10:05 by another device: no PUT, marker consumed."""
    client = _client(
        _progression(
            "OEBPS/file0001.xhtml",
            modified="2026-12-03T10:05:00Z",
            device={"id": "d9", "name": "iPad"},
        ),
        last_modified="2026-12-03T10:05:00Z",
    )
    client.find_results = ["KB1"]
    client.book = {
        **komga_book(
            metadata=MATCHING_BOOK_METADATA,
            read={"page": 5, "completed": False, "lastModified": "2026-12-03T10:05:00Z"},
        )
    }
    client.series = {"metadata": MATCHING_SERIES_METADATA}
    view = _view(output_filename="book.epub", restore_since="2026-12-03T10:00:00+00:00")

    result = service(client, now=lambda: _NOW).sync(view, restore_target=_TARGET)

    assert client.put_progressions == []
    assert result.restore_attempted is True
    assert result.capture is not None
    assert result.capture.device_id == "d9"
    assert result.capture.position.chapter_index == 1


def test_an_unchanged_bookmark_is_still_captured() -> None:
    """A bookmark equal to the stored position is captured anyway: the core decides about it."""
    client = _client(_progression("OEBPS/file0002.xhtml", device={"id": "d9", "name": "iPad"}))
    stored = ReadPosition(
        captured_at="2026-12-03T09:00:00+00:00",
        chapter_index=2,
        chapter_progress=0.5,
        chapter_title="Sample Beta - Ch 2",
        chapter_href="file0002.xhtml",
        total_chapters=2,
        chapter_key="file0002.xhtml",
    )

    result = service(client).refresh(_view(read_position=stored))

    assert result.capture is not None
    assert result.capture.position.chapter_index == 2
