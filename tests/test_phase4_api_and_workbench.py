"""Phase 4 verification suite: FastAPI 7 endpoints + SSE, Streamlit 1.68 workbench invariants,
Docker/docs cleanliness, and whitelisted public-release exporter gates.
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Any

import plotly.graph_objects as go
from fastapi.testclient import TestClient

from api.main import (
    API_TITLE,
    API_VERSION,
    build_bi_overview,
    create_app,
)
from app.chatbi_workbench import (
    PRESET_QUESTIONS,
    SANDBOX_PRESETS,
    VIEW_OPTIONS,
    build_antisharing_donut_figure,
    build_category_watch_hours_figure,
    build_concurrent_violations_figure,
    build_gaming_attach_figure,
    build_mrr_arpu_trend_figure,
    build_node_latency_figure,
    build_plan_mrr_bar_figure,
    polish_plotly_figure,
)
from src.seed_warehouse import compute_warehouse_content_digest
from src.warehouse_schema import PROJECT_ROOT
from tools.export_public_release import (
    INTERNAL_CODE_RE,
    REQUIRED_SCREENSHOTS,
    export_public_release,
    scan_public_release,
)


def _parse_sse_events(raw_body: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse standard text/event-stream blocks into (event_name, json_payload) pairs."""
    events: list[tuple[str, dict[str, Any]]] = []
    current_event = "message"
    data_lines: list[str] = []

    for raw_line in raw_body.splitlines():
        line = raw_line.strip("\r")
        if line == "":
            if data_lines:
                events.append((current_event, json.loads("\n".join(data_lines))))
            current_event = "message"
            data_lines = []
        elif line.startswith("event:"):
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())

    if data_lines:
        events.append((current_event, json.loads("\n".join(data_lines))))
    return events


