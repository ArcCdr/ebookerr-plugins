"""Tests for the read-state check's log lines: the marker is logged by its time and id count.

A live read-state marker holds the id of every book at its newest instant (``LIB-D14``), so
thousands of ids made one DEBUG line tens of thousands of characters long, which the host drops
with a WARNING each time. The lines name the marker's instant and the number of ids instead.
"""

from __future__ import annotations

import logging

import pytest
from test_komga_service import FakeKomga, _read, service

_KOMGA_LOGGER = "komga_sync.service"
_INSTANT = "2026-12-08T10:00:00+00:00"


def test_a_large_marker_is_logged_by_its_time_and_count(caplog: pytest.LogCaptureFixture) -> None:
    """A marker of 3 000 ids is logged as its instant and a count, never as itself."""
    marker = f"{_INSTANT}|" + ",".join(f"BOOK{n:05d}" for n in range(3_000))
    client = FakeKomga()
    client.progress_pages = [[_read("OLD", "2026-12-01T00:00:00Z")]]
    svc = service(client, library_id="L1")
    with caplog.at_level(logging.DEBUG, logger=_KOMGA_LOGGER):
        svc.read_state_changes(marker)
    messages = [r.getMessage() for r in caplog.records if r.name == _KOMGA_LOGGER]
    assert messages
    assert all(len(message) < 200 for message in messages)
    assert (
        "Komga live read state: 0 book(s) changed since 2026-12-08T10:00:00+00:00"
        " (3000 id(s) at that instant)"
    ) in messages


def test_an_unreadable_marker_is_logged_by_its_length(caplog: pytest.LogCaptureFixture) -> None:
    """An unreadable marker is logged by its length, never as itself."""
    client = FakeKomga()
    client.progress_pages = [[_read("B1", "2026-12-01T00:00:00Z")]]
    svc = service(client, library_id="L1")
    with caplog.at_level(logging.DEBUG, logger=_KOMGA_LOGGER):
        svc.read_state_changes("x" * 5_000)
    messages = [r.getMessage() for r in caplog.records if r.name == _KOMGA_LOGGER]
    assert all(len(message) < 200 for message in messages)
    assert (
        "Komga live read state: a marker of 5000 character(s) is unreadable; new baseline"
    ) in messages
