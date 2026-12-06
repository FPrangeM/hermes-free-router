"""Secure credential resolution across env, Fedora SecretService, and Hermes .env/auth.json."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE .env file without mutating os.environ."""
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            result[key] = val
    return result


def upsert_env_file(path: Path, key: str, value: str) -> None:
    """Safely add or update a key in a .env file with 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    found = False
    if path.is_file():
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw_line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, _ = stripped.split("=", 1)
                if k.strip() == key:
                    lines.append(f"{key}={value}")
                    found = True
                    continue
            lines.append(raw_line)
    if not found:
        lines.append(f"{key}={value}")
    content = "\n".join(lines).rstrip("\n") + "\n"
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o600)


def mask_secret(value: str | None) -> str:
    """Return a non-sensitive masked preview of a credential."""
    if not value:
        return "(missing)"
    if len(value) <= 8:
        return "****"
    return f"{value[:4]}...{value[-4:]}"


@dataclass
class SecretStore:
    """Resolves credentials safely without ever writing secrets into SQLite or YAML."""

    router_env_path: Path
    hermes_home: Path
    use_system_keyring: bool = True
    keyring_service: str = "hermes-router"

    def _lookup_keyring(self, key_name: str) -> str | None:
        if not self.use_system_keyring:
            return None
        if not shutil.which("secret-tool"):
            return None
        try:
            proc = subprocess.run(
                ["secret-tool", "lookup", "service", self.keyring_service, "account", key_name],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
        return None

    def store_keyring(self, key_name: str, value: str) -> bool:
        """Store a secret in Fedora SecretService via `secret-tool`."""
        if not shutil.which("secret-tool"):
            return False
        try:
            proc = subprocess.run(
                [
                    "secret-tool",
                    "store",
                    "--label",
                    f"{self.keyring_service}:{key_name}",
                    "service",
                    self.keyring_service,
                    "account",
                    key_name,
                ],
                input=value,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def resolve_env_key(self, key_names: list[str], read_hermes_env: bool = True) -> tuple[str | None, str]:
        """Resolve first non-empty key across os.environ, keyring, router .env, and Hermes .env."""
        for name in key_names:
            val = os.environ.get(name, "").strip()
            if val:
                return val, f"env:{name}"

        for name in key_names:
            val = self._lookup_keyring(name)
            if val:
                return val, f"keyring:{name}"

        router_env = parse_env_file(self.router_env_path)
        for name in key_names:
            val = router_env.get(name, "").strip()
            if val:
                return val, f"router_env:{name}"

        if read_hermes_env:
            hermes_env = parse_env_file(self.hermes_home / ".env")
            for name in key_names:
                val = hermes_env.get(name, "").strip()
                if val:
                    return val, f"hermes_env:{name}"

        return None, "missing"

    def resolve_hermes_auth_pool(self, provider_name: str) -> tuple[str | None, str]:
        """Read provider credentials from ~/.hermes/auth.json (`credential_pool` and `providers`)."""
        auth_file = self.hermes_home / "auth.json"
        if not auth_file.is_file():
            return None, "missing"
        try:
            data = json.loads(auth_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            return None, "invalid_json"
        if not isinstance(data, dict):
            return None, "missing"

        aliases = {
            "nous": ("nous", "nous_portal", "portal"),
            "openrouter": ("openrouter",),
            "gemini": ("gemini", "google"),
            "groq": ("groq",),
        }.get(provider_name.lower(), (provider_name.lower(),))

        fields = ("agent_key", "api_key", "access_token", "token") if provider_name.lower() == "nous" else (
            "api_key",
            "access_token",
            "token",
        )

        # 1) Check credential_pool entries sorted by priority
        pool = data.get("credential_pool")
        if isinstance(pool, dict):
            for alias in aliases:
                entries = pool.get(alias)
                if isinstance(entries, list):
                    sorted_entries = sorted(
                        (e for e in entries if isinstance(e, dict)),
                        key=lambda e: int(e.get("priority", 0)),
                    )
                    for entry in sorted_entries:
                        for field in fields:
                            val = entry.get(field)
                            if isinstance(val, str) and val.strip():
                                label = entry.get("label") or alias
                                return val.strip(), f"hermes_auth_pool:{label}:{field}"

        # 2) Fallback to providers.<name>
        providers = data.get("providers")
        if isinstance(providers, dict):
            for alias in aliases:
                node = providers.get(alias)
                if isinstance(node, dict):
                    for field in fields:
                        val = node.get(field)
                        if isinstance(val, str) and val.strip():
                            return val.strip(), f"hermes_auth_providers:{alias}:{field}"

        return None, "missing"

    def resolve_nous_auth_json(self) -> tuple[str | None, str]:
        """Backward-compatible helper for Nous token in ~/.hermes/auth.json."""
        return self.resolve_hermes_auth_pool("nous")

    def ensure_local_router_key(self, env_name: str = "HERMES_ROUTER_API_KEY") -> str:
        """Return or generate the local bearer token used between Hermes and hermes-router."""
        existing, _ = self.resolve_env_key([env_name, "CUSTOM_API_KEY"], read_hermes_env=True)
        if existing:
            return existing
        generated = f"hrouter_{secrets.token_urlsafe(24)}"
        upsert_env_file(self.router_env_path, env_name, generated)
        return generated