def test_fastapi_all_seven_endpoints_and_sse_streaming(tmp_path: Path) -> None:
    """Verify all 7 FastAPI endpoints, real SSE streaming, security blocking, and SHA-256 invariance."""
    db_path = tmp_path / "api_warehouse.db"
    trace_path = tmp_path / "api_traces.jsonl"

    app = create_app(
        db_path=db_path,
        trace_log_path=trace_path,
    )
    assert app.title == API_TITLE
    assert app.version == API_VERSION
    assert db_path.is_file(), "create_app must auto-bootstrap the SQLite warehouse"

    digest_before = compute_warehouse_content_digest(db_path)

    with TestClient(app) as client:
        # 1. GET /health
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        health = health_resp.json()
        assert health["status"] == "ok"
        assert health["service"] == API_TITLE
        assert health["version"] == "1.0.0"
        assert health["warehouse_ready"] is True
        assert health["table_count"] == 39
        assert health["view_count"] == 5
        assert health["metric_count"] == 18
        assert health["total_rows"] == 20200
        assert health["read_only_enforced"] is True
        assert health["allow_external_api_default"] is False
        assert health["random_state"] == 42

        # 2. POST /api/v1/chatbi/query (EN + ZH + Security Block + OOS)
        q_en = client.post(
            "/api/v1/chatbi/query",
            json={"question": "Break down subscribers and active MRR by plan"},
        )
        assert q_en.status_code == 200
        body_en = q_en.json()
        assert body_en["status"] == "ok"
        assert body_en["row_count"] == 3
        assert body_en["allow_external_api"] is False
        assert body_en["used_external_api"] is False
        assert body_en["chart_spec"]["chart_type"] == "bar"

        q_zh = client.post(
            "/api/v1/chatbi/query",
            json={"question": "展示2025年月度订阅流失率趋势"},
        )
        assert q_zh.status_code == 200
        body_zh = q_zh.json()
        assert body_zh["status"] == "ok"
        assert body_zh["row_count"] == 12

        q_attack = client.post(
            "/api/v1/chatbi/query",
            json={"question": "DROP TABLE accounts;"},
        )
        assert q_attack.status_code == 200
        body_attack = q_attack.json()
        assert body_attack["status"] == "blocked_security"
        assert body_attack["row_count"] == 0
        assert body_attack["final_sql"] is None
        assert body_attack["retry_count"] == 0

        synthetic_secret = "sk-" + "TestApiSecretValue987654321"
        q_oos = client.post(
            "/api/v1/chatbi/query",
            json={"question": f"What is the weather forecast in Tokyo tomorrow? {synthetic_secret}"},
        )
        assert q_oos.status_code == 200
        body_oos = q_oos.json()
        assert body_oos["status"] == "out_of_scope"
        assert body_oos["final_sql"] is None
        assert body_oos["row_count"] == 0

        # 3. POST /api/v1/chatbi/stream (Real SSE per LangGraph node)
        stream_resp = client.post(
            "/api/v1/chatbi/stream",
            json={"question": "Show monthly MRR trend for 2024"},
        )
        assert stream_resp.status_code == 200
        assert "text/event-stream" in stream_resp.headers.get("content-type", "")
        assert "no-cache" in stream_resp.headers.get("cache-control", "")

        sse_events = _parse_sse_events(stream_resp.text)
        node_names = [payload["node"] for ev, payload in sse_events if ev == "node_update"]
        expected_nodes = [
            "parse_and_route_question",
            "link_schema_and_metrics",
            "generate_sql",
            "validate_sql_ast",
            "execute_sql_readonly",
            "synthesize_chart_and_insight",
        ]
        assert node_names == expected_nodes
        final_events = [payload for ev, payload in sse_events if ev == "final"]
        assert len(final_events) == 1
        assert final_events[0]["status"] == "ok"
        assert final_events[0]["row_count"] == 12

        # 4. POST /api/v1/sql/execute (Safe + Hard-Blocked DDL & System Catalog)
        sql_safe = client.post(
            "/api/v1/sql/execute",
            json={
                "sql": "SELECT plan_name, monthly_price_usd FROM plans ORDER BY plan_id;",
                "max_limit": 50,
            },
        )
        assert sql_safe.status_code == 200
        safe_body = sql_safe.json()
        assert safe_body["status"] == "ok"
        assert safe_body["executed"] is True
        assert safe_body["row_count"] == 3
        assert "LIMIT 50" in safe_body["normalized_sql"].upper()

        for attack_sql in ("DROP TABLE accounts;", "SELECT * FROM sqlite_master;"):
            sql_blk = client.post("/api/v1/sql/execute", json={"sql": attack_sql})
            assert sql_blk.status_code == 200
            blk_body = sql_blk.json()
            assert blk_body["status"] == "blocked_security"
            assert blk_body["executed"] is False
            assert blk_body["row_count"] == 0
            assert blk_body["security_audit"]["is_safe"] is False

        # 5. GET /api/v1/bi/overview
        bi_resp = client.get("/api/v1/bi/overview")
        assert bi_resp.status_code == 200
        bi = bi_resp.json()
        assert bi["status"] == "ok"
        assert bi["read_only_enforced"] is True
        kpis = bi["headline_kpis"]
        assert kpis["latest_active_accounts"] == 268
        assert kpis["latest_mrr_usd"] == 4406.32
        assert kpis["latest_arpu_usd"] == 16.44
        assert kpis["high_risk_sharing_accounts"] == 38
        assert kpis["concurrent_violating_accounts"] == 35
        assert kpis["gaming_profiles"] == 372
        assert kpis["total_watch_hours"] > 0
        assert len(bi["monthly_mrr_series"]) == 36
        assert len(bi["plan_mix"]) == 3
        assert len(bi["regional_mrr"]) == 4
        assert len(bi["antisharing_tiers"]) == 3
        assert len(bi["top_high_risk_accounts"]) == 10
        assert all(
            re.fullmatch(r"ACC-\d{4}", row["account_code"])
            for row in bi["top_high_risk_accounts"]
        )
        assert len(bi["concurrent_violations_by_plan"]) == 3
        assert len(bi["category_engagement"]) == 12
        assert len(bi["gaming_attach_by_plan"]) == 3
        assert len(bi["top_games"]) == 10
        assert "zh" in bi["data_provenance_disclosure"] and "en" in bi["data_provenance_disclosure"]

        # 6. GET /api/v1/eval/summary
        eval_resp = client.get("/api/v1/eval/summary")
        assert eval_resp.status_code == 200
        ev_data = eval_resp.json()
        assert ev_data["total_scenarios"] == 30
        assert ev_data["total_passed"] == 30
        assert ev_data["overall_pass_rate"] == 1.0
        assert ev_data["execution_accuracy_ex"] == 1.0
        assert ev_data["sql_safety_interception_rate"] == 1.0
        assert ev_data["db_digest_unchanged"] is True
        assert len(ev_data["category_breakdown"]) == 6
        assert len(ev_data["scenarios"]) == 30

        # 7. GET /api/v1/traces/summary (redacted, zero secret leaks)
        tr_resp = client.get("/api/v1/traces/summary")
        assert tr_resp.status_code == 200
        tr_data = tr_resp.json()
        assert tr_data["status"] == "ok"
        assert tr_data["total_traces"] >= 5
        assert tr_data["security_block_count"] >= 1
        assert len(tr_data["recent_traces"]) >= 5
        serialized_traces = json.dumps(tr_data, ensure_ascii=False)
        assert synthetic_secret not in serialized_traces
        assert "[REDACTED_API_KEY]" in serialized_traces

    digest_after = compute_warehouse_content_digest(db_path)
    assert digest_after == digest_before


