"""SQLite WAL state store for rolling RPM/TPM/RPD quotas, circuit breakers, EWMA metrics, and audit logs."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from hermes_router.config import ProviderConfig
from hermes_router.models import QuotaSnapshot, RequestAuditRecord


def _split_distinct(raw: str | None) -> list[str]:
    """Split a SQLite GROUP_CONCAT result into a sorted set of non-empty values."""
    return sorted({part.strip() for part in (raw or "").split(",") if part.strip()})


class QuotaStateStore:
    """Thread-safe SQLite WAL store tracking provider quotas, model health, and routing history."""

    def __init__(self, db_path: Path, ewma_alpha: float = 0.25) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ewma_alpha = ewma_alpha
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;

                CREATE TABLE IF NOT EXISTS usage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    day_key TEXT NOT NULL,
                    ts_epoch REAL NOT NULL,
                    total_tokens INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_usage_prov_ts ON usage_events(provider, ts_epoch);
                CREATE INDEX IF NOT EXISTS idx_usage_prov_day ON usage_events(provider, day_key);

                CREATE TABLE IF NOT EXISTS model_state (
                    provider TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    circuit_state TEXT NOT NULL DEFAULT 'closed',
                    cooldown_until_epoch REAL NOT NULL DEFAULT 0.0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    ewma_latency_ms REAL NOT NULL DEFAULT 1200.0,
                    ewma_ttft_ms REAL NOT NULL DEFAULT 400.0,
                    success_rate REAL NOT NULL DEFAULT 1.0,
                    tool_success_rate REAL NOT NULL DEFAULT 1.0,
                    total_requests INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    updated_at_epoch REAL NOT NULL DEFAULT 0.0,
                    PRIMARY KEY (provider, model_id)
                );

                CREATE TABLE IF NOT EXISTS request_logs (
                    request_id TEXT PRIMARY KEY,
                    session_id TEXT,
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
                CREATE INDEX IF NOT EXISTS idx_req_created ON request_logs(created_at DESC);
                """
            )
            # Migration for databases created before session grouping existed.
            columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(request_logs)")
            }
            if "session_id" not in columns:
                self._conn.execute("ALTER TABLE request_logs ADD COLUMN session_id TEXT")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_req_session "
                "ON request_logs(session_id, created_at DESC)"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def day_key_for_tz(tz_name: str, now_epoch: float | None = None) -> str:
        """Compute YYYY-MM-DD in the provider's quota reset timezone."""
        ts = now_epoch if now_epoch is not None else time.time()
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc
        return datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d")

    def get_quota_snapshot(
        self,
        provider: str,
        model_id: str,
        prov_cfg: ProviderConfig,
        now_epoch: float | None = None,
    ) -> QuotaSnapshot:
        """Return combined provider RPM/TPM/RPD usage and model health/EWMA metrics."""
        now = now_epoch if now_epoch is not None else time.time()
        minute_ago = now - 60.0
        day_key = self.day_key_for_tz(prov_cfg.reset_timezone, now)

        with self._lock:
            rpm_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(SUM(total_tokens), 0) AS toks
                FROM usage_events
                WHERE provider = ? AND ts_epoch >= ?
                """,
                (provider, minute_ago),
            ).fetchone()
            rpd_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM usage_events
                WHERE provider = ? AND day_key = ?
                """,
                (provider, day_key),
            ).fetchone()
            state_row = self._conn.execute(
                """
                SELECT * FROM model_state
                WHERE provider = ? AND model_id = ?
                """,
                (provider, model_id),
            ).fetchone()

        rpm_used = int(rpm_row["cnt"]) if rpm_row else 0
        tpm_used = int(rpm_row["toks"]) if rpm_row else 0
        rpd_used = int(rpd_row["cnt"]) if rpd_row else 0

        if state_row is None:
            return QuotaSnapshot(
                provider=provider,
                model_id=model_id,
                rpm_used=rpm_used,
                rpm_limit=prov_cfg.rpm_limit,
                tpm_used=tpm_used,
                tpm_limit=prov_cfg.tpm_limit,
                rpd_used=rpd_used,
                rpd_limit=prov_cfg.rpd_limit,
            )

        circuit_state = state_row["circuit_state"]
        cooldown_until = float(state_row["cooldown_until_epoch"])
        if circuit_state == "open" and now >= cooldown_until:
            circuit_state = "half_open"

        return QuotaSnapshot(
            provider=provider,
            model_id=model_id,
            rpm_used=rpm_used,
            rpm_limit=prov_cfg.rpm_limit,
            tpm_used=tpm_used,
            tpm_limit=prov_cfg.tpm_limit,
            rpd_used=rpd_used,
            rpd_limit=prov_cfg.rpd_limit,
            circuit_state=circuit_state,
            cooldown_until_epoch=cooldown_until,
            consecutive_failures=int(state_row["consecutive_failures"]),
            ewma_latency_ms=float(state_row["ewma_latency_ms"]),
            ewma_ttft_ms=float(state_row["ewma_ttft_ms"]),
            success_rate=float(state_row["success_rate"]),
            tool_success_rate=float(state_row["tool_success_rate"]),
            total_requests=int(state_row["total_requests"]),
        )

    def record_success(
        self,
        provider: str,
        model_id: str,
        reset_timezone: str,
        latency_ms: float,
        ttft_ms: float | None,
        total_tokens: int,
        tools_requested: bool,
        tools_valid: bool,
        now_epoch: float | None = None,
    ) -> None:
        """Record a successful completion, updating rolling windows and EWMA scores."""
        now = now_epoch if now_epoch is not None else time.time()
        day_key = self.day_key_for_tz(reset_timezone, now)
        alpha = self.ewma_alpha

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO usage_events (provider, model_id, day_key, ts_epoch, total_tokens)
                VALUES (?, ?, ?, ?, ?)
                """,
                (provider, model_id, day_key, now, max(0, total_tokens)),
            )

            row = self._conn.execute(
                "SELECT * FROM model_state WHERE provider = ? AND model_id = ?",
                (provider, model_id),
            ).fetchone()

            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO model_state (
                        provider, model_id, circuit_state, cooldown_until_epoch,
                        consecutive_failures, ewma_latency_ms, ewma_ttft_ms,
                        success_rate, tool_success_rate, total_requests, last_error, updated_at_epoch
                    ) VALUES (?, ?, 'closed', 0.0, 0, ?, ?, 1.0, ?, 1, NULL, ?)
                    """,
                    (
                        provider,
                        model_id,
                        latency_ms,
                        ttft_ms if ttft_ms is not None else latency_ms * 0.35,
                        1.0 if (not tools_requested or tools_valid) else 0.5,
                        now,
                    ),
                )
            else:
                new_lat = (1.0 - alpha) * float(row["ewma_latency_ms"]) + alpha * latency_ms
                new_ttft = float(row["ewma_ttft_ms"])
                if ttft_ms is not None:
                    new_ttft = (1.0 - alpha) * new_ttft + alpha * ttft_ms
                new_succ = (1.0 - alpha) * float(row["success_rate"]) + alpha * 1.0
                new_tool_succ = float(row["tool_success_rate"])
                if tools_requested:
                    new_tool_succ = (1.0 - alpha) * new_tool_succ + alpha * (1.0 if tools_valid else 0.0)
                self._conn.execute(
                    """
                    UPDATE model_state
                    SET circuit_state = 'closed',
                        cooldown_until_epoch = 0.0,
                        consecutive_failures = 0,
                        ewma_latency_ms = ?,
                        ewma_ttft_ms = ?,
                        success_rate = ?,
                        tool_success_rate = ?,
                        total_requests = total_requests + 1,
                        last_error = NULL,
                        updated_at_epoch = ?
                    WHERE provider = ? AND model_id = ?
                    """,
                    (new_lat, new_ttft, new_succ, new_tool_succ, now, provider, model_id),
                )
            self._conn.commit()

    def record_failure(
        self,
        provider: str,
        model_id: str,
        reset_timezone: str,
        http_status: int,
        error_msg: str,
        retry_after_seconds: float | None = None,
        count_against_rpm: bool = True,
        now_epoch: float | None = None,
    ) -> float:
        """Record an upstream error and open the circuit breaker with backoff cooldown."""
        now = now_epoch if now_epoch is not None else time.time()
        day_key = self.day_key_for_tz(reset_timezone, now)
        alpha = self.ewma_alpha

        with self._lock:
            if count_against_rpm:
                self._conn.execute(
                    """
                    INSERT INTO usage_events (provider, model_id, day_key, ts_epoch, total_tokens)
                    VALUES (?, ?, ?, ?, 0)
                    """,
                    (provider, model_id, day_key, now),
                )

            row = self._conn.execute(
                "SELECT * FROM model_state WHERE provider = ? AND model_id = ?",
                (provider, model_id),
            ).fetchone()

            prev_failures = int(row["consecutive_failures"]) if row else 0
            failures = prev_failures + 1

            if retry_after_seconds is not None:
                cooldown = retry_after_seconds
            elif http_status == 429:
                cooldown = min(600.0, 30.0 * (2 ** min(failures - 1, 4)))
            elif http_status in {401, 403, 404}:
                cooldown = 300.0
            else:
                cooldown = min(300.0, 10.0 * (2 ** min(failures - 1, 4)))

            cooldown_until = now + cooldown
            prev_succ = float(row["success_rate"]) if row else 1.0
            new_succ = (1.0 - alpha) * prev_succ

            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO model_state (
                        provider, model_id, circuit_state, cooldown_until_epoch,
                        consecutive_failures, ewma_latency_ms, ewma_ttft_ms,
                        success_rate, tool_success_rate, total_requests, last_error, updated_at_epoch
                    ) VALUES (?, ?, 'open', ?, ?, 1500.0, 500.0, ?, 1.0, 1, ?, ?)
                    """,
                    (provider, model_id, cooldown_until, failures, new_succ, error_msg[:300], now),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE model_state
                    SET circuit_state = 'open',
                        cooldown_until_epoch = ?,
                        consecutive_failures = ?,
                        success_rate = ?,
                        total_requests = total_requests + 1,
                        last_error = ?,
                        updated_at_epoch = ?
                    WHERE provider = ? AND model_id = ?
                    """,
                    (cooldown_until, failures, new_succ, error_msg[:300], now, provider, model_id),
                )
            self._conn.commit()
        return cooldown

    def log_request(self, record: RequestAuditRecord) -> None:
        """Persist a metadata-only audit log of a routing decision."""
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO request_logs (
                    request_id, session_id, created_at, virtual_model, tier, selected_provider,
                    selected_model, attempts, fallback_chain_json, status, http_status,
                    latency_ms, ttft_ms, prompt_tokens, completion_tokens,
                    estimated_cost_usd, requires_tools, tool_calls_returned,
                    error_summary, reasons_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.request_id,
                    record.session_id,
                    record.created_at,
                    record.virtual_model,
                    record.tier.value,
                    record.selected_provider,
                    record.selected_model,
                    record.attempts,
                    json.dumps(record.fallback_chain, ensure_ascii=False),
                    record.status,
                    record.http_status,
                    record.latency_ms,
                    record.ttft_ms,
                    record.prompt_tokens,
                    record.completion_tokens,
                    record.estimated_cost_usd,
                    1 if record.requires_tools else 0,
                    record.tool_calls_returned,
                    record.error_summary,
                    json.dumps(record.reasons, ensure_ascii=False),
                ),
            )
            self._conn.commit()

    @staticmethod
    def _request_dict(row: sqlite3.Row) -> dict[str, Any]:
        """Normalize a request_logs row for CLI/UI consumption."""
        item = dict(row)
        item["fallback_chain"] = json.loads(item.pop("fallback_chain_json", "[]"))
        item["reasons"] = json.loads(item.pop("reasons_json", "[]"))
        item["requires_tools"] = bool(item["requires_tools"])
        item["session_key"] = item.get("session_id") or item["request_id"]
        return item

    def recent_requests(self, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch recent routing decisions for CLI/UI inspection."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM request_logs
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._request_dict(row) for row in rows]

    def recent_sessions(self, limit: int = 30) -> list[dict[str, Any]]:
        """Aggregate request logs per Hermes conversation (session affinity header).

        Requests without a session id fall back to their own request id so they still appear
        individually instead of being collapsed into one artificial session.
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT COALESCE(NULLIF(session_id, ''), request_id) AS session_key,
                       MAX(CASE WHEN session_id IS NOT NULL AND session_id != '' THEN 1 ELSE 0 END)
                           AS has_session,
                       COUNT(*) AS interactions,
                       MIN(created_at) AS first_at,
                       MAX(created_at) AS last_at,
                       SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok,
                       SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS not_ok,
                       COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                       COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens,
                       GROUP_CONCAT(DISTINCT selected_provider) AS providers,
                       GROUP_CONCAT(DISTINCT selected_model) AS models,
                       GROUP_CONCAT(DISTINCT tier) AS tiers
                FROM request_logs
                GROUP BY session_key
                ORDER BY last_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "session_key": row["session_key"],
                "has_session": bool(row["has_session"]),
                "interactions": int(row["interactions"]),
                "first_at": row["first_at"],
                "last_at": row["last_at"],
                "ok": int(row["ok"] or 0),
                "not_ok": int(row["not_ok"] or 0),
                "avg_latency_ms": round(float(row["avg_latency_ms"]), 1),
                "tokens": int(row["tokens"]),
                "providers": _split_distinct(row["providers"]),
                "models": _split_distinct(row["models"]),
                "tiers": _split_distinct(row["tiers"]),
            }
            for row in rows
        ]

    def session_requests(self, session_key: str, limit: int = 200) -> list[dict[str, Any]]:
        """Return the individual interactions that belong to one conversation."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM request_logs
                WHERE COALESCE(NULLIF(session_id, ''), request_id) = ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (session_key, limit),
            ).fetchall()
        return [self._request_dict(row) for row in rows]

    def model_metrics(self, days: int = 14) -> list[dict[str, Any]]:
        """Aggregate routing metrics per provider/model for the last `days` days."""
        since = (datetime.now(timezone.utc) - timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT selected_provider AS provider,
                       selected_model AS model,
                       COUNT(*) AS requests,
                       SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok,
                       COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                       COALESCE(MAX(latency_ms), 0.0) AS max_latency_ms,
                       COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(SUM(completion_tokens), 0) AS completion_tokens
                FROM request_logs
                WHERE substr(created_at, 1, 10) >= ?
                GROUP BY selected_provider, selected_model
                ORDER BY requests DESC
                """,
                (since,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            requests = int(r["requests"])
            ok = int(r["ok"] or 0)
            out.append(
                {
                    "provider": r["provider"],
                    "model": r["model"],
                    "requests": requests,
                    "ok": ok,
                    "success_rate": round(ok / requests, 4) if requests else 0.0,
                    "avg_latency_ms": round(float(r["avg_latency_ms"]), 1),
                    "max_latency_ms": round(float(r["max_latency_ms"]), 1),
                    "prompt_tokens": int(r["prompt_tokens"]),
                    "completion_tokens": int(r["completion_tokens"]),
                    "tokens": int(r["prompt_tokens"]) + int(r["completion_tokens"]),
                }
            )
        return out

    def daily_metrics(self, days: int = 21) -> list[dict[str, Any]]:
        """Return per-day aggregates (UTC dates) for the last `days` days."""
        since = (datetime.now(timezone.utc) - timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT substr(created_at, 1, 10) AS day,
                       COUNT(*) AS requests,
                       SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok,
                       COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                       COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens
                FROM request_logs
                WHERE substr(created_at, 1, 10) >= ?
                GROUP BY day
                ORDER BY day
                """,
                (since,),
            ).fetchall()
        return [
            {
                "day": r["day"],
                "requests": int(r["requests"]),
                "ok": int(r["ok"] or 0),
                "avg_latency_ms": round(float(r["avg_latency_ms"]), 1),
                "tokens": int(r["tokens"]),
            }
            for r in rows
        ]

    def summary_stats(self) -> dict[str, Any]:
        """Return aggregate usage stats (requests, tokens, failures, zero cost)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_requests,
                    SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS successful_requests,
                    COALESCE(SUM(prompt_tokens), 0) AS total_prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS total_completion_tokens,
                    COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms
                FROM request_logs
                """
            ).fetchone()
            by_tier = self._conn.execute(
                """
                SELECT tier, COUNT(*) AS count
                FROM request_logs
                GROUP BY tier
                """
            ).fetchall()
            by_provider = self._conn.execute(
                """
                SELECT selected_provider AS provider, COUNT(*) AS count,
                       COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens
                FROM request_logs
                GROUP BY selected_provider
                """
            ).fetchall()
        return {
            "total_requests": int(row["total_requests"]) if row else 0,
            "successful_requests": int(row["successful_requests"] or 0) if row else 0,
            "total_prompt_tokens": int(row["total_prompt_tokens"]) if row else 0,
            "total_completion_tokens": int(row["total_completion_tokens"]) if row else 0,
            "avg_latency_ms": round(float(row["avg_latency_ms"] or 0.0), 1) if row else 0.0,
            "total_cost_usd": 0.0,
            "by_tier": {r["tier"]: int(r["count"]) for r in by_tier},
            "by_provider": [dict(r) for r in by_provider],
        }

    def reset_cooldowns(self, provider: str | None = None) -> int:
        """Clear open circuit breakers (useful after quota reset or config changes)."""
        with self._lock:
            if provider:
                cur = self._conn.execute(
                    """
                    UPDATE model_state
                    SET circuit_state = 'closed', cooldown_until_epoch = 0.0, consecutive_failures = 0
                    WHERE provider = ?
                    """,
                    (provider,),
                )
            else:
                cur = self._conn.execute(
                    """
                    UPDATE model_state
                    SET circuit_state = 'closed', cooldown_until_epoch = 0.0, consecutive_failures = 0
                    """
                )
            self._conn.commit()
            return cur.rowcount

    def open_provider_cooldown(
        self,
        provider: str,
        model_ids: list[str],
        error_msg: str,
        cooldown_seconds: float,
        now_epoch: float | None = None,
    ) -> None:
        """Place all models of a provider into cooldown (e.g. account-wide RPD exhaustion)."""
        now = now_epoch if now_epoch is not None else time.time()
        until = now + cooldown_seconds
        with self._lock:
            for mid in model_ids:
                row = self._conn.execute(
                    "SELECT 1 FROM model_state WHERE provider = ? AND model_id = ?",
                    (provider, mid),
                ).fetchone()
                if row is None:
                    self._conn.execute(
                        """
                        INSERT INTO model_state (
                            provider, model_id, circuit_state, cooldown_until_epoch,
                            consecutive_failures, ewma_latency_ms, ewma_ttft_ms,
                            success_rate, tool_success_rate, total_requests, last_error, updated_at_epoch
                        ) VALUES (?, ?, 'open', ?, 1, 1500.0, 500.0, 0.8, 1.0, 0, ?, ?)
                        """,
                        (provider, mid, until, error_msg[:300], now),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE model_state
                        SET circuit_state = 'open',
                            cooldown_until_epoch = ?,
                            last_error = ?,
                            updated_at_epoch = ?
                        WHERE provider = ? AND model_id = ?
                        """,
                        (until, error_msg[:300], now, provider, mid),
                    )
            self._conn.commit()

    def prune_old_usage_events(self, retention_days: int = 7) -> None:
        """Delete old rolling-window usage rows to keep SQLite compact."""
        cutoff = time.time() - (retention_days * 86400)
        with self._lock:
            self._conn.execute("DELETE FROM usage_events WHERE ts_epoch < ?", (cutoff,))
            self._conn.commit()
