"""Kavita's capture of its bookmark: move time, covers, and guarded writes.

The service reports every read as ``SyncResult.capture`` (``RPH-ARCH-3``) and writes a reading
client's place only over a bookmark nobody else moved since the stamp ebookerr read
(``RDG-D4``). Fakes and builders come from ``test_kavita_write_through``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from ebookerr_sdk.spi import ReadPosition
from test_kavita_service import FakeKavita, service
from test_kavita_write_through import _TARGET, _TOC, _client, _view

_NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


class _StampedEchoKavita(FakeKavita):
    """Echoes the last page saved, keeping the bookmark's ``lastModifiedUtc`` like Kavita."""

    def get_progress(self, chapter_id: int) -> dict[str, Any]:
        """Return the canned progress with ``pageNum`` replaced by the last page saved."""
        if self.save_progress_calls:
            return {**self.get_progress_result, "pageNum": self.save_progress_calls[-1][1]}
        return self.get_progress_result


def _stamped(cls: type[FakeKavita], stamp: str, *, page: int = 1) -> FakeKavita:
    """A Kavita fake whose bookmark at *page* carries ``lastModifiedUtc`` *stamp*."""
    client = _client(cls, page=page)
    client.get_progress_result = {"pageNum": page, "lastModifiedUtc": stamp}
    return client


@pytest.mark.parametrize(
    "stamp", ["2026-12-03T08:00:00", "2026-12-03T08:00:00Z"], ids=["naive", "zulu"]
)
def test_the_bookmark_carries_kavitas_stamp(stamp: str) -> None:
    """``lastModifiedUtc`` (naive means UTC) is the bookmark's ``moved_at`` and capture date."""
    client = _stamped(FakeKavita, stamp, page=2)
    svc = service(client, now=lambda: _NOW)

    result = svc.refresh(_view())

    assert result.capture is not None
    assert result.capture.position.captured_at == "2026-12-03T08:00:00+00:00"
    bookmark = svc.read_bookmark("11")
    assert bookmark is not None
    assert bookmark.moved_at == "2026-12-03T08:00:00+00:00"
    assert bookmark.device_id is None
    assert bookmark.device_name is None
    assert bookmark.by_ebookerr is False


@pytest.mark.parametrize(
    ("expected", "status", "saves"),
    [("2026-12-03T07:00:00Z", "newer", 0), ("2026-12-03T08:00:00Z", "written", 1)],
    ids=["expected-older", "expected-equal"],
)
def test_write_through_refuses_a_bookmark_moved_since_expected(
    expected: str, status: str, saves: int
) -> None:
    """A bookmark stored after ``expected`` is left alone; an equal stamp is written."""
    client = _stamped(_StampedEchoKavita, "2026-12-03T08:00:00")

    answer, result = service(client, now=lambda: _NOW).write_position(
        _view(), _TARGET, expected=expected
    )

    assert answer == status
    assert len(client.save_progress_calls) == saves
    assert result is not None
    assert result.capture is not None
    assert "external_progress_modified" in result.fields
    if saves == 0:
        assert result.capture.position.chapter_index == 1


def test_a_marker_set_before_a_newer_server_move_is_not_placed() -> None:
    """``restore_since`` 10:00, Kavita moved at 10:05: no save, marker consumed, capture kept."""
    client = _stamped(FakeKavita, "2026-12-03T10:05:00Z")
    view = _view(restore_since="2026-12-03T10:00:00+00:00")

    result = service(client, now=lambda: _NOW).sync(view, restore_target=_TARGET)

    assert client.save_progress_calls == []
    assert result.restore_attempted is True
    assert result.restore_landed is False
    assert result.capture is not None
    assert result.capture.position.chapter_index == 1


def test_an_unchanged_bookmark_is_still_captured_with_its_covers() -> None:
    """A bookmark equal to the stored position is captured anyway, with its ``covers``."""
    client = _stamped(FakeKavita, "2026-12-03T08:00:00Z", page=2)
    client.book_chapters_result = _TOC
    stored = ReadPosition(
        captured_at="2026-12-03T08:00:00+00:00",
        chapter_index=2,
        chapter_progress=0.0,
        chapter_title="Ch 2",
        total_chapters=3,
        chapter_key="Ch 2",
    )

    result = service(client, now=lambda: _NOW).refresh(_view(read_position=stored))

    assert result.capture is not None
    assert result.capture.covers is not None
