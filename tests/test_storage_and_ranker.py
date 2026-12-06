from pathlib import Path

from hermes_router.config import ProviderConfig, RankingConfig
from hermes_router.models import CandidateModel, ClassificationResult, ComplexityTier
from hermes_router.ranker import rank_candidates
from hermes_router.storage import QuotaStateStore


def test_quota_circuit_breaker_and_adaptive_ranking(tmp_path: Path) -> None:
    store = QuotaStateStore(tmp_path / "router.db", ewma_alpha=0.5)
    providers = {
        "gemini": ProviderConfig(
            enabled=True,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            rpm_limit=2,
            rpd_limit=10,
            tpm_limit=100000,
            reset_timezone="America/Los_Angeles",
        ),
        "openrouter": ProviderConfig(
            enabled=True,
            base_url="https://openrouter.ai/api/v1",
            rpm_limit=20,
            rpd_limit=50,
            tpm_limit=250000,
            reset_timezone="UTC",
        ),
    }

    cands = [
        CandidateModel(
            provider="gemini",
            model_id="gemini-2.5-flash",
            tiers=[ComplexityTier.INTERMEDIATE, ComplexityTier.SIMPLE],
            prior_quality=0.88,
            verified_free=True,
        ),
        CandidateModel(
            provider="openrouter",
            model_id="meta-llama/llama-3.3-70b-instruct:free",
            tiers=[ComplexityTier.INTERMEDIATE],
            prior_quality=0.85,
            verified_free=True,
        ),
    ]
    cls = ClassificationResult(
        tier=ComplexityTier.INTERMEDIATE,
        estimated_input_tokens=200,
        requires_tools=True,
    )

    now = 1_700_000_000.0
    ranked, _ = rank_candidates(
        cands, providers, {"gemini", "openrouter"}, cls, store, RankingConfig(), now_epoch=now
    )
    assert ranked[0].candidate.provider == "gemini"

    # Trigger 429 on Gemini -> circuit opens, OpenRouter becomes #1
    store.record_failure(
        "gemini", "gemini-2.5-flash", "America/Los_Angeles", 429, "rate limit", retry_after_seconds=60.0, now_epoch=now
    )
    ranked2, rejected2 = rank_candidates(
        cands, providers, {"gemini", "openrouter"}, cls, store, RankingConfig(), now_epoch=now + 5.0
    )
    assert len(ranked2) == 1
    assert ranked2[0].candidate.provider == "openrouter"
    assert any("circuit_open" in r["reason"] for r in rejected2)

    # After cooldown expires, Gemini enters half_open and becomes eligible again
    ranked3, _ = rank_candidates(
        cands, providers, {"gemini", "openrouter"}, cls, store, RankingConfig(), now_epoch=now + 65.0
    )
    assert len(ranked3) == 2
    gem_snap = next(r.quota for r in ranked3 if r.candidate.provider == "gemini")
    assert gem_snap.circuit_state == "half_open"

    # Exhaust OpenRouter RPM (20 requests) -> filtered out cleanly
    for _ in range(20):
        store.record_success(
            "openrouter",
            "meta-llama/llama-3.3-70b-instruct:free",
            "UTC",
            latency_ms=400.0,
            ttft_ms=150.0,
            total_tokens=100,
            tools_requested=True,
            tools_valid=True,
            now_epoch=now + 70.0,
        )
    ranked4, rejected4 = rank_candidates(
        cands, providers, {"gemini", "openrouter"}, cls, store, RankingConfig(), now_epoch=now + 71.0
    )
    assert all(r.candidate.provider != "openrouter" for r in ranked4)
    assert any("rpm_exhausted" in r["reason"] for r in rejected4)
    store.close()
