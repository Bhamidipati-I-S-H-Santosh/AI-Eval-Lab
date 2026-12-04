"""Google Gemini with an API key (Google AI Studio), through Gemini's OpenAI-compatible endpoint."""
from __future__ import annotations

from .openai_compat import OpenAICompatibleProvider

GEMINI_BASE = "https://generativelanguage.googleapis.com"


class GeminiProvider(OpenAICompatibleProvider):
    def __init__(self, api_key: str | None = None, base_url: str | None = None, **kw):
        root = (base_url or GEMINI_BASE).rstrip("/")
        super().__init__(base_url=root if root.endswith("/openai") else root + "/v1beta/openai", api_key=api_key, **kw)
