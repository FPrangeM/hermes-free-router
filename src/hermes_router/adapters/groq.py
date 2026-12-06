"""Extensible Groq free-tier OpenAI-compatible adapter."""

from __future__ import annotations

from hermes_router.adapters.base import ProviderAdapter


class GroqAdapter(ProviderAdapter):
    """Adapter for Groq (`https://api.groq.com/openai/v1`)."""

    name = "groq"

    def build_headers(self, api_key: str | None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers
