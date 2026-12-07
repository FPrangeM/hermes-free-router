"""Tests for the behaviors added after the 13-test baseline.

Covers: non-streaming completeness gate (+ failover), streaming degraded
telemetry, classifier context/tool-loop escalation and the ranker complexity
penalty. No network: all upstream calls are mocked with respx.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from hermes_router.classifier import classify_request
from hermes_router.config import (
    CandidateEntryConfig,
    ClassifierConfig,
    ProviderConfig,
    RankingConfig,
    RouterConfig,
)
from hermes_router.models import (
    CandidateModel,
    ClassificationResult,
    ComplexityTier,
)
from hermes_router.proxy import RouterEngine, _completion_gate, _stream_gate
from hermes_router.ranker import rank_candidates
from hermes_router.secrets import SecretStore, upsert_env_file
from hermes_router.storage import QuotaStateStore


def _engine(
    tmp_path: Path,
    providers: dict[str, tuple[str, list[tuple[str, list[ComplexityTier], float]]]],
    client: httpx.AsyncClient | None,
) -> RouterEngine:
    env_path = tmp_path / "router.env"
    upsert_env_file(env_path, "GEMINI_API_KEY", "test-gem-key")
    upsert_env_file(env_path, "OPENROUTER_API_KEY", "test-or-key")

    cfg = RouterConfig(
        providers={
            name: ProviderConfig(
                enabled=True,
                base_url=base_url,
                api_key_envs=[f"{name.upper()}_API_KEY"],
                rpm_limit=10,
                rpd_limit=500,
                reset_timezone="UTC",
                candidates=[
                    CandidateEntryConfig(
                        id=model_id,
                        tiers=list(tiers),
                        prior_quality=prior,
                        supports_tools=True,
                    )
                    for model_id, tiers, prior in cands
                ],
            )
            for name, (base_url, cands) in providers.items()
        }
    )
    sec = SecretStore(router_env_path=env_path, hermes_home=tmp_path / "no_hermes", use_system_keyring=False)
    store = QuotaStateStore(tmp_path / "router.db")
    return RouterEngine(config=cfg, secrets=sec, store=store, http_client=client)


def _two_provider_engine(tmp_path: Path, client: httpx.AsyncClient) -> RouterEngine:
    return _engine(
        tmp_path,
        {
            "gemini": (
                "https://generativelanguage.googleapis.com/v1beta/openai",
                [("gemini-2.5-flash", [ComplexityTier.INTERMEDIATE, ComplexityTier.SIMPLE], 0.90)],
            ),
            "openrouter": (
                "https://openrouter.ai/api/v1",
                [
                    (
                        "meta-llama/llama-3.3-70b-instruct:free",
                        [ComplexityTier.INTERMEDIATE],
                        0.82,
                    )
                ],
            ),
        },
        client,
    )


def _sse(*events: str) -> bytes:
    return "".join(f"data: {event}\n\n" for event in events).encode("utf-8")


# ---------------------------------------------------------------------------
# Non-streaming completeness gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data, reason",
    [
        ({"choices": []}, "empty_choices"),
        ({"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]}, "empty_content"),
        ({"choices": [{"message": {"content": "parcial"}, "finish_reason": "length"}]}, "finish_reason_length"),
        ({"choices": [{"message": {"content": "parcial"}, "finish_reason": "content_filter"}]}, "finish_reason_content_filter"),
        ({"choices": [{"message": {"content": "parcial"}, "finish_reason": "max_tokens"}]}, "finish_reason_max_tokens"),
        (
            {
                "choices": [
                    {
                        "message": {"content": "", "tool_calls": [{"function": {"name": "f", "arguments": "{"}}]},
                        "finish_reason": "tool_calls",
                    }
                ]
            },
            "invalid_tool_call_arguments",
        ),
    ],
)
def test_completion_gate_rejects_incomplete_or_invalid_responses(data: dict, reason: str) -> None:
    ok, gate_reason = _completion_gate(data)
    assert ok is False
    assert gate_reason == reason


def test_completion_gate_accepts_valid_tool_call_without_content() -> None:
    data = {
        "choices": [
            {
                "message": {"content": None, "tool_calls": [{"function": {"name": "f", "arguments": '{"a": 1}'}}]},
                "finish_reason": "tool_calls",
            }
        ]
    }
    ok, reason = _completion_gate(data)
    assert ok is True
    assert reason == "ok_tool_calls"


def test_completion_gate_accepts_plain_content() -> None:
    ok, reason = _completion_gate({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
    assert ok is True
    assert reason == "ok_content"


# ---------------------------------------------------------------------------
# Non-streaming: failover on a truncated first candidate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_streaming_failover_when_first_candidate_truncated(tmp_path: Path) -> None:
    async with httpx.AsyncClient() as client:
        engine = _two_provider_engine(tmp_path, client)
        try:
            with respx.mock(assert_all_called=True) as mock:
                mock.post("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions").mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "id": "cmpl-trunc",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": "resposta truncada"},
                                    "finish_reason": "length",
                                }
                            ],
                            "usage": {"prompt_tokens": 20, "completion_tokens": 4, "total_tokens": 24},
                        },
                    )
                )
                mock.post("https://openrouter.ai/api/v1/chat/completions").mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "id": "cmpl-ok",
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": "resposta completa"},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 20, "completion_tokens": 6, "total_tokens": 26},
                        },
                    )
                )

                data, audit = await engine.execute_non_streaming(
                    {
                        "model": "router/auto",
                        "stream": False,
                        "messages": [
                            {
                                "role": "user",
                                "content": "Explique este endpoint Python e escreva testes unitários pytest.",
                            }
                        ],
                    }
                )
                logged = engine.store.recent_requests(1)[0]
        finally:
            await engine.close()

    assert data["choices"][0]["message"]["content"] == "resposta completa"
    assert audit.selected_provider == "openrouter"
    assert audit.attempts == 2
    assert audit.fallback_chain[0]["status"] == 422
    assert audit.fallback_chain[0]["error"] == "finish_reason_length"

    assert logged["status"] == "ok"
    assert logged["attempts"] == 2


# ---------------------------------------------------------------------------
# Streaming: degraded telemetry (content already delivered is not reverted)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "events, expected_reason",
    [
        (
            [
                '{"id":"1","choices":[{"index":0,"delta":{"content":"resposta"}}]}',
                '{"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"length"}]}',
                "[DONE]",
            ],
            "finish_reason_length",
        ),
        (
            [
                '{"id":"1","choices":[{"index":0,"delta":{"content":""}}]}',
                '{"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
                "[DONE]",
            ],
            "empty_content",
        ),
    ],
)
async def test_streaming_records_degraded_and_keeps_partial_content(
    tmp_path: Path, events: list[str], expected_reason: str
) -> None:
    async with httpx.AsyncClient() as client:
        engine = _engine(
            tmp_path,
            {
                "gemini": (
                    "https://generativelanguage.googleapis.com/v1beta/openai",
                    [("gemini-2.5-flash", [ComplexityTier.SIMPLE], 0.9)],
                )
            },
            client,
        )
        try:
            with respx.mock(assert_all_called=True) as mock:
                mock.post("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions").mock(
                    return_value=httpx.Response(200, content=_sse(*events), headers={"content-type": "text/event-stream"})
                )
                stream_gen, _headers = await engine.execute_streaming(
                    {"model": "router/auto", "stream": True, "messages": [{"role": "user", "content": "Diga oi"}]}
                )
                chunks = [chunk.decode("utf-8") async for chunk in stream_gen]
                logged = engine.store.recent_requests(1)[0]
        finally:
            await engine.close()

    joined = "".join(chunks)
    assert "[DONE]" in joined
    assert logged["status"] == "degraded"
    assert logged["error_summary"] == expected_reason


# ---------------------------------------------------------------------------
# Classifier: context and tool-loop escalation
# ---------------------------------------------------------------------------


def _prompt_with_chars(n: int) -> str:
    # ~3.6 chars/token estimate: 1 char ~ 0.33 token
    return "descreva o problema " * (n // 20 + 1)


@pytest.mark.parametrize(
    "chars, expected",
    [
        (100_000, ComplexityTier.INTERMEDIATE),  # ~33k tokens -> long context
        (400_000, ComplexityTier.COMPLEX),  # ~133k tokens -> complex context
    ],
)
def test_classifier_escalates_on_total_context(chars: int, expected: ComplexityTier) -> None:
    res = classify_request(
        {"model": "router/auto", "messages": [{"role": "user", "content": _prompt_with_chars(chars)}]},
        ClassifierConfig(),
    )
    assert res.tier == expected
    if expected == ComplexityTier.COMPLEX:
        assert any("complex_context" in r for r in res.reasons)
    else:
        assert any("long_context" in r for r in res.reasons)


def test_classifier_escalates_on_tool_loop_depth() -> None:
    cfg = ClassifierConfig()
    single = classify_request(
        {
            "model": "router/auto",
            "messages": [
                {"role": "user", "content": "ok"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
                {"role": "tool", "tool_call_id": "1", "content": "ok"},
            ],
        },
        cfg,
    )
    assert single.in_tool_loop is True
    assert single.tier == ComplexityTier.INTERMEDIATE

    deep = {
        "model": "router/auto",
        "messages": [{"role": "user", "content": "ok"}]
        + [
            {"role": "tool", "tool_call_id": str(i), "content": "ok"}
            for i in range(cfg.complex_min_tool_turns)
        ],
    }
    res = classify_request(deep, cfg)
    assert res.in_tool_loop is True
    assert res.tier == ComplexityTier.COMPLEX
    assert any("complex_tool_loop" in r for r in res.reasons)


# ---------------------------------------------------------------------------
# Ranker: complex-tier penalty
# ---------------------------------------------------------------------------


def _candidates() -> list[CandidateModel]:
    return [
        CandidateModel(
            provider="openrouter",
            model_id="capable:free",
            tiers=[ComplexityTier.COMPLEX],
            prior_quality=0.9,
            context_length=131072,
            verified_free=True,
        ),
        CandidateModel(
            provider="gemini",
            model_id="incapable:flash",
            tiers=[ComplexityTier.INTERMEDIATE, ComplexityTier.SIMPLE],
            prior_quality=0.9,
            context_length=131072,
            verified_free=True,
        ),
    ]


def test_ranker_penalizes_model_without_complex_tier(tmp_path: Path) -> None:
    from hermes_router.config import ProviderConfig

    providers = {
        "openrouter": ProviderConfig(enabled=True, base_url="https://openrouter.ai/api/v1"),
        "gemini": ProviderConfig(enabled=True, base_url="https://generativelanguage.googleapis.com/v1beta/openai"),
    }
    store = QuotaStateStore(tmp_path / "router.db")
    try:
        cls = ClassificationResult(
            tier=ComplexityTier.COMPLEX,
            estimated_input_tokens=500,
            requires_tools=True,
        )
        ranked, _ = rank_candidates(
            _candidates(),
            providers,
            {"openrouter", "gemini"},
            cls,
            store,
            RankingConfig(),
        )
        assert [r.candidate.model_id for r in ranked] == ["capable:free", "incapable:flash"]
        assert ranked[0].breakdown["affinity"] == 1.0
        # Modelo sem capacidade complexa fica no teto de 0.25 (não é restrição dura).
        assert ranked[1].breakdown["affinity"] == 0.25
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Transport timeout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_streaming_read_timeout_is_300s(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        {
            "gemini": (
                "https://generativelanguage.googleapis.com/v1beta/openai",
                [("gemini-2.5-flash", [ComplexityTier.SIMPLE], 0.9)],
            )
        },
        None,
    )
    try:
        assert engine.http.timeout.read == 300.0
    finally:
        await engine.close()