from pathlib import Path

import httpx
import pytest
import respx

from hermes_router.config import CandidateEntryConfig, ProviderConfig, RouterConfig
from hermes_router.models import ComplexityTier
from hermes_router.proxy import RouterEngine
from hermes_router.secrets import SecretStore, upsert_env_file
from hermes_router.server import create_app
from hermes_router.storage import QuotaStateStore


@pytest.mark.asyncio
async def test_fastapi_e2e_auth_paid_block_and_ui(tmp_path: Path) -> None:
    env_path = tmp_path / "router.env"
    upsert_env_file(env_path, "HERMES_ROUTER_API_KEY", "local-test-token")
    upsert_env_file(env_path, "OPENROUTER_API_KEY", "or-test-key")

    cfg = RouterConfig(
        providers={
            "openrouter": ProviderConfig(
                enabled=True,
                base_url="https://openrouter.ai/api/v1",
                api_key_envs=["OPENROUTER_API_KEY"],
                candidates=[
                    CandidateEntryConfig(
                        id="qwen/qwen3-coder:free",
                        tiers=[ComplexityTier.COMPLEX, ComplexityTier.INTERMEDIATE],
                        prior_quality=0.9,
                        supports_tools=True,
                    )
                ],
            )
        }
    )
    cfg.database.path = str(tmp_path / "router.db")
    sec = SecretStore(router_env_path=env_path, hermes_home=tmp_path / "none", use_system_keyring=False)
    store = QuotaStateStore(tmp_path / "router.db")

    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://openrouter.ai/api/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "chat-1",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
                },
            )
        )
        async with httpx.AsyncClient() as upstream_client:
            engine = RouterEngine(config=cfg, secrets=sec, store=store, http_client=upstream_client)
            app = create_app(config=cfg, secrets=sec, store=store, engine=engine, sync_on_startup=False)

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as api:
                # Unauthorized call rejected
                unauth = await api.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]})
                assert unauth.status_code == 401

                headers = {"Authorization": "Bearer local-test-token"}

                # Paid explicit model strictly blocked
                paid_resp = await api.post(
                    "/v1/chat/completions",
                    headers=headers,
                    json={"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                )
                assert paid_resp.status_code == 503

                # Auto-routed free completion succeeds
                ok_resp = await api.post(
                    "/v1/chat/completions",
                    headers={**headers, "x-hermes-router-session": "e2e-conversation"},
                    json={"model": "router/auto", "messages": [{"role": "user", "content": "Refactor this Python class"}]},
                )
                assert ok_resp.status_code == 200
                assert ok_resp.headers["X-Hermes-Router-Model"] == "qwen/qwen3-coder:free"

                sessions_resp = await api.get("/api/sessions")
                assert sessions_resp.status_code == 200
                sessions = sessions_resp.json()["sessions"]
                assert len(sessions) == 1
                assert sessions[0]["session_key"] == "e2e-conversation"
                assert sessions[0]["has_session"] is True
                assert sessions[0]["interactions"] == 1

                detail = await api.get("/api/sessions/e2e-conversation")
                assert detail.status_code == 200
                assert detail.json()["requests"][0]["session_id"] == "e2e-conversation"

                # Models & dashboard endpoints work
                models_resp = await api.get("/v1/models", headers=headers)
                assert models_resp.status_code == 200
                assert any(m["id"] == "router/auto" for m in models_resp.json()["data"])

                ov = await api.get("/api/overview")
                assert ov.status_code == 200
                assert ov.json()["summary"]["total_requests"] == 1
                assert ov.json()["summary"]["total_cost_usd"] == 0.0

                ui = await api.get("/ui")
                assert ui.status_code == 200
                assert "Hermes Auto-Model Router" in ui.text
                assert 'id="model-filter-provider"' in ui.text
                assert 'id="model-filter-tier"' in ui.text
                assert 'data-sort="provider"' in ui.text
                assert 'data-sort="model"' in ui.text
                assert 'data-sort="tiers"' in ui.text
                assert "MODELS_PAGE_SIZE = 10" in ui.text

            await engine.close()
