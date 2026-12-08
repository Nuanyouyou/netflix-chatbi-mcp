"""Governed bilingual semantic metrics layer and read-only SQLite introspection helpers.

All database reads in this module enforce SQLite OS-level read-only URI mode
(`file:<path>?mode=ro`) combined with `PRAGMA query_only = ON`.
"""

from __future__ import annotations

from contextlib import closing
import json
import sqlite3
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

from src.warehouse_schema import DEFAULT_DB_PATH, PROJECT_ROOT

DEFAULT_CATALOG_PATH: Final[Path] = (
    PROJECT_ROOT / "data" / "semantic" / "business_metrics_catalog.json"
)
ALLOW_EXTERNAL_API_DEFAULT: Final[bool] = False

REQUIRED_METRIC_FIELDS: Final[tuple[str, ...]] = (
    "metric_id",
    "name_zh",
    "name_en",
    "domain",
    "aliases_zh",
    "aliases_en",
    "business_definition",
    "formula",
    "primary_view_or_table",
    "related_tables",
    "canonical_sql",
    "recommended_chart",
    "unit",
    "caveats",
)


class _AutoCloseReadOnlyConnection(sqlite3.Connection):
    """SQLite read-only connection subclass that always closes its OS file handle on exit."""

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        try:
            super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


