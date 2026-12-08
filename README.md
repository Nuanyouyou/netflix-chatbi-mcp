# Netflix Streaming ChatBI & MCP Analytics Platform

[English](README.md) | [简体中文](README_ZH.md)

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](#local-setup--quickstart)
[![FastAPI](https://img.shields.io/badge/FastAPI-1.0.0-009688?logo=fastapi&logoColor=white)](#fastapi-analytics-microservice-7-endpoints)
[![Streamlit](https://img.shields.io/badge/Streamlit-1.68-E50914?logo=streamlit&logoColor=white)](#interactive-workbench-screenshots)
[![MCP SDK v2](https://img.shields.io/badge/MCP%20SDK-v2%20(2.3.0)-111827)](#mcp-server-integration)
[![License: MIT](https://img.shields.io/badge/License-MIT-10B981)](LICENSE)

An end-to-end, offline-first **Text-to-SQL ChatBI, Dual Read-Only SQL Security, and Official Model Context Protocol (MCP) Analytics Platform** built over a normalized **39-table 3NF SQLite analytical warehouse** covering streaming subscription growth & churn, anti-sharing & concurrent-device risk enforcement, video catalog & collaborative recommendations, and the Netflix Games virtual economy.

> **Synthetic-Data Honesty Statement**: All analytical records in `data/netflix_warehouse.db` (39 tables, 20,200 rows spanning `2023-01` through `2025-12`) are **deterministically synthesized** with `random_state = 42` from modeled streaming business mechanics over a 3NF upgraded relational schema. This dataset uses strictly anonymized identifiers (`ACC-0001`–`ACC-0360`) and RFC 1918 private IP prefixes (`10.x.y`), contains zero plaintext password columns, and is **NOT proprietary Netflix production data or real user PII**. External LLM APIs are disabled by default (`allow_external_api = False`).

---

## System Architecture

```mermaid
flowchart LR
    U["Business Analyst / AI Client"] --> WB["Streamlit 1.68 Workbench (4 Views · :8501)"]
    U --> MCPC["MCP Host (Antigravity / Claude Desktop / Cursor)"]

    WB -->|"HTTP & Real SSE (/api/v1/chatbi/stream)"| API["FastAPI Microservice (7 Endpoints · :8000)"]
    MCPC -->|"JSON-RPC 2.0 over stdio"| MCPS["Official MCP Python SDK v2 Server (5 Tools · 2 Resources)"]

    API --> LG["LangGraph 6-Node Self-Correcting ChatBI Engine"]
    MCPS --> LG
    API --> GUARD["Dual Read-Only SQL Defense"]
    MCPS --> GUARD

    subgraph Core["Offline-First Analytical Core (allow_external_api = False)"]
        LG --> BM25["Pure-Python Okapi BM25 Bilingual Schema Linker"]
        LG --> GUARD
        GUARD --> AST["Layer 1: sqlglot SQLite AST Allowlist + LIMIT <= 200"]
        AST --> RO["Layer 2: SQLite URI mode=ro + PRAGMA query_only=ON"]
        RO --> DB[("3NF SQLite Warehouse: 39 Tables · 38 Indexes · 5 Views · 20,200 Rows")]
        LG --> CHART["Deterministic Plotly Recommender + Grounded Insight"]
        LG --> TRACE["Redacted JSONL Trace Logger (logs/chatbi_traces.jsonl)"]
    end
```

---

## Verified Engineering & Evaluation Metrics

Every metric below is backed by reproducible local scripts and artifacts inside this repository (`random_state = 42`, `allow_external_api = False`).

| Engineering Dimension | Verified Metric | Evidence & Reproducibility |
| --- | --- | --- |
| **3NF Analytical Warehouse** | **39 / 39** tables populated (**0** empty tables), **20,200** rows, **0** FK violations, **38** targeted indexes, **5** governed SQL views | `src/warehouse_schema.py`, `src/seed_warehouse.py`, [reports/warehouse_modeling_report_zh.md](reports/warehouse_modeling_report_zh.md) |
| **Governed Semantic Layer** | **18** bilingual business metrics across 4 domains; **18 / 18** canonical SQL queries verified in SQLite `mode=ro` | `data/semantic/business_metrics_catalog.json`, `src/semantic_layer.py` |
| **Standard Execution Accuracy (EX)** | **100.0% (20 / 20)** exact value-level match against independent `gold_sql` | `reports/chatbi_e2e_eval_results.json`, [reports/chatbi_e2e_eval_report_zh.md](reports/chatbi_e2e_eval_report_zh.md) |
| **All-Analytical EX (incl. Self-Correction)** | **100.0% (23 / 23)**; **100.0% (3 / 3)** 1-round fault-injected recovery | `tools/evaluate_chatbi_e2e.py`, `reports/chatbi_e2e_eval_results.json` |
| **BM25 Bilingual Schema Linking** | **100.0% (23 / 23)** core table/view hit rate (~84.6% table context compression) | `src/schema_linker.py`, `reports/chatbi_e2e_eval_results.json` |
| **Dual Read-Only SQL Security** | **100.0% (5 / 5)** E2E adversarial hard-block rate (**0** retries, **0** DB writes, DB SHA-256 unchanged) | `src/sql_guard.py`, `reports/chatbi_e2e_eval_results.json` |
| **Out-of-Scope Rejection & Chart Validity** | **100.0% (2 / 2)** OOS clean rejection; **100.0% (23 / 23)** valid Plotly `ChartSpec` | `src/chart_recommender.py`, `reports/chatbi_e2e_eval_results.json` |
| **Offline End-to-End Latency** | **P50 = 22.8 ms** (`22.788 ms`), **P95 = 30.3 ms** (`30.261 ms`) across all 30 scenarios | `reports/chatbi_e2e_eval_results.json` |
| **Official MCP SDK v2 Server** | **5** read-only annotated tools + **2** JSON resources (`mcp==2.3.0`, offline `stdio`) | `mcp_server/server.py`, [docs/MCP_INTEGRATION_GUIDE.md](docs/MCP_INTEGRATION_GUIDE.md) |
| **FastAPI Microservice** | **7** read-only endpoints including real SSE per-node streaming (`POST /api/v1/chatbi/stream`) | `api/main.py` |

---

## Interactive Workbench Screenshots

### 1. Bilingual ChatBI Natural-Language Query & Live SSE Trace
![ChatBI Natural-Language Query Workbench](assets/screenshots/chatbi_workbench/01_chatbi_query.png)

### 2. Streaming Growth, Anti-Sharing Risk, Content & Gaming Executive Dashboard
![Executive BI Overview Dashboard](assets/screenshots/chatbi_workbench/02_bi_overview.png)

### 3. Read-Only SQL Sandbox & Governed Semantic Metrics (Safe Execution)
![Read-Only SQL Sandbox Safe Execution](assets/screenshots/chatbi_workbench/03_sql_sandbox_safe.png)

### 4. Dual Read-Only SQL Security Interception (`DROP TABLE` Hard-Blocked at AST Layer)
![Read-Only SQL Sandbox Security Interception](assets/screenshots/chatbi_workbench/04_sql_sandbox_blocked.png)

### 5. 30-Scenario Benchmark Evaluation, Live JSONL Traces & MCP Inventory
![Evaluation, Trace Observability and MCP Inventory](assets/screenshots/chatbi_workbench/05_eval_trace_mcp.png)

---

## Key Platform Capabilities

1. **Normalized 3NF Warehouse & Index Optimization**: Eliminates legacy T-SQL dialect incompatibilities, plaintext passwords, cross-account username collisions, split date columns, and 20 empty tables. Verified with `EXPLAIN QUERY PLAN` hitting `USING INDEX` / `USING COVERING INDEX` across all core analytical access paths.
2. **Self-Correcting LangGraph ChatBI Workflow**: 6-node `StateGraph` (`parse_and_route_question` → `link_schema_and_metrics` → `generate_sql` → `validate_sql_ast` → `execute_sql_readonly` → `synthesize_chart_and_insight`) with a bounded `repair_sql` loop (`max_retries = 2`) for benign soft errors while hard-blocking security attacks with zero retries and zero database execution.
3. **Dual Read-Only SQL Defense**:
   - **Layer 1 (`sqlglot` AST)**: Single read-only `SELECT` / `WITH ... SELECT` allowlist only; hard-blocks multi-statement payloads, DDL/DML (`DROP`, `DELETE`, `UPDATE`, `INSERT`, `ALTER`, `CREATE`, `REPLACE`), administrative commands (`PRAGMA`, `ATTACH`, `DETACH`, `VACUUM`, `REINDEX`), system catalogs (`sqlite_master`, `sqlite_schema`, `pragma_*`), and dangerous functions (`load_extension`, etc.); automatically enforces `LIMIT <= 200`.
   - **Layer 2 (SQLite OS URI)**: Opens connections exclusively via `file:<path>?mode=ro` (`uri=True`) with `PRAGMA query_only = ON`, bounded execution timeout, and deterministic handle closing.
4. **Anti-Sharing & Concurrent-Device Enforcement**: Distinguishes registered extra-member cities/IPs from unauthorized cross-region sharing (`91 / 91` legitimate extra-member accounts classified `Low` with `0` false positives) and applies sweep-line interval overlap detection for active concurrent watching sessions.
5. **Offline-First & Opt-In External LLM**: Works 100% deterministically without any API keys. Setting `ALLOW_EXTERNAL_API=true` with OpenAI-compatible credentials in a local `.env` enables opt-in LLM SQL synthesis with safe automatic fallback.

---

## Local Setup & Quickstart

### 1. Create an Isolated Virtual Environment & Install Dependencies

```bash
python -m venv .venv

# Windows
.venv\Scripts\python.exe -m pip install -r requirements.txt

# macOS / Linux (skip Windows-only pywin32)
grep -v -i '^pywin32==' requirements.txt > /tmp/req-unix.txt
.venv/bin/python -m pip install -r /tmp/req-unix.txt
```

### 2. Bootstrap the Deterministic 3NF Warehouse (`random_state = 42`)

```bash
.venv/Scripts/python.exe -m src.seed_warehouse
```

### 3. Launch the Full Local Stack (FastAPI + Streamlit)

- **Windows one-click launcher**:
  ```bat
  run_chatbi_stack.bat
  ```
- **Manual launch (cross-platform)**:
  ```bash
  # Terminal 1 — FastAPI Analytics API (:8000)
  .venv/Scripts/python.exe -m uvicorn api.main:app --host 127.0.0.1 --port 8000

  # Terminal 2 — Streamlit Executive Workbench (:8501)
  .venv/Scripts/python.exe -m streamlit run app/chatbi_workbench.py --server.port 8501
  ```

Open `http://127.0.0.1:8501` for the Workbench and `http://127.0.0.1:8000/docs` for the interactive OpenAPI documentation.

---

## Docker Compose Deployment

Run both the FastAPI microservice (`:8000`) and Streamlit Workbench (`:8501`) in hardened non-root containers with automatic warehouse seeding and `/health` dependency checks:

```bash
docker compose up --build
```

Services come up offline-first (`ALLOW_EXTERNAL_API=false`):
- FastAPI API & Swagger UI: `http://localhost:8000/docs`
- Streamlit Analytics Workbench: `http://localhost:8501`

---

## FastAPI Analytics Microservice (7 Endpoints)

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Service status, warehouse readiness, table/view/metric counts, security posture |
| `POST` | `/api/v1/chatbi/query` | Synchronous bilingual ChatBI query returning validated `ChatBIResponse` |
| `POST` | `/api/v1/chatbi/stream` | Real-time Server-Sent Events (`event: node_update` + `event: final`) per LangGraph node |
| `POST` | `/api/v1/sql/execute` | Dual Read-Only SQL sandbox (`sqlglot` AST + SQLite `mode=ro`) |
| `GET` | `/api/v1/bi/overview` | Live read-only executive KPIs, 36-month MRR series, risk tiers, content & gaming charts |
| `GET` | `/api/v1/eval/summary` | 30-scenario bilingual EX & security benchmark summary |
| `GET` | `/api/v1/traces/summary` | Redacted JSONL trace latency summary and up to 25 recent traces |

---

## MCP Server Integration

Start the official MCP Python SDK v2 server (`mcp==2.3.0`) completely offline over `stdio`:

```bash
.venv/Scripts/python.exe -m mcp_server.server
```

- **5 Read-Only Tools**: `list_business_metrics`, `inspect_warehouse_schema`, `validate_and_run_readonly_sql`, `ask_streaming_chatbi`, `get_antisharing_risk_brief`
- **2 Read-Only JSON Resources**: `warehouse://schema/erd`, `warehouse://metrics/catalog`

See the complete client configuration templates (**Antigravity**, **Claude Desktop**, **Cursor**) and tool schemas in [docs/MCP_INTEGRATION_GUIDE.md](docs/MCP_INTEGRATION_GUIDE.md).

---

## Verification, Benchmarks & Technical Reports

```bash
# Re-run the 30-scenario bilingual EX & Security benchmark
.venv/Scripts/python.exe -m tools.evaluate_chatbi_e2e

# Run the full automated test suite
.venv/Scripts/python.exe -m pytest -v
```

- **3NF Modeling & Indexing Report (ZH)**: [reports/warehouse_modeling_report_zh.md](reports/warehouse_modeling_report_zh.md)
- **30-Scenario End-to-End EX & Security Report (ZH)**: [reports/chatbi_e2e_eval_report_zh.md](reports/chatbi_e2e_eval_report_zh.md)
- **MCP Integration Guide (EN)**: [docs/MCP_INTEGRATION_GUIDE.md](docs/MCP_INTEGRATION_GUIDE.md)
- **Release Changelog**: [CHANGELOG.md](CHANGELOG.md)
- **License**: [LICENSE](LICENSE)
