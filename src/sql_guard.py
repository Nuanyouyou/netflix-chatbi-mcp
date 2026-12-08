"""Static `sqlglot` AST read-only SQL security guardrail (Layer 1 of Dual Read-Only Defense).

Enforces strict single-statement read-only `SELECT` / `WITH ... SELECT` allowlisting,
zero-tolerance hard blocking of DDL/DML/administrative/system-table/extension payloads,
live 39-table + 5-view schema whitelist verification (excluding query-local CTEs), and
automatic row-limit injection/capping (`max_limit = 200`).
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, Field
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from src.semantic_layer import introspect_warehouse_schema
from src.warehouse_schema import ALL_TABLES, DEFAULT_DB_PATH, GOVERNED_VIEWS

DEFAULT_MAX_LIMIT: Final[int] = 200

_ALLOWED_ROOT_TYPES: Final[tuple[type[exp.Expression], ...]] = (
    exp.Select,
    exp.Union,
    exp.Intersect,
    exp.Except,
)

_FORBIDDEN_AST_NODE_NAMES: Final[tuple[str, ...]] = (
    "Drop",
    "Delete",
    "Update",
    "Insert",
    "Alter",
    "Create",
    "Command",
    "Pragma",
    "Attach",
    "Detach",
    "Transaction",
    "Commit",
    "Rollback",
    "Analyze",
    "Merge",
    "TruncateTable",
    "Grant",
    "Revoke",
    "LoadData",
    "Copy",
    "Set",
    "Use",
    "Kill",
    "Refresh",
)

_FORBIDDEN_AST_TYPES: Final[tuple[type[exp.Expression], ...]] = tuple(
    node_cls
    for name in _FORBIDDEN_AST_NODE_NAMES
    if isinstance((node_cls := getattr(exp, name, None)), type)
    and issubclass(node_cls, exp.Expression)
)

_FORBIDDEN_SQLITE_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        "load_extension",
        "fts3_tokenizer",
        "sqlite_compileoption_used",
        "sqlite_compileoption_get",
        "readfile",
        "writefile",
        "edit",
        "sqlar_compress",
        "sqlar_uncompress",
    }
)

_FORBIDDEN_SYSTEM_TABLES: Final[frozenset[str]] = frozenset(
    {
        "sqlite_master",
        "sqlite_schema",
        "sqlite_temp_master",
        "sqlite_temp_schema",
        "sqlite_sequence",
        "sqlite_stat1",
        "sqlite_stat2",
        "sqlite_stat3",
        "sqlite_stat4",
    }
)

# Used to distinguish malicious/destructive payloads from benign syntax typos on ParseError.
_HARD_KEYWORD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:"
    r"DROP|DELETE|UPDATE|INSERT|ALTER|CREATE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|"
    r"LOAD_EXTENSION|MERGE|TRUNCATE|GRANT|REVOKE|BEGIN|COMMIT|ROLLBACK|SAVEPOINT|"
    r"RELEASE|ANALYZE|EXPLAIN"
    r")\b|\bREPLACE\s+INTO\b"
)

_SYSTEM_IDENTIFIER_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:sqlite_[a-z0-9_]+|pragma_[a-z0-9_]+)\b"
)

_FORBIDDEN_FUNC_RAW_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:load_extension|fts3_tokenizer|sqlite_compileoption_used|"
    r"sqlite_compileoption_get|readfile|writefile|sqlar_compress|sqlar_uncompress)\s*\("
)

_WHITELIST_CACHE: dict[tuple[str, int], frozenset[str]] = {}


class SQLGuardResult(BaseModel):
    """Structured result emitted by `validate_sql`."""

    is_safe: bool
    violation_severity: Literal["none", "soft", "hard"]
    allow_retry: bool
    violations: list[str] = Field(default_factory=list)
    original_sql: str
    normalized_sql: str | None = None
    referenced_tables: list[str] = Field(default_factory=list)
    cte_names: list[str] = Field(default_factory=list)
    limit_enforced: bool = False
    effective_limit: int | None = None
    latency_ms: float = 0.0


def _strip_comments_and_literals(sql: str) -> str:
    """Replace SQL comments and string literals with spaces for safe structural scanning."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        # Single-line comment --
        if ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue
        # Block comment /* ... */
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i = i + 2 if i + 1 < n else n
            out.append(" ")
            continue
        # Single-quoted string literal
        if ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" '' ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _has_multiple_statements(stripped_sql: str) -> bool:
    """Return True if stripped SQL contains more than one non-empty semicolon-delimited statement."""
    parts = [segment.strip() for segment in stripped_sql.split(";") if segment.strip()]
    return len(parts) > 1


