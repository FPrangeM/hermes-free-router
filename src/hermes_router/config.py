"""Persistent YAML configuration and read-only Hermes Agent provider/model discovery."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from hermes_router.models import CandidateModel, ComplexityTier


# Header Hermes must send (via `session_affinity_header`) so the router can group
# requests by conversation without logging prompt content.
HERMES_SESSION_HEADER = "x-hermes-router-session"


def default_config_path() -> Path:
    """Return the default user config path (~/.config/hermes-router/config.yaml)."""
    env_override = os.environ.get("HERMES_ROUTER_CONFIG")
    if env_override:
        return Path(env_override).expanduser()
    xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return xdg_cfg / "hermes-router" / "config.yaml"


def default_router_env_path() -> Path:
    """Return the default .env path for router secrets."""
    xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return xdg_cfg / "hermes-router" / ".env"


def default_db_path() -> Path:
    """Return the default SQLite path (~/.local/share/hermes-router/router.db)."""
    xdg_data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return xdg_data / "hermes-router" / "router.db"


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8787
    local_api_key_env: str = "HERMES_ROUTER_API_KEY"


class HermesDiscoveryConfig(BaseModel):
    home_dir: str = "~/.hermes"
    import_from_hermes_config: bool = True
    read_hermes_env: bool = True
    read_hermes_auth_json: bool = True

    @property
    def home_path(self) -> Path:
        return Path(self.home_dir).expanduser()


class SecurityConfig(BaseModel):
    strict_free_only: bool = True
    log_payload_bodies: bool = False
    use_system_keyring: bool = True


class DatabaseConfig(BaseModel):
    path: str | None = None

    @property
    def db_path(self) -> Path:
        if self.path:
            return Path(self.path).expanduser()
        return default_db_path()


class ClassifierConfig(BaseModel):
    # Deprecado: mantido apenas para compatibilidade com configs antigas.
    sticky_tool_loop_turns: int = 4
    simple_max_chars: int = 260
    simple_max_words: int = 45
    complex_min_chars: int = 1200
    # Escalonamento por contexto total e eventos de tool loop.
    intermediate_min_context_tokens: int = 32768
    complex_min_context_tokens: int = 131072
    complex_min_tool_turns: int = 32


class RankingConfig(BaseModel):
    weight_tier_affinity: float = 0.35
    weight_quality: float = 0.30
    weight_latency: float = 0.20
    weight_quota_headroom: float = 0.15
    ewma_alpha: float = 0.25


class CandidateEntryConfig(BaseModel):
    id: str
    tiers: list[ComplexityTier] = Field(default_factory=lambda: [ComplexityTier.INTERMEDIATE])
    prior_quality: float = 0.78
    context_length: int = 32768
    supports_tools: bool = True
    supports_vision: bool = False
    supports_json_schema: bool = True
    is_meta_router: bool = False


class ProviderConfig(BaseModel):
    enabled: bool = True
    base_url: str
    api_key_envs: list[str] = Field(default_factory=list)
    rpm_limit: int = 20
    rpd_limit: int = 50
    tpm_limit: int = 250000
    reset_timezone: str = "UTC"
    sync_models_interval_seconds: int = 1800
    allow_meta_router: bool = True
    data_collection: str = ""
    local_only: bool = False
    candidates: list[CandidateEntryConfig] = Field(default_factory=list)


class RouterConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    hermes: HermesDiscoveryConfig = Field(default_factory=HermesDiscoveryConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    classifier: ClassifierConfig = Field(default_factory=ClassifierConfig)
    ranking: RankingConfig = Field(default_factory=RankingConfig)
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)


def default_providers_config() -> dict[str, ProviderConfig]:
    """Return sane defaults for OpenRouter, Google AI Studio, Nous, Groq, and Ollama."""
    return {
        "openrouter": ProviderConfig(
            enabled=True,
            base_url="https://openrouter.ai/api/v1",
            api_key_envs=["OPENROUTER_API_KEY"],
            rpm_limit=20,
            rpd_limit=50,
            tpm_limit=250000,
            reset_timezone="UTC",
            data_collection="",
            candidates=[
                CandidateEntryConfig(
                    id="qwen/qwen3-coder:free",
                    tiers=[ComplexityTier.COMPLEX, ComplexityTier.INTERMEDIATE],
                    prior_quality=0.90,
                    context_length=131072,
                    supports_tools=True,
                ),
                CandidateEntryConfig(
                    id="deepseek/deepseek-r1:free",
                    tiers=[ComplexityTier.COMPLEX],
                    prior_quality=0.92,
                    context_length=65536,
                    supports_tools=False,
                ),
                CandidateEntryConfig(
                    id="meta-llama/llama-3.3-70b-instruct:free",
                    tiers=[ComplexityTier.INTERMEDIATE, ComplexityTier.COMPLEX],
                    prior_quality=0.85,
                    context_length=131072,
                    supports_tools=True,
                ),
                CandidateEntryConfig(
                    id="google/gemma-3-27b-it:free",
                    tiers=[ComplexityTier.SIMPLE, ComplexityTier.INTERMEDIATE],
                    prior_quality=0.80,
                    context_length=96000,
                    supports_tools=False,
                ),
                CandidateEntryConfig(
                    id="openrouter/free",
                    tiers=[
                        ComplexityTier.SIMPLE,
                        ComplexityTier.INTERMEDIATE,
                        ComplexityTier.COMPLEX,
                    ],
                    prior_quality=0.62,
                    context_length=65536,
                    supports_tools=True,
                    is_meta_router=True,
                ),
            ],
        ),
        "gemini": ProviderConfig(
            enabled=True,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            api_key_envs=["GEMINI_API_KEY", "GOOGLE_API_KEY"],
            rpm_limit=10,
            rpd_limit=500,
            tpm_limit=250000,
            reset_timezone="America/Los_Angeles",
            candidates=[
                CandidateEntryConfig(
                    id="gemini-2.5-pro",
                    tiers=[ComplexityTier.COMPLEX],
                    prior_quality=0.94,
                    context_length=1048576,
                    supports_tools=True,
                    supports_vision=True,
                ),
                CandidateEntryConfig(
                    id="gemini-2.5-flash",
                    tiers=[
                        ComplexityTier.INTERMEDIATE,
                        ComplexityTier.COMPLEX,
                        ComplexityTier.SIMPLE,
                    ],
                    prior_quality=0.88,
                    context_length=1048576,
                    supports_tools=True,
                    supports_vision=True,
                ),
                CandidateEntryConfig(
                    id="gemini-2.5-flash-lite",
                    tiers=[ComplexityTier.SIMPLE, ComplexityTier.INTERMEDIATE],
                    prior_quality=0.78,
                    context_length=1048576,
                    supports_tools=True,
                    supports_vision=True,
                ),
            ],
        ),
        "nous": ProviderConfig(
            enabled=True,
            base_url="https://inference-api.nousresearch.com/v1",
            api_key_envs=["NOUS_API_KEY"],
            rpm_limit=40,
            rpd_limit=1000,
            tpm_limit=400000,
            reset_timezone="UTC",
            candidates=[
                CandidateEntryConfig(
                    id="nous/welcome",
                    tiers=[ComplexityTier.SIMPLE, ComplexityTier.INTERMEDIATE],
                    prior_quality=0.75,
                    context_length=32768,
                    supports_tools=True,
                )
            ],
        ),
        "groq": ProviderConfig(
            enabled=False,
            base_url="https://api.groq.com/openai/v1",
            api_key_envs=["GROQ_API_KEY"],
            rpm_limit=30,
            rpd_limit=1000,
            tpm_limit=12000,
            reset_timezone="UTC",
            candidates=[],
        ),
        "ollama": ProviderConfig(
            enabled=False,
            base_url="http://127.0.0.1:11434/v1",
            api_key_envs=[],
            rpm_limit=120,
            rpd_limit=100000,
            tpm_limit=2000000,
            reset_timezone="UTC",
            local_only=True,
            candidates=[],
        ),
    }


def normalize_hermes_provider(raw_provider: str | None) -> str | None:
    """Map Hermes provider aliases (e.g., `google`, `gemini`, `nous`) to router IDs."""
    if not raw_provider:
        return None
    p = raw_provider.strip().lower()
    mapping = {
        "openrouter": "openrouter",
        "gemini": "gemini",
        "google": "gemini",
        "google-ai-studio": "gemini",
        "nous": "nous",
        "nousresearch": "nous",
        "portal": "nous",
        "groq": "groq",
        "ollama": "ollama",
    }
    return mapping.get(p)


def discover_hermes_registered_models(hermes_home: Path) -> list[dict[str, str]]:
    """Inspect ~/.hermes/config.yaml (read-only) for already-registered providers & models."""
    cfg_file = hermes_home / "config.yaml"
    if not cfg_file.is_file():
        return []
    try:
        raw = yaml.safe_load(cfg_file.read_text(encoding="utf-8", errors="replace")) or {}
    except (OSError, yaml.YAMLError):
        return []
    if not isinstance(raw, dict):
        return []

    discovered: list[dict[str, str]] = []

    def _add(provider_raw: Any, model_raw: Any, source: str) -> None:
        if not isinstance(model_raw, str) or not model_raw.strip():
            return
        norm_prov = normalize_hermes_provider(provider_raw if isinstance(provider_raw, str) else None)
        if norm_prov:
            discovered.append(
                {
                    "provider": norm_prov,
                    "model_id": model_raw.strip(),
                    "source": source,
                }
            )

    model_block = raw.get("model")
    if isinstance(model_block, dict):
        _add(model_block.get("provider"), model_block.get("default"), "hermes_primary")
    elif isinstance(model_block, str):
        # Handle provider/model shorthand if present
        if model_block.startswith("openrouter/"):
            _add("openrouter", model_block, "hermes_primary")

    fallbacks = raw.get("fallback_providers")
    if isinstance(fallbacks, list):
        for idx, item in enumerate(fallbacks):
            if isinstance(item, dict):
                _add(item.get("provider"), item.get("model"), f"hermes_fallback_{idx}")

    auxiliary = raw.get("auxiliary")
    if isinstance(auxiliary, dict):
        aux_model = auxiliary.get("model")
        if isinstance(aux_model, dict):
            _add(aux_model.get("provider"), aux_model.get("default"), "hermes_auxiliary")
        for slot_name, slot_val in auxiliary.items():
            if slot_name != "model" and isinstance(slot_val, dict):
                _add(slot_val.get("provider"), slot_val.get("model"), f"hermes_aux_{slot_name}")

    return discovered


def load_config(path: Path | None = None) -> RouterConfig:
    """Load router YAML configuration, merging defaults and discovered Hermes models."""
    cfg_path = path or default_config_path()
    if cfg_path.is_file():
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8", errors="replace")) or {}
        cfg = RouterConfig.model_validate(raw)
    else:
        cfg = RouterConfig(providers=default_providers_config())

    if not cfg.providers:
        cfg.providers = default_providers_config()

    # Merge any models already registered in ~/.hermes/config.yaml
    if cfg.hermes.import_from_hermes_config:
        for item in discover_hermes_registered_models(cfg.hermes.home_path):
            prov_name = item["provider"]
            model_id = item["model_id"]
            if model_id.startswith("router/"):
                continue
            prov_cfg = cfg.providers.get(prov_name)
            if not prov_cfg:
                continue
            existing_ids = {c.id for c in prov_cfg.candidates}
            if model_id not in existing_ids:
                tiers = [ComplexityTier.INTERMEDIATE]
                if "pro" in model_id.lower() or "coder" in model_id.lower() or "r1" in model_id.lower():
                    tiers = [ComplexityTier.COMPLEX, ComplexityTier.INTERMEDIATE]
                elif "lite" in model_id.lower() or "flash" in model_id.lower():
                    tiers = [ComplexityTier.SIMPLE, ComplexityTier.INTERMEDIATE]
                prov_cfg.candidates.append(
                    CandidateEntryConfig(
                        id=model_id,
                        tiers=tiers,
                        prior_quality=0.82,
                        context_length=131072 if "gemini" in model_id.lower() else 65536,
                        supports_tools=True,
                        is_meta_router=(model_id == "openrouter/free"),
                    )
                )
    return cfg


def save_config(cfg: RouterConfig, path: Path | None = None) -> Path:
    """Persist router configuration to YAML safely."""
    cfg_path = path or default_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    data = cfg.model_dump(mode="json")
    cfg_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return cfg_path


def build_initial_candidates(cfg: RouterConfig) -> list[CandidateModel]:
    """Flatten enabled provider candidate configs into CandidateModel objects."""
    candidates: list[CandidateModel] = []
    for prov_name, prov_cfg in cfg.providers.items():
        if not prov_cfg.enabled:
            continue
        for entry in prov_cfg.candidates:
            if entry.is_meta_router and not prov_cfg.allow_meta_router:
                continue
            candidates.append(
                CandidateModel(
                    provider=prov_name,
                    model_id=entry.id,
                    tiers=list(entry.tiers),
                    prior_quality=entry.prior_quality,
                    context_length=entry.context_length,
                    supports_tools=entry.supports_tools,
                    supports_vision=entry.supports_vision,
                    supports_json_schema=entry.supports_json_schema,
                    is_meta_router=entry.is_meta_router,
                    verified_free=False,
                    free_verification_reason="pending_verification",
                    source="config",
                )
            )
    return candidates
