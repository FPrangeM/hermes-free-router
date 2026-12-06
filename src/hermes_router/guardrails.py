"""Fail-closed zero-billing guardrails for all providers and models."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from hermes_router.models import CandidateModel

# Explicit free-tier allowlists for providers without reliable per-model pricing in /v1/models
DEFAULT_GEMINI_FREE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:models/)?gemini-\d+(?:\.\d+)?-flash(?:-lite)?(?:-[a-z0-9.-]+)?$"),
    re.compile(r"^(?:models/)?gemini-\d+(?:\.\d+)?-pro(?:-(?:exp|preview)[a-z0-9.-]*)?$"),
    re.compile(r"^(?:models/)?gemini-(?:flash|flash-lite|pro)-latest$"),
    re.compile(r"^(?:models/)?gemma-3-[a-z0-9.-]+$"),
)

_GEMINI_BLOCKED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r".*(?:veo|imagen|ultra|tts|robotics|embedding|aqa|computer-use|-image|-native-audio|-live).*"),
)

DEFAULT_NOUS_FREE_MODELS: frozenset[str] = frozenset(
    {
        "nous/welcome",
    }
)

DEFAULT_GROQ_FREE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^llama-3\.1-8b-instant$"),
    re.compile(r"^llama-3\.3-70b-versatile$"),
    re.compile(r"^qwen/qwen3-32b$"),
    re.compile(r"^openai/gpt-oss-(?:20b|120b)$"),
)


@dataclass
class FreeOnlyEnforcer:
    """Strictly verifies that every routed model is $0.00 (fail-closed)."""

    strict_free_only: bool = True
    # Maps model_id -> {"prompt": str|float, "completion": str|float, ...}
    openrouter_catalog: dict[str, dict] = field(default_factory=dict)
    openrouter_catalog_synced: bool = False
    nous_catalog: dict[str, dict] = field(default_factory=dict)
    nous_catalog_synced: bool = False
    nous_free_models: set[str] = field(default_factory=lambda: set(DEFAULT_NOUS_FREE_MODELS))

    @staticmethod
    def _is_zero_price(val: object) -> bool:
        if val is None:
            return False
        try:
            return float(str(val)) == 0.0
        except (ValueError, TypeError):
            return False

    def verify(self, candidate: CandidateModel) -> tuple[bool, str]:
        """Return (is_allowed, reason). Fails closed if free status cannot be proven."""
        if not self.strict_free_only:
            return True, "strict_free_only_disabled"

        provider = candidate.provider.lower()
        model_id = candidate.model_id.strip()

        if provider == "ollama":
            return True, "local_ollama_zero_cost"

        if provider == "openrouter":
            if model_id == "openrouter/free":
                return True, "openrouter_free_meta_router"
            if not model_id.endswith(":free"):
                return False, "blocked_non_free_openrouter_suffix"
            if self.openrouter_catalog_synced:
                info = self.openrouter_catalog.get(model_id)
                if info is None:
                    return False, "blocked_not_in_openrouter_live_catalog"
                pricing = info.get("pricing") or {}
                if not (
                    self._is_zero_price(pricing.get("prompt"))
                    and self._is_zero_price(pricing.get("completion"))
                ):
                    return False, "blocked_openrouter_nonzero_pricing"
                return True, "verified_openrouter_catalog_zero_price"
            return True, "verified_openrouter_free_suffix_offline"

        if provider == "gemini":
            clean_id = model_id.removeprefix("models/").lower()
            if any(pat.match(clean_id) for pat in _GEMINI_BLOCKED_PATTERNS):
                return False, "blocked_gemini_non_free_family"
            if any(pat.match(clean_id) for pat in DEFAULT_GEMINI_FREE_PATTERNS):
                return True, "verified_gemini_free_allowlist"
            return False, "blocked_unverified_gemini_model"

        if provider == "nous":
            if self.nous_catalog_synced:
                info = self.nous_catalog.get(model_id)
                if info is None:
                    return False, "blocked_not_in_nous_live_catalog"
                pricing = info.get("pricing") or {}
                if not (
                    self._is_zero_price(pricing.get("prompt"))
                    and self._is_zero_price(pricing.get("completion"))
                ):
                    return False, "blocked_nous_nonzero_pricing"
                return True, "verified_nous_catalog_zero_price"
            if model_id in self.nous_free_models or model_id.endswith(":free"):
                return True, "verified_nous_free_allowlist"
            return False, "blocked_unverified_nous_model"

        if provider == "groq":
            if any(pat.match(model_id) for pat in DEFAULT_GROQ_FREE_PATTERNS):
                return True, "verified_groq_free_allowlist"
            return False, "blocked_unverified_groq_model"

        return False, f"blocked_unknown_provider:{provider}"

    def filter_and_tag(self, candidates: list[CandidateModel]) -> list[CandidateModel]:
        """Tag every candidate with verification status and return allowed ones."""
        allowed: list[CandidateModel] = []
        for cand in candidates:
            ok, reason = self.verify(cand)
            cand.verified_free = ok
            cand.free_verification_reason = reason
            if ok:
                allowed.append(cand)
        return allowed