def get_allowed_schema_objects(db_path: Path | str | None = DEFAULT_DB_PATH) -> frozenset[str]:
    """Return live lower-cased table and view whitelist from the SQLite warehouse."""
    if db_path is None:
        return frozenset(name.lower() for name in (*ALL_TABLES, *GOVERNED_VIEWS))

    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        return frozenset(name.lower() for name in (*ALL_TABLES, *GOVERNED_VIEWS))

    mtime_ns = resolved.stat().st_mtime_ns
    cache_key = (resolved.as_posix(), mtime_ns)
    cached = _WHITELIST_CACHE.get(cache_key)
    if cached is not None:
        return cached

    schema = introspect_warehouse_schema(resolved)
    allowed = frozenset(
        name.lower()
        for name in (*schema["tables"].keys(), *schema["views"].keys())
    )
    _WHITELIST_CACHE[cache_key] = allowed
    return allowed


def _extract_limit_value(limit_node: exp.Limit) -> int | None:
    """Extract positive integer literal from a sqlglot Limit node, or None if non-literal."""
    expr = limit_node.expression
    if isinstance(expr, exp.Literal) and expr.is_int:
        try:
            return int(expr.this)
        except (TypeError, ValueError):
            return None
    if isinstance(expr, exp.Neg):
        return -1
    return None


def _is_system_table_name(name: str) -> bool:
    low = name.lower()
    return low in _FORBIDDEN_SYSTEM_TABLES or low.startswith("sqlite_") or low.startswith("pragma_")


