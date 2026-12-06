"""OpenRouter provider adapter with live /models pricing sync and free-tier routing."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from hermes_router.adapters.base import ProviderAdapter, ProviderHealthCheck
from hermes_router.models import CandidateModel, ComplexityTier

logger = logging.getLogger(__name__)


class OpenRouterAdapter(ProviderAdapter):
    """Adapter for OpenRouter (`:free` models and `openrouter/free`)."""

    name = "openrouter"

    def build_headers(self, api_key: str | None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/hermes-auto-model/hermes-router",
            "X-Title": "Hermes Auto-Model Router",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def normalize_payload(self, payload: dict[str, Any], candidate: CandidateModel) -> dict[str, Any]:
        body = super().normalize_payload(payload, candidate)
        if self.config.data_collection:
            provider_prefs = dict(body.get("provider") or {})
            provider_prefs.setdefault("data_collection", self.config.data_collection)
            body["provider"] = provider_prefs
        if not candidate.supports_tools:
            body.pop("tools", None)
            body.pop("tool_choice", None)
            body.pop("parallel_tool_calls", None)
        return body

    async def fetch_models_catalog(self, client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
        """Fetch OpenRouter /api/v1/models for strict $0 pricing and capability verification."""
        url = f"{self.config.base_url.rstrip('/')}/models"
        resp = await client.get(url, timeout=15.0)
        resp.raise_for_status()
        data = resp.json().get("data", [])
        catalog: dict[str, dict[str, Any]] = {}
        for item in data:
            model_id = item.get("id")
            if isinstance(model_id, str):
                catalog[model_id] = item
        return catalog

    async def sync_catalog(self, client: httpx.AsyncClient) -> list[CandidateModel]:
        """Discover active $0 :free models from OpenRouter's live catalog."""
        catalog = await self.fetch_models_catalog(client)
        discovered: list[CandidateModel] = []
        for model_id, info in catalog.items():
            if not (model_id.endswith(":free") or model_id == "openrouter/free"):
                continue
            pricing = info.get("pricing") or {}
            try:
                if float(str(pricing.get("prompt", "1"))) != 0.0:
                    continue
                if float(str(pricing.get("completion", "1"))) != 0.0:
                    continue
            except (ValueError, TypeError):
                continue

            params = set(info.get("supported_parameters") or [])
            arch = info.get("architecture") or {}
            input_mods = set(arch.get("input_modalities") or [])
            output_mods = set(arch.get("output_modalities") or ["text"])
            if "text" not in output_mods:
                continue
            ctx = int(info.get("context_length") or 32768)

            lower = model_id.lower()
            tiers = [ComplexityTier.INTERMEDIATE]
            prior = 0.78
            if any(k in lower for k in ("coder", "r1", "thinking", "405b", "550b", "ultra", "super", "reasoning")):
                tiers = [ComplexityTier.COMPLEX, ComplexityTier.INTERMEDIATE]
                prior = 0.88
            elif any(k in lower for k in ("flash", "lite", "8b", "9b", "mini", "1.7b", "lightning")):
                tiers = [ComplexityTier.SIMPLE, ComplexityTier.INTERMEDIATE]
                prior = 0.74
            elif model_id == "openrouter/free":
                tiers = [ComplexityTier.SIMPLE, ComplexityTier.INTERMEDIATE, ComplexityTier.COMPLEX]
                prior = 0.62

            discovered.append(
                CandidateModel(
                    provider="openrouter",
                    model_id=model_id,
                    tiers=tiers,
                    prior_quality=prior,
                    context_length=ctx,
                    supports_tools=("tools" in params) or (model_id == "openrouter/free"),
                    supports_vision=("image" in input_mods),
                    supports_json_schema=("structured_outputs" in params or "response_format" in params),
                    is_meta_router=(model_id == "openrouter/free"),
                    verified_free=True,
                    free_verification_reason="verified_openrouter_catalog_zero_price",
                    source="openrouter_catalog",
                )
            )
        return discovered

    async def fetch_key_status(self, client: httpx.AsyncClient, api_key: str) -> dict[str, Any] | None:
        """Best-effort query to OpenRouter /api/v1/key for remaining free/credit metadata."""
        url = f"{self.config.base_url.rstrip('/')}/key"
        try:
            resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}"}, timeout=8.0)
            if resp.status_code == 200:
                return resp.json().get("data")
        except httpx.HTTPError as exc:
            logger.debug("OpenRouter /key check failed: %s", exc)
        return None

    async def check_health(self, client: httpx.AsyncClient) -> ProviderHealthCheck:
        key, source = self.resolve_api_key()
        if not key:
            return ProviderHealthCheck(
                provider=self.name,
                configured=False,
                credential_source=source,
                reachable=False,
                detail="OPENROUTER_API_KEY missing",
            )
        key_data = await self.fetch_key_status(client, key)
        if key_data is not None:
            return ProviderHealthCheck(
                provider=self.name,
                configured=True,
                credential_source=source,
                reachable=True,
                detail="ok",
                extra={
                    "is_free_tier": key_data.get("is_free_tier"),
                    "limit_remaining": key_data.get("limit_remaining"),
                    "usage_daily": key_data.get("usage_daily"),
                },
            )
        return ProviderHealthCheck(
            provider=self.name,
            configured=True,
            credential_source=source,
            reachable=False,
            detail="key configured; /api/v1/key unreachable",
        )
