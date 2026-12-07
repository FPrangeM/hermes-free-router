"""Core data models for routing, quotas, guardrails, and telemetry."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class ComplexityTier(StrEnum):
    """Three-level request complexity classification."""

    SIMPLE = "simple"
    INTERMEDIATE = "intermediate"
    COMPLEX = "complex"


class CandidateModel(BaseModel):
    """A provider/model pair eligible for routing evaluation."""

    provider: str
    model_id: str
    tiers: list[ComplexityTier] = Field(
        default_factory=lambda: [ComplexityTier.INTERMEDIATE]
    )
    prior_quality: float = Field(default=0.75, ge=0.0, le=1.0)
    context_length: int = Field(default=32768, ge=1024)
    supports_tools: bool = True
    supports_vision: bool = False
    supports_json_schema: bool = True
    is_meta_router: bool = False
    verified_free: bool = False
    free_verification_reason: str = "unverified"
    source: str = "config"


class ClassificationResult(BaseModel):
    """Output of the request complexity and capability analyzer."""

    tier: ComplexityTier
    reasons: list[str] = Field(default_factory=list)
    estimated_input_tokens: int = 0
    requires_tools: bool = False
    requires_vision: bool = False
    requires_json_schema: bool = False
    in_tool_loop: bool = False
    is_auxiliary: bool = False


class QuotaSnapshot(BaseModel):
    """Current local rate-limit and circuit-breaker state for a provider/model."""

    provider: str
    model_id: str
    rpm_used: int = 0
    rpm_limit: int = 10
    tpm_used: int = 0
    tpm_limit: int = 100000
    rpd_used: int = 0
    rpd_limit: int = 50
    circuit_state: str = "closed"
    cooldown_until_epoch: float = 0.0
    consecutive_failures: int = 0
    ewma_latency_ms: float = 1200.0
    ewma_ttft_ms: float = 400.0
    success_rate: float = 1.0
    tool_success_rate: float = 1.0
    total_requests: int = 0

    @property
    def headroom_ratio(self) -> float:
        """Return remaining capacity ratio in [0.0, 1.0] across RPM/TPM/RPD."""
        ratios = []
        if self.rpm_limit > 0:
            ratios.append(max(0.0, 1.0 - (self.rpm_used / self.rpm_limit)))
        if self.tpm_limit > 0:
            ratios.append(max(0.0, 1.0 - (self.tpm_used / self.tpm_limit)))
        if self.rpd_limit > 0:
            ratios.append(max(0.0, 1.0 - (self.rpd_used / self.rpd_limit)))
        return min(ratios) if ratios else 0.0


class RankedCandidate(BaseModel):
    """A candidate scored and ordered for execution."""

    candidate: CandidateModel
    quota: QuotaSnapshot
    score: float
    breakdown: dict[str, float] = Field(default_factory=dict)


class RequestAuditRecord(BaseModel):
    """Metadata-only log entry for routing observability (no raw prompt bodies)."""

    request_id: str
    session_id: str | None = None
    created_at: str
    virtual_model: str
    tier: ComplexityTier
    selected_provider: str
    selected_model: str
    attempts: int
    fallback_chain: list[dict[str, Any]] = Field(default_factory=list)
    status: str
    http_status: int
    latency_ms: float
    ttft_ms: float | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: float = 0.0
    requires_tools: bool = False
    tool_calls_returned: int = 0
    error_summary: str | None = None
    reasons: list[str] = Field(default_factory=list)
