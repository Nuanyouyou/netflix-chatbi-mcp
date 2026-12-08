"""Phase 1 3NF SQLite warehouse, deterministic seeding, governed views, semantic layer, and cleanliness tests."""

from __future__ import annotations

from contextlib import closing
import re
import sqlite3
import tempfile
from pathlib import Path

import pytest

from src.seed_warehouse import (
    ALLOW_EXTERNAL_API_DEFAULT,
    DEFAULT_SEED,
    build_warehouse,
    compute_warehouse_content_digest,
    ensure_warehouse_exists,
)
from src.semantic_layer import (
    DEFAULT_CATALOG_PATH,
    execute_metric,
    execute_readonly_query,
    explain_query_plan,
    get_metric,
    introspect_warehouse_schema,
    list_metrics,
    load_metrics_catalog,
    open_readonly_connection,
    verify_all_metrics,
)
from src.warehouse_schema import ALL_TABLES, GOVERNED_VIEWS, PROJECT_ROOT


@pytest.fixture(scope="module")
def built_warehouse(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict]:
    """Build a fresh deterministic warehouse inside pytest tmp_path for Phase 1 tests."""
    tmp_dir = tmp_path_factory.mktemp("warehouse_phase1")
    db_path = tmp_dir / "netflix_test_warehouse.db"
    summary = build_warehouse(db_path=db_path, seed=DEFAULT_SEED)
    return db_path, summary


def test_warehouse_fk_integrity_and_schema_security(built_warehouse: tuple[Path, dict]) -> None:
    """Verify 0 FK violations, 39 tables, 5 views, 0 password/secret cols, and 0 split date cols."""
    db_path, _summary = built_warehouse
    assert ALLOW_EXTERNAL_API_DEFAULT is False

    with closing(open_readonly_connection(db_path)) as conn:
        fk_violations = conn.execute("PRAGMA foreign_key_check;").fetchall()
        assert fk_violations == [], f"Unexpected FK violations: {fk_violations}"

    schema = introspect_warehouse_schema(db_path)
    assert schema["table_count"] == 39
    assert set(schema["tables"].keys()) == set(ALL_TABLES)
    assert schema["view_count"] == 5
    assert set(schema["views"].keys()) == set(GOVERNED_VIEWS)

    forbidden_col_re = re.compile(r"(?:password|passwd|secret)", re.IGNORECASE)
    split_date_col_re = re.compile(r"^(?:year|month|day|[a-z]_(?:year|month|day))$", re.IGNORECASE)

    password_violations: list[str] = []
    split_date_violations: list[str] = []
    for table_name, table_meta in schema["tables"].items():
        for col in table_meta["columns"]:
            cname = col["name"]
            if forbidden_col_re.search(cname):
                password_violations.append(f"{table_name}.{cname}")
            if split_date_col_re.match(cname):
                split_date_violations.append(f"{table_name}.{cname}")

    assert not password_violations, f"Forbidden credential columns found: {password_violations}"
    assert not split_date_violations, f"Legacy split date columns found: {split_date_violations}"

    plan_cols = {c["name"] for c in schema["tables"]["plans"]["columns"]}
    assert "resolution" in plan_cols
    assert "revolution" not in plan_cols
    assert "monthly_price_usd" in plan_cols


def test_warehouse_scale_and_zero_empty_tables(built_warehouse: tuple[Path, dict]) -> None:
    """Verify 100% tables populated (0 empty) and all minimum enterprise scale thresholds met."""
    _db_path, summary = built_warehouse
    counts = summary["table_row_counts"]

    assert summary["empty_tables"] == [], f"Empty tables detected: {summary['empty_tables']}"
    assert all(count > 0 for count in counts.values())

    assert counts["accounts"] >= 300
    assert counts["profiles"] >= 650
    assert counts["login_logs"] >= 4000
    assert counts["movies"] >= 80
    assert counts["series"] >= 40
    assert (counts["watch_movies"] + counts["watch_episodes"]) >= 3500
    assert counts["games"] >= 18

    gaming_activity_total = (
        counts["game_downloads"]
        + counts["player_game_progress"]
        + counts["player_owned_cars"]
        + counts["player_owned_weapons"]
    )
    assert gaming_activity_total >= 1500


