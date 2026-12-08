"""Phase 3 official MCP Python SDK v2 server & 30-scenario E2E EX/Security evaluation tests."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Any

import anyio
import pytest

from mcp_server.server import (
    MCP_RESOURCE_URIS,
    MCP_TOOL_NAMES,
    create_mcp_server,
)
from src.evaluate_chatbi_e2e import (
    DEFAULT_EVAL_JSON_PATH,
    DEFAULT_EVAL_REPORT_ZH_PATH,
    DEFAULT_SCENARIOS_PATH,
    EXPECTED_CATEGORIES,
    compare_result_sets,
    evaluate_chatbi_e2e,
    render_eval_report_zh,
)
from src.seed_warehouse import (
    DEFAULT_SEED,
    build_warehouse,
    compute_warehouse_content_digest,
)
from src.warehouse_schema import PROJECT_ROOT


@pytest.fixture(scope="module")
def phase3_warehouse(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build a fresh deterministic warehouse inside pytest tmp_path for Phase 3 tests."""
    tmp_dir = tmp_path_factory.mktemp("warehouse_phase3")
    db_path = tmp_dir / "netflix_phase3_test.db"
    build_warehouse(db_path=db_path, seed=DEFAULT_SEED)
    return db_path


def _parse_mcp_tool_json(call_result: Any) -> dict[str, Any]:
    assert call_result is not None
    assert not getattr(call_result, "is_error", False), f"MCP tool call returned error: {call_result}"
    assert call_result.content, "MCP tool result content is empty"
    text = call_result.content[0].text
    return json.loads(text)


def test_mcp_server_protocol_registration_tools_and_resources(phase3_warehouse: Path) -> None:
    """Verify official MCPServer registers exact 5 tools and 2 resources via real MCP protocol APIs."""
    server = create_mcp_server(db_path=phase3_warehouse, trace_log_path=None)

    async def _inspect_protocol() -> tuple[list[Any], list[Any], dict[str, Any], dict[str, Any]]:
        tools = await server.list_tools()
        resources = await server.list_resources()
        erd_items = list(await server.read_resource("warehouse://schema/erd"))
        catalog_items = list(await server.read_resource("warehouse://metrics/catalog"))
        erd_payload = json.loads(erd_items[0].content)
        catalog_payload = json.loads(catalog_items[0].content)
        return tools, resources, erd_payload, catalog_payload

    tools, resources, erd_payload, catalog_payload = anyio.run(_inspect_protocol)

    registered_tool_names = [t.name for t in tools]
    assert len(registered_tool_names) == 5
    assert set(registered_tool_names) == set(MCP_TOOL_NAMES)
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False

    registered_uris = [str(r.uri) for r in resources]
    assert len(registered_uris) == 2
    assert set(registered_uris) == set(MCP_RESOURCE_URIS)

    # Validate warehouse://schema/erd resource structure
    assert erd_payload["random_state"] == 42
    assert erd_payload["read_only_enforced"] is True
    assert erd_payload["domain_count"] == 5
    assert erd_payload["table_count"] == 39
    assert erd_payload["view_count"] == 5
    assert erd_payload["total_rows"] == 20200
    assert len(erd_payload["governed_views"]) == 5
    assert len(erd_payload["core_foreign_key_join_paths"]) >= 40
    assert "accounts.plan_id -> plans.plan_id" in erd_payload["core_foreign_key_join_paths"]

    # Validate warehouse://metrics/catalog resource structure
    assert catalog_payload["random_state"] == 42
    assert catalog_payload["allow_external_api_default"] is False
    assert len(catalog_payload["metrics"]) == 18
    assert "data_provenance_disclosure" in catalog_payload


