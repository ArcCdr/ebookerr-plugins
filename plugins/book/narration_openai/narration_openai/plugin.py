"""The narration plugin: finds a book's characters and who speaks each line, one chapter per row.

A deferred, long-running BookPlugin holding the narration role. A run takes one book and
analyses the first reading-order document whose script is missing or was written for other text
(its asset's ``digest`` differs from the document's speech map digest): the document is cut into
pieces of at most ``max_words`` spoken words, each piece goes to an OpenAI-compatible chat model
that answers one JSON object, and the answers become the book's cast and the chapter's script,
both written as assets. When another document still needs analysis the run defers the book again
(``stage="chapter"``), so a book is analysed one chapter at a time and an interrupted run loses
at most one chapter. A document with nothing to say gets an empty script without asking the
model. A row whose stage is ``chapter:<n>`` analyses the n-th reading-order document (from 1)
alone and defers nothing, because a listener is about to hear that chapter.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ebookerr_sdk.domain.epub_metadata import language_code
from ebookerr_sdk.epub import EpubDocument
from ebookerr_sdk.epub.chapters import spine_document_hrefs
from ebookerr_sdk.generation.client import (
    MalformedAnswerError,
    chat_json,
    check_reachable,
    endpoint_netloc,
    probe,
)
from ebookerr_sdk.generation.support import (
    PROGRESS_REPORT_EVERY,
    epub_path_for,
    format_token_count,
    guarded_call,
    hold_configuration,
    model_options,
    report_generation_error,
)
from ebookerr_sdk.speech import (
    ASSET_KIND_CAST,
    ASSET_KIND_CHAPTER,
    Cast,
    ChapterScript,
    NarrationFormatError,
    SpeechMap,
    chapter_key_for,
    decode_cast,
    encode_cast,
    encode_chapter_script,
    speech_map,
)
from ebookerr_sdk.spi import (
    AssetView,
    AssetWrite,
    BookPatch,
    BookView,
    PluginContext,
    SettingOptions,
)
from ebookerr_sdk.spi.manifest import package_manifest

from narration_openai.analysis import (
    ANSWER_SCHEMA,
    DEFAULT_PROMPT,
    build_messages,
    parse_answer,
)
from narration_openai.cast_merge import merge_scripts, pieces

CAST_NAME = "cast"
"""The name of a book's one cast asset."""

CHAPTER_STAGE = "chapter"
"""The stage of the follow-up row that analyses the next chapter."""

ONE_CHAPTER_STAGE = "chapter:"
"""The stage prefix of a row that analyses one reading-order document: ``chapter:<n>``, n from 1."""

_TIMEOUT_S = 600.0
"""How long the model may stay silent before the endpoint counts as unreachable."""

_DEFAULT_MAX_WORDS = 6000
"""The ``max_words`` setting's default, used when the setting is missing or not a number."""


@dataclass(frozen=True, slots=True)
class _Chapter:
    """One reading-order document of the book being narrated.

    Attributes:
        index: The document's 0-based reading-order index.
        key: The chapter key naming its script asset.
        smap: The document's speech map.
    """

    index: int
    key: str
    smap: SpeechMap


