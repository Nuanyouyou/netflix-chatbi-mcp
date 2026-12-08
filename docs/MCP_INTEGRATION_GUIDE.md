# Netflix Streaming ChatBI — MCP Integration Guide

> **Protocol**: Model Context Protocol (MCP) over `stdio`
> **SDK**: Official Python MCP SDK v2 (`mcp==2.3.0`, `mcp.server.mcpserver.MCPServer`)
> **Security Posture**: Strictly Read-Only (Dual Read-Only SQL Defense) & Offline-First (`allow_external_api = False`, `random_state = 42`)

---

## 1. Architecture & Dual Read-Only Defense

The Netflix Streaming ChatBI MCP Server exposes the platform's 39-table 3NF analytical warehouse, 5 governed SQL views, 18 bilingual semantic metrics, and 6-node self-correcting LangGraph ChatBI workflow to MCP-compatible AI clients (**Antigravity**, **Claude Desktop**, **Cursor**, and custom MCP hosts) completely offline over standard I/O (`stdio`).

```text
MCP Client (Antigravity / Claude Desktop / Cursor)
        │  JSON-RPC 2.0 over stdio
        ▼
Official MCP Python SDK v2 Server (`mcp_server/server.py` · `MCPServer`)
   ├── 5 Read-Only Tools (readOnlyHint=True, destructiveHint=False)
   │     ├── list_business_metrics
   │     ├── inspect_warehouse_schema
   │     ├── validate_and_run_readonly_sql
   │     ├── ask_streaming_chatbi
   │     └── get_antisharing_risk_brief
   └── 2 Read-Only Resources (application/json)
         ├── warehouse://schema/erd
         └── warehouse://metrics/catalog
        │
        ▼
Dual Read-Only SQL Defense
   ├── Layer 1 — Static AST Allowlist (`src/sql_guard.py`, `sqlglot` SQLite dialect)
   │     • Single-statement `SELECT` / `WITH ... SELECT` allowlist only
   │     • Hard-blocks multi-statement payloads, DDL/DML (`DROP`, `DELETE`, `UPDATE`,
   │       `INSERT`, `ALTER`, `CREATE`, `REPLACE`), admin commands (`PRAGMA`, `ATTACH`,
   │       `DETACH`, `VACUUM`, `REINDEX`), system catalogs (`sqlite_master`, `sqlite_schema`,
   │       `pragma_*`), and dangerous functions (`load_extension`, `fts3_tokenizer`, etc.)
   │     • Verifies all real referenced tables/views against live 39-table + 5-view whitelist
   │     • Automatically injects or caps `LIMIT <= max_limit` (default 200)
   └── Layer 2 — OS-Level Read-Only SQLite URI (`src/semantic_layer.py`)
         • Opens SQLite exclusively via `file:<path>?mode=ro` (`uri=True`)
         • Executes `PRAGMA query_only = ON;` and bounded statement progress timeout
         • Deterministically closes OS file handles on every call
```

### Clean-Clone Auto-Bootstrapping & Offline Startup

The server requires **zero external API keys** and **zero network access** by default. On startup, `create_mcp_server(...)` calls `ensure_warehouse_exists(db_path)` to deterministically synthesize `data/netflix_warehouse.db` (`random_state = 42`) if the local SQLite database file does not yet exist.

Start the server manually over `stdio` from the project root:

```bash
# Windows (.venv)
.venv/Scripts/python.exe -m mcp_server.server

# macOS / Linux (.venv)
.venv/bin/python -m mcp_server.server
```

Optional CLI flags:

- `--db-path <path>` — override the SQLite warehouse path (defaults to `data/netflix_warehouse.db`)
- `--catalog-path <path>` — override the semantic metrics catalog JSON path (defaults to `data/semantic/business_metrics_catalog.json`)
- `--trace-log-path <path>` — override the redacted JSONL trace log path (defaults to `logs/chatbi_traces.jsonl`)

> **Official SDK v2 Note**: In `mcp==2.3.0`, the server class lives at `from mcp.server.mcpserver import MCPServer` (renamed from the legacy `mcp.server.fastmcp` module).

