"""Tests for the new /api/metrics and /api/sessions endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import sqlite3

import httpx
import pytest
from httpx import ASGITransport

from hermes_router.config import RouterConfig, ProviderConfig, CandidateEntryConfig
from hermes_router.models import ComplexityTier, RequestAuditRecord
from hermes_router.server import create_app
from hermes_router.storage import QuotaStateStore
from hermes_router.secrets import SecretStore, upsert_env_file
from hermes_router.proxy import RouterEngine
from pathlib import Path


@pytest.fixture
def app(tmp_path: Path):
    env = tmp_path / "router.env"
    upsert_env_file(env, "GEMINI_API_KEY", "test")
    upsert_env_file(env, "OPENROUTER_API_KEY", "test")

    cfg = RouterConfig(
        providers={
            "gemini": ProviderConfig(
                enabled=True,
                base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                api_key_envs=["GEMINI_API_KEY"],
                rpm_limit=10,
                rpd_limit=500,
                reset_timezone="UTC",
                candidates=[
                    CandidateEntryConfig(
                        id="gemini-2.5-flash",
                        tiers=[ComplexityTier.INTERMEDIATE, ComplexityTier.SIMPLE],
                        prior_quality=0.9,
                        supports_tools=True,
                    ),
                ],
            ),
            "openrouter": ProviderConfig(
                enabled=True,
                base_url="https://openrouter.ai/api/v1",
                api_key_envs=["OPENROUTER_API_KEY"],
                rpm_limit=10,
                rpd_limit=500,
                reset_timezone="UTC",
                candidates=[
                    CandidateEntryConfig(
                        id="meta-llama/llama-3.3-70b-instruct:free",
                        tiers=[ComplexityTier.INTERMEDIATE],
                        prior_quality=0.85,
                        supports_tools=True,
                    ),
                ],
            ),
        }
    )
    sec = SecretStore(router_env_path=env, hermes_home=tmp_path / "no_hermes", use_system_keyring=False)
    store = QuotaStateStore(tmp_path / "router.db")
    engine = RouterEngine(config=cfg, secrets=sec, store=store)
    fastapi_app = create_app(
        config=cfg, secrets=sec, store=store, engine=engine, sync_on_startup=False
    )
    return fastapi_app, store, engine


def _record(i: int, now: str | None = None, session_id: str | None = None) -> RequestAuditRecord:
    created_at = now or (
        datetime.now(timezone.utc) + timedelta(seconds=i)
    ).isoformat()
    return RequestAuditRecord(
        request_id=f"req-{i}",
        session_id=session_id,
        created_at=created_at,
        virtual_model="router/auto",
        tier=ComplexityTier.INTERMEDIATE if i % 2 == 0 else ComplexityTier.COMPLEX,
        selected_provider="gemini" if i % 2 == 0 else "openrouter",
        selected_model="gemini-2.5-flash" if i % 2 == 0 else "meta-llama/llama-3.3-70b-instruct:free",
        attempts=1,
        fallback_chain=[],
        status="ok" if i < 4 else "failed",
        http_status=200 if i < 4 else 500,
        latency_ms=100.0 + i * 10,
        ttft_ms=30.0 + i,
        prompt_tokens=50 + i * 5,
        completion_tokens=20 + i * 2,
        estimated_cost_usd=0.0,
        requires_tools=False,
        tool_calls_returned=0,
        error_summary=None,
        reasons=["long_context"] if i >= 3 else [],
    )


@pytest.mark.asyncio
async def test_metrics_endpoint(app):
    fastapi_app, store, engine = app
    transport = ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        now = datetime.now(timezone.utc).isoformat()
        for i in range(5):
            store.log_request(_record(i, now))

        resp = await client.get("/api/metrics?days=14")
        assert resp.status_code == 200
        data = resp.json()
        assert "window_days" in data
        assert "summary" in data
        assert "by_model" in data
        assert "daily" in data
        assert "today" in data
        assert "last_week_same_day" in data
        assert len(data["by_model"]) == 2
        assert data["summary"]["total_requests"] == 5

        resp2 = await client.get("/api/sessions?limit=10")
        assert resp2.status_code == 200
        data2 = resp2.json()
        assert "sessions" in data2
        assert len(data2["sessions"]) == 5
        assert all(item["interactions"] == 1 for item in data2["sessions"])
        assert all(item["has_session"] is False for item in data2["sessions"])

    await engine.close()


@pytest.mark.asyncio
async def test_sessions_grouped_by_header_and_detail(app):
    fastapi_app, store, engine = app
    base = datetime.now(timezone.utc)
    store.log_request(_record(0, (base + timedelta(seconds=0)).isoformat(), "conv-a"))
    store.log_request(_record(1, (base + timedelta(seconds=1)).isoformat(), "conv-a"))
    store.log_request(_record(2, (base + timedelta(seconds=2)).isoformat(), "conv-b"))
    store.log_request(_record(3, (base + timedelta(seconds=3)).isoformat()))

    transport = ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        sessions = (await client.get("/api/sessions")).json()["sessions"]
        by_key = {item["session_key"]: item for item in sessions}
        assert set(by_key) == {"conv-a", "conv-b", "req-3"}
        assert by_key["conv-a"]["interactions"] == 2
        assert by_key["conv-a"]["has_session"] is True
        assert by_key["conv-a"]["ok"] == 2
        assert by_key["req-3"]["has_session"] is False
        assert by_key["conv-a"]["tiers"] == ["complex", "intermediate"]

        detail = await client.get("/api/sessions/conv-a")
        assert detail.status_code == 200
        requests = detail.json()["requests"]
        assert [r["request_id"] for r in requests] == ["req-0", "req-1"]
        assert requests[0]["session_key"] == "conv-a"

        missing = await client.get("/api/sessions/does-not-exist")
        assert missing.status_code == 404

    await engine.close()


@pytest.mark.asyncio
async def test_chat_completions_forwards_session_header(app, monkeypatch):
    fastapi_app, store, engine = app
    captured: dict[str, str | None] = {}

    async def fake_execute(payload, session_id=None):
        captured["session_id"] = session_id
        return {"choices": []}, _record(0)

    monkeypatch.setattr(engine, "execute_non_streaming", fake_execute)
    token = fastapi_app.state.local_token
    transport = ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {token}",
                "x-hermes-router-session": "hermes-conv-42",
            },
            json={"model": "router/auto", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 200
        assert captured["session_id"] == "hermes-conv-42"

        await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}", "x-session-id": "alias-7"},
            json={"model": "router/auto", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert captured["session_id"] == "alias-7"

        await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "router/auto", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert captured["session_id"] is None

    await engine.close()


def test_request_logs_schema_migrates_for_session_grouping(tmp_path: Path) -> None:
    db_path = tmp_path / "old-router.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE request_logs (
            request_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            virtual_model TEXT NOT NULL,
            tier TEXT NOT NULL,
            selected_provider TEXT NOT NULL,
            selected_model TEXT NOT NULL,
            attempts INTEGER NOT NULL,
            fallback_chain_json TEXT NOT NULL,
            status TEXT NOT NULL,
            http_status INTEGER NOT NULL,
            latency_ms REAL NOT NULL,
            ttft_ms REAL,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
            requires_tools INTEGER NOT NULL DEFAULT 0,
            tool_calls_returned INTEGER NOT NULL DEFAULT 0,
            error_summary TEXT,
            reasons_json TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    store = QuotaStateStore(db_path)
    try:
        columns = {
            row["name"]
            for row in store._conn.execute("PRAGMA table_info(request_logs)")
        }
        assert "session_id" in columns
        store.log_request(_record(0, session_id="migrated-conv"))
        sessions = store.recent_sessions()
        assert sessions[0]["session_key"] == "migrated-conv"
        assert sessions[0]["interactions"] == 1
    finally:
        store.close()

