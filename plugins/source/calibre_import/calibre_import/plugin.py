"""CalibreImportPlugin — lists the books of a Calibre library mounted read-only.

An importer Source (``[roles.importer]``, SPI 4.5): it reads Calibre's ``metadata.db`` and lists
every book as an ``ImportItem`` — its details, files, cover and whether it is marked read — for
the core to import. It claims no URL and downloads nothing. The database is opened with SQLite's
``mode=ro``, so nothing the plugin does can change the library.

Each relation (authors, tags, formats, …) is read with one query for the whole library and
grouped in memory, never one query per book.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ebookerr_sdk.domain.authors import join_authors
from ebookerr_sdk.domain.epub_metadata import language_name
from ebookerr_sdk.domain.metadata import format_identifiers, sanitize_multiline
from ebookerr_sdk.spi import (
    BookPatch,
    BookView,
    ImportFile,
    ImportItem,
    PluginContext,
    SettingsSchema,
    SourcePullError,
)
from ebookerr_sdk.spi.manifest import package_manifest

from .columns import read_columns

__all__ = ["CalibreImportPlugin"]

logger = logging.getLogger(__name__)

ISO_639_2_TO_1: dict[str, str] = {
    "eng": "en",
    "fra": "fr",
    "fre": "fr",
    "deu": "de",
    "ger": "de",
    "spa": "es",
    "ita": "it",
    "por": "pt",
    "nld": "nl",
    "dut": "nl",
    "rus": "ru",
    "jpn": "ja",
    "zho": "zh",
    "chi": "zh",
    "kor": "ko",
    "pol": "pl",
    "swe": "sv",
    "dan": "da",
    "nor": "no",
    "nob": "nb",
    "fin": "fi",
    "ces": "cs",
    "cze": "cs",
    "hun": "hu",
    "tur": "tr",
    "ara": "ar",
    "heb": "he",
    "ell": "el",
    "gre": "el",
    "ukr": "uk",
    "cat": "ca",
}
"""Calibre's three-letter language codes (ISO 639-2) mapped to ebookerr's two-letter ones."""

_MIN_REAL_YEAR = 1000
"""A publication year below this is Calibre's "no date" (it stores year 101)."""

_NO_FOLDER = "Set the Calibre library folder."
"""What the user is told when the library folder setting is blank."""


def _database(folder: Path) -> Path:
    """Return the path of the library's ``metadata.db``."""
    return folder / "metadata.db"


def _open(folder: Path) -> sqlite3.Connection:
    """Open the library's ``metadata.db`` read-only.

    Args:
        folder: The Calibre library folder.

    Returns:
        A connection whose rows are ``sqlite3.Row``; SQLite itself refuses every write on it.

    Raises:
        sqlite3.Error: The database cannot be opened.
    """
    uri = f"file:{quote(str(_database(folder)))}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    return con


def _iso(stamp: Any) -> datetime | None:
    """Parse a Calibre timestamp (``2024-03-05 10:20:30+00:00``); ``None`` when unreadable."""
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return None


def _grouped(con: sqlite3.Connection, sql: str) -> dict[int, list[tuple[Any, ...]]]:
    """Run a ``(book, value, …)`` query and group the other columns by book, in row order."""
    out: dict[int, list[tuple[Any, ...]]] = defaultdict(list)
    for row in con.execute(sql):
        out[row[0]].append(tuple(row[1:]))
    return out


def _values(grouped: dict[int, list[tuple[Any, ...]]], book_id: int) -> list[Any]:
    """Return the first column of every row grouped under *book_id*, in row order."""
    return [row[0] for row in grouped.get(book_id, [])]


_BOOKS_QUERY = (
    "SELECT id, title, path, series_index, pubdate, has_cover, last_modified FROM books ORDER BY id"
)
"""The one query that lists the books themselves."""

