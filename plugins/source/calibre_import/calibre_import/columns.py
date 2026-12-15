"""Calibre's custom columns as the user-metadata JSON the core reads from an EPUB.

``read_columns`` turns every custom column of a library's ``metadata.db`` into the shape Calibre
embeds in an EPUB (``calibre:user_metadata``): per ``"#label"`` a dict with ``name``,
``datatype``, ``is_multiple``, ``display``, ``"#value#"`` and ``"#extra#"`` (a series column's
number). The core maps those into user columns; this module only reads and shapes them.

One query is run per column, for the whole library. Table names are built from the integer
``custom_columns.id`` only — never from settings or text.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from typing import Any

__all__ = ["read_columns"]

_MIN_REAL_YEAR = 1000
"""A date with a year below this is Calibre's "no date" (it stores year 101)."""

_NORMALIZED = frozenset({"text", "series", "enumeration", "rating"})
"""Datatypes Calibre stores in a value table joined by a link table."""

_MULTIPLE = {"cache_to_list": "|", "ui_to_list": ",", "list_to_ui": ", "}
"""The ``is_multiple`` JSON Calibre writes for a list-valued column."""

_SKIPPED = "composite"
"""The datatype of a computed column: it holds no stored value, so it is not imported."""


def _date(stamp: Any) -> str | None:
    """Return a Calibre timestamp as ISO-8601; ``None`` for no date or an unreadable one."""
    if not isinstance(stamp, str):
        return None
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return None if parsed.year < _MIN_REAL_YEAR else parsed.isoformat()


def _normalized_values(
    con: sqlite3.Connection, column_id: int, multiple_text: bool
) -> dict[int, tuple[Any, float | None]]:
    """Read a normalized column: ``{book: (value, extra)}``; a multiple text value is a list."""
    table = f"custom_column_{column_id}"
    link = f"books_custom_column_{column_id}_link"
    found: dict[int, tuple[Any, float | None]] = {}
    rows = con.execute(
        f"SELECT l.book, v.value, l.extra FROM {link} l "  # noqa: S608 - table names from integer ids
        f"JOIN {table} v ON v.id = l.value ORDER BY l.id"
    )
    grouped: dict[int, list[Any]] = defaultdict(list)
    for book, value, extra in rows:
        if multiple_text:
            grouped[book].append(value)
        else:
            found.setdefault(book, (value, extra))
    for book, values in grouped.items():
        found[book] = (values, None)
    return found


def _plain_values(
    con: sqlite3.Connection, column_id: int, datatype: str
) -> dict[int, tuple[Any, float | None]]:
    """Read a non-normalized column: ``{book: (value, None)}``; a NULL value is no value."""
    found: dict[int, tuple[Any, float | None]] = {}
    rows = con.execute(
        f"SELECT book, value FROM custom_column_{column_id} "  # noqa: S608 - integer id
        "WHERE book IS NOT NULL AND value IS NOT NULL ORDER BY id"
    )
    for book, value in rows:
        if datatype == "bool":
            value = bool(value)
        elif datatype == "datetime":
            value = _date(value)
        found.setdefault(book, (value, None))
    return found


def read_columns(
    con: sqlite3.Connection, *, skip_label: str
) -> dict[int, dict[str, dict[str, Any]]]:
    """Read every custom column of the library as per-book user-metadata JSON.

    Columns marked for delete, the column labelled *skip_label* (the read column, which becomes
    the item's read flag) and ``composite`` columns are left out. A book with no value for a
    column has no key for it.

    Args:
        con: The open library (``metadata.db``).
        skip_label: The read column's label without ``#``; empty for none.

    Returns:
        ``{book_id: {"#<label>": column JSON}}`` — the JSON holds ``name``, ``datatype``,
        ``is_multiple``, ``display``, ``"#value#"`` and ``"#extra#"``.

    Raises:
        sqlite3.Error: A column's table cannot be read.
    """
    out: dict[int, dict[str, dict[str, Any]]] = defaultdict(dict)
    columns = con.execute(
        "SELECT id, label, name, datatype, display, is_multiple FROM custom_columns "
        "WHERE COALESCE(mark_for_delete, 0) = 0 ORDER BY id"
    ).fetchall()
    for column_id, label, name, datatype, display, is_multiple in columns:
        if label == skip_label or datatype == _SKIPPED:
            continue
        column_id = int(column_id)
        if datatype in _NORMALIZED:
            values = _normalized_values(con, column_id, bool(is_multiple) and datatype == "text")
        else:
            values = _plain_values(con, column_id, datatype)
        for book, (value, extra) in values.items():
            out[book][f"#{label}"] = {
                "name": name,
                "datatype": datatype,
                "is_multiple": dict(_MULTIPLE) if is_multiple else {},
                "display": json.loads(display or "{}"),
                "#value#": value,
                "#extra#": extra,
            }
    return dict(out)
