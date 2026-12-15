"""Tests for the Calibre library import Source: what it lists, and that it never writes."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest
from calibre_import.plugin import CalibreImportPlugin
from ebookerr_sdk.testing import FakeContext

_SCHEMA = [
    "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT 'Unknown', sort TEXT, "
    "timestamp TIMESTAMP, pubdate TIMESTAMP, series_index REAL NOT NULL DEFAULT 1.0, "
    "author_sort TEXT, path TEXT NOT NULL DEFAULT '', uuid TEXT, has_cover BOOL DEFAULT 0, "
    "last_modified TIMESTAMP)",
    "CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL, sort TEXT, "
    "link TEXT NOT NULL DEFAULT '')",
    "CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, "
    "author INTEGER NOT NULL)",
    "CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT NOT NULL, sort TEXT)",
    "CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, "
    "series INTEGER NOT NULL)",
    "CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT NOT NULL)",
    "CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, "
    "tag INTEGER NOT NULL)",
    "CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, sort TEXT)",
    "CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, "
    "publisher INTEGER NOT NULL)",
    "CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT NOT NULL)",
    "CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, "
    "lang_code INTEGER NOT NULL, item_order INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, "
    "type TEXT NOT NULL DEFAULT 'isbn', val TEXT NOT NULL)",
    "CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, text TEXT NOT NULL)",
    "CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER)",
    "CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, "
    "rating INTEGER NOT NULL)",
    "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT NOT NULL, "
    "uncompressed_size INTEGER NOT NULL, name TEXT NOT NULL)",
    "CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT NOT NULL, name TEXT NOT NULL, "
    "datatype TEXT NOT NULL, mark_for_delete BOOL DEFAULT 0, editable BOOL DEFAULT 1, "
    "display TEXT DEFAULT '{}', is_multiple BOOL DEFAULT 0, normalized BOOL NOT NULL)",
]

_STAMP = "2024-03-05 10:20:30+00:00"


def _make_library(folder: Path, *, books: int = 1) -> sqlite3.Connection:
    """Create *folder*/metadata.db with Calibre's tables and *books* bare books; return it open."""
    folder.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(folder / "metadata.db")
    for statement in _SCHEMA:
        con.execute(statement)
    for n in range(1, books + 1):
        con.execute(
            "INSERT INTO books (id, title, path, pubdate, last_modified) VALUES (?, ?, ?, ?, ?)",
            (n, f"Book {n}", f"Au/Book {n} ({n})", _STAMP, _STAMP),
        )
    con.commit()
    return con


def _add_alpha(folder: Path) -> None:
    """Fill book 1 as "Alpha" with every relation, two formats and a cover on disk."""
    con = _make_library(folder, books=0)
    con.execute(
        "INSERT INTO books (id, title, path, series_index, pubdate, has_cover, last_modified) "
        "VALUES (1, 'Alpha', 'Ada Venn/Alpha (1)', 2.0, ?, 1, ?)",
        (_STAMP, _STAMP),
    )
    con.executemany(
        "INSERT INTO authors (id, name) VALUES (?, ?)", [(1, "Ada Venn"), (2, "Bo Lee")]
    )
    con.executemany("INSERT INTO books_authors_link (book, author) VALUES (1, ?)", [(1,), (2,)])
    con.execute("INSERT INTO series (id, name) VALUES (1, 'Saga')")
    con.execute("INSERT INTO books_series_link (book, series) VALUES (1, 1)")
    con.executemany("INSERT INTO tags (id, name) VALUES (?, ?)", [(1, "magic"), (2, "quest")])
    con.executemany("INSERT INTO books_tags_link (book, tag) VALUES (1, ?)", [(1,), (2,)])
    con.execute("INSERT INTO publishers (id, name) VALUES (1, 'Pub')")
    con.execute("INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1)")
    con.execute("INSERT INTO languages (id, lang_code) VALUES (1, 'eng')")
    con.execute("INSERT INTO books_languages_link (book, lang_code, item_order) VALUES (1, 1, 0)")
    con.execute("INSERT INTO identifiers (book, type, val) VALUES (1, 'isbn', '9780000000000')")
    con.execute("INSERT INTO comments (book, text) VALUES (1, '<p>Short.</p>')")
    con.execute("INSERT INTO ratings (id, rating) VALUES (1, 8)")
    con.execute("INSERT INTO books_ratings_link (book, rating) VALUES (1, 1)")
    con.executemany(
        "INSERT INTO data (book, format, uncompressed_size, name) "
        "VALUES (1, ?, 10, 'Alpha - Ada Venn')",
        [("EPUB",), ("MOBI",)],
    )
    con.commit()
    con.close()
    book = folder / "Ada Venn" / "Alpha (1)"
    book.mkdir(parents=True)
    for name in ("Alpha - Ada Venn.epub", "Alpha - Ada Venn.mobi", "cover.jpg"):
        (book / name).write_bytes(b"x")


def _add_read_column(folder: Path, *, book1: bool, book2: bool) -> None:
    """Add a yes/no custom column labelled ``read`` (id 1) with a value per book."""
    con = sqlite3.connect(folder / "metadata.db")
    con.execute(
        "INSERT INTO custom_columns (id, label, name, datatype, normalized) "
        "VALUES (1, 'read', 'Read', 'bool', 0)"
    )
    con.execute("CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, book INTEGER, value BOOL)")
    con.executemany(
        "INSERT INTO custom_column_1 (book, value) VALUES (?, ?)",
        [(1, int(book1)), (2, int(book2))],
    )
    con.commit()
    con.close()


