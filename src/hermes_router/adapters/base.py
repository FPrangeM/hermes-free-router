"""Base ProviderAdapter interface and shared OpenAI normalization utilities."""

from __future__ import annotations

import copy
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import httpx

from hermes_router.config import ProviderConfig
from hermes_router.models import CandidateModel
from hermes_router.secrets import SecretStore


@dataclass
class ProviderHealthCheck:
    provider: str
    configured: bool
    credential_source: str
    reachable: bool | None = None
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class ProviderAdapter(ABC):
    """Abstract adapter normalizing upstream LLM providers to OpenAI chat completions."""

    name: str

    def __init__(self, config: ProviderConfig, secrets: SecretStore, read_hermes_env: bool = True) -> None:
        self.config = config
        self.secrets = secrets
        self.read_hermes_env = read_hermes_env

    def resolve_api_key(self) -> tuple[str | None, str]:
        """Resolve provider API key from env, keyring, router .env, Hermes .env, or Hermes auth.json."""
        if not self.config.api_key_envs:
            return None, "none_required"
        key, source = self.secrets.resolve_env_key(
            self.config.api_key_envs, read_hermes_env=self.read_hermes_env
        )
        if key:
            return key, source
        if self.read_hermes_env:
            return self.secrets.resolve_hermes_auth_pool(self.name)
        return None, "missing"

    @abstractmethod
    def build_headers(self, api_key: str | None) -> dict[str, str]:
        """Build HTTP headers for upstream chat/completions request."""

    def chat_completions_url(self) -> str:
        return f"{self.config.base_url.rstrip('/')}/chat/completions"

    def normalize_payload(self, payload: dict[str, Any], candidate: CandidateModel) -> dict[str, Any]:
        """Return a safe copy of the OpenAI-format payload tailored to this provider."""
        body = copy.deepcopy(payload)
        body["model"] = candidate.model_id
        # Strip router-internal metadata if any
        body.pop("x_hermes_router", None)
        return body

    async def sync_catalog(self, client: httpx.AsyncClient) -> list[CandidateModel]:
        """Optionally query provider's /models endpoint to enrich capabilities."""
        return []

    async def check_health(self, client: httpx.AsyncClient) -> ProviderHealthCheck:
        """Verify credential presence and basic API reachability."""
        key, source = self.resolve_api_key()
        configured = bool(key) or self.config.local_only
        return ProviderHealthCheck(
            provider=self.name,
            configured=configured,
            credential_source=source,
            detail="configured" if configured else "missing_api_key",
        )

    @staticmethod
    def parse_retry_after_seconds(headers: httpx.Headers, body_text: str = "") -> float | None:
        """Extract Retry-After delay in seconds when provided by upstream."""
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw:
            try:
                return max(1.0, float(raw.strip()))
            except ValueError:
                pass
        return None
