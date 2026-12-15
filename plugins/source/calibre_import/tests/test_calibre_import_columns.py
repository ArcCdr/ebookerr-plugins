"""Tests for the Calibre import Source's custom columns: each becomes the column JSON the core reads."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from calibre_import.plugin import CalibreImportPlugin
from ebookerr_sdk.testing import FakeContext

_BOOKS = (
    "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL DEFAULT 'Unknown', sort TEXT, "
    "timestamp TIMESTAMP, pubdate TIMESTAMP, series_index REAL NOT NULL DEFAULT 1.0, "
    "author_sort TEXT, path TEXT NOT NULL DEFAULT '', uuid TEXT, has_cover BOOL DEFAULT 0, "
    "last_modified TIMESTAMP)"
)
_RELATIONS = [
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
    "CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT NOT NULL, "
    "name TEXT NOT NULL, datatype TEXT NOT NULL, mark_for_delete BOOL DEFAULT 0, "
    "editable BOOL DEFAULT 1, display TEXT DEFAULT '{}', is_multiple BOOL DEFAULT 0, "
    "normalized BOOL NOT NULL)",
]
_STAMP = "2024-03-05 10:20:30+00:00"
_NORMALIZED_TYPES = {"text": "TEXT", "series": "TEXT", "enumeration": "TEXT", "rating": "INTEGER"}
_PLAIN_TYPES = {
    "bool": "BOOL",
    "int": "INTEGER",
    "float": "REAL",
    "datetime": "TIMESTAMP",
    "comments": "TEXT",
}


def _add_column(
    con: sqlite3.Connection,
    column_id: int,
    label: str,
    datatype: str,
    *,
    name: str | None = None,
    multiple: bool = False,
    display: str = "{}",
) -> None:
    """Declare custom column *column_id* and create its table(s) the way Calibre does."""
    normalized = datatype in _NORMALIZED_TYPES
    con.execute(
        "INSERT INTO custom_columns (id, label, name, datatype, display, is_multiple, normalized) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (column_id, label, name or label.title(), datatype, display, int(multiple), normalized),
    )
    if normalized:
        con.execute(
            f"CREATE TABLE custom_column_{column_id} "  # noqa: S608
            f"(id INTEGER PRIMARY KEY, value {_NORMALIZED_TYPES[datatype]} NOT NULL)"
        )
        con.execute(
            f"CREATE TABLE books_custom_column_{column_id}_link "
            "(id INTEGER PRIMARY KEY, book INTEGER NOT NULL, value INTEGER NOT NULL, extra REAL)"
        )
    else:
        con.execute(
            f"CREATE TABLE custom_column_{column_id} "
            f"(id INTEGER PRIMARY KEY, book INTEGER, value {_PLAIN_TYPES[datatype]})"
        )


def _link(
    con: sqlite3.Connection, column_id: int, book: int, values: list[Any], extra: float | None = None
) -> None:
    """Give *book* the normalized *values* of column *column_id*, in link order."""
    for value in values:
        cursor = con.execute(f"INSERT INTO custom_column_{column_id} (value) VALUES (?)", (value,))  # noqa: S608
        con.execute(
            f"INSERT INTO books_custom_column_{column_id}_link (book, value, extra) "  # noqa: S608
            "VALUES (?, ?, ?)",
            (book, cursor.lastrowid, extra),
        )


def _plain(con: sqlite3.Connection, column_id: int, book: int, value: Any) -> None:
    """Give *book* the *value* of the non-normalized column *column_id*."""
    con.execute(
        f"INSERT INTO custom_column_{column_id} (book, value) VALUES (?, ?)",  # noqa: S608
        (book, value),
    )


def _library(folder: Path) -> Path:
    """Create a two-book library with nine custom columns, a read column and a composite one."""
    con = sqlite3.connect(folder / "metadata.db")
    for statement in [_BOOKS, *_RELATIONS]:
        con.execute(statement)
    for n in (1, 2):
        con.execute(
            "INSERT INTO books (id, title, path, pubdate, last_modified) VALUES (?, ?, ?, ?, ?)",
            (n, f"Book {n}", f"Au/Book {n} ({n})", _STAMP, _STAMP),
        )
    _add_column(con, 1, "mood", "text", name="Mood")
    _add_column(con, 2, "genres", "text", name="Genres", multiple=True)
    _add_column(con, 3, "shelf", "series", name="Shelf")
    _add_column(con, 4, "owned", "bool", name="Owned")
    _add_column(con, 5, "pages", "int", name="Pages")
    _add_column(con, 6, "score", "rating", name="Score")
    _add_column(con, 7, "read_on", "datetime", name="Read on")
    _add_column(con, 8, "notes", "comments", name="Notes")
    _add_column(
        con, 9, "state", "enumeration", name="State", display='{"enum_values": ["new", "done"]}'
    )
    _add_column(con, 10, "read", "bool", name="Read")
    con.execute(
        "INSERT INTO custom_columns (id, label, name, datatype, normalized) "
        "VALUES (11, 'blend', 'Blend', 'composite', 0)"
    )
    _link(con, 1, 1, ["Calm"])
    _link(con, 2, 1, ["Fantasy", "Epic"])
    _link(con, 3, 1, ["Saga"], extra=3.0)
    _plain(con, 4, 1, 1)
    _plain(con, 5, 1, 320)
    _link(con, 6, 1, [8])
    _plain(con, 7, 1, _STAMP)
    _plain(con, 8, 1, "<p>Fine.</p>")
    _link(con, 9, 1, ["done"])
    _plain(con, 10, 1, 1)
    con.commit()
    con.close()
    return folder


def _columns(folder: Path) -> list[dict[str, dict[str, Any]]]:
    """List the library and return each item's ``columns``, in book order."""
    ctx = FakeContext(settings={"library_folder": str(folder), "read_column": "#read"})
    return [dict(item.columns) for item in CalibreImportPlugin().list_library(ctx)]


def test_each_kind_of_custom_column_becomes_its_json(tmp_path: Path) -> None:
    columns = _columns(_library(tmp_path))[0]
    assert set(columns) == {
        "#mood",
        "#genres",
        "#shelf",
        "#owned",
        "#pages",
        "#score",
        "#read_on",
        "#notes",
        "#state",
    }
    assert columns["#mood"]["name"] == "Mood"
    assert columns["#mood"]["datatype"] == "text"
    assert columns["#mood"]["#value#"] == "Calm"
    assert columns["#genres"]["#value#"] == ["Fantasy", "Epic"]
    assert columns["#shelf"]["#value#"] == "Saga"
    assert columns["#shelf"]["#extra#"] == 3.0
    assert columns["#owned"]["#value#"] is True
    assert columns["#pages"]["#value#"] == 320
    assert columns["#score"]["#value#"] == 8
    assert isinstance(columns["#read_on"]["#value#"], str)
    assert columns["#read_on"]["#value#"].startswith("2024-03-05T10:20:30")
    assert columns["#notes"]["#value#"] == "<p>Fine.</p>"
    assert columns["#state"]["#value#"] == "done"
    assert columns["#state"]["display"]["enum_values"] == ["new", "done"]
    assert {label for label, col in columns.items() if col["is_multiple"]} == {"#genres"}


def test_the_read_column_and_composite_columns_are_left_out(tmp_path: Path) -> None:
    columns = _columns(_library(tmp_path))[0]
    assert "#read" not in columns
    assert "#blend" not in columns


def test_a_book_without_a_value_has_no_key(tmp_path: Path) -> None:
    columns = _columns(_library(tmp_path))
    assert "#mood" in columns[0]
    assert "#mood" not in columns[1]
    assert columns[1] == {}