def test_warehouse_deterministic_idempotency(tmp_path: Path) -> None:
    """Verify building twice into independent DB files yields 100% identical counts, views, and digest."""
    db_a = tmp_path / "warehouse_a.db"
    db_b = tmp_path / "warehouse_b.db"

    summary_a = build_warehouse(db_path=db_a, seed=DEFAULT_SEED)
    summary_b = build_warehouse(db_path=db_b, seed=DEFAULT_SEED)

    assert summary_a["table_row_counts"] == summary_b["table_row_counts"]
    assert summary_a["view_row_counts"] == summary_b["view_row_counts"]
    assert summary_a["content_digest_sha256"] == summary_b["content_digest_sha256"]
    assert compute_warehouse_content_digest(db_a) == compute_warehouse_content_digest(db_b)

    for view in GOVERNED_VIEWS:
        cols_a, rows_a = execute_readonly_query(f'SELECT * FROM "{view}";', db_path=db_a)
        cols_b, rows_b = execute_readonly_query(f'SELECT * FROM "{view}";', db_path=db_b)
        assert cols_a == cols_b
        assert rows_a == rows_b

    # Verify ensure_warehouse_exists does not corrupt an already existing database.
    ensured_path = ensure_warehouse_exists(db_path=db_a, seed=DEFAULT_SEED)
    assert ensured_path == db_a
    assert compute_warehouse_content_digest(db_a) == summary_a["content_digest_sha256"]


def test_governed_views_and_domain_invariants(built_warehouse: tuple[Path, dict]) -> None:
    """Verify all 5 governed SQL views execute cleanly in mode=ro and satisfy domain invariants."""
    db_path, _summary = built_warehouse

    # 1. v_monthly_subscription_mrr
    _, mrr_rows = execute_readonly_query(
        "SELECT * FROM v_monthly_subscription_mrr ORDER BY month;", db_path=db_path
    )
    assert len(mrr_rows) == 36
    assert mrr_rows[0]["month"] == "2023-01"
    assert mrr_rows[-1]["month"] == "2025-12"
    for row in mrr_rows:
        assert row["active_accounts"] > 0
        assert row["mrr_usd"] > 0.0
        assert row["arpu_usd"] > 0.0
        assert 0.0 <= row["monthly_churn_rate_pct"] <= 100.0

    # 2. v_antisharing_account_risk
    _, risk_rows = execute_readonly_query(
        "SELECT * FROM v_antisharing_account_risk;", db_path=db_path
    )
    assert len(risk_rows) == 360
    tiers = {row["risk_tier"] for row in risk_rows}
    assert tiers == {"High", "Medium", "Low"}

    # Verify accounts whose non-primary logins are strictly legitimate registered extra members are NOT flagged High.
    _, pure_extra_rows = execute_readonly_query(
        """
        SELECT r.account_id, r.out_of_home_logins, r.risk_tier
        FROM v_antisharing_account_risk AS r
        WHERE EXISTS (
            SELECT 1 FROM profiles AS p
            WHERE p.account_id = r.account_id AND p.is_extra_member = 1
        )
        AND NOT EXISTS (
            SELECT 1
            FROM login_logs AS l
            JOIN accounts AS a ON a.account_id = l.account_id
            JOIN profiles AS p ON p.profile_id = l.profile_id
            WHERE l.account_id = r.account_id
              AND NOT (l.login_city = a.primary_city AND l.ip_prefix = a.primary_ip_prefix)
              AND NOT (
                  p.is_extra_member = 1
                  AND l.login_city = p.extra_member_city
                  AND l.ip_prefix = p.extra_member_ip_prefix
              )
        );
        """,
        db_path=db_path,
    )
    assert len(pure_extra_rows) > 0, "Expected legitimate extra-member accounts in synthetic cohort"
    for row in pure_extra_rows:
        assert row["out_of_home_logins"] == 0
        assert row["risk_tier"] == "Low"

    # 3. v_concurrent_device_violations
    _, conc_rows = execute_readonly_query(
        "SELECT * FROM v_concurrent_device_violations;", db_path=db_path
    )
    assert len(conc_rows) >= 20
    assert {r["plan_name"] for r in conc_rows} == {"Basic", "Standard", "Premium"}
    for row in conc_rows:
        assert row["peak_concurrent_devices"] > row["max_concurrent_devices"]
        assert row["violation_session_count"] >= 1
        assert row["latest_violating_profile"]
        # Confirm the latest_violation_ts belongs to an active watching session (is_watching = 1).
        _, matching = execute_readonly_query(
            """
            SELECT l.is_watching
            FROM login_logs AS l
            JOIN profiles AS p ON p.profile_id = l.profile_id
            WHERE l.account_id = ?
              AND l.login_ts = ?
              AND p.profile_name = ?;
            """,
            db_path=db_path,
            params=(row["account_id"], row["latest_violation_ts"], row["latest_violating_profile"]),
        )
        assert matching and any(m["is_watching"] == 1 for m in matching)

    # 4. v_content_performance_summary
    _, content_rows = execute_readonly_query(
        "SELECT * FROM v_content_performance_summary;", db_path=db_path
    )
    types = {row["content_type"] for row in content_rows}
    assert types == {"Movie", "Series"}
    assert sum(1 for r in content_rows if r["content_type"] == "Movie") >= 80
    assert sum(1 for r in content_rows if r["content_type"] == "Series") >= 40
    for row in content_rows:
        assert row["total_views"] > 0
        assert row["total_watch_hours"] > 0.0
        assert 0.0 < row["avg_completion_pct"] <= 100.0
        if row["avg_rating"] is not None:
            assert 1.0 <= row["avg_rating"] <= 5.0

    # 5. v_gaming_player_engagement
    _, gaming_rows = execute_readonly_query(
        "SELECT * FROM v_gaming_player_engagement;", db_path=db_path
    )
    assert len(gaming_rows) >= 100
    for row in gaming_rows:
        assert row["games_downloaded"] >= 1
        assert row["max_car_total_power"] is not None
        assert row["max_car_total_power"] >= 0
        assert row["max_weapon_total_damage"] is not None
        assert row["max_weapon_total_damage"] >= 0
        assert row["total_playtime_hours"] >= 0.0


