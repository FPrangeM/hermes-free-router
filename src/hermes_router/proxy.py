"""Routing engine, catalog synchronization, and pre-stream failover proxy."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from hermes_router.adapters import build_adapters
from hermes_router.adapters.base import ProviderAdapter
from hermes_router.adapters.nous import NousAdapter
from hermes_router.adapters.openrouter import OpenRouterAdapter
from hermes_router.classifier import classify_request
from hermes_router.config import RouterConfig, build_initial_candidates
from hermes_router.guardrails import FreeOnlyEnforcer
from hermes_router.models import (
    CandidateModel,
    ClassificationResult,
    RankedCandidate,
    RequestAuditRecord,
)
from hermes_router.ranker import rank_candidates
from hermes_router.secrets import SecretStore
from hermes_router.storage import QuotaStateStore

logger = logging.getLogger(__name__)


def _validate_tool_calls_in_choice(choice: dict[str, Any]) -> tuple[int, bool]:
    """Validate tool_calls JSON arguments in a non-streaming completion choice."""
    msg = choice.get("message") or {}
    tcs = msg.get("tool_calls") or []
    if not tcs:
        return 0, True
    for tc in tcs:
        fn = tc.get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, str) and args.strip():
            try:
                json.loads(args)
            except json.JSONDecodeError:
                return len(tcs), False
    return len(tcs), True


def _completion_gate(data: dict[str, Any]) -> tuple[bool, str]:
    """Return (acceptable, reason) for a non-streaming chat completion.

    HTTP 200 is not enough: an empty answer, a truncated answer, or malformed
    tool arguments must not be recorded as a successful route.
    """
    choices = data.get("choices") or []
    if not choices:
        return False, "empty_choices"

    choice = choices[0] or {}
    message = choice.get("message") or {}
    content = message.get("content")
    if not isinstance(content, str):
        content = ""
    tool_calls = message.get("tool_calls") or []
    finish_reason = choice.get("finish_reason")

    if finish_reason in {"length", "content_filter", "max_tokens"}:
        return False, f"finish_reason_{finish_reason}"
    if tool_calls:
        _, valid = _validate_tool_calls_in_choice(choice)
        if not valid:
            return False, "invalid_tool_call_arguments"
        return True, "ok_tool_calls"
    if not content.strip():
        return False, "empty_content"
    return True, "ok_content"


def _stream_gate(content: str, tool_calls_seen: int, finish_reason: str | None) -> tuple[bool, str]:
    """Return (acceptable, reason) for a completed streaming response."""
    if finish_reason in {"length", "content_filter", "max_tokens"}:
        return False, f"finish_reason_{finish_reason}"
    if not content.strip() and tool_calls_seen == 0:
        return False, "empty_content"
    return True, "ok"


@dataclass
class FailoverExhaustedError(Exception):
    """Raised when all free candidates fail or are blocked."""

    status_code: int
    message: str
    attempts: list[dict[str, Any]]


class RouterEngine:
    """Orchestrates classification, free-only enforcement, ranking, and failover."""

    def __init__(
        self,
        config: RouterConfig,
        secrets: SecretStore,
        store: QuotaStateStore,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.secrets = secrets
        self.store = store
        self.adapters: dict[str, ProviderAdapter] = build_adapters(config, secrets)
        self.enforcer = FreeOnlyEnforcer(strict_free_only=config.security.strict_free_only)
        self.http = http_client or httpx.AsyncClient(
            # Non-streaming generations can take longer than 60s em contextos
            # grandes; o timeout de leitura é por operação, não total.
            timeout=httpx.Timeout(connect=6.0, read=300.0, write=15.0, pool=10.0)
        )
        self._owns_client = http_client is None
        self.last_catalog_sync_epoch: float = 0.0
        self.active_requests: dict[str, dict[str, Any]] = {}
        self.candidates: list[CandidateModel] = self.enforcer.filter_and_tag(
            build_initial_candidates(config)
        )

    def _set_active(
        self,
        req_id: str,
        tier: str,
        provider: str,
        model_id: str,
        attempt: int,
        started_epoch: float,
        stream: bool,
    ) -> None:
        self.active_requests[req_id] = {
            "request_id": req_id,
            "tier": tier,
            "provider": provider,
            "model_id": model_id,
            "attempt": attempt,
            "started_epoch": started_epoch,
            "stream": stream,
        }

    def _clear_active(self, req_id: str) -> None:
        self.active_requests.pop(req_id, None)

    def _handle_upstream_error_side_effects(
        self,
        provider: str,
        model_id: str,
        status_code: int,
        err_text: str,
        retry_after: float | None,
        skip_providers_in_req: set[str],
    ) -> float | None:
        """Apply smart provider-wide or long cooldowns and skip redundant retries within this request."""
        lower = err_text.lower()
        if status_code == 402:
            return 86400.0
        if "free-models-per-day" in lower or ("x-ratelimit-remaining" in lower and '"0"' in lower):
            # Account-wide daily cap on OpenRouter -> cool down all models of this provider
            prov_models = [c.model_id for c in self.candidates if c.provider == provider]
            self.store.open_provider_cooldown(provider, prov_models, err_text, cooldown_seconds=1800.0)
            skip_providers_in_req.add(provider)
            return 1800.0
        if "thought_signature" in lower:
            # Missing Gemini thought_signature in tool history affects all Gemini models for this turn
            skip_providers_in_req.add(provider)
            return 15.0
        if status_code == 404 and ("no longer available" in lower or "filter by data policy" in lower):
            return 21600.0
        return retry_after

    async def close(self) -> None:
        if self._owns_client:
            await self.http.aclose()
        self.store.close()

    def configured_providers(self) -> set[str]:
        """Return providers that currently have usable credentials (or are local-only)."""
        out: set[str] = set()
        for name, adapter in self.adapters.items():
            if adapter.config.local_only:
                out.add(name)
                continue
            key, _ = adapter.resolve_api_key()
            if key:
                out.add(name)
        return out

    async def sync_all_catalogs(self, force: bool = False) -> dict[str, Any]:
        """Refresh live model catalogs from configured adapters and re-verify free-only rules."""
        now = time.time()
        min_interval = min(
            (p.sync_models_interval_seconds for p in self.config.providers.values() if p.enabled),
            default=1800,
        )
        if not force and (now - self.last_catalog_sync_epoch) < min_interval:
            return {"skipped": True, "count": len(self.candidates)}

        merged: dict[tuple[str, str], CandidateModel] = {
            (c.provider, c.model_id): c for c in build_initial_candidates(self.config)
        }
        sync_errors: dict[str, str] = {}

        for name, adapter in self.adapters.items():
            try:
                if isinstance(adapter, OpenRouterAdapter):
                    raw_cat = await adapter.fetch_models_catalog(self.http)
                    self.enforcer.openrouter_catalog = raw_cat
                    self.enforcer.openrouter_catalog_synced = True
                elif isinstance(adapter, NousAdapter):
                    raw_nous = await adapter.fetch_models_catalog(self.http)
                    if raw_nous:
                        self.enforcer.nous_catalog = raw_nous
                        self.enforcer.nous_catalog_synced = True
                discovered = await adapter.sync_catalog(self.http)
                for cand in discovered:
                    key = (cand.provider, cand.model_id)
                    if key in merged:
                        # Keep user/config tier & quality priors, enrich live capabilities
                        existing = merged[key]
                        existing.context_length = cand.context_length
                        existing.supports_tools = cand.supports_tools
                        existing.supports_vision = cand.supports_vision
                        existing.supports_json_schema = cand.supports_json_schema
                    else:
                        merged[key] = cand
            except Exception as exc:
                sync_errors[name] = str(exc)
                logger.warning("Catalog sync failed for %s: %s", name, exc)

        all_candidates = list(merged.values())
        self.candidates = self.enforcer.filter_and_tag(all_candidates)
        self.last_catalog_sync_epoch = now
        return {
            "skipped": False,
            "verified_free_count": len(self.candidates),
            "total_evaluated": len(all_candidates),
            "errors": sync_errors,
        }

    def _select_ranked_candidates(
        self, payload: dict[str, Any]
    ) -> tuple[ClassificationResult, list[RankedCandidate], list[dict[str, str]]]:
        classification = classify_request(payload, self.config.classifier)
        requested_model = str(payload.get("model") or "router/auto").strip()
        is_virtual = requested_model.startswith("router/")

        pool = list(self.candidates)
        if not is_virtual:
            # Explicit model requested: verify against FreeOnlyEnforcer (fail closed!)
            matching = [c for c in pool if c.model_id == requested_model]
            if not matching:
                # Check if it's an unverified explicit model -> reject paid models immediately
                prov_guess = "openrouter" if "/" in requested_model else (
                    "gemini" if "gemini" in requested_model.lower() else "unknown"
                )
                probe = CandidateModel(provider=prov_guess, model_id=requested_model)
                ok, reason = self.enforcer.verify(probe)
                if not ok:
                    return classification, [], [
                        {"provider": prov_guess, "model": requested_model, "reason": reason}
                    ]
                probe.verified_free = True
                probe.free_verification_reason = reason
                pool = [probe] + pool
            else:
                # Put explicit requested model first, keeping remaining pool as fallback
                pool = matching + [c for c in pool if c.model_id != requested_model]

        ranked, rejected = rank_candidates(
            candidates=pool,
            providers_cfg=self.config.providers,
            configured_providers=self.configured_providers(),
            classification=classification,
            store=self.store,
            ranking_cfg=self.config.ranking,
        )

        # If caller asked for a specific free model, prioritize it at index 0 if eligible
        if not is_virtual and ranked:
            exact = [r for r in ranked if r.candidate.model_id == requested_model]
            others = [r for r in ranked if r.candidate.model_id != requested_model]
            ranked = exact + others

        return classification, ranked, rejected

    async def execute_non_streaming(
        self, payload: dict[str, Any], session_id: str | None = None
    ) -> tuple[dict[str, Any], RequestAuditRecord]:
        """Execute a non-streaming completion with automatic cross-provider failover."""
        req_id = str(uuid.uuid4())
        started = time.perf_counter()
        virtual_model = str(payload.get("model") or "router/auto")
        classification, ranked, rejected = self._select_ranked_candidates(payload)

        if not ranked:
            raise FailoverExhaustedError(
                status_code=503,
                message="Nenhum modelo gratuito elegível disponível no momento.",
                attempts=rejected,
            )

        fallback_chain: list[dict[str, Any]] = []
        skip_providers_in_req: set[str] = set()
        last_status = 502
        last_error = "upstream_failed"

        try:
            for idx, item in enumerate(ranked, start=1):
                cand = item.candidate
                if cand.provider in skip_providers_in_req:
                    continue
                adapter = self.adapters[cand.provider]
                api_key, _ = adapter.resolve_api_key()
                headers = adapter.build_headers(api_key)
                body = adapter.normalize_payload(payload, cand)
                body["stream"] = False
                url = adapter.chat_completions_url()

                self._set_active(req_id, classification.tier.value, cand.provider, cand.model_id, idx, time.time(), False)
                t0 = time.perf_counter()
                try:
                    resp = await self.http.post(url, headers=headers, json=body)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                except httpx.HTTPError as exc:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    self.store.record_failure(
                        cand.provider,
                        cand.model_id,
                        adapter.config.reset_timezone,
                        503,
                        str(exc),
                        count_against_rpm=False,
                    )
                    fallback_chain.append(
                        {
                            "provider": cand.provider,
                            "model": cand.model_id,
                            "status": 503,
                            "error": str(exc),
                            "latency_ms": round(elapsed_ms, 1),
                        }
                    )
                    last_status = 503
                    last_error = str(exc)
                    continue

                if resp.status_code >= 400:
                    err_text = resp.text[:400]
                    retry_after = adapter.parse_retry_after_seconds(resp.headers, err_text)
                    retry_after = self._handle_upstream_error_side_effects(
                        cand.provider, cand.model_id, resp.status_code, err_text, retry_after, skip_providers_in_req
                    )
                    self.store.record_failure(
                        cand.provider,
                        cand.model_id,
                        adapter.config.reset_timezone,
                        resp.status_code,
                        err_text,
                        retry_after_seconds=retry_after,
                        count_against_rpm=(resp.status_code == 429),
                    )
                    fallback_chain.append(
                        {
                            "provider": cand.provider,
                            "model": cand.model_id,
                            "status": resp.status_code,
                            "error": err_text,
                            "latency_ms": round(elapsed_ms, 1),
                        }
                    )
                    last_status = resp.status_code
                    last_error = err_text
                    continue

                try:
                    data = resp.json()
                except ValueError:
                    self.store.record_failure(
                        cand.provider,
                        cand.model_id,
                        adapter.config.reset_timezone,
                        502,
                        "invalid_json_response",
                        count_against_rpm=False,
                    )
                    fallback_chain.append(
                        {
                            "provider": cand.provider,
                            "model": cand.model_id,
                            "status": 502,
                            "error": "invalid_json_response",
                        }
                    )
                    continue

                # Some gateways return HTTP 200 with an embedded {"error": ...}
                if isinstance(data, dict) and data.get("error"):
                    err_obj = data["error"]
                    err_code = int(err_obj.get("code") or 502) if isinstance(err_obj, dict) else 502
                    err_msg = str(err_obj)
                    self.store.record_failure(
                        cand.provider,
                        cand.model_id,
                        adapter.config.reset_timezone,
                        err_code,
                        err_msg,
                        count_against_rpm=(err_code == 429),
                    )
                    fallback_chain.append(
                        {
                            "provider": cand.provider,
                            "model": cand.model_id,
                            "status": err_code,
                            "error": err_msg[:200],
                        }
                    )
                    last_status = err_code
                    last_error = err_msg
                    continue

                choices = data.get("choices") or []
                if not choices:
                    self.store.record_failure(
                        cand.provider,
                        cand.model_id,
                        adapter.config.reset_timezone,
                        502,
                        "empty_choices",
                    )
                    fallback_chain.append(
                        {
                            "provider": cand.provider,
                            "model": cand.model_id,
                            "status": 502,
                            "error": "empty_choices",
                        }
                    )
                    continue

                tool_count, tools_valid = _validate_tool_calls_in_choice(choices[0])
                gate_ok, gate_reason = _completion_gate(data)
                if not gate_ok:
                    self.store.record_failure(
                        cand.provider,
                        cand.model_id,
                        adapter.config.reset_timezone,
                        422,
                        gate_reason,
                        count_against_rpm=False,
                    )
                    fallback_chain.append(
                        {
                            "provider": cand.provider,
                            "model": cand.model_id,
                            "status": 422,
                            "error": gate_reason,
                            "latency_ms": round(elapsed_ms, 1),
                        }
                    )
                    last_status = 422
                    last_error = gate_reason
                    continue

                usage = data.get("usage") or {}
                prompt_toks = int(usage.get("prompt_tokens") or classification.estimated_input_tokens)
                comp_toks = int(usage.get("completion_tokens") or 0)
                total_toks = int(usage.get("total_tokens") or (prompt_toks + comp_toks))

                self.store.record_success(
                    provider=cand.provider,
                    model_id=cand.model_id,
                    reset_timezone=adapter.config.reset_timezone,
                    latency_ms=elapsed_ms,
                    ttft_ms=elapsed_ms,
                    total_tokens=total_toks,
                    tools_requested=classification.requires_tools,
                    tools_valid=tools_valid,
                )

                total_ms = (time.perf_counter() - started) * 1000.0
                audit = RequestAuditRecord(
                    request_id=req_id,
                    session_id=session_id,
                    created_at=datetime.now(timezone.utc).isoformat(),
                    virtual_model=virtual_model,
                    tier=classification.tier,
                    selected_provider=cand.provider,
                    selected_model=cand.model_id,
                    attempts=idx,
                    fallback_chain=fallback_chain,
                    status="ok",
                    http_status=200,
                    latency_ms=round(total_ms, 1),
                    ttft_ms=round(elapsed_ms, 1),
                    prompt_tokens=prompt_toks,
                    completion_tokens=comp_toks,
                    estimated_cost_usd=0.0,
                    requires_tools=classification.requires_tools,
                    tool_calls_returned=tool_count,
                    reasons=classification.reasons,
                )
                self.store.log_request(audit)
                return data, audit

            total_ms = (time.perf_counter() - started) * 1000.0
            fail_audit = RequestAuditRecord(
                request_id=req_id,
                session_id=session_id,
                created_at=datetime.now(timezone.utc).isoformat(),
                virtual_model=virtual_model,
                tier=classification.tier,
                selected_provider=fallback_chain[-1]["provider"] if fallback_chain else "none",
                selected_model=fallback_chain[-1]["model"] if fallback_chain else "none",
                attempts=len(fallback_chain),
                fallback_chain=fallback_chain,
                status="failed",
                http_status=last_status,
                latency_ms=round(total_ms, 1),
                estimated_cost_usd=0.0,
                requires_tools=classification.requires_tools,
                error_summary=last_error[:300],
                reasons=classification.reasons,
            )
            self.store.log_request(fail_audit)
            raise FailoverExhaustedError(
                status_code=last_status,
                message=f"Todos os candidatos falharam: {last_error[:200]}",
                attempts=fallback_chain,
            )
        finally:
            self._clear_active(req_id)

    async def execute_streaming(
        self, payload: dict[str, Any], session_id: str | None = None
    ) -> tuple[AsyncIterator[bytes], dict[str, str]]:
        """Open upstream SSE stream with pre-first-chunk failover before sending headers to client."""
        req_id = str(uuid.uuid4())
        started = time.perf_counter()
        virtual_model = str(payload.get("model") or "router/auto")
        classification, ranked, rejected = self._select_ranked_candidates(payload)

        if not ranked:
            raise FailoverExhaustedError(
                status_code=503,
                message="Nenhum modelo gratuito elegível disponível no momento.",
                attempts=rejected,
            )

        fallback_chain: list[dict[str, Any]] = []
        last_status = 502
        last_error = "upstream_stream_failed"

        for idx, item in enumerate(ranked, start=1):
            cand = item.candidate
            adapter = self.adapters[cand.provider]
            api_key, _ = adapter.resolve_api_key()
            headers = adapter.build_headers(api_key)
            body = adapter.normalize_payload(payload, cand)
            body["stream"] = True
            body.setdefault("stream_options", {"include_usage": True})
            url = adapter.chat_completions_url()

            t0 = time.perf_counter()
            stream_ctx = self.http.stream("POST", url, headers=headers, json=body)
            try:
                resp = await stream_ctx.__aenter__()
            except httpx.HTTPError as exc:
                self.store.record_failure(
                    cand.provider,
                    cand.model_id,
                    adapter.config.reset_timezone,
                    503,
                    str(exc),
                    count_against_rpm=False,
                )
                fallback_chain.append(
                    {
                        "provider": cand.provider,
                        "model": cand.model_id,
                        "status": 503,
                        "error": str(exc),
                    }
                )
                last_status = 503
                last_error = str(exc)
                continue

            if resp.status_code >= 400:
                raw_err = await resp.aread()
                await stream_ctx.__aexit__(None, None, None)
                err_text = raw_err.decode("utf-8", errors="replace")[:400]
                retry_after = adapter.parse_retry_after_seconds(resp.headers, err_text)
                if resp.status_code == 402:
                    retry_after = 86400.0
                self.store.record_failure(
                    cand.provider,
                    cand.model_id,
                    adapter.config.reset_timezone,
                    resp.status_code,
                    err_text,
                    retry_after_seconds=retry_after,
                    count_against_rpm=(resp.status_code == 429),
                )
                fallback_chain.append(
                    {
                        "provider": cand.provider,
                        "model": cand.model_id,
                        "status": resp.status_code,
                        "error": err_text,
                    }
                )
                last_status = resp.status_code
                last_error = err_text
                continue

            # Buffer initial SSE lines until we confirm the first valid non-error data event
            line_iter = resp.aiter_lines()
            buffered_lines: list[str] = []
            stream_error: tuple[int, str] | None = None
            got_valid_frame = False

            try:
                async for line in line_iter:
                    buffered_lines.append(line)
                    if line.startswith("data:"):
                        raw_data = line[5:].strip()
                        if raw_data == "[DONE]":
                            got_valid_frame = True
                            break
                        try:
                            parsed = json.loads(raw_data)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(parsed, dict) and parsed.get("error"):
                            err_obj = parsed["error"]
                            code = int(err_obj.get("code") or 502) if isinstance(err_obj, dict) else 502
                            stream_error = (code, str(err_obj))
                            break
                        got_valid_frame = True
                        break
            except httpx.HTTPError as exc:
                stream_error = (503, str(exc))

            if stream_error or not got_valid_frame:
                await stream_ctx.__aexit__(None, None, None)
                code, msg = stream_error or (502, "empty_sse_stream")
                self.store.record_failure(
                    cand.provider,
                    cand.model_id,
                    adapter.config.reset_timezone,
                    code,
                    msg,
                    count_against_rpm=(code == 429),
                )
                fallback_chain.append(
                    {
                        "provider": cand.provider,
                        "model": cand.model_id,
                        "status": code,
                        "error": msg[:200],
                    }
                )
                last_status = code
                last_error = msg
                continue

            ttft_ms = (time.perf_counter() - t0) * 1000.0

            async def _stream_generator() -> AsyncIterator[bytes]:
                prompt_toks = classification.estimated_input_tokens
                comp_toks = 0
                tool_calls_seen = 0
                content_parts: list[str] = []
                finish_reason: str | None = None
                stream_failed = False

                def _inspect_line(sse_line: str) -> None:
                    nonlocal prompt_toks, comp_toks, tool_calls_seen, finish_reason
                    if not sse_line.startswith("data:"):
                        return
                    raw_payload = sse_line[5:].strip()
                    if not raw_payload or raw_payload == "[DONE]":
                        return
                    try:
                        obj = json.loads(raw_payload)
                    except json.JSONDecodeError:
                        return
                    if not isinstance(obj, dict):
                        return
                    usage = obj.get("usage")
                    if isinstance(usage, dict):
                        if usage.get("prompt_tokens") is not None:
                            prompt_toks = int(usage["prompt_tokens"])
                        if usage.get("completion_tokens") is not None:
                            comp_toks = int(usage["completion_tokens"])
                    for ch in obj.get("choices") or []:
                        delta = ch.get("delta") or {}
                        if delta.get("content"):
                            content_parts.append(delta["content"])
                        if ch.get("finish_reason"):
                            finish_reason = ch["finish_reason"]
                        if delta.get("tool_calls"):
                            tool_calls_seen += len(delta["tool_calls"])

                try:
                    for bline in buffered_lines:
                        _inspect_line(bline)
                        yield (bline + "\n").encode("utf-8")

                    async for line in line_iter:
                        _inspect_line(line)
                        yield (line + "\n").encode("utf-8")
                except httpx.HTTPError as exc:
                    stream_failed = True
                    self.store.record_failure(
                        cand.provider,
                        cand.model_id,
                        adapter.config.reset_timezone,
                        503,
                        f"mid_stream_error:{exc}",
                        count_against_rpm=False,
                    )
                    logger.warning("Mid-stream error on %s/%s: %s", cand.provider, cand.model_id, exc)
                finally:
                    await stream_ctx.__aexit__(None, None, None)
                    total_ms = (time.perf_counter() - started) * 1000.0
                    if stream_failed:
                        status, error_summary = "failed", "mid_stream_error"
                    else:
                        gate_ok, gate_reason = _stream_gate(
                            "".join(content_parts), tool_calls_seen, finish_reason
                        )
                        if gate_ok:
                            self.store.record_success(
                                provider=cand.provider,
                                model_id=cand.model_id,
                                reset_timezone=adapter.config.reset_timezone,
                                latency_ms=(time.perf_counter() - t0) * 1000.0,
                                ttft_ms=ttft_ms,
                                total_tokens=prompt_toks + comp_toks,
                                tools_requested=classification.requires_tools,
                                tools_valid=True,
                            )
                            status, error_summary = "ok", None
                        else:
                            status, error_summary = "degraded", gate_reason
                    self.store.log_request(
                        RequestAuditRecord(
                            request_id=req_id,
                            session_id=session_id,
                            created_at=datetime.now(timezone.utc).isoformat(),
                            virtual_model=virtual_model,
                            tier=classification.tier,
                            selected_provider=cand.provider,
                            selected_model=cand.model_id,
                            attempts=idx,
                            fallback_chain=fallback_chain,
                            status=status,
                            http_status=503 if stream_failed else 200,
                            latency_ms=round(total_ms, 1),
                            ttft_ms=round(ttft_ms, 1),
                            prompt_tokens=prompt_toks,
                            completion_tokens=comp_toks,
                            estimated_cost_usd=0.0,
                            requires_tools=classification.requires_tools,
                            tool_calls_returned=tool_calls_seen,
                            error_summary=error_summary,
                            reasons=classification.reasons,
                        )
                    )

            response_headers = {
                "X-Hermes-Router-Tier": classification.tier.value,
                "X-Hermes-Router-Provider": cand.provider,
                "X-Hermes-Router-Model": cand.model_id,
                "X-Hermes-Router-Attempts": str(idx),
                "Cache-Control": "no-cache",
            }
            return _stream_generator(), response_headers

        total_ms = (time.perf_counter() - started) * 1000.0
        self.store.log_request(
            RequestAuditRecord(
                request_id=req_id,
                session_id=session_id,
                created_at=datetime.now(timezone.utc).isoformat(),
                virtual_model=virtual_model,
                tier=classification.tier,
                selected_provider=fallback_chain[-1]["provider"] if fallback_chain else "none",
                selected_model=fallback_chain[-1]["model"] if fallback_chain else "none",
                attempts=len(fallback_chain),
                fallback_chain=fallback_chain,
                status="failed",
                http_status=last_status,
                latency_ms=round(total_ms, 1),
                estimated_cost_usd=0.0,
                requires_tools=classification.requires_tools,
                error_summary=last_error[:300],
                reasons=classification.reasons,
            )
        )
        raise FailoverExhaustedError(
            status_code=last_status,
            message=f"Todos os candidatos falharam: {last_error[:200]}",
            attempts=fallback_chain,
        )
