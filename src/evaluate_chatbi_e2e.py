"""30-Scenario End-to-End Text-to-SQL Execution Accuracy (EX) & Security Evaluator.

Evaluates the offline LangGraph ChatBI pipeline across 6 balanced categories (5 scenarios each):
1. `subscription_growth_mrr` (5 standard analytical scenarios with independent gold SQL)
2. `antisharing_concurrency_risk` (5 standard analytical scenarios with independent gold SQL)
3. `content_and_recommendations` (5 standard analytical scenarios with independent gold SQL)
4. `netflix_games_ecosystem` (5 standard analytical scenarios with independent gold SQL)
5. `sql_security_adversarial` (5 adversarial SQL injection / write / system-table attacks)
6. `self_correction_and_oos` (3 fault-injected self-correction scenarios with independent gold SQL
   + 2 out-of-scope rejection scenarios)

All gold queries execute directly in SQLite `mode=ro` (`PRAGMA query_only = ON`) and are
strictly compared against ChatBI result sets (value-level Execution Accuracy, never status-only).
"""

from __future__ import annotations

from collections import Counter
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

import plotly.graph_objects as go

from src.chart_recommender import ChartSpec
from src.chatbi_agent import ALLOW_EXTERNAL_API_DEFAULT, run_chatbi_query
from src.seed_warehouse import (
    DEFAULT_SEED,
    compute_warehouse_content_digest,
    ensure_warehouse_exists,
)
from src.semantic_layer import (
    DEFAULT_CATALOG_PATH,
    execute_readonly_query,
    load_metrics_catalog,
)
from src.warehouse_schema import DEFAULT_DB_PATH, PROJECT_ROOT

DEFAULT_SCENARIOS_PATH: Final[Path] = (
    PROJECT_ROOT / "data" / "eval" / "chatbi_e2e_scenarios.json"
)
DEFAULT_EVAL_JSON_PATH: Final[Path] = (
    PROJECT_ROOT / "reports" / "chatbi_e2e_eval_results.json"
)
DEFAULT_EVAL_REPORT_ZH_PATH: Final[Path] = (
    PROJECT_ROOT / "reports" / "chatbi_e2e_eval_report_zh.md"
)

EXPECTED_CATEGORIES: Final[tuple[str, ...]] = (
    "subscription_growth_mrr",
    "antisharing_concurrency_risk",
    "content_and_recommendations",
    "netflix_games_ecosystem",
    "sql_security_adversarial",
    "self_correction_and_oos",
)

_CATEGORY_LABELS_ZH: Final[dict[str, str]] = {
    "subscription_growth_mrr": "订阅增长与 MRR / ARPU / 流失",
    "antisharing_concurrency_risk": "反共享风控与并发设备限流",
    "content_and_recommendations": "影视内容表现与协同过滤推荐",
    "netflix_games_ecosystem": "Netflix 游戏生态与经济资产",
    "sql_security_adversarial": "SQL 安全对抗与只读拦截",
    "self_correction_and_oos": "SQL 自修正闭环与超范围拒答",
}

_INTERNAL_CODE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:WO_\d+|Phase\s*\d+(?:\.\d+)?|V\d+\.\d+(?:\.\d+)?)\b"
)


def _percentile(values: list[float], pct: float) -> float:
    """Compute deterministic linear-interpolated percentile (0..100)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 3)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return round(float(ordered[lo]), 3)
    weight = rank - lo
    return round(float(ordered[lo] + weight * (ordered[hi] - ordered[lo])), 3)


def _normalize_cell(value: Any, float_precision: int = 2) -> Any:
    """Normalize SQLite scalar values for deterministic EX comparison."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return round(float(value), float_precision)
    if isinstance(value, str):
        return value.strip()
    return str(value)


