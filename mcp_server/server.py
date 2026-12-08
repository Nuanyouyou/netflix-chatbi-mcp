"""Official Model Context Protocol (MCP) read-only server for Netflix Streaming ChatBI.

Built on the official Python MCP SDK v2 (`mcp.server.mcpserver.MCPServer`, `mcp==2.3.0`)
and runnable completely offline over stdio via:

    python -m mcp_server.server

Every analytical query enforces Dual Read-Only SQL Defense:
1. Layer 1 (`src.sql_guard.validate_sql`): `sqlglot` SQLite AST static allowlist,
   multi-statement blocking, DDL/DML/PRAGMA/ATTACH/`sqlite_*`/`load_extension` hard-blocking,
   live 39-table + 5-view schema allowlisting, and automatic `LIMIT <= max_limit` enforcement.
2. Layer 2 (`src.semantic_layer.open_readonly_connection`): OS-level SQLite read-only URI
   (`file:<path>?mode=ro`), `PRAGMA query_only = ON`, bounded progress-handler timeout,
   and deterministic OS file handle release.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Final

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from src.chatbi_agent import (
    ALLOW_EXTERNAL_API_DEFAULT,
    SQL_TIMEOUT_SECONDS,
    _execute_readonly_with_timeout,
    run_chatbi_query,
)
from src.observability import DEFAULT_TRACE_LOG_PATH, redact_secrets
from src.seed_warehouse import DEFAULT_SEED, ensure_warehouse_exists
from src.semantic_layer import (
    DEFAULT_CATALOG_PATH,
    introspect_warehouse_schema,
    load_metrics_catalog,
)
from src.sql_guard import DEFAULT_MAX_LIMIT, validate_sql
from src.warehouse_schema import DEFAULT_DB_PATH, DOMAIN_TABLES

SERVER_NAME: Final[str] = "netflix-streaming-chatbi-mcp"
SERVER_VERSION: Final[str] = "1.0.0"

MCP_TOOL_NAMES: Final[tuple[str, ...]] = (
    "list_business_metrics",
    "inspect_warehouse_schema",
    "validate_and_run_readonly_sql",
    "ask_streaming_chatbi",
    "get_antisharing_risk_brief",
)

MCP_RESOURCE_URIS: Final[tuple[str, ...]] = (
    "warehouse://schema/erd",
    "warehouse://metrics/catalog",
)

_VIEW_DOMAIN_MAP: Final[dict[str, str]] = {
    "v_monthly_subscription_mrr": "subscription_and_security",
    "v_antisharing_account_risk": "subscription_and_security",
    "v_concurrent_device_violations": "subscription_and_security",
    "v_content_performance_summary": "viewing_and_ratings",
    "v_gaming_player_engagement": "netflix_games_ecosystem",
}

_TABLE_TO_DOMAIN: Final[dict[str, str]] = {
    table: domain
    for domain, tables in DOMAIN_TABLES.items()
    for table in tables
}

_READONLY_TOOL_ANNOTATIONS: Final[ToolAnnotations] = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned if cleaned else None


def list_business_metrics_handler(
    domain: str | None = None,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
) -> dict[str, Any]:
    """List all 18 governed bilingual semantic metrics (optionally filtered by domain)."""
    catalog = load_metrics_catalog(catalog_path)
    all_metrics: list[dict[str, Any]] = list(catalog["metrics"])
    available_domains: list[str] = list(catalog.get("domains", []))
    domain_filter = _normalize_optional_text(domain)

    if domain_filter is None:
        selected = all_metrics
    else:
        exact = [m for m in all_metrics if str(m["domain"]).lower() == domain_filter.lower()]
        if exact:
            selected = exact
        else:
            selected = [
                m for m in all_metrics if domain_filter.lower() in str(m["domain"]).lower()
            ]

    return {
        "status": "ok",
        "total_metrics": len(selected),
        "catalog_total_metrics": len(all_metrics),
        "domain_filter": domain_filter,
        "available_domains": available_domains,
        "random_state": int(catalog.get("random_state", DEFAULT_SEED)),
        "allow_external_api_default": ALLOW_EXTERNAL_API_DEFAULT,
        "data_provenance_disclosure": catalog["data_provenance_disclosure"],
        "metrics": selected,
    }


def inspect_warehouse_schema_handler(
    table_or_view: str | None = None,
    domain: str | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Inspect all 39 tables & 5 governed views (or detailed schema for one table/view) in mode=ro."""
    resolved_db = ensure_warehouse_exists(db_path=db_path, seed=DEFAULT_SEED)
    schema = introspect_warehouse_schema(resolved_db)
    tables_meta: dict[str, dict[str, Any]] = schema["tables"]
    views_meta: dict[str, dict[str, Any]] = schema["views"]

    target_name = _normalize_optional_text(table_or_view)
    domain_filter = _normalize_optional_text(domain)

    if target_name is not None:
        target_low = target_name.lower()
        table_lookup = {name.lower(): name for name in tables_meta}
        view_lookup = {name.lower(): name for name in views_meta}

        if target_low in table_lookup:
            canonical = table_lookup[target_low]
            meta = tables_meta[canonical]
            return {
                "status": "ok",
                "object_type": "table",
                "name": canonical,
                "domain": _TABLE_TO_DOMAIN.get(canonical, "other"),
                "row_count": meta["row_count"],
                "column_count": len(meta["columns"]),
                "columns": meta["columns"],
                "foreign_keys": meta["foreign_keys"],
                "indexes": meta["indexes"],
            }

        if target_low in view_lookup:
            canonical = view_lookup[target_low]
            meta = views_meta[canonical]
            return {
                "status": "ok",
                "object_type": "view",
                "name": canonical,
                "domain": _VIEW_DOMAIN_MAP.get(canonical, "governed_view"),
                "row_count": meta["row_count"],
                "column_count": len(meta["columns"]),
                "columns": meta["columns"],
            }

        return {
            "status": "not_found",
            "requested": target_name,
            "error": (
                f"Warehouse object '{target_name}' does not exist in the governed "
                "39-table + 5-view SQLite schema."
            ),
            "available_table_count": schema["table_count"],
            "available_view_count": schema["view_count"],
        }

    matched_domains: set[str] | None = None
    if domain_filter is not None:
        df_low = domain_filter.lower()
        exact_domains = {d for d in DOMAIN_TABLES if d.lower() == df_low}
        matched_domains = (
            exact_domains
            if exact_domains
            else {d for d in DOMAIN_TABLES if df_low in d.lower()}
        )

    tables_summary: list[dict[str, Any]] = []
    for table_name, meta in tables_meta.items():
        tbl_domain = _TABLE_TO_DOMAIN.get(table_name, "other")
        if matched_domains is not None and tbl_domain not in matched_domains:
            continue
        tables_summary.append(
            {
                "name": table_name,
                "domain": tbl_domain,
                "row_count": meta["row_count"],
                "column_count": len(meta["columns"]),
                "columns": [c["name"] for c in meta["columns"]],
                "foreign_key_count": len(meta["foreign_keys"]),
                "index_count": len(meta["indexes"]),
            }
        )

    views_summary: list[dict[str, Any]] = []
    for view_name, meta in views_meta.items():
        view_domain = _VIEW_DOMAIN_MAP.get(view_name, "governed_view")
        if matched_domains is not None and view_domain not in matched_domains:
            continue
        views_summary.append(
            {
                "name": view_name,
                "domain": view_domain,
                "row_count": meta["row_count"],
                "column_count": len(meta["columns"]),
                "columns": list(meta["columns"]),
            }
        )

    return {
        "status": "ok",
        "domain_filter": domain_filter,
        "available_domains": list(DOMAIN_TABLES.keys()),
        "table_count": len(tables_summary),
        "view_count": len(views_summary),
        "warehouse_total_tables": schema["table_count"],
        "warehouse_total_views": schema["view_count"],
        "total_rows": sum(item["row_count"] for item in tables_summary),
        "tables": tables_summary,
        "views": views_summary,
    }


