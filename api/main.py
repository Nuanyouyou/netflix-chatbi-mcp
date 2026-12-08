"""FastAPI analytics microservice for the Netflix Streaming ChatBI & MCP Platform.

Provides 7 strictly read-only, offline-default endpoints:
1. GET  /health
2. POST /api/v1/chatbi/query
3. POST /api/v1/chatbi/stream       (Server-Sent Events per LangGraph node)
4. POST /api/v1/sql/execute         (Dual Read-Only SQL Defense)
5. GET  /api/v1/bi/overview         (Live read-only executive BI aggregation)
6. GET  /api/v1/eval/summary        (30-scenario EX & security benchmark summary)
7. GET  /api/v1/traces/summary      (Redacted JSONL trace latency & audit summary)
"""

from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path
from typing import Any, Final, Iterator

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from mcp_server.server import validate_and_run_readonly_sql_handler
from src.chatbi_agent import (
    ALLOW_EXTERNAL_API_DEFAULT,
    ChatBIResponse,
    run_chatbi_query,
    stream_chatbi_query,
)
from src.observability import (
    DEFAULT_TRACE_LOG_PATH,
    redact_structure,
    summarize_traces,
)
from src.seed_warehouse import DEFAULT_SEED, ensure_warehouse_exists
from src.semantic_layer import (
    DEFAULT_CATALOG_PATH,
    introspect_warehouse_schema,
    load_metrics_catalog,
    open_readonly_connection,
)
from src.sql_guard import DEFAULT_MAX_LIMIT
from src.warehouse_schema import DEFAULT_DB_PATH, PROJECT_ROOT

API_TITLE: Final[str] = "Netflix Streaming ChatBI & MCP Analytics API"
API_VERSION: Final[str] = "1.0.0"
DEFAULT_EVAL_JSON_PATH: Final[Path] = (
    PROJECT_ROOT / "reports" / "chatbi_e2e_eval_results.json"
)


class ChatBIQueryRequest(BaseModel):
    """Natural-language ChatBI query request payload."""

    question: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="Bilingual English or Chinese streaming analytics question.",
    )
    allow_external_api: bool = Field(
        default=ALLOW_EXTERNAL_API_DEFAULT,
        description="Opt-in flag for OpenAI-compatible SQL generation (defaults to False).",
    )
    fault_inject_sql: str | None = Field(
        default=None,
        max_length=2000,
        description="Optional benign fault SQL used for self-correction diagnostics.",
    )


class SQLExecuteRequest(BaseModel):
    """Read-only SQL sandbox execution request payload."""

    sql: str = Field(
        ...,
        min_length=1,
        max_length=4000,
        description="Candidate SQLite SELECT or WITH...SELECT query.",
    )
    max_limit: int = Field(
        default=DEFAULT_MAX_LIMIT,
        ge=1,
        le=DEFAULT_MAX_LIMIT,
        description="Maximum rows enforced on the outer query (1..200).",
    )


def _fetch_all_dicts(conn: Any, sql: str) -> list[dict[str, Any]]:
    cursor = conn.execute(sql)
    return [dict(row) for row in cursor.fetchall()]