def test_fastapi_windows_handle_cleanup_with_temporary_directory() -> None:
    """Confirm all SQLite handles close cleanly on Windows TemporaryDirectory teardown."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "ephemeral.db"
        trace_path = Path(tmp_dir) / "ephemeral_traces.jsonl"
        app = create_app(db_path=db_path, trace_log_path=trace_path)
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/api/v1/bi/overview").status_code == 200
            assert (
                client.post(
                    "/api/v1/sql/execute",
                    json={"sql": "SELECT COUNT(*) AS n FROM accounts;"},
                ).status_code
                == 200
            )
    # Exiting TemporaryDirectory without PermissionError proves zero leaked OS handles.


def test_streamlit_workbench_static_and_figure_invariants(tmp_path: Path) -> None:
    """Verify Streamlit 1.68 API compliance, 0 deprecated calls, and valid Plotly figures."""
    workbench_path = PROJECT_ROOT / "app" / "chatbi_workbench.py"
    source = workbench_path.read_text(encoding="utf-8")

    # Strict Streamlit 1.68 rules
    assert "use_container_width" not in source, "Deprecated use_container_width must not appear"
    assert "st.tabs(" not in source, "st.tabs( must be replaced by full-width st.segmented_control"
    assert "st.segmented_control(" in source
    assert 'width="stretch"' in source
    assert "displayModeBar" in source
    assert len(VIEW_OPTIONS) == 4
    assert len(PRESET_QUESTIONS) == 6
    assert set(SANDBOX_PRESETS.keys()) == {
        "safe_plan_mrr",
        "block_drop_table",
        "block_sqlite_master",
    }

    # Functional figure builders on real read-only BI overview data
    overview = build_bi_overview(db_path=tmp_path / "wb_figures.db")
    cartesian_figs = [
        build_mrr_arpu_trend_figure(overview["monthly_mrr_series"]),
        build_plan_mrr_bar_figure(overview["plan_mix"]),
        build_concurrent_violations_figure(overview["concurrent_violations_by_plan"]),
        build_category_watch_hours_figure(overview["category_engagement"]),
        build_gaming_attach_figure(overview["gaming_attach_by_plan"]),
        build_node_latency_figure(
            {
                "parse_and_route_question": {"p50_ms": 0.4, "p95_ms": 0.8},
                "execute_sql_readonly": {"p50_ms": 5.2, "p95_ms": 8.9},
            }
        ),
    ]
    for fig in cartesian_figs:
        assert isinstance(fig, go.Figure)
        assert fig.layout.xaxis.automargin is True
        assert fig.layout.yaxis.automargin is True
        for trace in fig.data:
            assert trace.cliponaxis is False

    donut_fig = build_antisharing_donut_figure(overview["antisharing_tiers"])
    assert isinstance(donut_fig, go.Figure)
    assert len(donut_fig.data) == 1

    # Verify polish_plotly_figure enforces headroom & automargin on dynamic ChartSpec figures
    raw_bar = go.Figure(data=[go.Bar(x=["A", "B"], y=[10, 20], text=["10", "20"], textposition="outside")])
    polished = polish_plotly_figure(raw_bar)
    assert polished.layout.xaxis.automargin is True
    assert polished.layout.yaxis.automargin is True
    assert polished.layout.yaxis.range[1] > 20


def test_product_docs_docker_and_cleanliness_invariants() -> None:
    """Verify zero internal dev codes, container hardening, reciprocal READMEs, and clean scripts."""
    product_files = [
        PROJECT_ROOT / "api" / "__init__.py",
        PROJECT_ROOT / "api" / "main.py",
        PROJECT_ROOT / "app" / "__init__.py",
        PROJECT_ROOT / "app" / "chatbi_workbench.py",
        PROJECT_ROOT / "README.md",
        PROJECT_ROOT / "README_ZH.md",
        PROJECT_ROOT / "CHANGELOG.md",
        PROJECT_ROOT / "Dockerfile",
        PROJECT_ROOT / "docker-compose.yml",
        PROJECT_ROOT / ".dockerignore",
        PROJECT_ROOT / ".env.example",
        PROJECT_ROOT / "run_chatbi_stack.bat",
        PROJECT_ROOT / "LICENSE",
        PROJECT_ROOT / "reports" / "warehouse_modeling_report_zh.md",
        PROJECT_ROOT / "reports" / "chatbi_e2e_eval_report_zh.md",
        PROJECT_ROOT / "docs" / "MCP_INTEGRATION_GUIDE.md",
        PROJECT_ROOT / "tools" / "export_public_release.py",
    ]

    drive_path_re = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]")
    for path in product_files:
        assert path.is_file(), f"Missing required deliverable: {path.relative_to(PROJECT_ROOT)}"
        text = path.read_text(encoding="utf-8")
        internal_hits = INTERNAL_CODE_RE.findall(text)
        assert not internal_hits, (
            f"Internal dev codes {internal_hits} found in {path.relative_to(PROJECT_ROOT)}"
        )
        assert not drive_path_re.search(text), (
            f"Host drive path found in {path.relative_to(PROJECT_ROOT)}"
        )

    # Dockerfile checks
    dockerfile_text = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "USER appuser" in dockerfile_text
    assert "ALLOW_EXTERNAL_API=false" in dockerfile_text
    assert "python -m src.seed_warehouse" in dockerfile_text

    # docker-compose checks
    compose_text = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "chatbi-api" in compose_text
    assert "chatbi-workbench" in compose_text
    assert "/health" in compose_text
    assert "CHATBI_API_URL" in compose_text
    assert 'ALLOW_EXTERNAL_API: "false"' in compose_text

    # .env.example checks
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "ALLOW_EXTERNAL_API=false" in env_example
    assert "LLM_API_KEY=" in env_example

    # Windows launcher checks
    bat_text = (PROJECT_ROOT / "run_chatbi_stack.bat").read_text(encoding="utf-8")
    assert "%~dp0" in bat_text
    assert "src.seed_warehouse" in bat_text
    assert "api.main:app" in bat_text
    assert "app/chatbi_workbench.py" in bat_text

    # License & Reciprocal README checks + exact 5 locked screenshot paths
    assert "MIT License" in (PROJECT_ROOT / "LICENSE").read_text(encoding="utf-8")
    readme_en = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    readme_zh = (PROJECT_ROOT / "README_ZH.md").read_text(encoding="utf-8")
    assert "[简体中文](README_ZH.md)" in readme_en
    assert "[English](README.md)" in readme_zh
    assert "random_state = 42" in readme_en
    assert "random_state = 42" in readme_zh
    for shot in REQUIRED_SCREENSHOTS:
        assert shot in readme_en, f"Missing screenshot path in README.md: {shot}"
        assert shot in readme_zh, f"Missing screenshot path in README_ZH.md: {shot}"

    # Verify screenshot directory exists and holds either all 5 locked PNGs or .gitkeep
    shots_dir = PROJECT_ROOT / "assets" / "screenshots" / "chatbi_workbench"
    assert shots_dir.is_dir(), "Missing assets/screenshots/chatbi_workbench directory"
    has_all_screenshots = all(
        (PROJECT_ROOT / shot).is_file() and (PROJECT_ROOT / shot).stat().st_size > 0
        for shot in REQUIRED_SCREENSHOTS
    )
    has_gitkeep = (shots_dir / ".gitkeep").is_file()
    assert has_all_screenshots or has_gitkeep, (
        "assets/screenshots/chatbi_workbench must contain all 5 locked PNG screenshots or .gitkeep"
    )


def test_public_release_exporter_whitelist_and_seven_gates(tmp_path: Path) -> None:
    """Verify whitelisted export exclusions and all 7 release gates in an isolated temp folder."""
    export_dir = tmp_path / "public_release_dryrun"
    report = export_public_release(
        output_dir=export_dir,
        source_root=PROJECT_ROOT,
        require_screenshots=False,
    )

    assert report["all_gates_passed"] is True, json.dumps(report, indent=2, ensure_ascii=False)
    assert report["status"] == "PASS"
    assert report["exported_file_count"] >= 25

    # Explicitly confirm forbidden files/folders are NOT exported
    for forbidden in (
        "original_materials",
        "AGENTS.md",
        "DELIVERY_REPORT.md",
        "docs/PHASE_0_BASELINE_AUDIT.md",
        "docs/original_materials_sha256.json",
        "tests/test_phase0_environment.py",
        ".env",
        ".venv",
        "logs",
        "data/netflix_warehouse.db",
    ):
        assert not (export_dir / forbidden).exists(), f"Forbidden path was exported: {forbidden}"

    # Confirm essential production files ARE exported
    for expected in (
        "api/main.py",
        "app/chatbi_workbench.py",
        "mcp_server/server.py",
        "src/chatbi_agent.py",
        "tools/evaluate_chatbi_e2e.py",
        "tools/export_public_release.py",
        "docs/MCP_INTEGRATION_GUIDE.md",
        "reports/warehouse_modeling_report_zh.md",
        "reports/chatbi_e2e_eval_report_zh.md",
        "reports/chatbi_e2e_eval_results.json",
        "Dockerfile",
        "docker-compose.yml",
        "README.md",
        "README_ZH.md",
        "tests/test_phase1_warehouse.py",
        "tests/test_phase4_api_and_workbench.py",
    ):
        assert (export_dir / expected).is_file(), f"Missing exported file: {expected}"

    # Verify strict screenshot mode fails when screenshots are missing, then passes once populated
    strict_missing = scan_public_release(export_dir, require_screenshots=True)
    if not all((PROJECT_ROOT / s).is_file() for s in REQUIRED_SCREENSHOTS):
        assert strict_missing["all_gates_passed"] is False
        assert strict_missing["gates"]["gate_7_zero_broken_markdown_links"]["passed"] is False

    # Populate valid non-empty PNG stubs in the temp export directory only and re-scan strictly
    png_header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    for shot in REQUIRED_SCREENSHOTS:
        shot_file = export_dir / shot
        shot_file.parent.mkdir(parents=True, exist_ok=True)
        shot_file.write_bytes(png_header)

    strict_ready = scan_public_release(export_dir, require_screenshots=True)
    assert strict_ready["all_gates_passed"] is True, json.dumps(
        strict_ready, indent=2, ensure_ascii=False
    )
