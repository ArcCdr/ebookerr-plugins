"""Serve one wire request with the OpenAI-compatible narration plugin (``ebookerr_sdk.host``)."""

from ebookerr_sdk.host import run
from narration_openai.plugin import NarrationOpenAiPlugin

run(NarrationOpenAiPlugin())