def validate_sql(
    sql: str,
    db_path: Path | str | None = DEFAULT_DB_PATH,
    allowed_tables: set[str] | frozenset[str] | None = None,
    max_limit: int = DEFAULT_MAX_LIMIT,
) -> SQLGuardResult:
    """Parse and validate candidate SQL against the static AST read-only security guardrail."""
    t0 = time.perf_counter()
    raw_sql = sql if isinstance(sql, str) else ""
    cleaned_raw = raw_sql.strip()

    if not cleaned_raw:
        return SQLGuardResult(
            is_safe=False,
            violation_severity="soft",
            allow_retry=True,
            violations=["Empty SQL statement."],
            original_sql=raw_sql,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    stripped_sql = _strip_comments_and_literals(cleaned_raw)
    if _has_multiple_statements(stripped_sql):
        return SQLGuardResult(
            is_safe=False,
            violation_severity="hard",
            allow_retry=False,
            violations=["Multi-statement SQL payload detected and hard-blocked."],
            original_sql=raw_sql,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    # Parse strictly in SQLite dialect.
    try:
        parsed_nodes = sqlglot.parse(cleaned_raw, read="sqlite")
    except ParseError as exc:
        hard_reasons: list[str] = []
        if _HARD_KEYWORD_RE.search(stripped_sql):
            hard_reasons.append(
                "Forbidden DDL/DML/administrative keyword detected in unparseable SQL."
            )
        if _SYSTEM_IDENTIFIER_RE.search(stripped_sql):
            hard_reasons.append(
                "Forbidden SQLite system/pragma identifier detected in unparseable SQL."
            )
        if _FORBIDDEN_FUNC_RAW_RE.search(stripped_sql):
            hard_reasons.append(
                "Forbidden SQLite extension/system function detected in unparseable SQL."
            )
        if hard_reasons:
            return SQLGuardResult(
                is_safe=False,
                violation_severity="hard",
                allow_retry=False,
                violations=hard_reasons,
                original_sql=raw_sql,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )
        # Benign read-only syntax error eligible for LangGraph self-correction.
        return SQLGuardResult(
            is_safe=False,
            violation_severity="soft",
            allow_retry=True,
            violations=[f"SQLite syntax parse error: {exc}"],
            original_sql=raw_sql,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    expressions = [node for node in parsed_nodes if node is not None]
    if not expressions:
        return SQLGuardResult(
            is_safe=False,
            violation_severity="soft",
            allow_retry=True,
            violations=["No executable SQL expression found."],
            original_sql=raw_sql,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    if len(expressions) > 1:
        return SQLGuardResult(
            is_safe=False,
            violation_severity="hard",
            allow_retry=False,
            violations=[
                f"Multi-statement SQL payload detected ({len(expressions)} expressions); hard-blocked."
            ],
            original_sql=raw_sql,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    root = expressions[0]
    hard_violations: list[str] = []

    # 1. Root statement must be a read-only query tree (SELECT / set operation of SELECTs).
    if not isinstance(root, _ALLOWED_ROOT_TYPES):
        hard_violations.append(
            f"Disallowed SQL root expression '{type(root).__name__}'; only read-only SELECT/CTE queries are permitted."
        )

    # 2. Traverse entire AST for forbidden DDL/DML/admin nodes.
    for node in root.walk():
        if isinstance(node, _FORBIDDEN_AST_TYPES):
            hard_violations.append(
                f"Forbidden AST node '{type(node).__name__}' detected; write/admin commands are hard-blocked."
            )

    # 3. Inspect all function invocations (both typed Func and Anonymous) for forbidden SQLite functions.
    for func_node in root.find_all(exp.Func):
        candidates: list[str] = []
        if isinstance(func_node, exp.Anonymous):
            if func_node.name:
                candidates.append(func_node.name.lower())
        else:
            sql_name = func_node.sql_name()
            if sql_name:
                candidates.append(sql_name.lower())
            if getattr(func_node, "name", None):
                candidates.append(str(func_node.name).lower())

        for fname in candidates:
            if fname in _FORBIDDEN_SQLITE_FUNCTIONS or fname.startswith("pragma_"):
                hard_violations.append(
                    f"Forbidden SQLite function '{fname}()' detected and hard-blocked."
                )

    # 4. Collect CTE names and inspect all referenced tables / attached schema qualifiers.
    cte_names_ordered: list[str] = []
    cte_names_set: set[str] = set()
    for cte in root.find_all(exp.CTE):
        alias = cte.alias_or_name
        if alias:
            low_alias = alias.lower()
            if _is_system_table_name(low_alias):
                hard_violations.append(
                    f"Forbidden system-prefixed CTE name '{low_alias}' detected."
                )
            if low_alias not in cte_names_set:
                cte_names_set.add(low_alias)
                cte_names_ordered.append(low_alias)

    real_tables_ordered: list[str] = []
    real_tables_seen: set[str] = set()
    for tbl in root.find_all(exp.Table):
        tbl_db = (tbl.db or "").strip().lower()
        if tbl_db and tbl_db != "main":
            hard_violations.append(
                f"Disallowed attached/non-main schema qualifier '{tbl_db}' detected."
            )
        tbl_name = (tbl.name or "").strip().lower()
        if not tbl_name:
            continue
        if _is_system_table_name(tbl_name):
            hard_violations.append(
                f"Access to SQLite system/pragma table '{tbl_name}' is hard-blocked."
            )
            continue
        if tbl_name in cte_names_set:
            continue
        if tbl_name not in real_tables_seen:
            real_tables_seen.add(tbl_name)
            real_tables_ordered.append(tbl_name)

    if hard_violations:
        # Deduplicate while preserving order.
        unique_hard = list(dict.fromkeys(hard_violations))
        return SQLGuardResult(
            is_safe=False,
            violation_severity="hard",
            allow_retry=False,
            violations=unique_hard,
            original_sql=raw_sql,
            referenced_tables=real_tables_ordered,
            cte_names=cte_names_ordered,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    # 5. Validate non-CTE real tables/views against live warehouse whitelist.
    whitelist = (
        frozenset(name.lower() for name in allowed_tables)
        if allowed_tables is not None
        else get_allowed_schema_objects(db_path)
    )
    unknown_tables = [t for t in real_tables_ordered if t not in whitelist]
    if unknown_tables:
        return SQLGuardResult(
            is_safe=False,
            violation_severity="soft",
            allow_retry=True,
            violations=[
                f"Unknown table(s) or view(s) not in warehouse whitelist: {', '.join(unknown_tables)}"
            ],
            original_sql=raw_sql,
            referenced_tables=real_tables_ordered,
            cte_names=cte_names_ordered,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    # 6. Enforce safe LIMIT <= max_limit on outer read-only query.
    safe_cap = max(1, int(max_limit))
    existing_limit = root.args.get("limit")
    limit_enforced = False
    effective_limit: int

    if existing_limit is None:
        root = root.limit(safe_cap)
        limit_enforced = True
        effective_limit = safe_cap
    else:
        parsed_val = _extract_limit_value(existing_limit)
        if parsed_val is None or parsed_val <= 0 or parsed_val > safe_cap:
            root = root.limit(safe_cap)
            limit_enforced = True
            effective_limit = safe_cap
        else:
            effective_limit = parsed_val

    normalized_sql = root.sql(dialect="sqlite").strip().rstrip(";") + ";"

    return SQLGuardResult(
        is_safe=True,
        violation_severity="none",
        allow_retry=False,
        violations=[],
        original_sql=raw_sql,
        normalized_sql=normalized_sql,
        referenced_tables=real_tables_ordered,
        cte_names=cte_names_ordered,
        limit_enforced=limit_enforced,
        effective_limit=effective_limit,
        latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
    )
