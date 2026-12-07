"""Safe integration helpers for inspecting and configuring ~/.hermes without modifying Hermes internals."""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from hermes_router.config import (
    HERMES_SESSION_HEADER,
    RouterConfig,
    default_config_path,
    default_router_env_path,
    discover_hermes_registered_models,
    load_config,
    save_config,
)
from hermes_router.guardrails import FreeOnlyEnforcer
from hermes_router.models import CandidateModel
from hermes_router.secrets import SecretStore, mask_secret, upsert_env_file


def inspect_hermes_setup(cfg: RouterConfig, secrets: SecretStore) -> dict[str, Any]:
    """Inspect existing Hermes configuration, credentials, and registered models (read-only)."""
    hermes_home = cfg.hermes.home_path
    cfg_path = hermes_home / "config.yaml"
    env_path = hermes_home / ".env"
    auth_path = hermes_home / "auth.json"

    providers_status: dict[str, dict[str, Any]] = {}
    for name, pcfg in cfg.providers.items():
        if pcfg.local_only:
            providers_status[name] = {
                "enabled": pcfg.enabled,
                "configured": True,
                "source": "local_loopback",
                "masked": "(local)",
            }
            continue
        key, source = secrets.resolve_env_key(pcfg.api_key_envs, read_hermes_env=True)
        if not key and cfg.hermes.read_hermes_auth_json:
            key, source = secrets.resolve_hermes_auth_pool(name)
        providers_status[name] = {
            "enabled": pcfg.enabled,
            "configured": bool(key),
            "source": source,
            "masked": mask_secret(key),
        }

    registered = discover_hermes_registered_models(hermes_home)
    enforcer = FreeOnlyEnforcer(strict_free_only=cfg.security.strict_free_only)
    evaluated_registered = []
    for item in registered:
        cand = CandidateModel(provider=item["provider"], model_id=item["model_id"])
        ok, reason = enforcer.verify(cand)
        evaluated_registered.append(
            {
                **item,
                "verified_free": ok,
                "verification_reason": reason,
            }
        )

    return {
        "hermes_home": str(hermes_home),
        "hermes_home_exists": hermes_home.is_dir(),
        "config_yaml_exists": cfg_path.is_file(),
        "env_exists": env_path.is_file(),
        "auth_json_exists": auth_path.is_file(),
        "providers": providers_status,
        "registered_models": evaluated_registered,
    }


def configure_hermes(
    cfg: RouterConfig | None = None,
    dry_run: bool = False,
    configure_auxiliary: bool = True,
) -> dict[str, Any]:
    """Safely configure ~/.hermes/config.yaml to route through hermes-router with automatic backup."""
    router_cfg = cfg or load_config()
    sec = SecretStore(
        router_env_path=default_router_env_path(),
        hermes_home=router_cfg.hermes.home_path,
        use_system_keyring=router_cfg.security.use_system_keyring,
    )
    hermes_home = router_cfg.hermes.home_path
    hermes_cfg_path = hermes_home / "config.yaml"
    hermes_env_path = hermes_home / ".env"

    if not hermes_home.is_dir():
        raise FileNotFoundError(f"Diretório do Hermes não encontrado: {hermes_home}")

    # Ensure router config persists any discovered Hermes models BEFORE editing Hermes config
    save_config(router_cfg, default_config_path())
    router_token = sec.ensure_local_router_key(router_cfg.server.local_api_key_env)

    existing_raw: dict[str, Any] = {}
    if hermes_cfg_path.is_file():
        loaded = yaml.safe_load(hermes_cfg_path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(loaded, dict):
            existing_raw = loaded

    base_url = f"http://{router_cfg.server.host}:{router_cfg.server.port}/v1"
    updated = dict(existing_raw)
    updated["model"] = {
        "default": "router/auto",
        "provider": "custom",
        "base_url": base_url,
    }

    providers_section = dict(updated.get("providers") or {})
    providers_section["hermes-router"] = {
        "base_url": base_url,
        "key_env": "CUSTOM_API_KEY",
        "api_mode": "chat_completions",
        # Opt-in header so the router can group requests by Hermes conversation.
        "session_affinity_header": HERMES_SESSION_HEADER,
    }
    updated["providers"] = providers_section

    if configure_auxiliary:
        aux_section = dict(updated.get("auxiliary") or {})
        aux_section["compression"] = {
            "provider": "custom",
            "model": "router/auxiliary",
            "base_url": base_url,
        }
        updated["auxiliary"] = aux_section

    backup_path: str | None = None
    if not dry_run:
        if hermes_cfg_path.is_file():
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            bk = hermes_home / f"config.yaml.bak.{ts}"
            shutil.copy2(hermes_cfg_path, bk)
            backup_path = str(bk)
        hermes_cfg_path.write_text(
            yaml.safe_dump(updated, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        upsert_env_file(hermes_env_path, "CUSTOM_API_KEY", router_token)

    return {
        "dry_run": dry_run,
        "hermes_config_path": str(hermes_cfg_path),
        "backup_path": backup_path,
        "base_url": f"http://{router_cfg.server.host}:{router_cfg.server.port}/v1",
        "model_default": "router/auto",
        "auxiliary_configured": configure_auxiliary,
        "preview_yaml": yaml.safe_dump(updated, sort_keys=False, allow_unicode=True),
    }


def restore_hermes(hermes_home: Path | None = None) -> str:
    """Restore the most recent ~/.hermes/config.yaml.bak.* backup."""
    home = hermes_home or Path("~/.hermes").expanduser()
    backups = sorted(home.glob("config.yaml.bak.*"), reverse=True)
    if not backups:
        raise FileNotFoundError(f"Nenhum backup config.yaml.bak.* encontrado em {home}")
    latest = backups[0]
    target = home / "config.yaml"
    shutil.copy2(latest, target)
    return str(latest)