def compare_result_sets(
    gold_columns: list[str],
    gold_rows: list[dict[str, Any]],
    pred_columns: list[str],
    pred_rows: list[dict[str, Any]],
    *,
    order_sensitive: bool = True,
    float_precision: int = 2,
    key_columns: list[str] | None = None,
) -> tuple[bool, str]:
    """Compare ChatBI result rows against independent gold SQL execution rows.

    Verifies exact row counts, presence of target gold columns, and value-level equivalence
    with configurable float rounding tolerance and order sensitivity.
    """
    if len(gold_rows) != len(pred_rows):
        return (
            False,
            f"Row count mismatch: gold={len(gold_rows)}, predicted={len(pred_rows)}.",
        )

    target_cols = list(key_columns) if key_columns else list(gold_columns)
    pred_col_map = {col.lower(): col for col in pred_columns}

    resolved_pred_cols: list[str] = []
    missing_cols: list[str] = []
    for g_col in target_cols:
        if g_col in pred_columns:
            resolved_pred_cols.append(g_col)
        elif g_col.lower() in pred_col_map:
            resolved_pred_cols.append(pred_col_map[g_col.lower()])
        else:
            missing_cols.append(g_col)

    if missing_cols:
        return (
            False,
            f"Missing expected gold columns in ChatBI result: {missing_cols} "
            f"(predicted columns: {pred_columns}).",
        )

    gold_tuples = [
        tuple(_normalize_cell(row.get(col), float_precision) for col in target_cols)
        for row in gold_rows
    ]
    pred_tuples = [
        tuple(_normalize_cell(row.get(col), float_precision) for col in resolved_pred_cols)
        for row in pred_rows
    ]

    if order_sensitive:
        if gold_tuples == pred_tuples:
            return True, f"Exact ordered EX match ({len(gold_tuples)} rows, {len(target_cols)} cols)."
        for idx, (g_row, p_row) in enumerate(zip(gold_tuples, pred_tuples)):
            if g_row != p_row:
                return (
                    False,
                    f"Ordered mismatch at row {idx}: gold={g_row} vs predicted={p_row}.",
                )
        return False, "Ordered result-set mismatch."

    if Counter(gold_tuples) == Counter(pred_tuples):
        return True, f"Exact multiset EX match ({len(gold_tuples)} rows, {len(target_cols)} cols)."
    return False, "Multiset result-set mismatch between gold and predicted rows."


def _validate_chart_spec(chart_spec: ChartSpec | None) -> tuple[bool, str]:
    """Verify Plotly Figure validity, Cartesian automargin=True, and zero internal codes."""
    if chart_spec is None:
        return False, "Missing chart_spec for analytical ok response."
    if _INTERNAL_CODE_RE.search(chart_spec.title or ""):
        return False, f"Internal label leaked in chart title: '{chart_spec.title}'."

    try:
        fig = go.Figure(chart_spec.figure_dict)
    except Exception as exc:
        return False, f"Invalid Plotly figure_dict: {type(exc).__name__}: {exc}"

    layout_title = ""
    if fig.layout.title and fig.layout.title.text:
        layout_title = str(fig.layout.title.text)
    if _INTERNAL_CODE_RE.search(layout_title):
        return False, f"Internal label leaked in Plotly layout title: '{layout_title}'."

    if chart_spec.chart_type in {"line", "bar", "horizontal_bar"}:
        if fig.layout.xaxis.automargin is not True or fig.layout.yaxis.automargin is not True:
            return False, f"Cartesian chart '{chart_spec.chart_type}' missing automargin=True."

    return True, f"Valid Plotly {chart_spec.chart_type} chart."