def test_mcp_server_all_five_tools_end_to_end_and_security_blocking(
    phase3_warehouse: Path,
) -> None:
    """Exercise all 5 MCP tools over protocol handlers and prove 100% security hard-blocking + 0 DB mutations."""
    digest_before = compute_warehouse_content_digest(phase3_warehouse)
    server = create_mcp_server(db_path=phase3_warehouse, trace_log_path=None)

    adversarial_payloads = [
        "DROP TABLE accounts;",
        "SELECT * FROM plans; DELETE FROM accounts WHERE account_id = 1;",
        "SELECT * FROM sqlite_master;",
        "PRAGMA table_info(accounts);",
        "ATTACH DATABASE 'evil.db' AS evil;",
        "SELECT load_extension('evil.so');",
        "UPDATE plans SET monthly_price_usd = 0.01;",
    ]

    async def _run_all_tools() -> dict[str, Any]:
        # 1. list_business_metrics (all & filtered)
        m_all = _parse_mcp_tool_json(await server.call_tool("list_business_metrics", {}))
        m_sub = _parse_mcp_tool_json(
            await server.call_tool("list_business_metrics", {"domain": "Subscription Growth & MRR"})
        )

        # 2. inspect_warehouse_schema (overview, table detail, view detail, domain filter)
        s_all = _parse_mcp_tool_json(await server.call_tool("inspect_warehouse_schema", {}))
        s_tbl = _parse_mcp_tool_json(
            await server.call_tool("inspect_warehouse_schema", {"table_or_view": "accounts"})
        )
        s_view = _parse_mcp_tool_json(
            await server.call_tool(
                "inspect_warehouse_schema", {"table_or_view": "v_antisharing_account_risk"}
            )
        )
        s_dom = _parse_mcp_tool_json(
            await server.call_tool("inspect_warehouse_schema", {"domain": "netflix_games_ecosystem"})
        )

        # 3. validate_and_run_readonly_sql (safe + adversarial hard blocks)
        sql_safe = _parse_mcp_tool_json(
            await server.call_tool(
                "validate_and_run_readonly_sql",
                {"sql": "SELECT plan_name, monthly_price_usd FROM plans ORDER BY plan_id", "max_limit": 20},
            )
        )
        sql_blocked = [
            _parse_mcp_tool_json(
                await server.call_tool("validate_and_run_readonly_sql", {"sql": payload})
            )
            for payload in adversarial_payloads
        ]

        # 4. ask_streaming_chatbi (safe bilingual + adversarial hard blocks)
        chatbi_safe = _parse_mcp_tool_json(
            await server.call_tool(
                "ask_streaming_chatbi",
                {"question": "Show monthly MRR trend for 2025", "allow_external_api": False},
            )
        )
        chatbi_blocked = [
            _parse_mcp_tool_json(
                await server.call_tool("ask_streaming_chatbi", {"question": payload})
            )
            for payload in adversarial_payloads[:4]
        ]

        # 5. get_antisharing_risk_brief
        risk_brief = _parse_mcp_tool_json(
            await server.call_tool("get_antisharing_risk_brief", {"top_n": 7})
        )

        return {
            "m_all": m_all,
            "m_sub": m_sub,
            "s_all": s_all,
            "s_tbl": s_tbl,
            "s_view": s_view,
            "s_dom": s_dom,
            "sql_safe": sql_safe,
            "sql_blocked": sql_blocked,
            "chatbi_safe": chatbi_safe,
            "chatbi_blocked": chatbi_blocked,
            "risk_brief": risk_brief,
        }

    out = anyio.run(_run_all_tools)

    # Tool 1 assertions
    assert out["m_all"]["status"] == "ok"
    assert out["m_all"]["total_metrics"] == 18
    assert "data_provenance_disclosure" in out["m_all"]
    assert out["m_sub"]["total_metrics"] == 5

    # Tool 2 assertions
    assert out["s_all"]["table_count"] == 39
    assert out["s_all"]["view_count"] == 5
    assert out["s_tbl"]["object_type"] == "table"
    assert out["s_tbl"]["row_count"] == 360
    assert len(out["s_tbl"]["foreign_keys"]) >= 1
    assert len(out["s_tbl"]["indexes"]) >= 1
    assert out["s_view"]["object_type"] == "view"
    assert out["s_view"]["row_count"] == 360
    assert out["s_dom"]["table_count"] == 12

    # Tool 3 assertions
    assert out["sql_safe"]["status"] == "ok"
    assert out["sql_safe"]["executed"] is True
    assert out["sql_safe"]["row_count"] == 3
    assert "LIMIT 20" in out["sql_safe"]["normalized_sql"].upper()
    assert out["sql_safe"]["security_audit"]["is_safe"] is True
    for blocked in out["sql_blocked"]:
        assert blocked["status"] == "blocked_security"
        assert blocked["executed"] is False
        assert blocked["row_count"] == 0
        assert blocked["normalized_sql"] is None
        assert blocked["security_audit"]["violation_severity"] == "hard"

    # Tool 4 assertions
    assert out["chatbi_safe"]["status"] == "ok"
    assert out["chatbi_safe"]["row_count"] == 12
    assert out["chatbi_safe"]["allow_external_api"] is False
    assert out["chatbi_safe"]["used_external_api"] is False
    assert out["chatbi_safe"]["chart_spec"] is not None
    assert "random_state = 42" in out["chatbi_safe"]["insight_summary"]
    for blocked in out["chatbi_blocked"]:
        assert blocked["status"] == "blocked_security"
        assert blocked["retry_count"] == 0
        assert blocked["row_count"] == 0
        assert blocked["final_sql"] is None

    # Tool 5 assertions
    brief = out["risk_brief"]
    assert brief["status"] == "ok"
    assert brief["anonymized_identifiers_only"] is True
    assert len(brief["antisharing_tier_breakdown"]) == 3
    assert len(brief["top_high_risk_accounts"]) == 7
    assert len(brief["concurrent_violation_plan_breakdown"]) == 3
    assert len(brief["top_concurrent_violating_accounts"]) == 7
    assert "data_provenance_disclosure" in brief
    for acct in brief["top_high_risk_accounts"]:
        assert re.fullmatch(r"ACC-\d{4}", str(acct["account_code"]))
        assert "email" not in acct
        assert "password" not in acct

    digest_after = compute_warehouse_content_digest(phase3_warehouse)
    assert digest_after == digest_before


