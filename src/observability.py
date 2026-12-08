"""Thread-safe JSONL execution trace logging, credential/path redaction, and latency aggregation."""

from __future__ import annotations

import json
import math
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from src.warehouse_schema import PROJECT_ROOT

DEFAULT_TRACE_LOG_PATH: Final[Path] = PROJECT_ROOT / "logs" / "chatbi_traces.jsonl"

# Secret & sensitive-path redaction patterns (zero literal credentials or drive paths).
_SECRET_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # OpenAI / Anthropic / similar sk-* keys
    (re.compile(r"\bsk-[A-Za-z0-9\-_]{16,}\b"), "[REDACTED_API_KEY]"),
    # Google API keys
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{16,}\b"), "[REDACTED_API_KEY]"),
    # GitHub personal / fine-grained tokens
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"), "[REDACTED_TOKEN]"),
    # AWS access key IDs
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    # Bearer authorization headers
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"), "Bearer [REDACTED_TOKEN]"),
    # Key-value secret assignments (API_KEY=..., SECRET=..., TOKEN=..., PASSWORD=...)
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|ACCESS_KEY|SECRET_KEY|AUTH_TOKEN|SECRET|TOKEN|PASSWORD)\s*[:=]\s*)"
            r"(?:\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
        ),
        r"\1[REDACTED_SECRET]",
    ),
    # Host drive absolute paths (Windows drive letter + slash/backslash, avoiding URL schemes)
    (re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|,;}\]]*"), "[REDACTED_PATH]"),
)


def redact_secrets(text: str) -> str:
    """Scrub API keys, Bearer tokens, secret assignments, and host drive paths from text."""
    if not text:
        return text
    sanitized = text
    for pattern, replacement in _SECRET_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)
    return sanitized


def redact_structure(value: Any) -> Any:
    """Recursively redact all string values inside nested dicts, lists, and tuples."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {str(k): redact_structure(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_structure(item) for item in value]
    if isinstance(value, tuple):
        return [redact_structure(item) for item in value]
    return value


def _percentile(values: list[float], pct: float) -> float:
    """Compute deterministic linear-interpolated percentile (0..100) for non-empty values."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 3)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lower_idx = int(math.floor(rank))
    upper_idx = int(math.ceil(rank))
    if lower_idx == upper_idx:
        return round(float(ordered[lower_idx]), 3)
    weight = rank - lower_idx
    interpolated = ordered[lower_idx] + weight * (ordered[upper_idx] - ordered[lower_idx])
    return round(float(interpolated), 3)


class TraceLogger:
    """Thread-safe JSONL trace logger with automatic secret and absolute-path redaction."""

    def __init__(self, log_path: Path | str = DEFAULT_TRACE_LOG_PATH) -> None:
        self._log_path = Path(log_path)
        self._lock = threading.Lock()

    @property
    def log_path(self) -> Path:
        return self._log_path

    def log_trace(self, record: dict[str, Any]) -> dict[str, Any]:
        """Redact and atomically append a single trace dictionary as one JSONL line."""
        payload = dict(record)
        payload.setdefault(
            "logged_at_utc",
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
        redacted = redact_structure(payload)
        line = json.dumps(redacted, ensure_ascii=False, sort_keys=False)

        with self._lock:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
                handle.flush()

        return redacted


def summarize_traces(log_path: Path | str = DEFAULT_TRACE_LOG_PATH) -> dict[str, Any]:
    """Aggregate status counts, self-correction recovery rate, security blocks, and P50/P95 latencies."""
    path = Path(log_path)
    if not path.is_file():
        return {
            "total_traces": 0,
            "status_counts": {},
            "repaired_count": 0,
            "repair_attempted_count": 0,
            "self_correction_recovery_rate": 0.0,
            "security_block_count": 0,
            "p50_latency_ms": 0.0,
            "p95_latency_ms": 0.0,
            "node_latencies_ms": {},
        }

    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            records.append(json.loads(stripped))

    total_traces = len(records)
    status_counts: dict[str, int] = {}
    total_latencies: list[float] = []
    per_node_latencies: dict[str, list[float]] = {}
    repaired_ok_count = 0
    repair_attempted_count = 0
    security_block_count = 0

    for rec in records:
        status = str(rec.get("status", "unknown"))
        status_counts[status] = status_counts.get(status, 0) + 1
        if status == "blocked_security":
            security_block_count += 1

        retry_count = int(rec.get("retry_count", 0) or 0)
        repaired_flag = bool(rec.get("repaired", False))
        if retry_count > 0 or repaired_flag:
            repair_attempted_count += 1
            if status == "ok":
                repaired_ok_count += 1

        latency = rec.get("total_latency_ms")
        if isinstance(latency, (int, float)):
            total_latencies.append(float(latency))

        node_timings = rec.get("node_timings_ms")
        if isinstance(node_timings, dict):
            for node_name, node_ms in node_timings.items():
                if isinstance(node_ms, (int, float)):
                    per_node_latencies.setdefault(str(node_name), []).append(float(node_ms))

    recovery_rate = (
        round(repaired_ok_count / repair_attempted_count, 4)
        if repair_attempted_count > 0
        else 0.0
    )

    node_summary: dict[str, dict[str, float | int]] = {}
    for node_name in sorted(per_node_latencies.keys()):
        vals = per_node_latencies[node_name]
        node_summary[node_name] = {
            "count": len(vals),
            "p50_ms": _percentile(vals, 50.0),
            "p95_ms": _percentile(vals, 95.0),
        }

    return {
        "total_traces": total_traces,
        "status_counts": status_counts,
        "repaired_count": repaired_ok_count,
        "repair_attempted_count": repair_attempted_count,
        "self_correction_recovery_rate": recovery_rate,
        "security_block_count": security_block_count,
        "p50_latency_ms": _percentile(total_latencies, 50.0),
        "p95_latency_ms": _percentile(total_latencies, 95.0),
        "node_latencies_ms": node_summary,
    }
