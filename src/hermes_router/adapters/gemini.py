"""Google AI Studio (Gemini OpenAI-compatible endpoint) adapter."""

from __future__ import annotations

import re
from typing import Any

import httpx

from hermes_router.adapters.base import ProviderAdapter, ProviderHealthCheck
from hermes_router.models import CandidateModel, ComplexityTier


class GeminiOpenAIAdapter(ProviderAdapter):
    """Adapter for https://generativelanguage.googleapis.com/v1beta/openai."""

    name = "gemini"

    _UNSUPPORTED_TOP_LEVEL_FIELDS = (
        "store",
        "logit_bias",
        "user",
        "parallel_tool_calls",
        "metadata",
        "service_tier",
        "prediction",
        "modalities",
        "audio",
    )

    def build_headers(self, api_key: str | None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def normalize_payload(self, payload: dict[str, Any], candidate: CandidateModel) -> dict[str, Any]:
        body = super().normalize_payload(payload, candidate)

        for field in self._UNSUPPORTED_TOP_LEVEL_FIELDS:
            body.pop(field, None)

        # Normalize max_completion_tokens -> max_tokens if max_tokens absent
        if "max_completion_tokens" in body and "max_tokens" not in body:
            body["max_tokens"] = body.pop("max_completion_tokens")
        else:
            body.pop("max_completion_tokens", None)

        # Gemini's OpenAI-compat endpoint expects "system", not "developer"
        messages = body.get("messages")
        if isinstance(messages, list):
            normalized_msgs = []
            for msg in messages:
                if not isinstance(msg, dict):
                    normalized_msgs.append(msg)
                    continue
                m = dict(msg)
                if m.get("role") == "developer":
                    m["role"] = "system"
                # Gemini rejects tool messages or assistant tool_calls with None content in some edge cases
                if m.get("role") == "assistant" and m.get("tool_calls") and m.get("content") is None:
                    m["content"] = ""
                if m.get("role") == "tool" and m.get("content") is None:
                    m["content"] = ""
                normalized_msgs.append(m)
            body["messages"] = normalized_msgs

        # Normalize tool_choice when tools are absent
        if not body.get("tools"):
            body.pop("tools", None)
            body.pop("tool_choice", None)

        return body

    @staticmethod
    def parse_retry_after_seconds(headers: httpx.Headers, body_text: str = "") -> float | None:
        base = ProviderAdapter.parse_retry_after_seconds(headers, body_text)
        if base is not None:
            return base
        # Google RESOURCE_EXHAUSTED errors sometimes embed "retryDelay": "42s"
        match = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', body_text)
        if match:
            return max(1.0, float(match.group(1)))
        return None

    async def check_health(self, client: httpx.AsyncClient) -> ProviderHealthCheck:
        key, source = self.resolve_api_key()
        if not key:
            return ProviderHealthCheck(
                provider=self.name,
                configured=False,
                credential_source=source,
                reachable=False,
                detail="GEMINI_API_KEY / GOOGLE_API_KEY missing",
            )
        url = f"{self.config.base_url.rstrip('/')}/models"
        try:
            resp = await client.get(url, headers=self.build_headers(key), timeout=8.0)
            return ProviderHealthCheck(
                provider=self.name,
                configured=True,
                credential_source=source,
                reachable=(resp.status_code == 200),
                detail="ok" if resp.status_code == 200 else f"http_{resp.status_code}",
            )
        except httpx.HTTPError as exc:
            return ProviderHealthCheck(
                provider=self.name,
                configured=True,
                credential_source=source,
                reachable=False,
                detail=str(exc),
            )

    async def sync_catalog(self, client: httpx.AsyncClient) -> list[CandidateModel]:
        """Discover active Gemini models on the configured API key via OpenAI /models."""
        key, _ = self.resolve_api_key()
        if not key:
            return []
        url = f"{self.config.base_url.rstrip('/')}/models"
        resp = await client.get(url, headers=self.build_headers(key), timeout=10.0)
        resp.raise_for_status()
        items = resp.json().get("data", [])
        out: list[CandidateModel] = []
        for item in items:
            raw_id = item.get("id")
            if not isinstance(raw_id, str):
                continue
            mid = raw_id.removeprefix("models/")
            lower = mid.lower()
            if any(bad in lower for bad in ("-image", "-native-audio", "-live", "tts", "embedding", "imagen", "veo")):
                continue
            if "flash-lite" in lower:
                tiers = [ComplexityTier.SIMPLE, ComplexityTier.INTERMEDIATE]
                prior = 0.78
            elif "flash" in lower:
                tiers = [ComplexityTier.INTERMEDIATE, ComplexityTier.COMPLEX, ComplexityTier.SIMPLE]
                prior = 0.88
            elif "pro" in lower:
                tiers = [ComplexityTier.COMPLEX]
                prior = 0.94
            else:
                tiers = [ComplexityTier.SIMPLE, ComplexityTier.INTERMEDIATE]
                prior = 0.76
            out.append(
                CandidateModel(
                    provider="gemini",
                    model_id=mid,
                    tiers=tiers,
                    prior_quality=prior,
                    context_length=1048576,
                    supports_tools=("gemma" not in lower),
                    supports_vision=("gemma" not in lower),
                    supports_json_schema=("gemma" not in lower),
                    verified_free=False,
                    free_verification_reason="pending_verification",
                    source="gemini_catalog",
                )
            )
        return out