def test_readonly_connection_blocks_writes(built_warehouse: tuple[Path, dict]) -> None:
    """Verify OS-level mode=ro + PRAGMA query_only = ON rejects all write statements."""
    db_path, _summary = built_warehouse
    with closing(open_readonly_connection(db_path)) as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM plans WHERE plan_id = 1;")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE forbidden_write_test (id INTEGER);")


def test_readonly_connections_release_os_file_handles_for_rebuild_and_cleanup() -> None:
    """Regression test: TemporaryDirectory build -> inspect -> metrics -> in-place rebuild -> cleanup releases all locks."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "ephemeral_warehouse.db"
        summary_first = build_warehouse(db_path=db_path, seed=DEFAULT_SEED)

        schema = introspect_warehouse_schema(db_path)
        assert schema["table_count"] == 39

        metrics = verify_all_metrics(db_path=db_path, catalog_path=DEFAULT_CATALOG_PATH)
        assert len(metrics) >= 15

        # Also verify direct `with open_readonly_connection(...)` releases the OS file handle on exit.
        with open_readonly_connection(db_path) as conn:
            plan_count = conn.execute("SELECT COUNT(*) FROM plans;").fetchone()[0]
            assert plan_count == 3

        # In-place rebuild over the exact same DB file must succeed without WinError 32 / PermissionError.
        summary_rebuilt = build_warehouse(db_path=db_path, seed=DEFAULT_SEED)
        assert summary_rebuilt["content_digest_sha256"] == summary_first["content_digest_sha256"]
    # Exiting TemporaryDirectory() above deletes db_path and must succeed with 0 PermissionError.


def test_semantic_metrics_catalog_and_all_canonical_sql_execute(
    built_warehouse: tuple[Path, dict],
) -> None:
    """Verify >= 15 bilingual metrics, provenance disclosure, and 100% mode=ro SQL execution."""
    db_path, _summary = built_warehouse
    catalog = load_metrics_catalog(DEFAULT_CATALOG_PATH)

    assert catalog["random_state"] == 42
    assert catalog["allow_external_api_default"] is False
    disclosure = catalog["data_provenance_disclosure"]
    assert "42" in disclosure["zh"] and "42" in disclosure["en"]

    all_metrics = list_metrics(catalog_path=DEFAULT_CATALOG_PATH)
    assert len(all_metrics) >= 15
    domains = {m["domain"] for m in all_metrics}
    assert domains == {
        "Subscription Growth & MRR",
        "Anti-Sharing & Concurrency Risk",
        "Content & Viewing Analytics",
        "Netflix Games Ecosystem",
    }

    # Verify lookup and domain filtering helpers.
    mrr_metric = get_metric("monthly_mrr_trend", catalog_path=DEFAULT_CATALOG_PATH)
    assert mrr_metric["primary_view_or_table"] == "v_monthly_subscription_mrr"
    assert len(list_metrics(domain="Netflix Games Ecosystem")) >= 4
    with pytest.raises(KeyError):
        get_metric("non_existent_metric_id")

    # Execute every single canonical_sql in mode=ro and verify valid non-empty results.
    verification = verify_all_metrics(db_path=db_path, catalog_path=DEFAULT_CATALOG_PATH)
    assert len(verification) == len(all_metrics)
    for item in verification:
        assert item["row_count"] > 0, f"Metric '{item['metric_id']}' returned 0 rows"
        assert len(item["columns"]) >= 2

    # Spot-check execute_metric structure.
    sample_exec = execute_metric("antisharing_risk_tier_distribution", db_path=db_path)
    assert sample_exec["row_count"] == 3


def test_explain_query_plan_verifies_index_utilization(
    built_warehouse: tuple[Path, dict],
) -> None:
    """Verify EXPLAIN QUERY PLAN proves index usage across >= 5 core analytical queries."""
    db_path, _summary = built_warehouse
    core_queries = {
        "accounts_plan_status": (
            "SELECT plan_id, COUNT(*) FROM accounts "
            "WHERE plan_id = 3 AND subscription_status = 'active' GROUP BY plan_id;"
        ),
        "login_logs_account_watching_ts": (
            "SELECT log_id, device_id, login_ts FROM login_logs "
            "WHERE account_id = 12 AND is_watching = 1 AND login_ts >= '2025-01-01T00:00:00Z';"
        ),
        "watch_movies_movie_watched": (
            "SELECT movie_id, COUNT(*), AVG(rating) FROM watch_movies "
            "WHERE movie_id = 5 AND watched_at >= '2024-01-01T00:00:00Z' GROUP BY movie_id;"
        ),
        "series_actors_actor": (
            "SELECT sa.series_id, s.title FROM series_actors AS sa "
            "JOIN series AS s ON s.series_id = sa.series_id WHERE sa.actor_id = 10;"
        ),
        "game_downloads_game_at": (
            "SELECT game_id, COUNT(*) FROM game_downloads "
            "WHERE game_id = 1 AND downloaded_at < '2024-11-01T00:00:00Z' GROUP BY game_id;"
        ),
        "player_owned_cars_profile_game": (
            "SELECT poc.car_id, c.base_power + poc.bonus_power AS total_power "
            "FROM player_owned_cars AS poc JOIN game_cars AS c ON c.car_id = poc.car_id "
            "WHERE poc.profile_id = 10 AND poc.game_id = 1;"
        ),
    }

    assert len(core_queries) >= 5
    for name, sql in core_queries.items():
        plan_lines = explain_query_plan(sql, db_path=db_path)
        joined = " | ".join(plan_lines)
        assert ("USING INDEX" in joined) or ("USING COVERING INDEX" in joined), (
            f"Query '{name}' did not utilize an index: {joined}"
        )


def test_phase1_artifacts_and_reports_are_clean() -> None:
    """Extend cleanliness scan to reports/*.md and data/semantic/*.json (0 paths, 0 secrets, 0 skips)."""
    modeling_report = PROJECT_ROOT / "reports" / "warehouse_modeling_report_zh.md"
    assert modeling_report.is_file(), "Missing reports/warehouse_modeling_report_zh.md"
    report_text = modeling_report.read_text(encoding="utf-8")
    assert "random_state = 42" in report_text
    assert "EXPLAIN QUERY PLAN" in report_text

    scan_files: list[Path] = [
        modeling_report,
        DEFAULT_CATALOG_PATH,
    ]
    delivery_report = PROJECT_ROOT / "DELIVERY_REPORT.md"
    if delivery_report.is_file():
        scan_files.insert(0, delivery_report)
    scan_files.extend(sorted((PROJECT_ROOT / "reports").glob("*.md")))
    scan_files.extend(sorted((PROJECT_ROOT / "data" / "semantic").glob("*.json")))
    scan_files.extend(sorted((PROJECT_ROOT / "src").rglob("*.py")))
    scan_files.extend(sorted((PROJECT_ROOT / "tests").rglob("*.py")))

    drive_path_re = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]")
    api_key_re = re.compile(
        r"(?:sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})"
    )
    skip_marker_re = re.compile(r"(?:pytest|unittest)\." + r"skip\b")

    drive_hits: list[str] = []
    secret_hits: list[str] = []
    skip_hits: list[str] = []
    seen: set[Path] = set()
    for path in scan_files:
        if path in seen:
            continue
        seen.add(path)
        rel = path.relative_to(PROJECT_ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        if drive_path_re.search(text):
            drive_hits.append(rel)
        if api_key_re.search(text):
            secret_hits.append(rel)
        if path.suffix == ".py" and skip_marker_re.search(text):
            skip_hits.append(rel)

    assert not drive_hits, f"Host drive absolute paths found in: {drive_hits}"
    assert not secret_hits, f"Secret patterns found in: {secret_hits}"
    assert not skip_hits, f"Test skip markers found in: {skip_hits}"
