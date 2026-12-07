import json
from pathlib import Path

import yaml

from hermes_router.config import RouterConfig, default_providers_config, load_config
from hermes_router.hermes_sync import configure_hermes, inspect_hermes_setup, restore_hermes
from hermes_router.secrets import SecretStore, parse_env_file


def test_hermes_discovery_configure_backup_and_restore(tmp_path: Path, monkeypatch) -> None:
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()

    # Simulate existing user Hermes setup with OpenRouter, Google Gemini, Nous auth.json, and a paid model
    (hermes_home / ".env").write_text(
        "GEMINI_API_KEY=AIzaSecret5678\n",
        encoding="utf-8",
    )
    (hermes_home / "auth.json").write_text(
        json.dumps(
            {
                "providers": {
                    "nous": {"agent_key": "nous-agent-key-9999", "access_token": "nous-oauth-tok-9999"}
                },
                "credential_pool": {
                    "openrouter": [
                        {"label": "or-oauth", "priority": 0, "access_token": "sk-or-v1-pool1234"}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    original_cfg = {
        "model": {"provider": "openrouter", "default": "qwen/qwen3-coder:free"},
        "fallback_providers": [
            {"provider": "google", "model": "gemini-flash-latest"},
            {"provider": "openrouter", "model": "anthropic/claude-sonnet-4"},
        ],
        "memory": {"enabled": True},
    }
    (hermes_home / "config.yaml").write_text(yaml.safe_dump(original_cfg), encoding="utf-8")

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / ".local/share"))

    cfg = RouterConfig(providers=default_providers_config())
    cfg.hermes.home_dir = str(hermes_home)
    cfg_path = tmp_path / ".config/hermes-router/config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")

    loaded = load_config(cfg_path)
    sec = SecretStore(
        router_env_path=tmp_path / ".config/hermes-router/.env",
        hermes_home=hermes_home,
        use_system_keyring=False,
    )
    info = inspect_hermes_setup(loaded, sec)
    assert info["providers"]["openrouter"]["configured"] is True
    assert info["providers"]["gemini"]["configured"] is True
    assert info["providers"]["nous"]["configured"] is True

    # Paid fallback model from Hermes must be flagged as blocked!
    reg_by_id = {m["model_id"]: m for m in info["registered_models"]}
    assert reg_by_id["qwen/qwen3-coder:free"]["verified_free"] is True
    assert reg_by_id["gemini-flash-latest"]["verified_free"] is True
    assert reg_by_id["anthropic/claude-sonnet-4"]["verified_free"] is False

    # Dry-run does not modify config.yaml
    dry = configure_hermes(cfg=loaded, dry_run=True)
    assert dry["dry_run"] is True
    assert yaml.safe_load((hermes_home / "config.yaml").read_text())["model"]["provider"] == "openrouter"

    # Real configure creates backup, preserves memory & existing API keys, and adds CUSTOM_API_KEY
    res = configure_hermes(cfg=loaded, dry_run=False)
    assert res["backup_path"] is not None
    new_hermes_cfg = yaml.safe_load((hermes_home / "config.yaml").read_text())
    assert new_hermes_cfg["model"]["provider"] == "custom"
    assert new_hermes_cfg["model"]["default"] == "router/auto"
    assert new_hermes_cfg["model"]["base_url"] == "http://127.0.0.1:8787/v1"
    assert new_hermes_cfg["providers"]["hermes-router"]["base_url"] == "http://127.0.0.1:8787/v1"
    assert (
        new_hermes_cfg["providers"]["hermes-router"]["session_affinity_header"]
        == "x-hermes-router-session"
    )
    assert new_hermes_cfg["auxiliary"]["compression"]["model"] == "router/auxiliary"
    assert new_hermes_cfg["memory"] == {"enabled": True}

    env_after = parse_env_file(hermes_home / ".env")
    assert env_after["GEMINI_API_KEY"] == "AIzaSecret5678"
    assert "CUSTOM_API_KEY" in env_after

    # Restore brings back exact original provider
    restore_hermes(hermes_home)
    restored = yaml.safe_load((hermes_home / "config.yaml").read_text())
    assert restored["model"]["provider"] == "openrouter"