_RELATION_QUERIES = {
    "authors": (
        "SELECT l.book, a.name FROM books_authors_link l "
        "JOIN authors a ON a.id = l.author ORDER BY l.id"
    ),
    "series": (
        "SELECT l.book, s.name FROM books_series_link l "
        "JOIN series s ON s.id = l.series ORDER BY l.id"
    ),
    "tags": (
        "SELECT l.book, t.name FROM books_tags_link l JOIN tags t ON t.id = l.tag ORDER BY l.id"
    ),
    "publishers": (
        "SELECT l.book, p.name FROM books_publishers_link l "
        "JOIN publishers p ON p.id = l.publisher ORDER BY l.id"
    ),
    "languages": (
        "SELECT l.book, g.lang_code FROM books_languages_link l "
        "JOIN languages g ON g.id = l.lang_code ORDER BY l.item_order, l.id"
    ),
    "identifiers": "SELECT book, type, val FROM identifiers ORDER BY id",
    "comments": "SELECT book, text FROM comments ORDER BY id",
    "ratings": (
        "SELECT l.book, r.rating FROM books_ratings_link l JOIN ratings r ON r.id = l.rating"
    ),
    "formats": "SELECT book, format, name FROM data ORDER BY id",
}
"""One query per relation, each answering ``(book, value, …)`` rows for the whole library."""


def _stars(stored: int | None) -> int | None:
    """Convert Calibre's 0-10 rating (two per star) to 1-5 stars; ``None`` when unrated."""
    if not stored or stored <= 0:
        return None
    return max(1, min(5, round(stored / 2)))


def _language(codes: list[str]) -> str | None:
    """Return the display name of a book's first Calibre language, as the library stores it.

    Args:
        codes: The book's Calibre language codes (ISO 639-2), in order.

    Returns:
        The display name (``LIB-D9``): "eng" -> "en" -> "English"; an unknown code comes back as
        given; ``None`` when the book has no language.
    """
    if not codes:
        return None
    return language_name(ISO_639_2_TO_1.get(codes[0], codes[0]))


def _book_fields(
    row: sqlite3.Row, relations: dict[str, dict[int, list[tuple[Any, ...]]]]
) -> dict[str, Any]:
    """Build one book's native fields from its row and the library-wide relations.

    Args:
        row: The book's ``books`` row.
        relations: The grouped relation rows, keyed as in ``_RELATION_QUERIES``.

    Returns:
        The ``ImportItem.fields`` mapping; a field the book has no value for is left out. The
        language is its display name (``LIB-D9``), as the library stores it.
    """
    book_id = row["id"]
    fields: dict[str, Any] = {"title": row["title"]}
    if author := join_authors(_values(relations["authors"], book_id)):
        fields["author"] = author
    if series := _values(relations["series"], book_id):
        fields["series"] = series[0]
        fields["series_index"] = float(row["series_index"])
    if tags := _values(relations["tags"], book_id):
        fields["tags"] = ", ".join(tags)
    if publishers := _values(relations["publishers"], book_id):
        fields["publisher"] = publishers[0]
    published = _iso(row["pubdate"])
    # Calibre's "no date" is a year-101 value: no publication date.
    if published is not None and published.year >= _MIN_REAL_YEAR:
        fields["date_published"] = published.isoformat()
    if language := _language(_values(relations["languages"], book_id)):
        fields["language"] = language
    if description := sanitize_multiline((_values(relations["comments"], book_id) or [None])[0]):
        fields["description"] = description
    if identifiers := format_identifiers(relations["identifiers"].get(book_id, [])):
        fields["identifiers"] = identifiers
    if (stars := _stars((_values(relations["ratings"], book_id) or [None])[0])) is not None:
        fields["rating"] = stars
    return fields


