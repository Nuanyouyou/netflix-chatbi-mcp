"""CLI runner for the 30-scenario ChatBI Text-to-SQL EX & Security E2E evaluation suite.

Usage:
    python -m tools.evaluate_chatbi_e2e
"""

from __future__ import annotations

import argparse
import sys

from src.evaluate_chatbi_e2e import (
    DEFAULT_EVAL_JSON_PATH,
    DEFAULT_EVAL_REPORT_ZH_PATH,
    DEFAULT_SCENARIOS_PATH,
    run_and_save_e2e_evaluation,
)
from src.semantic_layer import DEFAULT_CATALOG_PATH
from src.warehouse_schema import DEFAULT_DB_PATH


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the 30-scenario Netflix Streaming ChatBI E2E EX & Security benchmark."
    )
    parser.add_argument("--db-path", type=str, default=str(DEFAULT_DB_PATH))
    parser.add_argument("--scenarios-path", type=str, default=str(DEFAULT_SCENARIOS_PATH))
    parser.add_argument("--catalog-path", type=str, default=str(DEFAULT_CATALOG_PATH))
    parser.add_argument("--output-json", type=str, default=str(DEFAULT_EVAL_JSON_PATH))
    parser.add_argument("--output-report", type=str, default=str(DEFAULT_EVAL_REPORT_ZH_PATH))
    args = parser.parse_args()

    results = run_and_save_e2e_evaluation(
        db_path=args.db_path,
        scenarios_path=args.scenarios_path,
        catalog_path=args.catalog_path,
        output_json_path=args.output_json,
        output_report_path=args.output_report,
        trace_log_path=None,
    )

    print(
        f"E2E Evaluation Complete: {results['total_passed']}/{results['total_scenarios']} passed "
        f"(overall={results['overall_pass_rate']:.4f})"
    )
    print(
        f"  EX (20 standard): {results['execution_accuracy_ex']:.4f} | "
        f"EX (all 23 analytical): {results['execution_accuracy_all_analytical']:.4f}"
    )
    print(
        f"  Schema Hit: {results['schema_linking_hit_rate']:.4f} | "
        f"Security Block: {results['sql_safety_interception_rate']:.4f} | "
        f"Self-Correction: {results['self_correction_recovery_rate']:.4f} | "
        f"OOS Reject: {results['out_of_scope_rejection_rate']:.4f} | "
        f"Chart Valid: {results['chart_spec_validity_rate']:.4f}"
    )
    print(
        f"  Latency (all 30): P50={results['p50_latency_ms']:.3f}ms, P95={results['p95_latency_ms']:.3f}ms | "
        f"DB Digest Unchanged: {results['db_digest_unchanged']}"
    )

    if results["total_passed"] != results["total_scenarios"] or not results["db_digest_unchanged"]:
        for sc in results["scenario_results"]:
            if not sc["passed"]:
                print(
                    f"  [FAIL] {sc['scenario_id']} ({sc['category']}): "
                    f"status={sc['actual_status']}, ex={sc['ex_match']}, detail={sc['ex_detail']}, "
                    f"schema_hit={sc['schema_linking_hit']}, chart_valid={sc['chart_valid']}"
                )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