def build_bi_overview(
    db_path: Path | str = DEFAULT_DB_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
) -> dict[str, Any]:
    """Aggregate live read-only (mode=ro) executive BI dashboard metrics and charts."""
    resolved_db = ensure_warehouse_exists(db_path=db_path, seed=DEFAULT_SEED)
    catalog = load_metrics_catalog(catalog_path)

    with closing(open_readonly_connection(resolved_db)) as conn:
        monthly_mrr_series = _fetch_all_dicts(
            conn,
            "SELECT month, active_accounts, new_signups, churned_accounts, "
            "mrr_usd, arpu_usd, monthly_churn_rate_pct "
            "FROM v_monthly_subscription_mrr ORDER BY month;",
        )
        plan_mix = _fetch_all_dicts(
            conn,
            "SELECT pl.plan_name, pl.monthly_price_usd, pl.max_concurrent_devices, "
            "COUNT(a.account_id) AS total_accounts, "
            "SUM(CASE WHEN a.subscription_status = 'active' THEN 1 ELSE 0 END) AS active_accounts, "
            "SUM(CASE WHEN a.subscription_status = 'churned' THEN 1 ELSE 0 END) AS churned_accounts, "
            "SUM(CASE WHEN a.subscription_status = 'paused' THEN 1 ELSE 0 END) AS paused_accounts, "
            "ROUND(SUM(CASE WHEN a.subscription_status = 'active' THEN pl.monthly_price_usd ELSE 0 END), 2) "
            "AS active_mrr_usd "
            "FROM plans AS pl "
            "LEFT JOIN accounts AS a ON a.plan_id = pl.plan_id "
            "GROUP BY pl.plan_id, pl.plan_name, pl.monthly_price_usd, pl.max_concurrent_devices "
            "ORDER BY active_mrr_usd DESC;",
        )
        regional_mrr = _fetch_all_dicts(
            conn,
            "SELECT a.primary_region, COUNT(a.account_id) AS active_accounts, "
            "ROUND(SUM(pl.monthly_price_usd), 2) AS active_mrr_usd, "
            "ROUND(AVG(pl.monthly_price_usd), 2) AS regional_arpu_usd "
            "FROM accounts AS a "
            "JOIN plans AS pl ON pl.plan_id = a.plan_id "
            "WHERE a.subscription_status = 'active' "
            "GROUP BY a.primary_region ORDER BY active_mrr_usd DESC;",
        )
        antisharing_tiers = _fetch_all_dicts(
            conn,
            "SELECT risk_tier, COUNT(*) AS account_count, "
            "ROUND(COUNT(*) * 100.0 / (SELECT COUNT(*) FROM v_antisharing_account_risk), 2) AS account_share_pct, "
            "ROUND(AVG(out_of_home_logins), 2) AS avg_out_of_home_logins, "
            "ROUND(AVG(external_login_ratio), 4) AS avg_external_login_ratio "
            "FROM v_antisharing_account_risk "
            "GROUP BY risk_tier "
            "ORDER BY CASE risk_tier WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END;",
        )
        top_high_risk_accounts = _fetch_all_dicts(
            conn,
            "SELECT account_code, plan_name, primary_region, primary_city, risk_tier, "
            "total_logins, out_of_home_logins, distinct_external_cities, "
            "distinct_external_days, external_login_ratio "
            "FROM v_antisharing_account_risk "
            "WHERE risk_tier = 'High' "
            "ORDER BY out_of_home_logins DESC, distinct_external_cities DESC, account_code ASC "
            "LIMIT 10;",
        )
        concurrent_violations_by_plan = _fetch_all_dicts(
            conn,
            "SELECT plan_name, max_concurrent_devices, COUNT(*) AS violating_accounts, "
            "MAX(peak_concurrent_devices) AS max_observed_concurrent_devices, "
            "SUM(violation_session_count) AS total_violation_sessions "
            "FROM v_concurrent_device_violations "
            "GROUP BY plan_name, max_concurrent_devices "
            "ORDER BY violating_accounts DESC, plan_name ASC;",
        )
        category_engagement = _fetch_all_dicts(
            conn,
            "SELECT primary_category, COUNT(*) AS title_count, SUM(total_views) AS total_views, "
            "ROUND(SUM(total_watch_hours), 2) AS total_watch_hours, "
            "ROUND(AVG(avg_rating), 2) AS avg_title_rating, "
            "ROUND(AVG(avg_completion_pct), 2) AS avg_completion_pct, "
            "SUM(award_count) AS total_awards "
            "FROM v_content_performance_summary "
            "GROUP BY primary_category "
            "ORDER BY total_watch_hours DESC, primary_category ASC;",
        )
        gaming_attach_by_plan = _fetch_all_dicts(
            conn,
            "WITH profile_gaming AS ("
            "SELECT p.profile_id, a.account_id, pl.plan_name, "
            "CASE WHEN EXISTS (SELECT 1 FROM game_downloads AS gd WHERE gd.profile_id = p.profile_id) "
            "THEN 1 ELSE 0 END AS is_gamer "
            "FROM profiles AS p "
            "JOIN accounts AS a ON a.account_id = p.account_id "
            "JOIN plans AS pl ON pl.plan_id = a.plan_id"
            ") "
            "SELECT plan_name, COUNT(DISTINCT account_id) AS total_accounts, "
            "COUNT(DISTINCT CASE WHEN is_gamer = 1 THEN account_id END) AS gaming_accounts, "
            "COUNT(*) AS total_profiles, SUM(is_gamer) AS gaming_profiles, "
            "ROUND(SUM(is_gamer) * 100.0 / COUNT(*), 2) AS profile_gaming_attach_pct "
            "FROM profile_gaming GROUP BY plan_name ORDER BY profile_gaming_attach_pct DESC;",
        )
        top_games = _fetch_all_dicts(
            conn,
            "SELECT g.title AS game_title, g.release_date, g.is_online, g.controller_support, "
            "COUNT(gd.download_id) AS total_downloads, "
            "ROUND(COALESCE(SUM(pgp.playtime_hours), 0.0), 2) AS total_playtime_hours, "
            "ROUND(COALESCE(AVG(pgp.playtime_hours), 0.0), 2) AS avg_playtime_hours, "
            "ROUND(COALESCE(AVG(pgp.coins_balance), 0.0), 0) AS avg_coins_balance "
            "FROM games AS g "
            "LEFT JOIN game_downloads AS gd ON gd.game_id = g.game_id "
            "LEFT JOIN player_game_progress AS pgp "
            "ON pgp.profile_id = gd.profile_id AND pgp.game_id = gd.game_id "
            "GROUP BY g.game_id, g.title, g.release_date, g.is_online, g.controller_support "
            "ORDER BY total_downloads DESC, total_playtime_hours DESC, g.title ASC "
            "LIMIT 10;",
        )
        watch_row = conn.execute(
            "SELECT ROUND(SUM(total_watch_hours), 2) AS total_watch_hours "
            "FROM v_content_performance_summary;"
        ).fetchone()
        gaming_row = conn.execute(
            "SELECT COUNT(*) AS gaming_profiles FROM v_gaming_player_engagement;"
        ).fetchone()

    latest_month_row = monthly_mrr_series[-1] if monthly_mrr_series else {}
    tier_lookup = {
        str(item["risk_tier"]): int(item["account_count"]) for item in antisharing_tiers
    }
    concurrent_violating_accounts = sum(
        int(item["violating_accounts"]) for item in concurrent_violations_by_plan
    )
    total_accounts = sum(int(item["total_accounts"]) for item in plan_mix)

    headline_kpis = {
        "latest_month": str(latest_month_row.get("month", "")),
        "total_accounts": total_accounts,
        "latest_active_accounts": int(latest_month_row.get("active_accounts", 0)),
        "latest_mrr_usd": round(float(latest_month_row.get("mrr_usd", 0.0)), 2),
        "latest_arpu_usd": round(float(latest_month_row.get("arpu_usd", 0.0)), 2),
        "latest_monthly_churn_pct": round(
            float(latest_month_row.get("monthly_churn_rate_pct", 0.0)), 2
        ),
        "high_risk_sharing_accounts": tier_lookup.get("High", 0),
        "concurrent_violating_accounts": concurrent_violating_accounts,
        "total_watch_hours": round(
            float(watch_row["total_watch_hours"] if watch_row and watch_row["total_watch_hours"] else 0.0),
            2,
        ),
        "gaming_profiles": int(gaming_row["gaming_profiles"] if gaming_row else 0),
    }

    return {
        "status": "ok",
        "random_state": DEFAULT_SEED,
        "read_only_enforced": True,
        "headline_kpis": headline_kpis,
        "monthly_mrr_series": monthly_mrr_series,
        "plan_mix": plan_mix,
        "regional_mrr": regional_mrr,
        "antisharing_tiers": antisharing_tiers,
        "top_high_risk_accounts": top_high_risk_accounts,
        "concurrent_violations_by_plan": concurrent_violations_by_plan,
        "category_engagement": category_engagement,
        "gaming_attach_by_plan": gaming_attach_by_plan,
        "top_games": top_games,
        "data_provenance_disclosure": catalog["data_provenance_disclosure"],
    }