class NarrationOpenAiPlugin:
    """The narration plugin: a cast and one chapter script per row, from a chat model."""

    manifest = package_manifest(__file__)

    def enrich(self, books: tuple[BookView, ...], ctx: PluginContext) -> list[BookPatch]:
        """Analyse the next chapter of each book (one book per deferred row).

        Missing settings hold the plugin until they are saved. Every per-book failure goes to the
        context, so one row settles as held, retried or given up: an endpoint that does not
        answer runs through the generation kit's breaker, and a model that never answers JSON
        fails the row as retryable.

        Args:
            books: The books to process.
            ctx: The run's context.

        Returns:
            One patch per book that gained a cast and a chapter script.
        """
        plugin_id = self.manifest.id
        patches: list[BookPatch] = []
        for view in books:
            try:
                patch = self._narrate_one(ctx, view, plugin_id)
            except MalformedAnswerError as exc:
                ctx.report_failure(view.book_id, exc.reason, retryable=True)
                ctx.logger.warning(
                    'Narration failed for "%s" (book_id=%s) by plugin=%s: %s',
                    view.title or view.book_id,
                    view.book_id,
                    plugin_id,
                    exc.reason,
                )
                continue
            except Exception as exc:  # noqa: BLE001 — mapped per outcome, unknown errors re-raised
                report_generation_error(ctx, view, exc, plugin_id=plugin_id)
                continue
            if patch is not None:
                patches.append(patch)
        return patches

    def _endpoint(self, ctx: PluginContext, plugin_id: str) -> tuple[str, str]:
        """Return the configured base URL and model, or hold the plugin until they are saved.

        Raises:
            GenerationHeld: The Base URL or the Model is not set.
        """
        base_url = str(ctx.settings.get("base_url") or "").strip()
        model = str(ctx.settings.get("model") or "").strip()
        name = self.manifest.name
        if not endpoint_netloc(base_url):
            raise hold_configuration(
                ctx, plugin_id, name, f"set the Base URL in the {name} settings"
            )
        if not model:
            raise hold_configuration(ctx, plugin_id, name, f"set the Model in the {name} settings")
        return base_url, model

    def _narrate_one(self, ctx: PluginContext, view: BookView, plugin_id: str) -> BookPatch | None:
        """Analyse the next chapter of one book, or the one a ``chapter:<n>`` row names.

        Skips the book when its chapter is current, when the row names no chapter or an
        unreadable one, and holds configuration when the endpoint is not set.
        """
        base_url, model = self._endpoint(ctx, plugin_id)
        epub = epub_path_for(ctx, view)
        if epub is None:
            ctx.report_failure(view.book_id, "the book has no EPUB file", retryable=False)
            return None

        title = view.title or view.book_id
        started = time.monotonic()
        doc = EpubDocument.open(epub)
        language = language_code(view.language) if view.language else doc.opf.get_language()
        hrefs = spine_document_hrefs(doc)
        # A row for one chapter names it by number; any other stage analyses the book in order.
        requested = _requested_chapter(str(ctx.ui_context.get("stage") or ""))
        if requested is not None and not 1 <= requested <= len(hrefs):
            ctx.report_skip(view.book_id, "the book has no such chapter")
            ctx.logger.info(
                'Narration skipped for "%s" (book_id=%s) by plugin=%s: it has no chapter %d',
                title,
                view.book_id,
                plugin_id,
                requested,
            )
            return None
        indexes = [requested - 1] if requested is not None else range(len(hrefs))
        written = {
            asset.name: asset.meta.get("digest", "")
            for asset in view.assets
            if asset.kind == ASSET_KIND_CHAPTER and asset.namespace == plugin_id
        }
        cast = self._known_cast(ctx, view, plugin_id)

        writes: list[AssetWrite] = []
        pending = False
        unreadable = False
        analysed: _Chapter | None = None
        for index in indexes:
            chapter = self._chapter_of(ctx, doc, index, hrefs[index], language or "en", title, view)
            if chapter is None or written.get(chapter.key) == chapter.smap.digest:
                unreadable = unreadable or chapter is None
                continue
            if analysed is not None:
                # One chapter per row: the rest waits for the follow-up row.
                pending = True
                break
            if not any(unit.say.strip() for unit in chapter.smap.units):
                # Nothing to say: an empty script settles the document without asking the model.
                writes.append(_chapter_asset(chapter, _empty_script(chapter)))
                continue
            analysed = chapter
            script, cast = self._analyse(ctx, view, chapter, cast, len(hrefs), base_url, model)
            writes.append(_chapter_asset(chapter, script))

        if not writes:
            # The one chapter asked for that cannot be read (warned above) is not "up to date".
            what, state = (
                ("chapter", "unreadable")
                if requested is not None and unreadable
                else ("narration", "up to date")
            )
            ctx.report_skip(view.book_id, f"the {what} is {state}")
            ctx.logger.info(
                'Narration skipped for "%s" (book_id=%s) by plugin=%s: it is %s',
                title,
                view.book_id,
                plugin_id,
                state,
            )
            return None
        if analysed is not None:
            writes.append(
                AssetWrite(
                    kind=ASSET_KIND_CAST,
                    name=CAST_NAME,
                    media_type="application/json",
                    data=encode_cast(cast),
                )
            )
        if pending:
            ctx.defer(view.book_id, stage=CHAPTER_STAGE)
        ctx.logger.info(
            'Narration written for "%s" (book_id=%s): model=%s, %d chapter script(s), '
            "%d character(s) in %.0fs",
            title,
            view.book_id,
            model,
            len(writes) - (1 if analysed is not None else 0),
            len(cast.members),
            time.monotonic() - started,
        )
        return BookPatch(book_id=view.book_id, assets=tuple(writes))

    def _chapter_of(
        self,
        ctx: PluginContext,
        doc: EpubDocument,
        index: int,
        href: str,
        language: str,
        title: str,
        view: BookView,
    ) -> _Chapter | None:
        """Map one reading-order document, or answer ``None`` (logged) when it cannot be read."""
        data = doc.member_bytes(doc.member_name(href))
        try:
            xhtml = data.decode("utf-8") if data is not None else None
        except UnicodeDecodeError:
            xhtml = None
        if xhtml is None:
            ctx.logger.warning(
                'Narration skipped document %d of "%s" (book_id=%s) by plugin=%s: it is unreadable',
                index + 1,
                title,
                view.book_id,
                self.manifest.id,
            )
            return None
        return _Chapter(index, chapter_key_for(doc, href), speech_map(xhtml, language=language))

    def _known_cast(self, ctx: PluginContext, view: BookView, plugin_id: str) -> Cast:
        """Read the cast this plugin wrote for the book, or an empty cast."""
        for asset in view.assets:
            if asset.kind == ASSET_KIND_CAST and asset.namespace == plugin_id:
                data = _read_asset(ctx, asset)
                if data is None:
                    break
                try:
                    return decode_cast(data)
                except NarrationFormatError as exc:
                    ctx.logger.warning(
                        'Cast of "%s" (book_id=%s) is unreadable, starting again (plugin=%s): %s',
                        view.title or view.book_id,
                        view.book_id,
                        plugin_id,
                        exc,
                    )
        return Cast(members=())

    def _analyse(  # noqa: PLR0913 — one chapter's analysis needs the book, chapter, cast and endpoint
        self,
        ctx: PluginContext,
        view: BookView,
        chapter: _Chapter,
        cast: Cast,
        total: int,
        base_url: str,
        model: str,
    ) -> tuple[ChapterScript, Cast]:
        """Ask the model about each piece of one chapter and return its script and the new cast.

        Args:
            ctx: The run's context.
            view: The book.
            chapter: The chapter to analyse.
            cast: The characters known so far.
            total: The number of reading-order documents, for the progress note.
            base_url: The text endpoint base URL.
            model: The text model name.

        Returns:
            The chapter's script and the cast with this chapter's characters merged in.

        Raises:
            MalformedAnswerError: The model did not answer JSON, even after one retry.
            GenerationError: Any classified endpoint failure, as the generation kit raises it.
        """
        settings = ctx.settings
        prompt = str(settings.get("prompt") or DEFAULT_PROMPT)
        max_words = _int(settings.get("max_words"), _DEFAULT_MAX_WORDS)
        headers = dict(ctx.auth_headers(base_url))
        note = f"Chapter {chapter.index + 1} of {total}"
        percent = 100.0 * chapter.index / max(1, total)
        ctx.report(percent, note=note, detail="")

        def on_token(count: int, _answering: bool = True) -> None:
            """Report the tokens received so far as the row's detail."""
            if count == 1 or count % PROGRESS_REPORT_EVERY == 0:
                ctx.report(percent, note=note, detail=format_token_count(count))

        parts: list[dict[str, Any]] = []
        # Piece by piece, the cast carried on: each answer sees the characters found before it.
        for piece in pieces(chapter.smap.units, max_words):
            messages = build_messages(prompt, cast, piece, view.title or "")
            answer = _ask(ctx, base_url, model, headers, messages, on_token)
            cast, piece_fields = parse_answer(answer, piece, cast)
            parts.append(piece_fields)
        script = ChapterScript(
            chapter=chapter.key, digest=chapter.smap.digest, **merge_scripts(parts)
        )
        ctx.report(100.0 * (chapter.index + 1) / max(1, total), note=note, detail="")
        return script, cast

    def test_connection(self, ctx: PluginContext) -> tuple[bool, str]:
        """Check the text endpoint answers and accepts the configured credential.

        Args:
            ctx: The test context; reads ``base_url`` from ``ctx.settings``.

        Returns:
            ``(ok, message)``, one line naming the endpoint.
        """
        base_url = str(ctx.settings.get("base_url") or "").strip()
        if not base_url:
            return (False, "Text model: set the Base URL first")
        ok, message = probe(
            "openai", base_url, timeout_s=30.0, headers=dict(ctx.auth_headers(base_url))
        )
        return (ok, f"Text model: {message}")

    def setting_options(
        self, key: str, values: Mapping[str, Any], ctx: PluginContext
    ) -> SettingOptions:
        """List the text models the endpoint serves, for the Model field.

        Args:
            key: The field asked about.
            values: The current Base URL (``base_url``).
            ctx: The plugin's context, for the endpoint's credentials.

        Returns:
            The endpoint's models, or why none could be listed.
        """
        if key != "model":
            return SettingOptions(problem="This field lists no choices.")
        return model_options("openai", str(values.get("base_url") or ""), ctx)


