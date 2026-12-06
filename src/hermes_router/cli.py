"""Click + Rich CLI for managing, inspecting, and serving hermes-router."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import click
import httpx
import uvicorn
from rich.console import Console
from rich.table import Table

from hermes_router.classifier import classify_request
from hermes_router.config import (
    build_initial_candidates,
    default_config_path,
    default_router_env_path,
    load_config,
    save_config,
)
from hermes_router.guardrails import FreeOnlyEnforcer
from hermes_router.hermes_sync import configure_hermes, inspect_hermes_setup, restore_hermes
from hermes_router.ranker import rank_candidates
from hermes_router.secrets import SecretStore
from hermes_router.server import create_app
from hermes_router.storage import QuotaStateStore

console = Console()


def _load_context():
    cfg = load_config()
    sec = SecretStore(
        router_env_path=default_router_env_path(),
        hermes_home=cfg.hermes.home_path,
        use_system_keyring=cfg.security.use_system_keyring,
    )
    return cfg, sec


@click.group()
def main() -> None:
    """Intelligent, zero-billing LLM router for Hermes Agent."""


@main.command()
@click.option("--host", default=None, help="Bind host (default from config: 127.0.0.1)")
@click.option("--port", type=int, default=None, help="Bind port (default from config: 8787)")
def serve(host: str | None, port: int | None) -> None:
    """Start the local OpenAI-compatible router server and Web UI."""
    cfg, sec = _load_context()
    bind_host = host or cfg.server.host
    bind_port = port or cfg.server.port
    app = create_app(config=cfg, secrets=sec)
    console.print(f"[bold green]hermes-router[/] listening at http://{bind_host}:{bind_port}")
    console.print(f"Web UI: http://{bind_host}:{bind_port}/ui")
    uvicorn.run(app, host=bind_host, port=bind_port, log_level="info")


@main.command()
def init() -> None:
    """Initialize router config, import Hermes providers/models, and generate local auth token."""
    cfg, sec = _load_context()
    cfg_path = save_config(cfg, default_config_path())
    sec.ensure_local_router_key(cfg.server.local_api_key_env)
    console.print(f"[green]Configuração salva em:[/] {cfg_path}")
    console.print(f"[green]Env local do router:[/] {default_router_env_path()}")


@main.command()
@click.option("--live/--no-live", default=True, help="Test live provider reachability over HTTPS")
def doctor(live: bool) -> None:
    """Validate Hermes discovery, API keys, and free-only compliance."""
    cfg, sec = _load_context()
    info = inspect_hermes_setup(cfg, sec)

    console.print(f"[bold]Hermes Home:[/] {info['hermes_home']} (exists={info['hermes_home_exists']})")

    ptable = Table(title="Provedores e Credenciais")
    ptable.add_column("Provedor")
    ptable.add_column("Habilitado")
    ptable.add_column("Credencial")
    ptable.add_column("Origem")
    ptable.add_column("Prévia")

    for name, p in info["providers"].items():
        ptable.add_row(
            name,
            "sim" if p["enabled"] else "não",
            "[green]OK[/]" if p["configured"] else "[red]Ausente[/]",
            p["source"],
            p["masked"],
        )
    console.print(ptable)

    if info["registered_models"]:
        mtable = Table(title="Modelos Descobertos em ~/.hermes/config.yaml")
        mtable.add_column("Origem")
        mtable.add_column("Provedor")
        mtable.add_column("Modelo")
        mtable.add_column("Free-Only")
        for m in info["registered_models"]:
            badge = "[green]Permitido[/]" if m["verified_free"] else f"[red]Bloqueado ({m['verification_reason']})[/]"
            mtable.add_row(m["source"], m["provider"], m["model_id"], badge)
        console.print(mtable)

    if live:
        from hermes_router.adapters import build_adapters

        async def _probe() -> None:
            adapters = build_adapters(cfg, sec)
            async with httpx.AsyncClient() as client:
                for name, adp in adapters.items():
                    res = await adp.check_health(client)
                    status = "[green]online[/]" if res.reachable else "[yellow]offline/sem chave[/]"
                    console.print(f"Probe [bold]{name}[/]: {status} ({res.detail})")

        asyncio.run(_probe())


@main.command()
def status() -> None:
    """Show local quota windows and summary telemetry from SQLite."""
    cfg, _ = _load_context()
    store = QuotaStateStore(cfg.database.db_path, ewma_alpha=cfg.ranking.ewma_alpha)
    try:
        summary = store.summary_stats()
        console.print(
            f"[bold]Total:[/] {summary['total_requests']} reqs | "
            f"[bold]Sucesso:[/] {summary['successful_requests']} | "
            f"[bold]Latência média:[/] {summary['avg_latency_ms']} ms | "
            f"[bold]Custo:[/] $0.00"
        )
        table = Table(title="Cotas Locais por Provedor")
        table.add_column("Provedor")
        table.add_column("RPM")
        table.add_column("RPD")
        table.add_column("TPM")
        table.add_column("Reset")
        for pname, pcfg in cfg.providers.items():
            if not pcfg.enabled:
                continue
            snap = store.get_quota_snapshot(pname, "_provider", pcfg)
            table.add_row(
                pname,
                f"{snap.rpm_used}/{pcfg.rpm_limit}",
                f"{snap.rpd_used}/{pcfg.rpd_limit}",
                f"{snap.tpm_used}/{pcfg.tpm_limit}",
                pcfg.reset_timezone,
            )
        console.print(table)
    finally:
        store.close()


@main.command()
def models() -> None:
    """List candidate models and whether FreeOnlyEnforcer permits or blocks them."""
    cfg, _ = _load_context()
    enforcer = FreeOnlyEnforcer(strict_free_only=cfg.security.strict_free_only)
    cands = build_initial_candidates(cfg)
    enforcer.filter_and_tag(cands)

    table = Table(title="Catálogo Inicial e Verificação Free-Only")
    table.add_column("Provedor")
    table.add_column("Modelo")
    table.add_column("Níveis")
    table.add_column("Tools")
    table.add_column("Status Free-Only")
    for c in cands:
        st = f"[green]OK[/] ({c.free_verification_reason})" if c.verified_free else f"[red]BLOQUEADO[/] ({c.free_verification_reason})"
        table.add_row(
            c.provider,
            c.model_id,
            ",".join(t.value for t in c.tiers),
            "sim" if c.supports_tools else "não",
            st,
        )
    console.print(table)


@main.command()
@click.option("--limit", default=20, type=int, help="Number of recent decisions to show")
def history(limit: int) -> None:
    """Display recent routing decisions from the local audit log."""
    cfg, _ = _load_context()
    store = QuotaStateStore(cfg.database.db_path, ewma_alpha=cfg.ranking.ewma_alpha)
    try:
        rows = store.recent_requests(limit=limit)
        table = Table(title=f"Últimas {len(rows)} Decisões de Roteamento")
        table.add_column("Data/Hora")
        table.add_column("Nível")
        table.add_column("Provedor/Modelo")
        table.add_column("Tent.")
        table.add_column("Status")
        table.add_column("Latência")
        for r in rows:
            table.add_row(
                r["created_at"][:19],
                r["tier"],
                f"{r['selected_provider']}/{r['selected_model']}",
                str(r["attempts"]),
                f"{r['status']} ({r['http_status']})",
                f"{r['latency_ms']} ms",
            )
        console.print(table)
    finally:
        store.close()


@main.command()
@click.argument("prompt")
@click.option("--tools/--no-tools", default=False, help="Simulate tools payload")
def classify(prompt: str, tools: bool) -> None:
    """Dry-run 3-tier classification and candidate ranking for a prompt."""
    cfg, sec = _load_context()
    payload: dict = {"model": "router/auto", "messages": [{"role": "user", "content": prompt}]}
    if tools:
        payload["tools"] = [{"type": "function", "function": {"name": "demo", "parameters": {}}}]

    res = classify_request(payload, cfg.classifier)
    console.print(f"[bold]Nível:[/] {res.tier.value} | [bold]Motivos:[/] {', '.join(res.reasons)}")

    enforcer = FreeOnlyEnforcer(strict_free_only=cfg.security.strict_free_only)
    cands = enforcer.filter_and_tag(build_initial_candidates(cfg))
    configured = set()
    for name, pcfg in cfg.providers.items():
        if not pcfg.enabled:
            continue
        if pcfg.local_only:
            configured.add(name)
            continue
        k, _ = sec.resolve_env_key(pcfg.api_key_envs, read_hermes_env=cfg.hermes.read_hermes_env)
        if not k and cfg.hermes.read_hermes_auth_json:
            k, _ = sec.resolve_hermes_auth_pool(name)
        if k:
            configured.add(name)

    store = QuotaStateStore(cfg.database.db_path, ewma_alpha=cfg.ranking.ewma_alpha)
    try:
        ranked, rejected = rank_candidates(
            cands, cfg.providers, configured, res, store, cfg.ranking
        )
        console.print("[bold]Candidatos ranqueados:[/]")
        for i, item in enumerate(ranked[:5], start=1):
            console.print(
                f"  {i}. {item.candidate.provider}/{item.candidate.model_id} "
                f"(score={item.score}, breakdown={json.dumps(item.breakdown)})"
            )
        if not ranked:
            console.print(f"[yellow]Nenhum candidato elegível. Rejeitados: {rejected}[/]")
    finally:
        store.close()


@main.command("configure-hermes")
@click.option("--dry-run", is_flag=True, help="Preview changes without modifying ~/.hermes")
@click.option("--no-auxiliary", is_flag=True, help="Do not configure auxiliary model slot")
def configure_hermes_cmd(dry_run: bool, no_auxiliary: bool) -> None:
    """Safely configure ~/.hermes/config.yaml to use hermes-router (with automatic backup)."""
    cfg, _ = _load_context()
    res = configure_hermes(cfg=cfg, dry_run=dry_run, configure_auxiliary=not no_auxiliary)
    if dry_run:
        console.print("[yellow]DRY-RUN — nenhuma alteração gravada em ~/.hermes/config.yaml[/]")
        console.print(res["preview_yaml"])
    else:
        console.print(f"[green]Hermes configurado para:[/] {res['base_url']} (model={res['model_default']})")
        if res["backup_path"]:
            console.print(f"[green]Backup criado em:[/] {res['backup_path']}")


@main.command("restore-hermes")
def restore_hermes_cmd() -> None:
    """Restore ~/.hermes/config.yaml from the latest backup."""
    cfg, _ = _load_context()
    restored_from = restore_hermes(cfg.hermes.home_path)
    console.print(f"[green]Configuração do Hermes restaurada a partir de:[/] {restored_from}")


@main.command("install-systemd")
@click.option("--enable/--no-enable", default=True, help="Enable and start systemd user service")
def install_systemd(enable: bool) -> None:
    """Install a Fedora systemd --user service for hermes-router."""
    unit_dir = Path("~/.config/systemd/user").expanduser()
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path = unit_dir / "hermes-router.service"

    exec_bin = shutil.which("hermes-router") or f"{sys.executable} -m hermes_router"
    unit_content = f"""[Unit]
Description=Hermes Auto-Model Intelligent LLM Router
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={exec_bin} serve
Restart=on-failure
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
"""
    unit_path.write_text(unit_content, encoding="utf-8")
    console.print(f"[green]Unit gravada em:[/] {unit_path}")
    if enable:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        subprocess.run(["systemctl", "--user", "enable", "--now", "hermes-router.service"], check=False)
        console.print("[green]Serviço systemd --user habilitado e iniciado.[/]")