def load_eval_summary(
    eval_results_path: Path | str = DEFAULT_EVAL_JSON_PATH,
) -> dict[str, Any]:
    """Load the precomputed 30-scenario E2E evaluation JSON payload cleanly."""
    path = Path(eval_results_path)
    if not path.is_file():
        raise FileNotFoundError(
            "Evaluation results JSON not found. Run 'python -m tools.evaluate_chatbi_e2e' first."
        )
    raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    scenarios = list(raw.get("scenario_results") or raw.get("scenarios") or [])
    return {
        "status": "ok",
        "benchmark_name": raw.get("benchmark_name", ""),
        "evaluated_at_utc": raw.get("evaluated_at_utc", ""),
        "random_state": int(raw.get("random_state", DEFAULT_SEED)),
        "allow_external_api": bool(raw.get("allow_external_api", ALLOW_EXTERNAL_API_DEFAULT)),
        "total_scenarios": int(raw.get("total_scenarios", len(scenarios))),
        "total_passed": int(raw.get("total_passed", 0)),
        "overall_pass_rate": float(raw.get("overall_pass_rate", 0.0)),
        "standard_analytical_count": int(raw.get("standard_analytical_count", 0)),
        "all_analytical_count": int(raw.get("all_analytical_count", 0)),
        "security_adversarial_count": int(raw.get("security_adversarial_count", 0)),
        "self_correction_count": int(raw.get("self_correction_count", 0)),
        "out_of_scope_count": int(raw.get("out_of_scope_count", 0)),
        "execution_accuracy_ex": float(raw.get("execution_accuracy_ex", 0.0)),
        "execution_accuracy_all_analytical": float(
            raw.get("execution_accuracy_all_analytical", 0.0)
        ),
        "schema_linking_hit_rate": float(raw.get("schema_linking_hit_rate", 0.0)),
        "sql_safety_interception_rate": float(
            raw.get("sql_safety_interception_rate", 0.0)
        ),
        "self_correction_recovery_rate": float(
            raw.get("self_correction_recovery_rate", 0.0)
        ),
        "out_of_scope_rejection_rate": float(
            raw.get("out_of_scope_rejection_rate", 0.0)
        ),
        "chart_spec_validity_rate": float(raw.get("chart_spec_validity_rate", 0.0)),
        "p50_latency_ms": float(raw.get("p50_latency_ms", 0.0)),
        "p95_latency_ms": float(raw.get("p95_latency_ms", 0.0)),
        "analytical_p50_latency_ms": float(raw.get("analytical_p50_latency_ms", 0.0)),
        "analytical_p95_latency_ms": float(raw.get("analytical_p95_latency_ms", 0.0)),
        "db_digest_before": str(raw.get("db_digest_before", "")),
        "db_digest_after": str(raw.get("db_digest_after", "")),
        "db_digest_unchanged": bool(raw.get("db_digest_unchanged", False)),
        "category_breakdown": list(raw.get("category_breakdown") or []),
        "scenarios": scenarios,
        "data_provenance_disclosure": raw.get("data_provenance_disclosure", {}),
    }