def _ask(
    ctx: PluginContext,
    base_url: str,
    model: str,
    headers: Mapping[str, str],
    messages: list[dict[str, str]],
    on_token: Callable[[int, bool], None],
) -> dict[str, Any]:
    """Ask the model one question behind the endpoint's breaker and return its JSON answer.

    Raises:
        MalformedAnswerError: The model did not answer JSON, even after one retry.
        GenerationError: Any classified endpoint failure, as the generation kit raises it.
    """

    def call() -> dict[str, Any]:
        """Stream one strict-JSON chat completion."""
        return chat_json(
            base_url,
            model=model,
            messages=messages,
            schema=ANSWER_SCHEMA,
            schema_name="narration",
            max_completion_tokens=0,
            timeout_s=_TIMEOUT_S,
            headers=headers,
            on_token=on_token,
            check_cancelled=ctx.check_cancelled,
        )

    return guarded_call(
        ctx, base_url, call, check=lambda: check_reachable("openai", base_url, headers=headers)
    )


def _int(value: Any, default: int) -> int:
    """Return *value* as an int, or *default* when it is not a number."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _requested_chapter(stage: str) -> int | None:
    """Return the chapter number a ``chapter:<n>`` stage names, or ``None`` for any other stage.

    Args:
        stage: The row's stage, as ``ctx.ui_context["stage"]`` gives it.

    Returns:
        ``n`` when *stage* is ``ONE_CHAPTER_STAGE`` followed by only ASCII digits, else ``None``
        (so ``chapter:`` with nothing after it, or ``chapter:x``, keeps the book-wide analysis).
    """
    if not stage.startswith(ONE_CHAPTER_STAGE):
        return None
    number = stage.removeprefix(ONE_CHAPTER_STAGE)
    if not (number.isascii() and number.isdigit()):
        return None
    return int(number)


def _empty_script(chapter: _Chapter) -> ChapterScript:
    """Return the script of a chapter with nothing to say: no directions, the narrator alone."""
    return ChapterScript(chapter=chapter.key, digest=chapter.smap.digest, directions=())


def _chapter_asset(chapter: _Chapter, script: ChapterScript) -> AssetWrite:
    """Return the asset write that stores one chapter's script under its key and digest."""
    return AssetWrite(
        kind=ASSET_KIND_CHAPTER,
        name=chapter.key,
        media_type="application/json",
        data=encode_chapter_script(script),
        meta={"digest": chapter.smap.digest},
    )


def _read_asset(ctx: PluginContext, asset: AssetView) -> bytes | None:
    """Read an asset's bytes: a stored file by its absolute path, a library file under the root.

    Returns:
        The bytes, or ``None`` (logged at WARNING) when the file cannot be read.
    """
    path = Path(asset.path)
    if not path.is_absolute() and ctx.library_root is not None:
        path = ctx.library_root / path
    try:
        return path.read_bytes()
    except OSError as exc:
        ctx.logger.warning(
            "The %s asset %s cannot be read: %s", asset.kind, asset.name, exc.strerror or exc
        )
        return None