def _ctx(folder: Path | str, read_column: str = "#read") -> FakeContext:
    """A context carrying the plugin's two settings."""
    return FakeContext(settings={"library_folder": str(folder), "read_column": read_column})


def test_a_book_lists_its_details_files_and_cover(tmp_path: Path) -> None:
    _add_alpha(tmp_path)
    items = CalibreImportPlugin().list_library(_ctx(tmp_path))
    assert len(items) == 1
    item = items[0]
    assert item.origin_key == "1"
    assert item.fields["title"] == "Alpha"
    assert item.fields["author"] == "Ada Venn & Bo Lee"
    assert item.fields["series"] == "Saga"
    assert item.fields["series_index"] == 2.0
    assert item.fields["tags"] == "magic, quest"
    assert item.fields["publisher"] == "Pub"
    assert item.fields["language"] == "English"
    assert item.fields["description"] == "Short."
    assert item.fields["identifiers"] == "isbn:9780000000000"
    assert item.fields["rating"] == 4
    assert item.fields["date_published"].startswith("2024-03-05")
    assert [f.format for f in item.files] == ["epub", "mobi"]
    assert all(f.path.startswith(str(tmp_path)) for f in item.files)
    assert item.files[0].path == str(tmp_path / "Ada Venn" / "Alpha (1)" / "Alpha - Ada Venn.epub")
    assert item.cover_path is not None
    assert item.cover_path.endswith("cover.jpg")
    assert item.modified is not None
    assert item.modified.startswith("2024-03-05T10:20:30")
    assert item.columns == {}


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        pytest.param("eng", "English", id="eng"),
        pytest.param("fra", "French", id="fra"),
        pytest.param("zzz", "zzz", id="unknown"),
        pytest.param(None, None, id="none"),
    ],
)
def test_the_language_is_stored_as_a_display_name(
    tmp_path: Path, code: str | None, expected: str | None
) -> None:
    con = _make_library(tmp_path, books=1)
    if code is not None:
        con.execute("INSERT INTO languages (id, lang_code) VALUES (1, ?)", (code,))
        con.execute(
            "INSERT INTO books_languages_link (book, lang_code, item_order) VALUES (1, 1, 0)"
        )
        con.commit()
    con.close()
    (item,) = CalibreImportPlugin().list_library(_ctx(tmp_path))
    if expected is None:
        assert "language" not in item.fields
    else:
        assert item.fields["language"] == expected


def test_the_read_column_marks_books_read(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _make_library(tmp_path, books=2).close()
    _add_read_column(tmp_path, book1=True, book2=False)
    plugin = CalibreImportPlugin()
    assert [i.read for i in plugin.list_library(_ctx(tmp_path))] == [True, False]
    assert [i.read for i in plugin.list_library(_ctx(tmp_path, read_column=""))] == [False, False]
    with caplog.at_level(logging.WARNING):
        items = plugin.list_library(_ctx(tmp_path, read_column="#nope"))
    assert [i.read for i in items] == [False, False]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "#nope" in warnings[0].getMessage()


def test_calibre_no_date_is_no_publication_date(tmp_path: Path) -> None:
    con = _make_library(tmp_path)
    con.execute("UPDATE books SET pubdate = '0101-01-01 00:00:00+00:00'")
    con.commit()
    con.close()
    (item,) = CalibreImportPlugin().list_library(_ctx(tmp_path))
    assert "date_published" not in item.fields


def test_the_test_button_reports_the_library(tmp_path: Path) -> None:
    library = tmp_path / "lib"
    _make_library(library, books=2).close()
    empty = tmp_path / "empty"
    empty.mkdir()
    plugin = CalibreImportPlugin()
    assert plugin.test_connection(_ctx(library)) == (True, f"2 books in {library}.")
    assert plugin.test_connection(_ctx(empty)) == (False, f"No metadata.db in {empty}.")
    assert plugin.test_connection(_ctx("")) == (False, "Set the Calibre library folder.")


def test_a_locked_database_says_so(tmp_path: Path) -> None:
    _make_library(tmp_path).close()
    holder = sqlite3.connect(tmp_path / "metadata.db", isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        ok, message = CalibreImportPlugin().test_connection(_ctx(tmp_path))
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert ok is False
    assert message == "The database is locked by Calibre — close Calibre or use a copy."


def _snapshot(folder: Path) -> dict[str, tuple[bytes, int]]:
    """Every file under *folder* with its bytes and mtime."""
    return {
        str(p): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def test_the_plugin_never_writes_the_library(tmp_path: Path) -> None:
    _add_alpha(tmp_path)
    _add_read_column(tmp_path, book1=True, book2=False)
    before = _snapshot(tmp_path)
    folders_before = sorted(p.name for p in tmp_path.iterdir())
    plugin = CalibreImportPlugin()
    plugin.list_library(_ctx(tmp_path))
    plugin.test_connection(_ctx(tmp_path))
    assert _snapshot(tmp_path) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == folders_before


def test_it_claims_no_url() -> None:
    assert CalibreImportPlugin().claims("https://example.test/book") is False
