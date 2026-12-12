"""Serve one wire request with the Audiobookshelf Sync plugin (``ebookerr_sdk.host``)."""

from audiobookshelf_sync.plugin import AudiobookshelfSyncPlugin
from ebookerr_sdk.host import run

run(AudiobookshelfSyncPlugin())