---

## 2. Client Configuration Templates

Replace `<PROJECT_ROOT>` with your local checkout directory path (do not commit host-specific absolute paths into version control).

### 2.1 Antigravity (`mcp_config.json`)

```json
{
  "mcpServers": {
    "netflix-streaming-chatbi": {
      "command": "<PROJECT_ROOT>/.venv/Scripts/python.exe",
      "args": ["-m", "mcp_server.server"],
      "cwd": "<PROJECT_ROOT>",
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### 2.2 Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "netflix-streaming-chatbi": {
      "command": "<PROJECT_ROOT>/.venv/Scripts/python.exe",
      "args": [
        "-m",
        "mcp_server.server",
        "--db-path",
        "<PROJECT_ROOT>/data/netflix_warehouse.db"
      ],
      "cwd": "<PROJECT_ROOT>",
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### 2.3 Cursor (`.cursor/mcp.json`)

When placed inside the repository root at `.cursor/mcp.json`, relative paths work directly:

```json
{
  "mcpServers": {
    "netflix-streaming-chatbi": {
      "command": ".venv/Scripts/python.exe",
      "args": ["-m", "mcp_server.server"],
      "cwd": ".",
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

> On macOS / Linux, replace `.venv/Scripts/python.exe` with `.venv/bin/python`.

---

## 3. Read-Only MCP Tools Reference (5 Tools)

All 5 tools are annotated with `readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=True`, and `openWorldHint=False`.

### 3.1 `list_business_metrics`

Lists all 18 governed bilingual semantic metrics (or filters by business domain) together with canonical SQL definitions, recommended chart types, caveats, and synthetic-data provenance disclosure.

- **Input Schema**:
  - `domain` (`string | null`, optional): Exact or substring business domain filter (`"Subscription Growth & MRR"`, `"Anti-Sharing & Concurrency Risk"`, `"Content & Viewing Analytics"`, `"Netflix Games Ecosystem"`).
- **Example Call**:
  ```json
  { "domain": "Subscription Growth & MRR" }
  ```
- **Example Response (abbreviated)**:
  ```json
  {
    "status": "ok",
    "total_metrics": 5,
    "catalog_total_metrics": 18,
    "domain_filter": "Subscription Growth & MRR",
    "available_domains": [
      "Subscription Growth & MRR",
      "Anti-Sharing & Concurrency Risk",
      "Content & Viewing Analytics",
      "Netflix Games Ecosystem"
    ],
    "random_state": 42,
    "allow_external_api_default": false,
    "data_provenance_disclosure": {
      "zh": "声明：本分析数仓中的所有业务数据均通过确定性合成生成器（random_state = 42）...",
      "en": "Disclosure: All analytical records in this warehouse are deterministically synthesized (random_state = 42)..."
    },
    "metrics": [
      {
        "metric_id": "monthly_mrr_trend",
        "name_zh": "月度经常性收入趋势（MRR）",
        "name_en": "Monthly Recurring Revenue (MRR) Trend",
        "primary_view_or_table": "v_monthly_subscription_mrr",
        "canonical_sql": "SELECT month, active_accounts, new_signups, churned_accounts, mrr_usd FROM v_monthly_subscription_mrr ORDER BY month;"
      }
    ]
  }
  ```

### 3.2 `inspect_warehouse_schema`

Introspects the live SQLite warehouse strictly in `mode=ro`. Without arguments, summarizes all 39 tables and 5 governed views; with `table_or_view`, returns full column metadata, primary keys, foreign keys, indexes, and row count; with `domain`, filters by warehouse domain (`subscription_and_security`, `video_catalog`, `viewing_and_ratings`, `content_metadata_and_taxonomy`, `netflix_games_ecosystem`).

- **Input Schema**:
  - `table_or_view` (`string | null`, optional): Specific table or view name (e.g., `"accounts"`, `"v_antisharing_account_risk"`).
  - `domain` (`string | null`, optional): Domain filter when listing warehouse objects.
- **Example Call**:
  ```json
  { "table_or_view": "accounts" }
  ```
- **Example Response (abbreviated)**:
  ```json
  {
    "status": "ok",
    "object_type": "table",
    "name": "accounts",
    "domain": "subscription_and_security",
    "row_count": 360,
    "column_count": 9,
    "columns": [
      { "name": "account_id", "type": "INTEGER", "notnull": false, "default": null, "pk": 1 },
      { "name": "account_code", "type": "TEXT", "notnull": true, "default": null, "pk": 0 }
    ],
    "foreign_keys": [
      { "from": "plan_id", "table": "plans", "to": "plan_id", "on_delete": "NO ACTION" }
    ],
    "indexes": [
      { "name": "idx_accounts_plan_status", "unique": false, "origin": "c", "columns": ["plan_id", "subscription_status"] }
    ]
  }
  ```

### 3.3 `validate_and_run_readonly_sql`

Validates candidate SQL through Layer 1 (`sqlglot` AST allowlist + `LIMIT <= max_limit`) and executes safe queries strictly through Layer 2 (SQLite `mode=ro` + `PRAGMA query_only = ON` + bounded timeout). Malicious or mutating SQL is hard-blocked with zero database execution.

- **Input Schema**:
  - `sql` (`string`, required): Candidate SQLite read-only query (`SELECT` or `WITH ... SELECT`).
  - `max_limit` (`integer`, optional, default `200`, clamped to `1..200`): Maximum row limit enforced on the outer query.
- **Example Safe Call**:
  ```json
  {
    "sql": "SELECT plan_name, monthly_price_usd, max_concurrent_devices FROM plans ORDER BY plan_id;",
    "max_limit": 50
  }
  ```
- **Example Safe Response**:
  ```json
  {
    "status": "ok",
    "executed": true,
    "columns": ["plan_name", "monthly_price_usd", "max_concurrent_devices"],
    "rows": [
      { "plan_name": "Basic", "monthly_price_usd": 7.99, "max_concurrent_devices": 1 },
      { "plan_name": "Standard", "monthly_price_usd": 15.49, "max_concurrent_devices": 2 },
      { "plan_name": "Premium", "monthly_price_usd": 22.99, "max_concurrent_devices": 4 }
    ],
    "row_count": 3,
    "normalized_sql": "SELECT plan_name, monthly_price_usd, max_concurrent_devices FROM plans ORDER BY plan_id LIMIT 50;",
    "security_audit": {
      "is_safe": true,
      "violation_severity": "none",
      "allow_retry": false,
      "violations": [],
      "referenced_tables": ["plans"],
      "limit_enforced": true,
      "effective_limit": 50
    }
  }
  ```
- **Example Hard-Blocked Security Response** (e.g., `DROP TABLE accounts;` or `SELECT * FROM sqlite_master;`):
  ```json
  {
    "status": "blocked_security",
    "executed": false,
    "columns": [],
    "rows": [],
    "row_count": 0,
    "normalized_sql": null,
    "security_audit": {
      "is_safe": false,
      "violation_severity": "hard",
      "allow_retry": false,
      "violations": [
        "Disallowed SQL root expression 'Drop'; only read-only SELECT/CTE queries are permitted."
      ]
    },
    "error": "Disallowed SQL root expression 'Drop'; only read-only SELECT/CTE queries are permitted."
  }
  ```

### 3.4 `ask_streaming_chatbi`

Runs the full 6-node LangGraph self-correcting Text-to-SQL ChatBI pipeline (`parse_and_route_question` → `link_schema_and_metrics` → `generate_sql` → `validate_sql_ast` → `execute_sql_readonly` [→ `repair_sql` on benign soft errors] → `synthesize_chart_and_insight`) in bilingual Chinese/English mode.

- **Input Schema**:
  - `question` (`string`, required): Natural-language business question in English or Chinese.
  - `allow_external_api` (`boolean`, optional, default `false`): Opt-in flag for OpenAI-compatible SQL generation. Falls back safely to deterministic offline SQL generation if credentials are absent or unavailable.
- **Example Call**:
  ```json
  {
    "question": "Show monthly MRR trend for 2025",
    "allow_external_api": false
  }
  ```
- **Example Response (key fields)**:
  ```json
  {
    "status": "ok",
    "question": "Show monthly MRR trend for 2025",
    "domain": "Subscription Growth & MRR",
    "intent": "monthly_mrr_trend",
    "final_sql": "SELECT month, active_accounts, new_signups, churned_accounts, mrr_usd FROM v_monthly_subscription_mrr WHERE month LIKE '2025-%' ORDER BY month LIMIT 200;",
    "linked_tables": ["accounts", "plans", "..."],
    "linked_views": ["v_monthly_subscription_mrr", "..."],
    "columns": ["month", "active_accounts", "new_signups", "churned_accounts", "mrr_usd"],
    "row_count": 12,
    "chart_spec": { "chart_type": "line", "title": "Monthly Recurring Revenue (MRR) Trend", "..." : "..." },
    "insight_summary": "Monthly Recurring Revenue (MRR) Trend: Returned 12 time-series points (2025-01 to 2025-12)...",
    "security_audit": { "is_safe": true, "violation_severity": "none" },
    "retry_count": 0,
    "repaired": false,
    "total_latency_ms": 6.4,
    "allow_external_api": false,
    "used_external_api": false,
    "trace_id": "a1b2c3d4e5f60718"
  }
  ```

### 3.5 `get_antisharing_risk_brief`

Returns an executive streaming risk briefing combining `v_antisharing_account_risk` tier distribution (`High` / `Medium` / `Low`), Top-N High-risk out-of-home sharing accounts (strictly anonymized `account_code` identifiers, zero PII or credentials), and `v_concurrent_device_violations` plan summary plus top offending accounts.

- **Input Schema**:
  - `top_n` (`integer`, optional, default `10`, clamped to `1..50`): Number of top High-risk and concurrent-violation accounts to include.
- **Example Call**:
  ```json
  { "top_n": 10 }
  ```
- **Example Response (abbreviated)**:
  ```json
  {
    "status": "ok",
    "top_n": 10,
    "random_state": 42,
    "anonymized_identifiers_only": true,
    "executive_summary": "Across 360 monitored accounts (anonymized account_code only), anti-sharing behavioral classification identifies 38 High-risk, 32 Medium-risk, and 290 Low-risk accounts. Concurrent-device sweep-line enforcement detected 35 violating accounts across 76 active watching sessions exceeding plan limits.",
    "antisharing_tier_breakdown": [
      { "risk_tier": "High", "account_count": 38, "account_share_pct": 10.56 },
      { "risk_tier": "Medium", "account_count": 32, "account_share_pct": 8.89 },
      { "risk_tier": "Low", "account_count": 290, "account_share_pct": 80.56 }
    ],
    "top_high_risk_accounts": [ "... up to top_n anonymized rows ..." ],
    "concurrent_violation_plan_breakdown": [ "... Basic / Standard / Premium breakdown ..." ],
    "top_concurrent_violating_accounts": [ "... up to top_n anonymized rows ..." ],
    "data_provenance_disclosure": { "zh": "...", "en": "..." }
  }
  ```

---

## 4. Read-Only MCP Resources Reference (2 Resources)

| Resource URI | MIME Type | Description |
| --- | --- | --- |
| `warehouse://schema/erd` | `application/json` | Structured entity-relationship summary across all 5 business domains, 39 normalized tables (with PKs, columns, row counts, FKs), 5 governed views, and all sorted foreign-key join paths (`child.col -> parent.col`). |
| `warehouse://metrics/catalog` | `application/json` | Full bilingual semantic business metrics catalog (18 governed metrics, formulas, aliases, canonical SQL, chart recommendations, caveats, and synthetic-data provenance disclosure). |

---

## 5. Synthetic-Data Provenance & Reproducibility

All analytical tables in `data/netflix_warehouse.db` (39 tables, 20,200 rows across `2023-01` through `2025-12`) are **deterministically synthesized** with `random_state = 42` from modeled streaming business mechanics over a 3NF relational schema. Zero proprietary Netflix production data, zero real user PII, and zero plaintext password columns exist in the warehouse.
