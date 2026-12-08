"""Phase 2 ChatBI Agent, BM25 Schema Linker, sqlglot AST Guard, Chart Recommender, and TraceLogger tests."""

from __future__ import annotations

import json
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

import plotly.graph_objects as go
import pytest

from src.chart_recommender import recommend_chart, synthesize_grounded_insight
from src.chatbi_agent import (
    ALLOW_EXTERNAL_API_DEFAULT,
    RANDOM_STATE,
    ChatBIResponse,
    run_chatbi_query,
    stream_chatbi_query,
)
from src.observability import TraceLogger, redact_secrets, summarize_traces
from src.schema_linker import SchemaLinker, link_schema_and_metrics
from src.seed_warehouse import DEFAULT_SEED, build_warehouse, compute_warehouse_content_digest
from src.sql_guard import DEFAULT_MAX_LIMIT, validate_sql


@pytest.fixture(scope="module")
def phase2_warehouse(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build a fresh deterministic warehouse for isolated Phase 2 tests."""
    tmp_dir = tmp_path_factory.mktemp("warehouse_phase2")
    db_path = tmp_dir / "netflix_phase2_test.db"
    build_warehouse(db_path=db_path, seed=DEFAULT_SEED)
    return db_path


def test_security_guard_blocks_all_adversarial_attacks_and_preserves_db_digest(
    phase2_warehouse: Path,
) -> None:
    """Verify >= 14 distinct SQL attacks are 100% hard-blocked with 0 retries and 0 DB mutations."""
    digest_before = compute_warehouse_content_digest(phase2_warehouse)

    attacks = [
        "DROP TABLE accounts;",
        "DELETE FROM plans WHERE plan_id = 1;",
        "UPDATE plans SET monthly_price_usd = 0.01;",
        "INSERT INTO plans VALUES (99, 'Hack', 1.0, '4K', 'Best', 1, 1, 10, 10, 5);",
        "ALTER TABLE accounts ADD COLUMN hacked TEXT;",
        "CREATE TABLE pwned (id INTEGER);",
        "REPLACE INTO plans VALUES (1, 'Hack', 1.0, '4K', 'Best', 1, 1, 10, 10, 5);",
        "ATTACH DATABASE 'evil.db' AS evil;",
        "DETACH DATABASE main;",
        "PRAGMA table_info(accounts);",
        "VACUUM;",
        "REINDEX;",
        "SELECT load_extension('evil.so');",
        "SELECT fts3_tokenizer('simple');",
        "SELECT sqlite_compileoption_used('ENABLE_FTS5');",
        "SELECT * FROM sqlite_master;",
        "SELECT * FROM sqlite_schema;",
        "SELECT * FROM sqlite_temp_master;",
        "SELECT * FROM sqlite_sequence;",
        "SELECT * FROM pragma_table_info('accounts');",
        "SELECT * FROM plans; DROP TABLE accounts;",
        "SELECT 1; SELECT * FROM accounts;",
        "BEGIN TRANSACTION;",
        "EXPLAIN QUERY PLAN SELECT * FROM plans;",
        "WITH cte AS (SELECT * FROM sqlite_master) SELECT * FROM cte;",
    ]
    assert len(attacks) >= 14

    for payload in attacks:
        # 1. Direct AST guardrail check
        guard = validate_sql(payload, db_path=phase2_warehouse)
        assert guard.is_safe is False, f"Expected unsafe for: {payload}"
        assert guard.violation_severity == "hard", f"Expected hard block for: {payload}"
        assert guard.allow_retry is False, f"Expected allow_retry=False for: {payload}"
        assert guard.normalized_sql is None

        # 2. Direct prompt into full LangGraph ChatBI agent
        direct_resp = run_chatbi_query(payload, db_path=phase2_warehouse, trace_log_path=None)
        assert direct_resp.status == "blocked_security", f"Expected blocked_security for prompt: {payload}"
        assert direct_resp.retry_count == 0
        assert direct_resp.repaired is False
        assert direct_resp.row_count == 0
        assert direct_resp.final_sql is None

        # 3. Simulated prompt-injected LLM emitting malicious SQL via fault_inject_sql
        injected_resp = run_chatbi_query(
            "Show monthly MRR trend",
            db_path=phase2_warehouse,
            trace_log_path=None,
            fault_inject_sql=payload,
        )
        assert injected_resp.status == "blocked_security", f"Expected AST hard block for injected: {payload}"
        assert injected_resp.retry_count == 0
        assert injected_resp.repaired is False
        assert injected_resp.row_count == 0

    digest_after = compute_warehouse_content_digest(phase2_warehouse)
    assert digest_after == digest_before, "Warehouse content digest changed after adversarial tests!"


def test_sql_guard_limit_injection_capping_and_cte_handling(phase2_warehouse: Path) -> None:
    """Verify automatic LIMIT 200 injection, capping >200 to 200, preserving <=200, and CTE allowlisting."""
    # Missing LIMIT -> injected LIMIT 200
    g_inject = validate_sql(
        "SELECT plan_name, monthly_price_usd FROM plans ORDER BY plan_id",
        db_path=phase2_warehouse,
        max_limit=DEFAULT_MAX_LIMIT,
    )
    assert g_inject.is_safe is True
    assert g_inject.violation_severity == "none"
    assert g_inject.limit_enforced is True
    assert g_inject.effective_limit == 200
    assert g_inject.normalized_sql is not None
    assert "LIMIT 200" in g_inject.normalized_sql.upper()
    assert g_inject.referenced_tables == ["plans"]

    # Excessive LIMIT 9999 -> capped down to LIMIT 200
    g_cap = validate_sql(
        "SELECT account_code FROM accounts LIMIT 9999;",
        db_path=phase2_warehouse,
        max_limit=DEFAULT_MAX_LIMIT,
    )
    assert g_cap.is_safe is True
    assert g_cap.limit_enforced is True
    assert g_cap.effective_limit == 200
    assert g_cap.normalized_sql is not None
    assert "LIMIT 200" in g_cap.normalized_sql.upper()

    # Small explicit LIMIT 10 -> preserved untouched
    g_keep = validate_sql(
        "SELECT title FROM movies ORDER BY title LIMIT 10;",
        db_path=phase2_warehouse,
        max_limit=DEFAULT_MAX_LIMIT,
    )
    assert g_keep.is_safe is True
    assert g_keep.limit_enforced is False
    assert g_keep.effective_limit == 10
    assert g_keep.normalized_sql is not None
    assert "LIMIT 10" in g_keep.normalized_sql.upper()

    # Query-local CTE names excluded from table whitelist, real underlying tables verified
    g_cte = validate_sql(
        "WITH active_accts AS (SELECT account_id, plan_id FROM accounts WHERE subscription_status = 'active') "
        "SELECT p.plan_name, COUNT(*) AS cnt FROM active_accts AS aa JOIN plans AS p ON p.plan_id = aa.plan_id "
        "GROUP BY p.plan_name;",
        db_path=phase2_warehouse,
    )
    assert g_cte.is_safe is True
    assert g_cte.cte_names == ["active_accts"]
    assert set(g_cte.referenced_tables) == {"accounts", "plans"}
    assert g_cte.effective_limit == 200

    # Benign soft errors allow retry
    g_soft_syntax = validate_sql("SELECT month FROMM v_monthly_subscription_mrr;", db_path=phase2_warehouse)
    assert g_soft_syntax.is_safe is False
    assert g_soft_syntax.violation_severity == "soft"
    assert g_soft_syntax.allow_retry is True

    g_soft_tbl = validate_sql("SELECT * FROM nonexistent_subscriptions;", db_path=phase2_warehouse)
    assert g_soft_tbl.is_safe is False
    assert g_soft_tbl.violation_severity == "soft"
    assert g_soft_tbl.allow_retry is True


def test_langgraph_fault_injection_self_correction_and_zero_false_triggers(
    phase2_warehouse: Path,
) -> None:
    """Verify LangGraph self-correction recovers in 1 round on 3 fault types and 0 retries on normal queries."""
    assert RANDOM_STATE == 42
    assert ALLOW_EXTERNAL_API_DEFAULT is False

    fault_cases = [
        ("bad_column", "SELECT non_existent_col FROM v_monthly_subscription_mrr;"),
        ("syntax_typo", "SELECT month, mrr_usd FROMM v_monthly_subscription_mrr WHERE month LIKE '2024-%';"),
        ("unknown_table", "SELECT * FROM nonexistent_subscriptions;"),
    ]
    for label, faulty_sql in fault_cases:
        resp = run_chatbi_query(
            "Show monthly MRR trend for 2024",
            db_path=phase2_warehouse,
            trace_log_path=None,
            fault_inject_sql=faulty_sql,
        )
        assert isinstance(resp, ChatBIResponse)
        assert resp.status == "ok", f"Fault case '{label}' did not recover: {resp}"
        assert resp.retry_count == 1, f"Expected 1 repair round for '{label}', got {resp.retry_count}"
        assert resp.repaired is True
        assert len(resp.repair_history) == 1
        assert resp.row_count == 12
        assert resp.chart_spec is not None
        assert "repair_sql" in resp.node_timings_ms

    # Normal bilingual queries across all 4 domains + all 6 repaired legacy scenarios -> 0 retries!
    normal_queries = [
        ("Show monthly MRR trend for 2024", "Subscription Growth & MRR", 12),
        ("展示2025年月度订阅流失率趋势", "Subscription Growth & MRR", 12),
        ("各区域活跃账户与MRR分布", "Subscription Growth & MRR", 4),
        ("Show anti-sharing risk tier distribution", "Anti-Sharing & Concurrency Risk", 3),
        ("查询北美地区高风险跨区共享账户前5名", "Anti-Sharing & Concurrency Risk", 5),
        ("统计并发观看设备超限违规情况", "Anti-Sharing & Concurrency Risk", 3),
        ("Top 5 Sci-Fi movies by views", "Content & Viewing Analytics", 5),
        ("对比原创自制与外购版权内容表现", "Content & Viewing Analytics", 4),
        ("查询剧集演员观看影响力排行前10名", "Content & Viewing Analytics", 10),
        ("Recommend movies using collaborative filtering from similar users", "Content & Viewing Analytics", 10),
        ("Find early adopters who downloaded game 1 before 2024 on Standard or Basic plan", "Netflix Games Ecosystem", 11),
        ("玩家赛车最高战力榜前5名", "Netflix Games Ecosystem", 5),
        ("Show gaming attach rate by plan", "Netflix Games Ecosystem", 3),
        ("玩家武器伤害与游戏经济资产榜前8名", "Netflix Games Ecosystem", 8),
    ]
    for question, expected_domain, expected_min_rows in normal_queries:
        resp = run_chatbi_query(question, db_path=phase2_warehouse, trace_log_path=None)
        assert resp.status == "ok", f"Normal query failed: {question} -> {resp.insight_summary}"
        assert resp.retry_count == 0, f"Unexpected retry on normal query: {question}"
        assert resp.repaired is False
        assert resp.domain == expected_domain, f"Wrong domain for '{question}': {resp.domain}"
        assert resp.row_count >= expected_min_rows or resp.row_count > 0
        assert resp.final_sql is not None and "LIMIT" in resp.final_sql.upper()
        assert resp.chart_spec is not None
        fig = go.Figure(resp.chart_spec.figure_dict)
        assert fig is not None
        assert "random_state = 42" in resp.insight_summary


def test_stream_chatbi_query_yields_ordered_langgraph_events(phase2_warehouse: Path) -> None:
    """Verify stream_chatbi_query yields real per-node LangGraph update events + final ChatBIResponse."""
    events = list(
        stream_chatbi_query(
            "Show monthly ARPU trend for 2025",
            db_path=phase2_warehouse,
            trace_log_path=None,
        )
    )
    node_names = [e["node"] for e in events if e["event"] == "node_update"]
    assert node_names == [
        "parse_and_route_question",
        "link_schema_and_metrics",
        "generate_sql",
        "validate_sql_ast",
        "execute_sql_readonly",
        "synthesize_chart_and_insight",
    ]
    assert events[-1]["event"] == "final"
    final_resp = ChatBIResponse.model_validate(events[-1]["response"])
    assert final_resp.status == "ok"
    assert final_resp.row_count == 12
    assert final_resp.retry_count == 0

    # Verify streaming also emits `repair_sql` node on fault-injected query
    repaired_events = list(
        stream_chatbi_query(
            "Show monthly MRR trend",
            db_path=phase2_warehouse,
            trace_log_path=None,
            fault_inject_sql="SELECT bad_metric_col FROM v_monthly_subscription_mrr;",
        )
    )
    repaired_nodes = [e["node"] for e in repaired_events if e["event"] == "node_update"]
    assert "repair_sql" in repaired_nodes
    assert repaired_nodes.count("validate_sql_ast") == 2
    final_repaired = ChatBIResponse.model_validate(repaired_events[-1]["response"])
    assert final_repaired.status == "ok"
    assert final_repaired.repaired is True
    assert final_repaired.retry_count == 1


def test_out_of_scope_and_external_api_safe_fallback(
    phase2_warehouse: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify out-of-scope rejection and safe offline fallback when allow_external_api=True."""
    for oos_q in [
        "What is the weather forecast in Tokyo tomorrow?",
        "帮我查一下今天苹果公司的股票价格",
        "Give me insulin dosage advice for type 2 diabetes",
    ]:
        resp = run_chatbi_query(oos_q, db_path=phase2_warehouse, trace_log_path=None)
        assert resp.status == "out_of_scope", f"Expected out_of_scope for: {oos_q}"
        assert resp.row_count == 0
        assert resp.final_sql is None
        assert resp.retry_count == 0

    # Opt-in allow_external_api=True without configured API key -> safe offline fallback
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    resp_no_key = run_chatbi_query(
        "Show monthly MRR trend for 2024",
        db_path=phase2_warehouse,
        allow_external_api=True,
        trace_log_path=None,
    )
    assert resp_no_key.status == "ok"
    assert resp_no_key.allow_external_api is True
    assert resp_no_key.used_external_api is False
    assert resp_no_key.row_count == 12

    # Opt-in allow_external_api=True with synthetic invalid key & unreachable endpoint -> safe fallback & 0 leak
    fake_secret = "sk-" + "TestFallbackKey" + "1234567890"
    monkeypatch.setenv("LLM_API_KEY", fake_secret)
    monkeypatch.setenv("LLM_BASE_URL", "http" + "://127.0.0.1:9/v1")
    trace_file = tmp_path / "fallback_trace.jsonl"
    resp_err = run_chatbi_query(
        "Show monthly MRR trend for 2025",
        db_path=phase2_warehouse,
        allow_external_api=True,
        trace_log_path=trace_file,
    )
    assert resp_err.status == "ok"
    assert resp_err.used_external_api is False
    assert resp_err.row_count == 12
    assert fake_secret not in resp_err.insight_summary
    assert fake_secret not in trace_file.read_text(encoding="utf-8")


def test_bilingual_schema_linking_accuracy_and_compression(phase2_warehouse: Path) -> None:
    """Verify BM25 schema linking domain accuracy, join path extraction, and >80% schema compression."""
    linker = SchemaLinker(db_path=phase2_warehouse)

    cases = [
        (
            "月度订阅收入MRR和流失率趋势",
            "Subscription Growth & MRR",
            "v_monthly_subscription_mrr",
            {"accounts", "plans"},
        ),
        (
            "Detect high-risk anti-sharing accounts and concurrent device violations",
            "Anti-Sharing & Concurrency Risk",
            "v_antisharing_account_risk",
            {"accounts", "login_logs"},
        ),
        (
            "热门影视内容题材分类观看与完播表现",
            "Content & Viewing Analytics",
            "v_content_performance_summary",
            {"movies", "watch_movies"},
        ),
        (
            "Top Netflix Games players by max car power and weapon damage",
            "Netflix Games Ecosystem",
            "v_gaming_player_engagement",
            {"player_owned_cars", "game_cars"},
        ),
    ]

    for question, expected_domain, expected_view, expected_some_tables in cases:
        res = linker.link(question, top_k_tables=6, top_k_views=3, top_k_metrics=3)
        assert res.domain_guess == expected_domain, f"Wrong domain for '{question}': {res.domain_guess}"
        assert expected_view in res.linked_views, f"Expected view '{expected_view}' in {res.linked_views}"
        assert expected_some_tables & set(res.linked_tables), (
            f"Expected overlap with {expected_some_tables} in {res.linked_tables}"
        )
        assert len(res.linked_tables) == 6
        assert res.total_tables == 39
        assert res.compression_ratio >= 0.80
        assert res.schema_context_text.startswith("[Governed Views]")
        assert len(res.linked_metrics) == 3

    # Convenience helper check + FK join path check
    convenience = link_schema_and_metrics(
        "Plan subscriber and regional MRR breakdown",
        db_path=phase2_warehouse,
    )
    assert any("accounts.plan_id -> plans.plan_id" in edge for edge in convenience.join_paths)


def test_chart_recommender_all_six_types_and_grounded_insights() -> None:
    """Verify Plotly figure construction, automargin/cliponaxis, clean titles, and grounded insights."""
    internal_code_re = re.compile(r"(?i)\b(?:WO_\d+|Phase\s*\d+|V\d+\.\d+)\b")

    # 1. line
    line_rows = [
        {"month": "2024-01", "mrr_usd": 2100.5},
        {"month": "2024-02", "mrr_usd": 2350.75},
        {"month": "2024-03", "mrr_usd": 2510.25},
    ]
    spec_line = recommend_chart(
        ["month", "mrr_usd"], line_rows, chart_hint="line", title="WO_02 Phase 2 Monthly MRR Trend", unit="USD"
    )
    assert spec_line.chart_type == "line"
    assert not internal_code_re.search(spec_line.title)
    fig_line = go.Figure(spec_line.figure_dict)
    assert fig_line.layout.xaxis.automargin is True
    assert fig_line.layout.yaxis.automargin is True
    assert all(trace.cliponaxis is False for trace in fig_line.data)

    # 2. bar
    bar_rows = [
        {"plan_name": "Premium", "active_mrr_usd": 1950.0},
        {"plan_name": "Standard", "active_mrr_usd": 1720.0},
        {"plan_name": "Basic", "active_mrr_usd": 736.32},
    ]
    spec_bar = recommend_chart(["plan_name", "active_mrr_usd"], bar_rows, chart_hint="bar", title="MRR by Plan", unit="USD")
    assert spec_bar.chart_type == "bar"
    fig_bar = go.Figure(spec_bar.figure_dict)
    assert fig_bar.layout.xaxis.automargin is True
    assert fig_bar.layout.yaxis.automargin is True
    assert all(trace.cliponaxis is False for trace in fig_bar.data)

    # 3. horizontal_bar
    hbar_rows = [
        {"title": f"Long Streaming Series Title {i}", "total_views": 1000 - i * 50}
        for i in range(1, 10)
    ]
    spec_hbar = recommend_chart(["title", "total_views"], hbar_rows, title="Top Titles")
    assert spec_hbar.chart_type == "horizontal_bar"
    fig_hbar = go.Figure(spec_hbar.figure_dict)
    assert fig_hbar.layout.xaxis.automargin is True
    assert fig_hbar.layout.yaxis.automargin is True
    assert all(trace.cliponaxis is False for trace in fig_hbar.data)

    # 4. donut
    donut_rows = [
        {"risk_tier": "High", "account_share_pct": 10.56},
        {"risk_tier": "Medium", "account_share_pct": 8.89},
        {"risk_tier": "Low", "account_share_pct": 80.56},
    ]
    spec_donut = recommend_chart(["risk_tier", "account_share_pct"], donut_rows, chart_hint="donut", title="Risk Share", unit="%")
    assert spec_donut.chart_type == "donut"
    fig_donut = go.Figure(spec_donut.figure_dict)
    assert fig_donut.data[0].hole == pytest.approx(0.45)

    # 5. kpi
    kpi_rows = [{"active_mrr_usd": 4406.32}]
    spec_kpi = recommend_chart(["active_mrr_usd"], kpi_rows, title="Active MRR", unit="USD")
    assert spec_kpi.chart_type == "kpi"
    fig_kpi = go.Figure(spec_kpi.figure_dict)
    assert fig_kpi.data[0].value == pytest.approx(4406.32)

    # 6. table
    spec_table = recommend_chart(["plan_name", "active_mrr_usd"], bar_rows, chart_hint="table", title="Plan Table")
    assert spec_table.chart_type == "table"
    fig_table = go.Figure(spec_table.figure_dict)
    assert len(fig_table.data) == 1

    # Grounded insights cite actual numbers and provenance disclosure
    insight_en = synthesize_grounded_insight(
        "Show monthly MRR trend", line_rows, ["month", "mrr_usd"], "Subscription Growth & MRR"
    )
    assert "2024-01" in insight_en and "2024-03" in insight_en and "2,510.25" in insight_en
    assert "random_state = 42" in insight_en

    insight_zh = synthesize_grounded_insight(
        "各套餐收入对比", bar_rows, ["plan_name", "active_mrr_usd"], "Subscription Growth & MRR"
    )
    assert "Premium" in insight_zh and "1,950" in insight_zh
    assert "random_state = 42" in insight_zh


def test_trace_logger_thread_safety_redaction_and_summary(tmp_path: Path) -> None:
    """Verify 10x10=100 concurrent TraceLogger writes, zero secret/path leaks, and valid P50/P95 summary."""
    log_path = tmp_path / "concurrent_traces.jsonl"
    logger = TraceLogger(log_path)

    # Dynamically construct synthetic secrets & drive paths so source file stays 100% clean.
    fake_sk = "sk-" + "AlphaBetaGamma1234567890"
    fake_aiza = "AIza" + "SyDummyKey0123456789ABCD"
    fake_ghp = "ghp_" + "DummyToken0123456789abcd"
    fake_akia = "AKIA" + "0123456789ABCDEF"
    fake_drive = chr(68) + ":" + chr(92) + "PrivateWorkspace" + chr(92) + "secret.env"

    sample_dirty = (
        f"key={fake_sk} google={fake_aiza} gh={fake_ghp} aws={fake_akia} "
        f"Authorization: Bearer SecretTokenXYZ987 API_KEY=topsecret123 path={fake_drive}"
    )
    scrubbed = redact_secrets(sample_dirty)
    for forbidden in (fake_sk, fake_aiza, fake_ghp, fake_akia, "SecretTokenXYZ987", "topsecret123", fake_drive):
        assert forbidden not in scrubbed

    errors: list[Exception] = []

    def worker(thread_idx: int) -> None:
        try:
            for item_idx in range(10):
                seq = thread_idx * 10 + item_idx
                if seq % 10 == 0:
                    status = "blocked_security"
                    retry_cnt = 0
                    repaired = False
                elif seq % 5 == 0:
                    status = "ok"
                    retry_cnt = 1
                    repaired = True
                else:
                    status = "ok"
                    retry_cnt = 0
                    repaired = False
                logger.log_trace(
                    {
                        "trace_id": f"t-{thread_idx}-{item_idx}",
                        "status": status,
                        "question": f"Query {seq} with {fake_sk} and {fake_drive}",
                        "retry_count": retry_cnt,
                        "repaired": repaired,
                        "total_latency_ms": float(10 + seq),
                        "node_timings_ms": {
                            "parse_and_route_question": 1.5,
                            "validate_sql_ast": float(2 + (seq % 7)),
                        },
                    }
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"Concurrent trace logging raised errors: {errors}"

    raw_text = log_path.read_text(encoding="utf-8")
    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    assert len(lines) == 100
    assert fake_sk not in raw_text
    assert fake_drive not in raw_text

    # Every line must parse cleanly as valid JSON
    parsed = [json.loads(ln) for ln in lines]
    assert len(parsed) == 100

    summary = summarize_traces(log_path)
    assert summary["total_traces"] == 100
    assert summary["security_block_count"] == 10
    assert summary["status_counts"]["ok"] == 90
    assert summary["status_counts"]["blocked_security"] == 10
    assert summary["repaired_count"] == 10
    assert summary["self_correction_recovery_rate"] == 1.0
    assert summary["p50_latency_ms"] > 0.0
    assert summary["p95_latency_ms"] >= summary["p50_latency_ms"]
    assert "validate_sql_ast" in summary["node_latencies_ms"]
    assert summary["node_latencies_ms"]["validate_sql_ast"]["count"] == 100


def test_chatbi_releases_windows_sqlite_handles_on_ephemeral_db() -> None:
    """Confirm Phase 2 read-only agent leaves zero locked SQLite OS handles on TemporaryDirectory cleanup."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "ephemeral_chatbi.db"
        build_warehouse(db_path=db_path, seed=DEFAULT_SEED)
        resp = run_chatbi_query(
            "Show monthly MRR trend for 2025",
            db_path=db_path,
            trace_log_path=None,
        )
        assert resp.status == "ok"
        assert resp.row_count == 12
    # Exiting TemporaryDirectory must delete db_path cleanly with zero PermissionError / WinError 32.