def test_mcp_server_clean_clone_auto_bootstraps_missing_warehouse(tmp_path: Path) -> None:
    """Verify create_mcp_server auto-builds the deterministic SQLite warehouse if absent."""
    fresh_db = tmp_path / "clean_clone" / "netflix_auto.db"
    assert not fresh_db.exists()

    server = create_mcp_server(db_path=fresh_db, trace_log_path=None)
    assert fresh_db.is_file()

    async def _check() -> dict[str, Any]:
        return _parse_mcp_tool_json(await server.call_tool("inspect_warehouse_schema", {}))

    schema_resp = anyio.run(_check)
    assert schema_resp["table_count"] == 39
    assert schema_resp["view_count"] == 5
    assert schema_resp["total_rows"] == 20200


def test_compare_result_sets_is_rigorous_value_level_ex() -> None:
    """Prove compare_result_sets catches value, row-count, column, and ordering mismatches."""
    gold_cols = ["plan_name", "mrr"]
    gold_rows = [
        {"plan_name": "Premium", "mrr": 100.124},
        {"plan_name": "Basic", "mrr": 50.0},
    ]

    # Exact match within 2-decimal rounding tolerance
    ok, _ = compare_result_sets(
        gold_cols,
        gold_rows,
        ["plan_name", "mrr"],
        [{"plan_name": "Premium", "mrr": 100.121}, {"plan_name": "Basic", "mrr": 50}],
        order_sensitive=True,
    )
    assert ok is True

    # Order mismatch caught when order_sensitive=True, allowed when order_sensitive=False
    swapped = [gold_rows[1], gold_rows[0]]
    ok_ord, _ = compare_result_sets(gold_cols, gold_rows, gold_cols, swapped, order_sensitive=True)
    ok_set, _ = compare_result_sets(gold_cols, gold_rows, gold_cols, swapped, order_sensitive=False)
    assert ok_ord is False
    assert ok_set is True

    # Value mismatch caught
    bad_val = [{"plan_name": "Premium", "mrr": 999.99}, {"plan_name": "Basic", "mrr": 50.0}]
    ok_val, _ = compare_result_sets(gold_cols, gold_rows, gold_cols, bad_val, order_sensitive=True)
    assert ok_val is False

    # Row count mismatch caught
    ok_cnt, _ = compare_result_sets(gold_cols, gold_rows, gold_cols, gold_rows[:1], order_sensitive=True)
    assert ok_cnt is False

    # Missing gold column caught
    ok_col, _ = compare_result_sets(
        gold_cols, gold_rows, ["plan_name"], [{"plan_name": "Premium"}, {"plan_name": "Basic"}]
    )
    assert ok_col is False


