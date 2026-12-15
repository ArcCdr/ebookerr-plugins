"""Serve one wire request with the Calibre library import Source (``ebookerr_sdk.host``)."""

from calibre_import.plugin import CalibreImportPlugin
from ebookerr_sdk.host import run

run(CalibreImportPlugin())