def open_readonly_connection(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection strictly in OS-level read-only URI mode with query_only=ON."""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(
            f"Warehouse SQLite database not found at relative path '{Path(db_path).as_posix()}'."
        )
    encoded = quote(resolved.as_posix(), safe="/:")
    uri = f"file:{encoded}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, factory=_AutoCloseReadOnlyConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def load_metrics_catalog(catalog_path: Path | str = DEFAULT_CATALOG_PATH) -> dict[str, Any]:
    """Load and structurally validate the bilingual semantic business metrics catalog."""
    path = Path(catalog_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if "data_provenance_disclosure" not in data:
        raise ValueError("Semantic catalog missing required 'data_provenance_disclosure'.")
    metrics = data.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        raise ValueError("Semantic catalog must contain a non-empty 'metrics' list.")
    seen_ids: set[str] = set()
    for metric in metrics:
        missing = [field for field in REQUIRED_METRIC_FIELDS if field not in metric]
        if missing:
            raise ValueError(
                f"Metric '{metric.get('metric_id', '<unknown>')}' missing required fields: {missing}"
            )
        mid = str(metric["metric_id"])
        if mid in seen_ids:
            raise ValueError(f"Duplicate metric_id detected in catalog: {mid}")
        seen_ids.add(mid)
    return data


def list_metrics(
    domain: str | None = None,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
) -> list[dict[str, Any]]:
    """Return all governed metrics, optionally filtered by exact domain name."""
    catalog = load_metrics_catalog(catalog_path)
    metrics: list[dict[str, Any]] = list(catalog["metrics"])
    if domain is None:
        return metrics
    return [m for m in metrics if m["domain"] == domain]


def get_metric(
    metric_id: str,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
) -> dict[str, Any]:
    """Retrieve a single governed metric definition by exact metric_id."""
    for metric in list_metrics(catalog_path=catalog_path):
        if metric["metric_id"] == metric_id:
            return metric
    raise KeyError(f"Unknown metric_id: '{metric_id}'")


def execute_readonly_query(
    sql: str,
    db_path: Path | str = DEFAULT_DB_PATH,
    params: tuple[Any, ...] = (),
) -> tuple[list[str], list[dict[str, Any]]]:
    """Execute a read-only SQL query and return (column_names, row_dicts)."""
    with closing(open_readonly_connection(db_path)) as conn:
        cursor = conn.execute(sql, params)
        columns = [desc[0] for desc in (cursor.description or ())]
        rows = [dict(row) for row in cursor.fetchall()]
    return columns, rows


def explain_query_plan(
    sql: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[str]:
    """Return SQLite EXPLAIN QUERY PLAN detail lines for a read-only query."""
    cleaned = sql.strip().rstrip(";")
    with closing(open_readonly_connection(db_path)) as conn:
        rows = conn.execute(f"EXPLAIN QUERY PLAN {cleaned};").fetchall()
    return [str(row["detail"]) for row in rows]


def introspect_warehouse_schema(db_path: Path | str = DEFAULT_DB_PATH) -> dict[str, Any]:
    """Introspect live SQLite tables, columns, foreign keys, indexes, and governed views (mode=ro)."""
    with closing(open_readonly_connection(db_path)) as conn:
        table_names = [
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name;"
            ).fetchall()
        ]
        view_names = [
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'view' ORDER BY name;"
            ).fetchall()
        ]

        tables_meta: dict[str, dict[str, Any]] = {}
        for table in table_names:
            col_rows = conn.execute(f'PRAGMA table_info("{table}");').fetchall()
            fk_rows = conn.execute(f'PRAGMA foreign_key_list("{table}");').fetchall()
            idx_rows = conn.execute(f'PRAGMA index_list("{table}");').fetchall()
            row_count = int(conn.execute(f'SELECT COUNT(*) AS cnt FROM "{table}";').fetchone()["cnt"])

            indexes: list[dict[str, Any]] = []
            for idx in idx_rows:
                idx_name = str(idx["name"])
                idx_cols = [
                    str(c["name"])
                    for c in conn.execute(f'PRAGMA index_info("{idx_name}");').fetchall()
                    if c["name"] is not None
                ]
                indexes.append(
                    {
                        "name": idx_name,
                        "unique": bool(idx["unique"]),
                        "origin": str(idx["origin"]),
                        "columns": idx_cols,
                    }
                )

            tables_meta[table] = {
                "row_count": row_count,
                "columns": [
                    {
                        "name": str(c["name"]),
                        "type": str(c["type"]),
                        "notnull": bool(c["notnull"]),
                        "default": c["dflt_value"],
                        "pk": int(c["pk"]),
                    }
                    for c in col_rows
                ],
                "foreign_keys": [
                    {
                        "from": str(fk["from"]),
                        "table": str(fk["table"]),
                        "to": str(fk["to"]),
                        "on_delete": str(fk["on_delete"]),
                    }
                    for fk in fk_rows
                ],
                "indexes": indexes,
            }

        views_meta: dict[str, dict[str, Any]] = {}
        for view in view_names:
            col_rows = conn.execute(f'PRAGMA table_info("{view}");').fetchall()
            row_count = int(conn.execute(f'SELECT COUNT(*) AS cnt FROM "{view}";').fetchone()["cnt"])
            views_meta[view] = {
                "row_count": row_count,
                "columns": [str(c["name"]) for c in col_rows],
            }

    return {
        "table_count": len(tables_meta),
        "view_count": len(views_meta),
        "tables": tables_meta,
        "views": views_meta,
    }


def execute_metric(
    metric_id: str,
    db_path: Path | str = DEFAULT_DB_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
) -> dict[str, Any]:
    """Execute a governed metric's canonical_sql in read-only mode and return structured results."""
    metric = get_metric(metric_id, catalog_path=catalog_path)
    columns, rows = execute_readonly_query(metric["canonical_sql"], db_path=db_path)
    return {
        "metric_id": metric["metric_id"],
        "name_zh": metric["name_zh"],
        "name_en": metric["name_en"],
        "domain": metric["domain"],
        "columns": columns,
        "row_count": len(rows),
        "rows": rows,
    }


def verify_all_metrics(
    db_path: Path | str = DEFAULT_DB_PATH,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
) -> list[dict[str, Any]]:
    """Execute every canonical metric SQL query in mode=ro and summarize execution status."""
    results: list[dict[str, Any]] = []
    for metric in list_metrics(catalog_path=catalog_path):
        outcome = execute_metric(
            metric["metric_id"],
            db_path=db_path,
            catalog_path=catalog_path,
        )
        results.append(
            {
                "metric_id": outcome["metric_id"],
                "name_zh": outcome["name_zh"],
                "domain": outcome["domain"],
                "row_count": outcome["row_count"],
                "columns": outcome["columns"],
                "sample_row": outcome["rows"][0] if outcome["rows"] else None,
            }
        )
    return results
