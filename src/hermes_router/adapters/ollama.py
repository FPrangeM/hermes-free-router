"""Extensible local Ollama OpenAI-compatible adapter."""

from __future__ import annotations

import httpx

from hermes_router.adapters.base import ProviderAdapter, ProviderHealthCheck
from hermes_router.models import CandidateModel, ComplexityTier


class OllamaAdapter(ProviderAdapter):
    """Adapter for local Ollama (`http://127.0.0.1:11434/v1`)."""

    name = "ollama"

    def build_headers(self, api_key: str | None) -> dict[str, str]:
        return {"Content-Type": "application/json"}

    async def sync_catalog(self, client: httpx.AsyncClient) -> list[CandidateModel]:
        url = f"{self.config.base_url.rstrip('/')}/models"
        resp = await client.get(url, timeout=5.0)
        resp.raise_for_status()
        models = resp.json().get("data", [])
        out: list[CandidateModel] = []
        for item in models:
            mid = item.get("id")
            if not isinstance(mid, str):
                continue
            out.append(
                CandidateModel(
                    provider="ollama",
                    model_id=mid,
                    tiers=[ComplexityTier.SIMPLE, ComplexityTier.INTERMEDIATE],
                    prior_quality=0.72,
                    context_length=32768,
                    supports_tools=True,
                    verified_free=True,
                    free_verification_reason="local_ollama_zero_cost",
                    source="ollama_local",
                )
            )
        return out

    async def check_health(self, client: httpx.AsyncClient) -> ProviderHealthCheck:
        url = f"{self.config.base_url.rstrip('/')}/models"
        try:
            resp = await client.get(url, timeout=3.0)
            return ProviderHealthCheck(
                provider=self.name,
                configured=True,
                credential_source="local_loopback",
                reachable=(resp.status_code == 200),
                detail="ok" if resp.status_code == 200 else f"http_{resp.status_code}",
            )
        except httpx.HTTPError as exc:
            return ProviderHealthCheck(
                provider=self.name,
                configured=True,
                credential_source="local_loopback",
                reachable=False,
                detail=str(exc),
            )
