"""Adapter registry factory."""

from __future__ import annotations

from hermes_router.adapters.base import ProviderAdapter
from hermes_router.adapters.gemini import GeminiOpenAIAdapter
from hermes_router.adapters.groq import GroqAdapter
from hermes_router.adapters.nous import NousAdapter
from hermes_router.adapters.ollama import OllamaAdapter
from hermes_router.adapters.openrouter import OpenRouterAdapter
from hermes_router.config import RouterConfig
from hermes_router.secrets import SecretStore

ADAPTER_CLASSES: dict[str, type[ProviderAdapter]] = {
    "openrouter": OpenRouterAdapter,
    "gemini": GeminiOpenAIAdapter,
    "nous": NousAdapter,
    "groq": GroqAdapter,
    "ollama": OllamaAdapter,
}


def build_adapters(cfg: RouterConfig, secrets: SecretStore) -> dict[str, ProviderAdapter]:
    """Instantiate enabled provider adapters."""
    adapters: dict[str, ProviderAdapter] = {}
    for prov_name, prov_cfg in cfg.providers.items():
        if not prov_cfg.enabled:
            continue
        cls = ADAPTER_CLASSES.get(prov_name)
        if cls is None:
            continue
        adapters[prov_name] = cls(
            config=prov_cfg,
            secrets=secrets,
            read_hermes_env=cfg.hermes.read_hermes_env,
        )
    return adapters
