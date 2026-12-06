from pathlib import Path

import httpx
import pytest
import respx

from hermes_router.config import CandidateEntryConfig, ProviderConfig, RouterConfig
from hermes_router.models import ComplexityTier
from hermes_router.proxy import RouterEngine
from hermes_router.secrets import SecretStore, upsert_env_file
from hermes_router.storage import QuotaStateStore


def _make_test_engine(tmp_path: Path, client: httpx.AsyncClient) -> RouterEngine:
    env_path = tmp_path / "router.env"
    upsert_env_file(env_path, "GEMINI_API_KEY", "test-gem-key")
    upsert_env_file(env_path, "OPENROUTER_API_KEY", "test-or-key")

    cfg = RouterConfig(
        providers={
            "gemini": ProviderConfig(
                enabled=True,
                base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                api_key_envs=["GEMINI_API_KEY"],
                rpm_limit=10,
                rpd_limit=500,
                reset_timezone="America/Los_Angeles",
                candidates=[
                    CandidateEntryConfig(
                        id="gemini-2.5-flash",
                        tiers=[ComplexityTier.INTERMEDIATE, ComplexityTier.SIMPLE],
                        prior_quality=0.90,
                        supports_tools=True,
                    )
                ],
            ),
            "openrouter": ProviderConfig(
                enabled=True,
                base_url="https://openrouter.ai/api/v1",
                api_key_envs=["OPENROUTER_API_KEY"],
                rpm_limit=20,
                rpd_limit=50,
                reset_timezone="UTC",
                candidates=[
                    CandidateEntryConfig(
                        id="meta-llama/llama-3.3-70b-instruct:free",
                        tiers=[ComplexityTier.INTERMEDIATE],
                        prior_quality=0.82,
                        supports_tools=True,
                    )
                ],
            ),
        }
    )
    sec = SecretStore(router_env_path=env_path, hermes_home=tmp_path / "no_hermes", use_system_keyring=False)
    store = QuotaStateStore(tmp_path / "router.db")
    return RouterEngine(config=cfg, secrets=sec, store=store, http_client=client)


@pytest.mark.asyncio
async def test_failover_on_429_and_gemini_payload_normalization(tmp_path: Path) -> None:
    captured_bodies: list[dict] = []

    with respx.mock(assert_all_called=True) as mock:
        def _gemini_handler(request: httpx.Request) -> httpx.Response:
            import json
            captured_bodies.append(json.loads(request.content))
            return httpx.Response(
                429,
                headers={"Retry-After": "45"},
                json={"error": {"code": 429, "message": "RESOURCE_EXHAUSTED"}},
            )

        mock.post("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions").mock(
            side_effect=_gemini_handler
        )
        mock.post("https://openrouter.ai/api/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "chatcmpl-or-1",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {"name": "ls", "arguments": "{\"path\": \".\"}"},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62},
                },
            )
        )

        async with httpx.AsyncClient() as client:
            engine = _make_test_engine(tmp_path, client)
            data, audit = await engine.execute_non_streaming(
                {
                    "model": "router/auto",
                    "store": True,
                    "max_completion_tokens": 512,
                    "tools": [{"type": "function", "function": {"name": "ls", "parameters": {}}}],
                    "messages": [
                        {"role": "developer", "content": "Be concise"},
                        {"role": "user", "content": "Analise este código Python e liste os arquivos."},
                    ],
                }
            )
            await engine.close()

    # Verify Gemini normalization stripped unsupported fields and converted developer -> system
    assert captured_bodies[0]["messages"][0]["role"] == "system"
    assert "store" not in captured_bodies[0]
    assert captured_bodies[0]["max_tokens"] == 512

    # Verify automatic failover succeeded on OpenRouter and logged tool call
    assert audit.selected_provider == "openrouter"
    assert audit.attempts == 2
    assert audit.tool_calls_returned == 1
    assert data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "ls"


@pytest.mark.asyncio
async def test_streaming_pre_first_token_failover_on_sse_error(tmp_path: Path) -> None:
    with respx.mock(assert_all_called=True) as mock:
        # Gemini returns 200 OK but embeds an SSE error frame before emitting content
        sse_err = b'data: {"error": {"code": 429, "message": "Overloaded"}}\n\n'
        mock.post("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions").mock(
            return_value=httpx.Response(200, content=sse_err, headers={"content-type": "text/event-stream"})
        )

        sse_ok = (
            b'data: {"id":"1","choices":[{"index":0,"delta":{"role":"assistant","content":"Ola"}}]}\n\n'
            b'data: {"id":"1","choices":[{"index":0,"delta":{"content":" mundo"}}],"usage":{"prompt_tokens":10,"completion_tokens":2}}\n\n'
            b"data: [DONE]\n\n"
        )
        mock.post("https://openrouter.ai/api/v1/chat/completions").mock(
            return_value=httpx.Response(200, content=sse_ok, headers={"content-type": "text/event-stream"})
        )

        async with httpx.AsyncClient() as client:
            engine = _make_test_engine(tmp_path, client)
            stream_gen, headers = await engine.execute_streaming(
                {
                    "model": "router/auto",
                    "stream": True,
                    "messages": [{"role": "user", "content": "Analise este script Python."}],
                }
            )
            chunks = [chunk.decode("utf-8") async for chunk in stream_gen]
            await engine.close()

    joined = "".join(chunks)
    assert headers["X-Hermes-Router-Provider"] == "openrouter"
    assert headers["X-Hermes-Router-Attempts"] == "2"
    assert "Ola" in joined and "mundo" in joined
    assert "[DONE]" in joined
