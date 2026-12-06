"""Adaptive candidate ranking engine combining tier affinity, quality, latency, and quota."""

from __future__ import annotations

import time

from hermes_router.config import ProviderConfig, RankingConfig
from hermes_router.models import (
    CandidateModel,
    ClassificationResult,
    ComplexityTier,
    QuotaSnapshot,
    RankedCandidate,
)
from hermes_router.storage import QuotaStateStore


def _tier_affinity_score(candidate: CandidateModel, classification: ClassificationResult) -> float:
    """Compute how well the candidate matches the requested complexity tier."""
    tier = classification.tier
    tiers = candidate.tiers
    is_lightweight = any(
        tag in candidate.model_id.lower()
        for tag in ("lite", "8b", "9b", "mini", "nano", "welcome")
    )
    is_flagship = any(
        tag in candidate.model_id.lower()
        for tag in ("pro", "coder", "r1", "405b", "thinking", "70b")
    )

    if tier in tiers:
        # Primary match
        base = 1.0 if tiers[0] == tier else 0.85
    else:
        base = 0.35

    # Prevent wasting advanced flagship quotas on simple tasks
    if tier == ComplexityTier.SIMPLE:
        if is_lightweight or "flash" in candidate.model_id.lower():
            base = min(1.0, base + 0.12)
        elif is_flagship:
            base = max(0.15, base - 0.35)

    # Prefer stronger models for complex engineering/reasoning
    if tier == ComplexityTier.COMPLEX:
        if is_flagship:
            base = min(1.0, base + 0.10)
        elif is_lightweight:
            base = max(0.20, base - 0.30)
        if ComplexityTier.COMPLEX not in tiers:
            # Não deixe latência/cota escolher um modelo sem capacidade de
            # complexidade quando existe pelo menos um candidato apto.
            base = min(base, 0.25)

    # Random meta-router is kept as a resilient fallback rather than top choice
    if candidate.is_meta_router:
        base = min(base, 0.45)

    return round(base, 4)


def rank_candidates(
    candidates: list[CandidateModel],
    providers_cfg: dict[str, ProviderConfig],
    configured_providers: set[str],
    classification: ClassificationResult,
    store: QuotaStateStore,
    ranking_cfg: RankingConfig,
    now_epoch: float | None = None,
) -> tuple[list[RankedCandidate], list[dict[str, str]]]:
    """Filter eligible free candidates and return them ordered by descending adaptive score."""
    now = now_epoch if now_epoch is not None else time.time()
    ranked: list[RankedCandidate] = []
    rejected: list[dict[str, str]] = []

    required_ctx = max(1024, int(classification.estimated_input_tokens * 1.25))

    for cand in candidates:
        if not cand.verified_free:
            rejected.append(
                {
                    "provider": cand.provider,
                    "model": cand.model_id,
                    "reason": cand.free_verification_reason,
                }
            )
            continue

        if cand.provider not in configured_providers:
            rejected.append(
                {
                    "provider": cand.provider,
                    "model": cand.model_id,
                    "reason": "provider_missing_credentials",
                }
            )
            continue

        prov_cfg = providers_cfg.get(cand.provider)
        if prov_cfg is None or not prov_cfg.enabled:
            rejected.append(
                {
                    "provider": cand.provider,
                    "model": cand.model_id,
                    "reason": "provider_disabled",
                }
            )
            continue

        if classification.requires_tools and not cand.supports_tools:
            rejected.append(
                {
                    "provider": cand.provider,
                    "model": cand.model_id,
                    "reason": "missing_tool_support",
                }
            )
            continue

        if classification.requires_vision and not cand.supports_vision:
            rejected.append(
                {
                    "provider": cand.provider,
                    "model": cand.model_id,
                    "reason": "missing_vision_support",
                }
            )
            continue

        if cand.context_length < required_ctx:
            rejected.append(
                {
                    "provider": cand.provider,
                    "model": cand.model_id,
                    "reason": f"context_too_small:{cand.context_length}<{required_ctx}",
                }
            )
            continue

        quota: QuotaSnapshot = store.get_quota_snapshot(
            cand.provider, cand.model_id, prov_cfg, now_epoch=now
        )

        # Enforce circuit breaker & local rate-limit ceilings
        if quota.circuit_state == "open":
            rejected.append(
                {
                    "provider": cand.provider,
                    "model": cand.model_id,
                    "reason": f"circuit_open_cooldown_{int(max(1, quota.cooldown_until_epoch - now))}s",
                }
            )
            continue

        if quota.rpm_used >= quota.rpm_limit:
            rejected.append(
                {
                    "provider": cand.provider,
                    "model": cand.model_id,
                    "reason": f"rpm_exhausted:{quota.rpm_used}/{quota.rpm_limit}",
                }
            )
            continue

        if quota.rpd_used >= quota.rpd_limit:
            rejected.append(
                {
                    "provider": cand.provider,
                    "model": cand.model_id,
                    "reason": f"rpd_exhausted:{quota.rpd_used}/{quota.rpd_limit}",
                }
            )
            continue

        if quota.tpm_used + classification.estimated_input_tokens > quota.tpm_limit and quota.tpm_used > 0:
            rejected.append(
                {
                    "provider": cand.provider,
                    "model": cand.model_id,
                    "reason": f"tpm_headroom_low:{quota.tpm_used}/{quota.tpm_limit}",
                }
            )
            continue

        # Adaptive scoring components in [0.0, 1.0]
        affinity = _tier_affinity_score(cand, classification)

        # Blend prior quality with observed success rate (and tool fidelity when tools are used)
        observed_quality = quota.success_rate
        if classification.requires_tools:
            observed_quality = 0.5 * quota.success_rate + 0.5 * quota.tool_success_rate
        confidence = min(1.0, quota.total_requests / 10.0)
        quality = (1.0 - 0.6 * confidence) * cand.prior_quality + (0.6 * confidence) * observed_quality

        # Latency score: 300ms -> ~0.95, 3000ms -> ~0.40, 10000ms -> ~0.10
        latency_score = max(0.05, min(1.0, 1.0 - (quota.ewma_latency_ms / 10000.0)))
        headroom_score = quota.headroom_ratio

        half_open_penalty = 0.25 if quota.circuit_state == "half_open" else 0.0

        score = (
            ranking_cfg.weight_tier_affinity * affinity
            + ranking_cfg.weight_quality * quality
            + ranking_cfg.weight_latency * latency_score
            + ranking_cfg.weight_quota_headroom * headroom_score
            - half_open_penalty
        )

        ranked.append(
            RankedCandidate(
                candidate=cand,
                quota=quota,
                score=round(score, 4),
                breakdown={
                    "affinity": round(affinity, 4),
                    "quality": round(quality, 4),
                    "latency": round(latency_score, 4),
                    "headroom": round(headroom_score, 4),
                    "half_open_penalty": half_open_penalty,
                },
            )
        )

    ranked.sort(key=lambda r: r.score, reverse=True)
    return ranked, rejected