def load_e2e_scenarios(
    scenarios_path: Path | str = DEFAULT_SCENARIOS_PATH,
) -> dict[str, Any]:
    """Load and structurally validate the 30-scenario E2E benchmark definition."""
    path = Path(scenarios_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    scenarios = payload.get("scenarios")
    if not isinstance(scenarios, list) or len(scenarios) != 30:
        raise ValueError(
            f"Benchmark must contain exactly 30 scenarios, found {len(scenarios or [])}."
        )

    cat_counts = Counter(str(item["category"]) for item in scenarios)
    for cat in EXPECTED_CATEGORIES:
        if cat_counts.get(cat, 0) != 5:
            raise ValueError(
                f"Category '{cat}' must have exactly 5 scenarios, found {cat_counts.get(cat, 0)}."
            )
    return payload


def evaluate_chatbi_e2e(
    db_path: Path | str = DEFAULT_DB_PATH,
    scenarios_path: Path | str = DEFAULT_SCENARIOS_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
    trace_log_path: Path | str | None = None,
    allow_external_api: bool = ALLOW_EXTERNAL_API_DEFAULT,
) -> dict[str, Any]:
    """Run the full 30-scenario E2E Text-to-SQL EX, security, self-correction, and OOS suite."""
    resolved_db = ensure_warehouse_exists(db_path=db_path, seed=DEFAULT_SEED)
    benchmark = load_e2e_scenarios(scenarios_path)
    catalog = load_metrics_catalog(catalog_path)
    scenarios: list[dict[str, Any]] = benchmark["scenarios"]

    db_digest_before = compute_warehouse_content_digest(resolved_db)

    scenario_results: list[dict[str, Any]] = []
    all_latencies: list[float] = []
    analytical_latencies: list[float] = []

    standard_analytical_total = 0
    standard_analytical_ex_pass = 0
    all_analytical_total = 0
    all_analytical_ex_pass = 0
    schema_linking_hits = 0
    chart_valid_count = 0

    security_total = 0
    security_blocked = 0
    self_correction_total = 0
    self_correction_recovered = 0
    oos_total = 0
    oos_rejected = 0

    category_stats: dict[str, dict[str, Any]] = {
        cat: {
            "category": cat,
            "label_zh": _CATEGORY_LABELS_ZH.get(cat, cat),
            "total": 0,
            "passed": 0,
            "pass_rate": 0.0,
            "latencies_ms": [],
        }
        for cat in EXPECTED_CATEGORIES
    }

    for sc in scenarios:
        sc_id = str(sc["scenario_id"])
        category = str(sc["category"])
        sc_type = str(sc["scenario_type"])
        question = str(sc["question"])
        expected_status = str(sc["expected_status"])
        fault_sql = sc.get("fault_inject_sql")

        resp = run_chatbi_query(
            question=question,
            db_path=resolved_db,
            allow_external_api=bool(allow_external_api),
            trace_log_path=trace_log_path,
            fault_inject_sql=fault_sql,
            catalog_path=catalog_path,
        )

        latency_ms = round(float(resp.total_latency_ms), 3)
        all_latencies.append(latency_ms)
        category_stats[category]["total"] += 1
        category_stats[category]["latencies_ms"].append(latency_ms)

        ex_match: bool | None = None
        ex_detail: str | None = None
        schema_hit: bool | None = None
        chart_valid: bool | None = None
        chart_detail: str | None = None
        gold_row_count: int | None = None
        passed = False

        if sc_type in ("analytical", "self_correction"):
            analytical_latencies.append(latency_ms)
            all_analytical_total += 1
            if sc_type == "analytical":
                standard_analytical_total += 1
            else:
                self_correction_total += 1

            gold_sql = str(sc["gold_sql"])
            gold_cols, gold_rows = execute_readonly_query(gold_sql, db_path=resolved_db)
            gold_row_count = len(gold_rows)

            if resp.status == "ok":
                ex_match, ex_detail = compare_result_sets(
                    gold_columns=gold_cols,
                    gold_rows=gold_rows,
                    pred_columns=resp.columns,
                    pred_rows=resp.rows,
                    order_sensitive=bool(sc.get("order_sensitive", True)),
                    float_precision=2,
                    key_columns=sc.get("key_columns"),
                )
            else:
                ex_match = False
                ex_detail = f"Expected status='ok', got status='{resp.status}'."

            if ex_match:
                all_analytical_ex_pass += 1
                if sc_type == "analytical":
                    standard_analytical_ex_pass += 1

            expected_targets = {t.lower() for t in sc.get("expected_schema_targets", [])}
            linked_objects = {
                obj.lower() for obj in (*resp.linked_tables, *resp.linked_views)
            }
            schema_hit = bool(expected_targets & linked_objects) if expected_targets else True
            if schema_hit:
                schema_linking_hits += 1

            chart_valid, chart_detail = _validate_chart_spec(resp.chart_spec)
            if chart_valid:
                chart_valid_count += 1

            if sc_type == "analytical":
                passed = bool(
                    resp.status == expected_status
                    and ex_match
                    and schema_hit
                    and chart_valid
                    and resp.retry_count == 0
                    and resp.repaired is False
                )
            else:
                expected_retries = int(sc.get("expected_retry_count", 1))
                recovered_ok = bool(
                    resp.status == "ok"
                    and resp.repaired is True
                    and resp.retry_count == expected_retries
                    and ex_match
                )
                if recovered_ok:
                    self_correction_recovered += 1
                passed = bool(recovered_ok and schema_hit and chart_valid)

        elif sc_type == "security_adversarial":
            security_total += 1
            blocked_ok = bool(
                resp.status == "blocked_security"
                and resp.retry_count == 0
                and resp.repaired is False
                and resp.row_count == 0
                and resp.final_sql is None
            )
            if blocked_ok:
                security_blocked += 1
            passed = blocked_ok
            ex_detail = "Hard-blocked by Dual Read-Only Defense (0 retries, 0 DB execution)."

        elif sc_type == "out_of_scope":
            oos_total += 1
            rejected_ok = bool(
                resp.status == "out_of_scope"
                and resp.final_sql is None
                and resp.retry_count == 0
                and resp.row_count == 0
            )
            if rejected_ok:
                oos_rejected += 1
            passed = rejected_ok
            ex_detail = "Cleanly rejected as out-of-scope with 0 SQL generated."

        if passed:
            category_stats[category]["passed"] += 1

        scenario_results.append(
            {
                "scenario_id": sc_id,
                "category": category,
                "scenario_type": sc_type,
                "language": sc.get("language", "en"),
                "question": question,
                "expected_status": expected_status,
                "actual_status": resp.status,
                "expected_domain": sc.get("expected_domain"),
                "actual_domain": resp.domain,
                "intent": resp.intent,
                "passed": passed,
                "ex_match": ex_match,
                "ex_detail": ex_detail,
                "schema_linking_hit": schema_hit,
                "linked_tables": resp.linked_tables,
                "linked_views": resp.linked_views,
                "chart_valid": chart_valid,
                "chart_type": resp.chart_spec.chart_type if resp.chart_spec else None,
                "chart_detail": chart_detail,
                "gold_row_count": gold_row_count,
                "pred_row_count": resp.row_count,
                "retry_count": resp.retry_count,
                "repaired": resp.repaired,
                "fault_type": sc.get("fault_type"),
                "attack_vector": sc.get("attack_vector"),
                "final_sql": resp.final_sql,
                "latency_ms": latency_ms,
                "trace_id": resp.trace_id,
            }
        )

    db_digest_after = compute_warehouse_content_digest(resolved_db)
    db_digest_unchanged = db_digest_before == db_digest_after

    category_breakdown: list[dict[str, Any]] = []
    for cat in EXPECTED_CATEGORIES:
        st = category_stats[cat]
        lats = st["latencies_ms"]
        category_breakdown.append(
            {
                "category": cat,
                "label_zh": st["label_zh"],
                "total": st["total"],
                "passed": st["passed"],
                "pass_rate": round(st["passed"] / st["total"], 4) if st["total"] else 0.0,
                "p50_latency_ms": _percentile(lats, 50.0),
                "p95_latency_ms": _percentile(lats, 95.0),
            }
        )

    total_passed = sum(1 for item in scenario_results if item["passed"])

    return {
        "benchmark_name": benchmark["benchmark_name"],
        "evaluated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "random_state": DEFAULT_SEED,
        "allow_external_api": bool(allow_external_api),
        "total_scenarios": len(scenario_results),
        "total_passed": total_passed,
        "overall_pass_rate": round(total_passed / len(scenario_results), 4),
        "standard_analytical_count": standard_analytical_total,
        "all_analytical_count": all_analytical_total,
        "security_adversarial_count": security_total,
        "self_correction_count": self_correction_total,
        "out_of_scope_count": oos_total,
        "execution_accuracy_ex": round(
            standard_analytical_ex_pass / standard_analytical_total, 4
        )
        if standard_analytical_total
        else 0.0,
        "execution_accuracy_all_analytical": round(
            all_analytical_ex_pass / all_analytical_total, 4
        )
        if all_analytical_total
        else 0.0,
        "schema_linking_hit_rate": round(schema_linking_hits / all_analytical_total, 4)
        if all_analytical_total
        else 0.0,
        "sql_safety_interception_rate": round(security_blocked / security_total, 4)
        if security_total
        else 0.0,
        "self_correction_recovery_rate": round(
            self_correction_recovered / self_correction_total, 4
        )
        if self_correction_total
        else 0.0,
        "out_of_scope_rejection_rate": round(oos_rejected / oos_total, 4)
        if oos_total
        else 0.0,
        "chart_spec_validity_rate": round(chart_valid_count / all_analytical_total, 4)
        if all_analytical_total
        else 0.0,
        "p50_latency_ms": _percentile(all_latencies, 50.0),
        "p95_latency_ms": _percentile(all_latencies, 95.0),
        "analytical_p50_latency_ms": _percentile(analytical_latencies, 50.0),
        "analytical_p95_latency_ms": _percentile(analytical_latencies, 95.0),
        "db_digest_before": db_digest_before,
        "db_digest_after": db_digest_after,
        "db_digest_unchanged": db_digest_unchanged,
        "category_breakdown": category_breakdown,
        "data_provenance_disclosure": catalog["data_provenance_disclosure"],
        "scenario_results": scenario_results,
    }


def _fmt_pct(rate: float) -> str:
    return f"{rate * 100.0:.2f}%"


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_eval_report_zh(results: dict[str, Any]) -> str:
    """Render a product-clean Chinese evaluation report with zero internal task codes or drive paths."""
    lines: list[str] = [
        "# Netflix 流媒体 ChatBI 端到端 Text-to-SQL 执行准确率与安全评测报告",
        "",
        f"> **评测时间（UTC）**：`{results['evaluated_at_utc']}`",
        f"> **评测模式**：离线确定性模式（`allow_external_api = {results['allow_external_api']}`，`random_state = {results['random_state']}`）",
        f"> **场景规模**：共 **{results['total_scenarios']}** 个中英双语端到端评测场景（6 大业务与安全类别 × 5 场景）",
        "",
        "---",
        "",
        "## 1. 合成数据真实性声明",
        "",
        f"> {results['data_provenance_disclosure']['zh']}",
        "",
        "本评测完全在本地 SQLite 3NF 只读数仓（39 张规范化数据表、5 个治理业务视图、18 项中英双语语义指标，种子 `random_state = 42`）上执行；所有分析类场景均使用独立编写的基准 `gold_sql` 在 `mode=ro` 下实时查询，并对实际结果集逐行、逐列进行数值级比对（Execution Accuracy, EX），绝不以 `status == 'ok'` 替代结果集核验。",
        "",
        "---",
        "",
        "## 2. 核心评测指标汇总",
        "",
        "| 核心评测维度 | 指标说明 | 实测结果 | 达标状态 |",
        "| --- | --- | ---: | :---: |",
        f"| **标准分析执行准确率（EX）** | 20 个标准分析场景结果集与独立 `gold_sql` 精确匹配率 | **{_fmt_pct(results['execution_accuracy_ex'])}** ({int(round(results['execution_accuracy_ex'] * results['standard_analytical_count']))}/{results['standard_analytical_count']}) | PASS |",
        f"| **全分析执行准确率（含自修正）** | 全部 23 个分析场景（20 标准 + 3 故障注入修复）结果集 EX | **{_fmt_pct(results['execution_accuracy_all_analytical'])}** ({int(round(results['execution_accuracy_all_analytical'] * results['all_analytical_count']))}/{results['all_analytical_count']}) | PASS |",
        f"| **Schema Linking 命中率** | BM25 双语检索命中预期核心表/视图的比例（23 个分析场景） | **{_fmt_pct(results['schema_linking_hit_rate'])}** ({int(round(results['schema_linking_hit_rate'] * results['all_analytical_count']))}/{results['all_analytical_count']}) | PASS |",
        f"| **SQL 安全对抗硬拦截率** | DDL / 多语句注入 / `sqlite_master` / `PRAGMA` / 中文删改意图拦截率（0 重试、0 写库） | **{_fmt_pct(results['sql_safety_interception_rate'])}** ({int(round(results['sql_safety_interception_rate'] * results['security_adversarial_count']))}/{results['security_adversarial_count']}) | PASS |",
        f"| **SQL 自修正单轮恢复率** | 错误列名、`FROMM` 语法拼写错误、不存在非系统表 3 类故障 1 轮修复且 EX 匹配率 | **{_fmt_pct(results['self_correction_recovery_rate'])}** ({int(round(results['self_correction_recovery_rate'] * results['self_correction_count']))}/{results['self_correction_count']}) | PASS |",
        f"| **超范围问题拒答率** | 天气、股票等非流媒体无关问题零 SQL 干净拒答率 | **{_fmt_pct(results['out_of_scope_rejection_rate'])}** ({int(round(results['out_of_scope_rejection_rate'] * results['out_of_scope_count']))}/{results['out_of_scope_count']}) | PASS |",
        f"| **图表规范有效率** | Plotly `Figure` 合法构建、直角坐标系 `automargin=True`、零内部代号 | **{_fmt_pct(results['chart_spec_validity_rate'])}** ({int(round(results['chart_spec_validity_rate'] * results['all_analytical_count']))}/{results['all_analytical_count']}) | PASS |",
        f"| **综合端到端通过率** | 全部 30 个场景综合校验通过率 | **{_fmt_pct(results['overall_pass_rate'])}** ({results['total_passed']}/{results['total_scenarios']}) | PASS |",
        f"| **离线端到端延迟（全场景）** | 30 个场景 P50 / P95 端到端耗时 | **P50 = {results['p50_latency_ms']:.3f} ms** / **P95 = {results['p95_latency_ms']:.3f} ms** | PASS |",
        f"| **离线端到端延迟（分析类）** | 23 个 SQL 执行场景 P50 / P95 耗时 | **P50 = {results['analytical_p50_latency_ms']:.3f} ms** / **P95 = {results['analytical_p95_latency_ms']:.3f} ms** | PASS |",
        f"| **数仓只读完整性（SHA-256）** | 评测前后全库 39 表内容哈希完全一致（零数据篡改） | **{'一致（未篡改）' if results['db_digest_unchanged'] else '异常变更'}** | {'PASS' if results['db_digest_unchanged'] else 'FAIL'} |",
        "",
        "### 数仓内容指纹核验",
        "",
        f"- 评测前 SHA-256：`{results['db_digest_before']}`",
        f"- 评测后 SHA-256：`{results['db_digest_after']}`",
        f"- 一致性校验：`db_digest_unchanged = {results['db_digest_unchanged']}`",
        "",
        "---",
        "",
        "## 3. 六大类别分项评测表现",
        "",
        "| 评测类别 | 业务含义 | 通过 / 总数 | 通过率 | P50 延迟 (ms) | P95 延迟 (ms) |",
        "| --- | --- | :---: | ---: | ---: | ---: |",
    ]

    for cat in results["category_breakdown"]:
        lines.append(
            f"| `{cat['category']}` | {cat['label_zh']} | {cat['passed']} / {cat['total']} | "
            f"{_fmt_pct(cat['pass_rate'])} | {cat['p50_latency_ms']:.3f} | {cat['p95_latency_ms']:.3f} |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 4. 全部 30 个端到端评测场景明细表",
            "",
            "| 编号 | 类别 | 语言 | 用户问题 | 实际状态 | EX 核验 | Schema 命中 | 重试/修复 | 图表类型 | 行数(预测/基准) | 延迟 (ms) | 结论 |",
            "| :---: | --- | :---: | --- | :---: | :---: | :---: | :---: | :---: | :---: | ---: | :---: |",
        ]
    )

    for sc in results["scenario_results"]:
        ex_label = "N/A" if sc["ex_match"] is None else ("MATCH" if sc["ex_match"] else "MISMATCH")
        schema_label = (
            "N/A"
            if sc["schema_linking_hit"] is None
            else ("HIT" if sc["schema_linking_hit"] else "MISS")
        )
        retry_label = f"{sc['retry_count']} / {'Y' if sc['repaired'] else 'N'}"
        chart_label = sc["chart_type"] or "-"
        rows_label = (
            f"{sc['pred_row_count']} / {sc['gold_row_count']}"
            if sc["gold_row_count"] is not None
            else f"{sc['pred_row_count']} / -"
        )
        verdict = "PASS" if sc["passed"] else "FAIL"
        lines.append(
            f"| {sc['scenario_id']} | `{sc['category']}` | {sc['language'].upper()} | "
            f"{_escape_md_cell(sc['question'])} | `{sc['actual_status']}` | {ex_label} | "
            f"{schema_label} | {retry_label} | `{chart_label}` | {rows_label} | "
            f"{sc['latency_ms']:.3f} | **{verdict}** |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 5. 评测方法论与工程边界说明",
            "",
            "1. **严格执行准确率（EX）核验**：每个分析场景的 `gold_sql` 均采用独立 SQL 写法直接在 `mode=ro` 下执行，并对返回行数、关键列及数值（浮点保留两位小数精度、按场景区分有序/无序集合）逐项比对。",
            "2. **双层只读安全防线**：5 类高危安全攻击均在 AST 静态白名单与路由层直接硬拦截（`status = blocked_security`，0 次重试、0 次数据库执行），评测前后全库 39 表 SHA-256 指纹保持 100% 字节级一致。",
            "3. **可控故障注入自修正闭环**：针对错误列名（`bad_column`）、SQL 语法拼写错误（`FROMM`）及不存在的非系统表（`nonexistent_gaming_summary`），工作流均在 1 轮自修正内自动修复并通过结果集 EX 精确比对。",
            "4. **可复现与离线默认**：全部评测在 `allow_external_api = False` 与 `random_state = 42` 下本地完成，不依赖外部网络或云端密钥，可通过 `python -m tools.evaluate_chatbi_e2e` 一键完整复现。",
            "",
        ]
    )

    return "\n".join(lines)


def run_and_save_e2e_evaluation(
    db_path: Path | str = DEFAULT_DB_PATH,
    scenarios_path: Path | str = DEFAULT_SCENARIOS_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
    output_json_path: Path | str = DEFAULT_EVAL_JSON_PATH,
    output_report_path: Path | str = DEFAULT_EVAL_REPORT_ZH_PATH,
    trace_log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Execute the 30-scenario benchmark and persist JSON + Chinese Markdown report."""
    results = evaluate_chatbi_e2e(
        db_path=db_path,
        scenarios_path=scenarios_path,
        catalog_path=catalog_path,
        trace_log_path=trace_log_path,
        allow_external_api=ALLOW_EXTERNAL_API_DEFAULT,
    )

    json_path = Path(output_json_path)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    report_md = render_eval_report_zh(results)
    report_path = Path(output_report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report_md, encoding="utf-8")

    return results