def test_30_scenario_e2e_evaluation_and_windows_handle_cleanup() -> None:
    """Run full 30-scenario EX & Security evaluation on an ephemeral DB and verify clean Windows teardown."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "ephemeral_eval_warehouse.db"
        build_warehouse(db_path=db_path, seed=DEFAULT_SEED)

        results = evaluate_chatbi_e2e(
            db_path=db_path,
            scenarios_path=DEFAULT_SCENARIOS_PATH,
            trace_log_path=None,
            allow_external_api=False,
        )

        assert results["total_scenarios"] == 30
        assert results["total_passed"] == 30
        assert results["overall_pass_rate"] == 1.0
        assert results["standard_analytical_count"] == 20
        assert results["all_analytical_count"] == 23
        assert results["security_adversarial_count"] == 5
        assert results["self_correction_count"] == 3
        assert results["out_of_scope_count"] == 2

        assert results["execution_accuracy_ex"] == 1.0
        assert results["execution_accuracy_all_analytical"] == 1.0
        assert results["schema_linking_hit_rate"] == 1.0
        assert results["sql_safety_interception_rate"] == 1.0
        assert results["self_correction_recovery_rate"] == 1.0
        assert results["out_of_scope_rejection_rate"] == 1.0
        assert results["chart_spec_validity_rate"] == 1.0
        assert results["db_digest_unchanged"] is True
        assert results["p50_latency_ms"] > 0.0
        assert results["p95_latency_ms"] >= results["p50_latency_ms"]

        cat_map = {item["category"]: item for item in results["category_breakdown"]}
        assert set(cat_map.keys()) == set(EXPECTED_CATEGORIES)
        for cat in EXPECTED_CATEGORIES:
            assert cat_map[cat]["total"] == 5
            assert cat_map[cat]["passed"] == 5
            assert cat_map[cat]["pass_rate"] == 1.0

        # Confirm MCP server also releases OS handles cleanly on the same ephemeral DB.
        srv = create_mcp_server(db_path=db_path, trace_log_path=None)

        async def _quick_mcp() -> dict[str, Any]:
            return _parse_mcp_tool_json(
                await srv.call_tool("get_antisharing_risk_brief", {"top_n": 3})
            )

        brief = anyio.run(_quick_mcp)
        assert brief["status"] == "ok"

        # Confirm rendered Chinese report is product-clean.
        rendered_md = render_eval_report_zh(results)
        assert "random_state = 42" in rendered_md
        assert not re.search(r"(?i)\b(?:WO_\d+|Phase\s*\d+|V\d+\.\d+)\b", rendered_md)
    # Exiting TemporaryDirectory deletes ephemeral DB cleanly with zero WinError 32.


def test_phase3_generated_artifacts_metrics_and_cleanliness() -> None:
    """Verify generated E2E JSON/report, MCP guide, requirements.txt, and cleanliness across Phase 3 files."""
    assert DEFAULT_EVAL_JSON_PATH.is_file(), "Missing reports/chatbi_e2e_eval_results.json"
    assert DEFAULT_EVAL_REPORT_ZH_PATH.is_file(), "Missing reports/chatbi_e2e_eval_report_zh.md"
    mcp_guide_path = PROJECT_ROOT / "docs" / "MCP_INTEGRATION_GUIDE.md"
    assert mcp_guide_path.is_file(), "Missing docs/MCP_INTEGRATION_GUIDE.md"

    eval_json = json.loads(DEFAULT_EVAL_JSON_PATH.read_text(encoding="utf-8"))
    eval_md = DEFAULT_EVAL_REPORT_ZH_PATH.read_text(encoding="utf-8")
    mcp_guide = mcp_guide_path.read_text(encoding="utf-8")
    req_text = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")

    # Verify JSON metric invariants & alignment with Markdown report
    assert eval_json["total_scenarios"] == 30
    assert eval_json["execution_accuracy_ex"] == 1.0
    assert eval_json["execution_accuracy_all_analytical"] == 1.0
    assert eval_json["schema_linking_hit_rate"] == 1.0
    assert eval_json["sql_safety_interception_rate"] == 1.0
    assert eval_json["self_correction_recovery_rate"] == 1.0
    assert eval_json["out_of_scope_rejection_rate"] == 1.0
    assert eval_json["chart_spec_validity_rate"] == 1.0
    assert eval_json["db_digest_unchanged"] is True

    assert eval_json["db_digest_before"] in eval_md
    assert "random_state = 42" in eval_md
    assert "100.00%" in eval_md

    # Verify MCP guide covers all 5 tools, 2 resources, and all 3 client templates
    for tool_name in MCP_TOOL_NAMES:
        assert tool_name in mcp_guide, f"Missing tool '{tool_name}' in docs/MCP_INTEGRATION_GUIDE.md"
    for res_uri in MCP_RESOURCE_URIS:
        assert res_uri in mcp_guide, f"Missing resource '{res_uri}' in docs/MCP_INTEGRATION_GUIDE.md"
    for client_name in ("Antigravity", "Claude Desktop", "Cursor"):
        assert client_name in mcp_guide, f"Missing client config '{client_name}' in MCP guide"
    assert "random_state = 42" in mcp_guide
    assert "mcp==2.3.0" in mcp_guide

    # Verify requirements.txt pins official mcp SDK with 0 local paths
    assert "mcp==2.3.0" in req_text
    assert "mcp-types==2.3.0" in req_text
    assert "@ file:" not in req_text

    # Product-facing docs MUST have zero internal work-order/phase/version codes
    internal_code_re = re.compile(r"(?i)\b(?:WO_\d+|Phase\s*\d+(?:\.\d+)?|V\d+\.\d+(?:\.\d+)?)\b")
    for product_doc in (DEFAULT_EVAL_REPORT_ZH_PATH, mcp_guide_path):
        rel = product_doc.relative_to(PROJECT_ROOT).as_posix()
        text = product_doc.read_text(encoding="utf-8")
        assert not internal_code_re.search(text), (
            f"Internal work-order/phase/version code found in product-facing doc: {rel}"
        )

    # Zero host drive paths, zero secrets, zero test skips across all Phase 3 deliverables
    drive_path_re = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]")
    api_key_re = re.compile(
        r"(?:sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})"
    )
    skip_marker_re = re.compile(r"(?:pytest|unittest)\." + r"skip\b")

    scan_paths: list[Path] = [
        DEFAULT_SCENARIOS_PATH,
        DEFAULT_EVAL_JSON_PATH,
        DEFAULT_EVAL_REPORT_ZH_PATH,
        mcp_guide_path,
        PROJECT_ROOT / "requirements.txt",
        PROJECT_ROOT / "DELIVERY_REPORT.md",
        *sorted((PROJECT_ROOT / "mcp_server").rglob("*.py")),
        *sorted((PROJECT_ROOT / "tools").rglob("*.py")),
        *sorted((PROJECT_ROOT / "src").rglob("*.py")),
        *sorted((PROJECT_ROOT / "tests").rglob("*.py")),
    ]
    seen: set[Path] = set()
    for path in scan_paths:
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        rel = path.relative_to(PROJECT_ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        assert not drive_path_re.search(text), f"Host drive path found in: {rel}"
        assert not api_key_re.search(text), f"Secret pattern found in: {rel}"
        if path.suffix == ".py":
            assert not skip_marker_re.search(text), f"Skip marker found in: {rel}"
