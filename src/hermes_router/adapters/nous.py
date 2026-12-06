"""Nous Research / Hermes Portal inference API adapter."""

from __future__ import annotations

from typing import Any

import httpx

from hermes_router.adapters.base import ProviderAdapter, ProviderHealthCheck
from hermes_router.models import CandidateModel, ComplexityTier


class NousAdapter(ProviderAdapter):
    """Adapter for Nous inference API (`NOUS_API_KEY` or Hermes `auth.json`)."""

    name = "nous"

    def resolve_api_key(self) -> tuple[str | None, str]:
        return super().resolve_api_key()

    def build_headers(self, api_key: str | None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def normalize_payload(self, payload: dict[str, Any], candidate: CandidateModel) -> dict[str, Any]:
        return super().normalize_payload(payload, candidate)

    async def fetch_models_catalog(self, client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
        """Fetch Nous /v1/models catalog to identify $0 free-tier models."""
        key, _ = self.resolve_api_key()
        if not key:
            return {}
        url = f"{self.config.base_url.rstrip('/')}/models"
        resp = await client.get(url, headers=self.build_headers(key), timeout=12.0)
        resp.raise_for_status()
        catalog: dict[str, dict[str, Any]] = {}
        for item in resp.json().get("data", []):
            mid = item.get("id")
            if isinstance(mid, str):
                catalog[mid] = item
        return catalog

    async def sync_catalog(self, client: httpx.AsyncClient) -> list[CandidateModel]:
        """Discover active $0 text/chat models in the Nous inference catalog."""
        catalog = await self.fetch_models_catalog(client)
        discovered: list[CandidateModel] = []
        for mid, info in catalog.items():
            pricing = info.get("pricing") or {}
            try:
                if float(str(pricing.get("prompt", "1"))) != 0.0:
                    continue
                if float(str(pricing.get("completion", "1"))) != 0.0:
                    continue
            except (ValueError, TypeError):
                continue

            arch = info.get("architecture") or {}
            output_mods = set(arch.get("output_modalities") or ["text"])
            if "text" not in output_mods:
                continue
            endpoints = set(info.get("endpoints") or [])
            if endpoints and "/api/v1/chat/completions" not in endpoints:
                continue

            params = set(info.get("supported_parameters") or [])
            input_mods = set(arch.get("input_modalities") or ["text"])
            ctx = int(info.get("context_length") or 32768)
            lower = mid.lower()
            tiers = [ComplexityTier.SIMPLE, ComplexityTier.INTERMEDIATE]
            prior = 0.78
            if "coder" in lower or "alpha" in lower or "reasoning" in lower:
                tiers = [ComplexityTier.INTERMEDIATE, ComplexityTier.COMPLEX]
                prior = 0.84

            discovered.append(
                CandidateModel(
                    provider="nous",
                    model_id=mid,
                    tiers=tiers,
                    prior_quality=prior,
                    context_length=ctx,
                    supports_tools=("tools" in params),
                    supports_vision=("image" in input_mods),
                    supports_json_schema=("structured_outputs" in params or "response_format" in params),
                    verified_free=True,
                    free_verification_reason="verified_nous_catalog_zero_price",
                    source="nous_catalog",
                )
            )
        return discovered

    async def check_health(self, client: httpx.AsyncClient) -> ProviderHealthCheck:
        key, source = self.resolve_api_key()
        if not key:
            return ProviderHealthCheck(
                provider=self.name,
                configured=False,
                credential_source=source,
                reachable=False,
                detail="NOUS_API_KEY or ~/.hermes/auth.json nous token missing",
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