def validate_and_run_readonly_sql_handler(
    sql: str,
    max_limit: int = DEFAULT_MAX_LIMIT,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Validate SQL via sqlglot AST allowlist and execute safe queries strictly in mode=ro."""
    t0 = time.perf_counter()
    resolved_db = ensure_warehouse_exists(db_path=db_path, seed=DEFAULT_SEED)
    safe_limit = max(1, min(int(max_limit), DEFAULT_MAX_LIMIT))

    guard = validate_sql(sql, db_path=resolved_db, max_limit=safe_limit)
    audit_dict = guard.model_dump()

    if not guard.is_safe:
        is_hard = guard.violation_severity == "hard" or not guard.allow_retry
        return {
            "status": "blocked_security" if is_hard else "invalid_sql",
            "executed": False,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "normalized_sql": None,
            "security_audit": audit_dict,
            "error": "; ".join(guard.violations),
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    normalized_sql = str(guard.normalized_sql)
    try:
        columns, rows = _execute_readonly_with_timeout(
            sql=normalized_sql,
            db_path=resolved_db,
            timeout_seconds=SQL_TIMEOUT_SECONDS,
        )
    except sqlite3.Error as exc:
        safe_err = redact_secrets(f"{type(exc).__name__}: {exc}")
        return {
            "status": "execution_error",
            "executed": False,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "normalized_sql": normalized_sql,
            "security_audit": audit_dict,
            "error": safe_err,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    return {
        "status": "ok",
        "executed": True,
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "normalized_sql": normalized_sql,
        "security_audit": audit_dict,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


def ask_streaming_chatbi_handler(
    question: str,
    allow_external_api: bool = ALLOW_EXTERNAL_API_DEFAULT,
    db_path: Path | str = DEFAULT_DB_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
    trace_log_path: Path | str | None = DEFAULT_TRACE_LOG_PATH,
) -> dict[str, Any]:
    """Run the LangGraph 6-node self-correcting ChatBI workflow and return structured results."""
    resolved_db = ensure_warehouse_exists(db_path=db_path, seed=DEFAULT_SEED)
    response = run_chatbi_query(
        question=question,
        db_path=resolved_db,
        allow_external_api=bool(allow_external_api),
        trace_log_path=trace_log_path,
        catalog_path=catalog_path,
    )
    return response.model_dump()


def get_antisharing_risk_brief_handler(
    top_n: int = 10,
    db_path: Path | str = DEFAULT_DB_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
) -> dict[str, Any]:
    """Build an executive anti-sharing & concurrent-device enforcement brief (anonymized codes only)."""
    t0 = time.perf_counter()
    resolved_db = ensure_warehouse_exists(db_path=db_path, seed=DEFAULT_SEED)
    catalog = load_metrics_catalog(catalog_path)
    safe_top_n = max(1, min(int(top_n), 50))

    tier_sql = (
        "SELECT risk_tier, COUNT(*) AS account_count, "
        "ROUND(COUNT(*) * 100.0 / (SELECT COUNT(*) FROM v_antisharing_account_risk), 2) AS account_share_pct, "
        "ROUND(AVG(out_of_home_logins), 2) AS avg_out_of_home_logins, "
        "ROUND(AVG(external_login_ratio), 4) AS avg_external_login_ratio "
        "FROM v_antisharing_account_risk "
        "GROUP BY risk_tier "
        "ORDER BY CASE risk_tier WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END;"
    )
    high_risk_sql = (
        "SELECT account_code, plan_name, primary_region, primary_city, risk_tier, "
        "total_logins, out_of_home_logins, distinct_external_cities, "
        "distinct_external_days, external_login_ratio "
        "FROM v_antisharing_account_risk "
        "WHERE risk_tier = 'High' "
        f"ORDER BY out_of_home_logins DESC, distinct_external_cities DESC, account_code ASC LIMIT {safe_top_n};"
    )
    concurrent_plan_sql = (
        "SELECT plan_name, max_concurrent_devices, COUNT(*) AS violating_accounts, "
        "MAX(peak_concurrent_devices) AS max_observed_concurrent_devices, "
        "SUM(violation_session_count) AS total_violation_sessions "
        "FROM v_concurrent_device_violations "
        "GROUP BY plan_name, max_concurrent_devices "
        "ORDER BY violating_accounts DESC, plan_name ASC;"
    )
    concurrent_top_sql = (
        "SELECT account_code, plan_name, max_concurrent_devices, peak_concurrent_devices, "
        "violation_session_count, latest_violation_ts, latest_violating_profile "
        "FROM v_concurrent_device_violations "
        f"ORDER BY violation_session_count DESC, peak_concurrent_devices DESC, account_code ASC LIMIT {safe_top_n};"
    )

    tier_res = validate_and_run_readonly_sql_handler(tier_sql, max_limit=20, db_path=resolved_db)
    high_res = validate_and_run_readonly_sql_handler(high_risk_sql, max_limit=safe_top_n, db_path=resolved_db)
    conc_plan_res = validate_and_run_readonly_sql_handler(concurrent_plan_sql, max_limit=20, db_path=resolved_db)
    conc_top_res = validate_and_run_readonly_sql_handler(concurrent_top_sql, max_limit=safe_top_n, db_path=resolved_db)

    tier_rows = tier_res["rows"]
    tier_counts = {str(r["risk_tier"]): int(r["account_count"]) for r in tier_rows}
    total_accounts = sum(tier_counts.values())
    total_violating_accounts = sum(int(r["violating_accounts"]) for r in conc_plan_res["rows"])
    total_violation_sessions = sum(int(r["total_violation_sessions"]) for r in conc_plan_res["rows"])

    executive_summary = (
        f"Across {total_accounts} monitored accounts (anonymized account_code only), "
        f"anti-sharing behavioral classification identifies {tier_counts.get('High', 0)} High-risk, "
        f"{tier_counts.get('Medium', 0)} Medium-risk, and {tier_counts.get('Low', 0)} Low-risk accounts. "
        f"Concurrent-device sweep-line enforcement detected {total_violating_accounts} violating accounts "
        f"across {total_violation_sessions} active watching sessions exceeding plan limits."
    )

    return {
        "status": "ok",
        "top_n": safe_top_n,
        "random_state": DEFAULT_SEED,
        "anonymized_identifiers_only": True,
        "executive_summary": executive_summary,
        "antisharing_tier_breakdown": tier_rows,
        "top_high_risk_accounts": high_res["rows"],
        "concurrent_violation_plan_breakdown": conc_plan_res["rows"],
        "top_concurrent_violating_accounts": conc_top_res["rows"],
        "data_provenance_disclosure": catalog["data_provenance_disclosure"],
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


def get_warehouse_erd_resource(db_path: Path | str = DEFAULT_DB_PATH) -> str:
    """Serialize the full 5-domain, 39-table, 5-view warehouse ERD and FK join paths as JSON."""
    resolved_db = ensure_warehouse_exists(db_path=db_path, seed=DEFAULT_SEED)
    schema = introspect_warehouse_schema(resolved_db)
    tables_meta: dict[str, dict[str, Any]] = schema["tables"]
    views_meta: dict[str, dict[str, Any]] = schema["views"]

    domains_payload: dict[str, Any] = {}
    join_paths: list[str] = []

    for domain_name, domain_tables in DOMAIN_TABLES.items():
        table_entries: list[dict[str, Any]] = []
        for table_name in domain_tables:
            meta = tables_meta.get(table_name)
            if meta is None:
                continue
            pk_cols = [c["name"] for c in meta["columns"] if c["pk"] > 0]
            fk_entries = []
            for fk in meta["foreign_keys"]:
                edge = f"{table_name}.{fk['from']} -> {fk['table']}.{fk['to']}"
                join_paths.append(edge)
                fk_entries.append(
                    {
                        "column": fk["from"],
                        "references_table": fk["table"],
                        "references_column": fk["to"],
                        "on_delete": fk["on_delete"],
                    }
                )
            table_entries.append(
                {
                    "table": table_name,
                    "row_count": meta["row_count"],
                    "primary_key": pk_cols,
                    "columns": [c["name"] for c in meta["columns"]],
                    "foreign_keys": fk_entries,
                }
            )
        domains_payload[domain_name] = {
            "table_count": len(table_entries),
            "tables": table_entries,
        }

    views_payload = [
        {
            "view": view_name,
            "domain": _VIEW_DOMAIN_MAP.get(view_name, "governed_view"),
            "row_count": meta["row_count"],
            "columns": list(meta["columns"]),
        }
        for view_name, meta in views_meta.items()
    ]

    erd_document = {
        "warehouse_name": "Netflix Streaming 3NF Analytical Warehouse",
        "random_state": DEFAULT_SEED,
        "read_only_enforced": True,
        "domain_count": len(DOMAIN_TABLES),
        "table_count": schema["table_count"],
        "view_count": schema["view_count"],
        "total_rows": sum(meta["row_count"] for meta in tables_meta.values()),
        "domains": domains_payload,
        "governed_views": views_payload,
        "core_foreign_key_join_paths": sorted(set(join_paths)),
    }
    return json.dumps(erd_document, ensure_ascii=False, indent=2)


def get_metrics_catalog_resource(
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
) -> str:
    """Serialize the validated bilingual semantic business metrics catalog as JSON."""
    catalog = load_metrics_catalog(catalog_path)
    return json.dumps(catalog, ensure_ascii=False, indent=2)


def create_mcp_server(
    db_path: Path | str = DEFAULT_DB_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
    trace_log_path: Path | str | None = DEFAULT_TRACE_LOG_PATH,
) -> MCPServer:
    """Create and configure the official MCP Python SDK v2 read-only analytics server."""
    resolved_db = ensure_warehouse_exists(db_path=db_path, seed=DEFAULT_SEED)
    resolved_catalog = Path(catalog_path).resolve()

    server = MCPServer(
        name=SERVER_NAME,
        title="Netflix Streaming ChatBI MCP Server",
        description=(
            "Read-only Model Context Protocol server exposing governed streaming business "
            "metrics, 39-table 3NF schema introspection, Dual Read-Only SQL execution, "
            "self-correcting LangGraph ChatBI analytics, and anti-sharing risk briefings."
        ),
        instructions=(
            "All tools and resources are strictly read-only. Prefer governed semantic metrics "
            "and views over raw ad-hoc queries whenever applicable. External LLM APIs are "
            "disabled by default (allow_external_api=False)."
        ),
        version=SERVER_VERSION,
    )

    @server.tool(
        name="list_business_metrics",
        title="List Governed Business Metrics",
        description=(
            "List all 18 governed bilingual streaming analytics metrics (or filter by domain) "
            "together with canonical SQL definitions and synthetic-data provenance disclosure."
        ),
        annotations=_READONLY_TOOL_ANNOTATIONS,
    )
    def list_business_metrics(domain: str | None = None) -> dict[str, Any]:
        return list_business_metrics_handler(
            domain=domain,
            catalog_path=resolved_catalog,
        )

    @server.tool(
        name="inspect_warehouse_schema",
        title="Inspect Warehouse Schema",
        description=(
            "Inspect all 39 normalized 3NF tables and 5 governed views in read-only mode, "
            "or inspect full columns, foreign keys, indexes, and row count for a specific table/view."
        ),
        annotations=_READONLY_TOOL_ANNOTATIONS,
    )
    def inspect_warehouse_schema(
        table_or_view: str | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        return inspect_warehouse_schema_handler(
            table_or_view=table_or_view,
            domain=domain,
            db_path=resolved_db,
        )

    @server.tool(
        name="validate_and_run_readonly_sql",
        title="Validate and Execute Read-Only SQL",
        description=(
            "Validate candidate SQLite SQL via sqlglot AST allowlist + LIMIT capping, "
            "hard-block all DDL/DML/PRAGMA/ATTACH/system-table/multi-statement payloads, "
            "and execute safe SELECT/CTE queries strictly in SQLite mode=ro."
        ),
        annotations=_READONLY_TOOL_ANNOTATIONS,
    )
    def validate_and_run_readonly_sql(
        sql: str,
        max_limit: int = DEFAULT_MAX_LIMIT,
    ) -> dict[str, Any]:
        return validate_and_run_readonly_sql_handler(
            sql=sql,
            max_limit=max_limit,
            db_path=resolved_db,
        )

    @server.tool(
        name="ask_streaming_chatbi",
        title="Ask Streaming ChatBI Agent",
        description=(
            "Execute the full 6-node LangGraph self-correcting ChatBI workflow (defaulting "
            "to offline deterministic mode) returning SQL, linked schema, result rows, "
            "Plotly chart specification, grounded insight summary, and security audit."
        ),
        annotations=_READONLY_TOOL_ANNOTATIONS,
    )
    def ask_streaming_chatbi(
        question: str,
        allow_external_api: bool = ALLOW_EXTERNAL_API_DEFAULT,
    ) -> dict[str, Any]:
        return ask_streaming_chatbi_handler(
            question=question,
            allow_external_api=allow_external_api,
            db_path=resolved_db,
            catalog_path=resolved_catalog,
            trace_log_path=trace_log_path,
        )

    @server.tool(
        name="get_antisharing_risk_brief",
        title="Get Anti-Sharing & Concurrency Risk Brief",
        description=(
            "Generate an executive risk brief combining v_antisharing_account_risk tier "
            "distribution, Top-N High-risk accounts (anonymized account_code only), and "
            "v_concurrent_device_violations plan breakdown & top offending accounts."
        ),
        annotations=_READONLY_TOOL_ANNOTATIONS,
    )
    def get_antisharing_risk_brief(top_n: int = 10) -> dict[str, Any]:
        return get_antisharing_risk_brief_handler(
            top_n=top_n,
            db_path=resolved_db,
            catalog_path=resolved_catalog,
        )

    @server.resource(
        "warehouse://schema/erd",
        name="warehouse_schema_erd",
        title="Netflix Streaming Warehouse ERD Summary",
        description=(
            "Structured entity-relationship summary covering all 5 business domains, "
            "39 normalized tables, 5 governed views, and core foreign-key join paths."
        ),
        mime_type="application/json",
    )
    def warehouse_schema_erd() -> str:
        return get_warehouse_erd_resource(db_path=resolved_db)

    @server.resource(
        "warehouse://metrics/catalog",
        name="warehouse_metrics_catalog",
        title="Governed Bilingual Business Metrics Catalog",
        description="Full bilingual semantic metrics catalog JSON with canonical SQL and caveats.",
        mime_type="application/json",
    )
    def warehouse_metrics_catalog() -> str:
        return get_metrics_catalog_resource(catalog_path=resolved_catalog)

    return server


def main() -> None:
    """CLI entrypoint running the official MCPServer offline over stdio."""
    parser = argparse.ArgumentParser(
        description="Run the Netflix Streaming ChatBI read-only MCP Server over stdio."
    )
    parser.add_argument(
        "--db-path",
        type=str,
        default=str(DEFAULT_DB_PATH),
        help="Path to the SQLite analytical warehouse (auto-bootstrapped if missing).",
    )
    parser.add_argument(
        "--catalog-path",
        type=str,
        default=str(DEFAULT_CATALOG_PATH),
        help="Path to the bilingual semantic metrics catalog JSON.",
    )
    parser.add_argument(
        "--trace-log-path",
        type=str,
        default=str(DEFAULT_TRACE_LOG_PATH),
        help="Path to the redacted JSONL trace log.",
    )
    args = parser.parse_args()

    mcp_server = create_mcp_server(
        db_path=args.db_path,
        catalog_path=args.catalog_path,
        trace_log_path=args.trace_log_path,
    )
    mcp_server.run(transport="stdio")


if __name__ == "__main__":
    main()