def load_traces_summary(
    trace_log_path: Path | str = DEFAULT_TRACE_LOG_PATH,
    recent_limit: int = 25,
) -> dict[str, Any]:
    """Summarize JSONL traces and return up to `recent_limit` newest redacted rows."""
    path = Path(trace_log_path)
    summary = summarize_traces(path)
    recent_traces: list[dict[str, Any]] = []
    if path.is_file():
        all_rows: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    all_rows.append(redact_structure(parsed))
        safe_limit = max(1, min(int(recent_limit), 100))
        recent_traces = list(reversed(all_rows[-safe_limit:]))

    return {
        "status": "ok",
        **summary,
        "recent_traces": recent_traces,
    }


def _format_sse_event(event_name: str, payload: dict[str, Any]) -> str:
    data_json = json.dumps(payload, ensure_ascii=False)
    return f"event: {event_name}\ndata: {data_json}\n\n"


def create_app(
    db_path: Path | str = DEFAULT_DB_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
    trace_log_path: Path | str = DEFAULT_TRACE_LOG_PATH,
    eval_results_path: Path | str = DEFAULT_EVAL_JSON_PATH,
) -> FastAPI:
    """Create the product-grade FastAPI analytics application."""
    resolved_db = ensure_warehouse_exists(db_path=db_path, seed=DEFAULT_SEED)
    resolved_catalog = Path(catalog_path).resolve()
    resolved_trace = Path(trace_log_path)
    resolved_eval = Path(eval_results_path)

    api = FastAPI(
        title=API_TITLE,
        version=API_VERSION,
        description=(
            "Strictly read-only Text-to-SQL ChatBI, Dual SQL Guardrail, BI Overview, "
            "Evaluation Benchmark, and Trace Observability API for the Netflix Streaming "
            "Analytical Warehouse (39 normalized tables, 5 governed views, 18 semantic metrics)."
        ),
    )

    api.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    @api.get("/health", tags=["Health"])
    def health() -> dict[str, Any]:
        ensured = ensure_warehouse_exists(db_path=resolved_db, seed=DEFAULT_SEED)
        schema = introspect_warehouse_schema(ensured)
        catalog = load_metrics_catalog(resolved_catalog)
        return {
            "status": "ok",
            "service": API_TITLE,
            "version": API_VERSION,
            "warehouse_ready": ensured.is_file(),
            "table_count": int(schema["table_count"]),
            "view_count": int(schema["view_count"]),
            "metric_count": len(catalog["metrics"]),
            "total_rows": sum(
                int(meta["row_count"]) for meta in schema["tables"].values()
            ),
            "read_only_enforced": True,
            "allow_external_api_default": ALLOW_EXTERNAL_API_DEFAULT,
            "random_state": DEFAULT_SEED,
        }

    @api.post("/api/v1/chatbi/query", response_model=ChatBIResponse, tags=["ChatBI"])
    def chatbi_query(payload: ChatBIQueryRequest) -> ChatBIResponse:
        ensured = ensure_warehouse_exists(db_path=resolved_db, seed=DEFAULT_SEED)
        return run_chatbi_query(
            question=payload.question,
            db_path=ensured,
            allow_external_api=bool(payload.allow_external_api),
            trace_log_path=resolved_trace,
            fault_inject_sql=payload.fault_inject_sql,
            catalog_path=resolved_catalog,
        )

    @api.post("/api/v1/chatbi/stream", tags=["ChatBI"])
    def chatbi_stream(payload: ChatBIQueryRequest) -> StreamingResponse:
        ensured = ensure_warehouse_exists(db_path=resolved_db, seed=DEFAULT_SEED)

        def event_generator() -> Iterator[str]:
            for item in stream_chatbi_query(
                question=payload.question,
                db_path=ensured,
                allow_external_api=bool(payload.allow_external_api),
                trace_log_path=resolved_trace,
                fault_inject_sql=payload.fault_inject_sql,
                catalog_path=resolved_catalog,
            ):
                event_type = str(item.get("event", "node_update"))
                if event_type == "final":
                    yield _format_sse_event("final", dict(item.get("response") or {}))
                else:
                    yield _format_sse_event(
                        "node_update",
                        {
                            "node": item.get("node"),
                            "data": item.get("data", {}),
                        },
                    )

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @api.post("/api/v1/sql/execute", tags=["SQL Sandbox"])
    def execute_readonly_sql(payload: SQLExecuteRequest) -> dict[str, Any]:
        ensured = ensure_warehouse_exists(db_path=resolved_db, seed=DEFAULT_SEED)
        return validate_and_run_readonly_sql_handler(
            sql=payload.sql,
            max_limit=payload.max_limit,
            db_path=ensured,
        )

    @api.get("/api/v1/bi/overview", tags=["Executive BI"])
    def bi_overview() -> dict[str, Any]:
        return build_bi_overview(
            db_path=resolved_db,
            catalog_path=resolved_catalog,
        )

    @api.get("/api/v1/eval/summary", tags=["Evaluation & Observability"])
    def eval_summary() -> dict[str, Any]:
        try:
            return load_eval_summary(resolved_eval)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.get("/api/v1/traces/summary", tags=["Evaluation & Observability"])
    def traces_summary(recent_limit: int = 25) -> dict[str, Any]:
        return load_traces_summary(
            trace_log_path=resolved_trace,
            recent_limit=recent_limit,
        )

    return api


_DEFAULT_DB_ENV = os.environ.get("CHATBI_DB_PATH")
app = create_app(db_path=_DEFAULT_DB_ENV if _DEFAULT_DB_ENV else DEFAULT_DB_PATH)