class CalibreImportPlugin:
    """Importer Source plugin that lists a Calibre library's books.

    It lists every book of the library folder named by the ``library_folder`` setting
    (``list_library``), checks that the folder holds a readable library (``test_connection``)
    and declares its settings (``settings_schema``). It claims no URL and ``pull`` always
    refuses, because an importer downloads nothing.

    Lifecycle and invariants:
        The library is opened read-only for the length of one call and never written. A folder
        without a readable ``metadata.db`` makes ``list_library`` raise ``SourcePullError`` with a
        message written for the user; ``test_connection`` returns ``(False, message)`` instead.
    """

    manifest = package_manifest(__file__)

    def settings_schema(self) -> SettingsSchema:
        """Return the plugin's settings schema (declared in the manifest)."""
        return SettingsSchema()

    def claims(self, url: str) -> bool:
        """Claim no URL: an importer reads a mounted library, it never downloads."""
        return False

    def pull(
        self,
        url: str,
        work_dir: Path,
        prior: BookView | None,
        ctx: PluginContext,
    ) -> BookPatch:
        """Refuse: this plugin imports a library and downloads nothing.

        Raises:
            SourcePullError: Always.
        """
        raise SourcePullError("This plugin imports a library; it downloads nothing.")

    def test_connection(self, ctx: PluginContext) -> tuple[bool, str]:
        """Check that the configured folder holds a readable Calibre library.

        Args:
            ctx: The plugin context; its ``library_folder`` setting names the folder.

        Returns:
            ``(True, "<n> books in <folder>.")``, or ``(False, message)`` naming the problem:
            no folder set, no ``metadata.db``, a database Calibre has locked, or an unreadable one.
        """
        raw = str(ctx.settings.get("library_folder") or "").strip()
        if not raw:
            return False, _NO_FOLDER
        folder = Path(raw)
        if not _database(folder).is_file():
            return False, f"No metadata.db in {folder}."
        try:
            con = _open(folder)
            try:
                count = con.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            finally:
                con.close()
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower():
                return False, "The database is locked by Calibre — close Calibre or use a copy."
            return False, f"Can't read {_database(folder)}: {exc}"
        except sqlite3.Error as exc:
            return False, f"Can't read {_database(folder)}: {exc}"
        return True, f"{count:,} books in {folder}."

    def list_library(self, ctx: PluginContext) -> list[ImportItem]:
        """List every book of the Calibre library.

        Args:
            ctx: The plugin context; ``library_folder`` names the library and ``read_column``
                the yes/no custom column that marks a book as read (empty for none).

        Returns:
            One ``ImportItem`` per book, in Calibre's id order, its custom columns in ``columns``.

        Raises:
            SourcePullError: No folder is set, it holds no ``metadata.db``, or the database
                cannot be read.
        """
        raw = str(ctx.settings.get("library_folder") or "").strip()
        if not raw:
            raise SourcePullError(_NO_FOLDER)
        folder = Path(raw)
        if not _database(folder).is_file():
            raise SourcePullError(f"No metadata.db in {folder}.")
        read_column = str(ctx.settings.get("read_column") or "").strip()
        try:
            con = _open(folder)
            try:
                items = self._items(con, folder, read_column, ctx)
            finally:
                con.close()
        except sqlite3.Error as exc:
            ctx.logger.warning("Could not read the Calibre library %s: %s", folder, exc)
            raise SourcePullError(f"Can't read {_database(folder)}: {exc}") from exc
        ctx.logger.info("Listed %d books from %s", len(items), folder)
        return items

    def _items(
        self, con: sqlite3.Connection, folder: Path, read_column: str, ctx: PluginContext
    ) -> list[ImportItem]:
        """Build the items of every book, reading each relation once for the whole library."""
        relations = {name: _grouped(con, sql) for name, sql in _RELATION_QUERIES.items()}
        read_books = self._read_books(con, read_column, ctx)
        columns = read_columns(con, skip_label=read_column.lstrip("#"))
        items: list[ImportItem] = []
        for row in con.execute(_BOOKS_QUERY):
            book_dir = folder / row["path"]
            modified = _iso(row["last_modified"])
            items.append(
                ImportItem(
                    origin_key=str(row["id"]),
                    files=tuple(
                        ImportFile(str(book_dir / f"{name}.{fmt.lower()}"), fmt.lower())
                        for fmt, name in relations["formats"].get(row["id"], [])
                    ),
                    fields=_book_fields(row, relations),
                    cover_path=str(book_dir / "cover.jpg") if row["has_cover"] else None,
                    columns=columns.get(row["id"], {}),
                    read=row["id"] in read_books,
                    modified=modified.isoformat() if modified is not None else None,
                )
            )
        return items

    def _read_books(
        self, con: sqlite3.Connection, read_column: str, ctx: PluginContext
    ) -> set[int]:
        """Return the ids of the books the read column marks read.

        Args:
            con: The open library.
            read_column: The setting's value (``"#read"``); empty for none.
            ctx: The plugin context, for the warning when the column is not found.

        Returns:
            The ids whose value in the yes/no column is true; empty when no column is set or found.
        """
        if not read_column:
            return set()
        found = con.execute(
            "SELECT id FROM custom_columns WHERE label = ? AND datatype = 'bool' "
            "AND COALESCE(mark_for_delete, 0) = 0",
            (read_column.lstrip("#"),),
        ).fetchone()
        if found is None:
            ctx.logger.warning(
                "Read column %s not found or not a yes/no column; no book is marked read",
                read_column,
            )
            return set()
        # The id comes from the database as an integer, so the table name is never user text.
        table = f"custom_column_{int(found['id'])}"
        return {
            row["book"]
            for row in con.execute(f"SELECT book FROM {table} WHERE value")  # noqa: S608
        }
