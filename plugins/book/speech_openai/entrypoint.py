"""Serve one wire request with the OpenAI-compatible speech plugin (``ebookerr_sdk.host``)."""

from ebookerr_sdk.host import run
from speech_openai.plugin import SpeechOpenAiPlugin

run(SpeechOpenAiPlugin())
