"""FastAPI OpenAI-compatible HTTP server and local dashboard API."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from hermes_router.config import RouterConfig, default_router_env_path, load_config
from hermes_router.proxy import FailoverExhaustedError, RouterEngine
from hermes_router.secrets import SecretStore
from hermes_router.storage import QuotaStateStore

_UI_PATH = Path(__file__).resolve().parent / "ui" / "index.html"


def create_app(
    config: RouterConfig | None = None,
    secrets: SecretStore | None = None,
    store: QuotaStateStore | None = None,
    engine: RouterEngine | None = None,
    sync_on_startup: bool = True,
) -> FastAPI:
    """Build the FastAPI application exposing OpenAI endpoints and the local dashboard."""
    cfg = config or load_config()
    sec = secrets or SecretStore(
        router_env_path=default_router_env_path(),
        hermes_home=cfg.hermes.home_path,
        use_system_keyring=cfg.security.use_system_keyring,
    )
    local_token = sec.ensure_local_router_key(cfg.server.local_api_key_env)
    db_store = store or QuotaStateStore(cfg.database.db_path, ewma_alpha=cfg.ranking.ewma_alpha)
    router_engine = engine or RouterEngine(config=cfg, secrets=sec, store=db_store)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        bg_task: asyncio.Task | None = None
        if sync_on_startup:
            with contextlib.suppress(Exception):
                await router_engine.sync_all_catalogs(force=True)

            async def _periodic_sync() -> None:
                while True:
                    await asyncio.sleep(900)
                    with contextlib.suppress(Exception):
                        await router_engine.sync_all_catalogs(force=False)

            bg_task = asyncio.create_task(_periodic_sync())
        try:
            yield
        finally:
            if bg_task is not None:
                bg_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await bg_task
            await router_engine.close()

    app = FastAPI(title="Hermes Auto-Model Router", version="0.1.0", lifespan=lifespan)
    app.state.engine = router_engine
    app.state.local_token = local_token

    def verify_bearer(authorization: str | None = Header(default=None)) -> None:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing Bearer token")
        provided = authorization[len("Bearer ") :].strip()
        if not hmac.compare_digest(provided, local_token):
            raise HTTPException(status_code=401, detail="Invalid router token")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        configured = sorted(router_engine.configured_providers())
        return {
            "status": "ok",
            "strict_free_only": cfg.security.strict_free_only,
            "configured_providers": configured,
            "verified_free_models": len(router_engine.candidates),
        }

    @app.get("/v1/models", dependencies=[Depends(verify_bearer)])
    async def list_models() -> dict[str, Any]:
        now = int(time.time())
        virtuals = [
            "router/auto",
            "router/simple",
            "router/intermediate",
            "router/complex",
            "router/auxiliary",
        ]
        data = [
            {"id": vid, "object": "model", "created": now, "owned_by": "hermes-router"}
            for vid in virtuals
        ]
        for cand in router_engine.candidates:
            data.append(
                {
                    "id": cand.model_id,
                    "object": "model",
                    "created": now,
                    "owned_by": cand.provider,
                    "context_length": cand.context_length,
                }
            )
        return {"object": "list", "data": data}

    @app.post("/v1/chat/completions", dependencies=[Depends(verify_bearer)])
    async def chat_completions(request: Request):
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
            raise HTTPException(status_code=400, detail="Payload must include messages list")

        is_stream = bool(payload.get("stream", False))
        try:
            if is_stream:
                stream_gen, headers = await router_engine.execute_streaming(payload)
                return StreamingResponse(
                    stream_gen,
                    media_type="text/event-stream",
                    headers=headers,
                )
            data, audit = await router_engine.execute_non_streaming(payload)
            return JSONResponse(
                content=data,
                headers={
                    "X-Hermes-Router-Tier": audit.tier.value,
                    "X-Hermes-Router-Provider": audit.selected_provider,
                    "X-Hermes-Router-Model": audit.selected_model,
                    "X-Hermes-Router-Attempts": str(audit.attempts),
                },
            )
        except FailoverExhaustedError as exc:
            return JSONResponse(
                status_code=exc.status_code if exc.status_code >= 400 else 503,
                content={
                    "error": {
                        "message": exc.message,
                        "type": "router_failover_exhausted",
                        "code": exc.status_code,
                        "attempts": exc.attempts,
                    }
                },
            )

    @app.get("/api/overview")
    async def api_overview() -> dict[str, Any]:
        configured = router_engine.configured_providers()
        providers_info = []
        for prov_name, prov_cfg in cfg.providers.items():
            if not prov_cfg.enabled:
                continue
            prov_cands = [c for c in router_engine.candidates if c.provider == prov_name]
            snap = (
                db_store.get_quota_snapshot(prov_name, prov_cands[0].model_id, prov_cfg)
                if prov_cands
                else db_store.get_quota_snapshot(prov_name, "_provider", prov_cfg)
            )
            providers_info.append(
                {
                    "provider": prov_name,
                    "configured": prov_name in configured,
                    "rpm_used": snap.rpm_used,
                    "rpm_limit": prov_cfg.rpm_limit,
                    "tpm_used": snap.tpm_used,
                    "tpm_limit": prov_cfg.tpm_limit,
                    "rpd_used": snap.rpd_used,
                    "rpd_limit": prov_cfg.rpd_limit,
                    "reset_timezone": prov_cfg.reset_timezone,
                    "models_count": len(prov_cands),
                }
            )
        return {
            "summary": db_store.summary_stats(),
            "providers": providers_info,
            "strict_free_only": cfg.security.strict_free_only,
            "last_catalog_sync_epoch": router_engine.last_catalog_sync_epoch,
        }

    @app.get("/api/models")
    async def api_models() -> dict[str, Any]:
        configured = router_engine.configured_providers()
        items = []
        for cand in router_engine.candidates:
            prov_cfg = cfg.providers[cand.provider]
            snap = db_store.get_quota_snapshot(cand.provider, cand.model_id, prov_cfg)
            items.append(
                {
                    "provider": cand.provider,
                    "model_id": cand.model_id,
                    "tiers": [t.value for t in cand.tiers],
                    "prior_quality": cand.prior_quality,
                    "context_length": cand.context_length,
                    "supports_tools": cand.supports_tools,
                    "supports_vision": cand.supports_vision,
                    "verified_free": cand.verified_free,
                    "free_reason": cand.free_verification_reason,
                    "configured": cand.provider in configured,
                    "circuit_state": snap.circuit_state,
                    "cooldown_until_epoch": snap.cooldown_until_epoch,
                    "ewma_latency_ms": round(snap.ewma_latency_ms, 1),
                    "success_rate": round(snap.success_rate, 3),
                    "tool_success_rate": round(snap.tool_success_rate, 3),
                    "total_requests": snap.total_requests,
                }
            )
        return {"models": items}

    @app.get("/api/history")
    async def api_history(limit: int = 50) -> dict[str, Any]:
        return {"requests": db_store.recent_requests(limit=max(1, min(200, limit)))}

    @app.post("/api/sync")
    async def api_sync() -> dict[str, Any]:
        return await router_engine.sync_all_catalogs(force=True)

    @app.get("/ui", response_class=HTMLResponse)
    async def ui_page() -> HTMLResponse:
        if not _UI_PATH.is_file():
            return HTMLResponse("<h1>Dashboard UI not found</h1>", status_code=404)
        return HTMLResponse(_UI_PATH.read_text(encoding="utf-8"))

    return app
