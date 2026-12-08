# Changelog

All notable releases and engineering milestones for the **Netflix Streaming ChatBI & MCP Platform** are documented here.

## Release 1.0.0 (2026-12-08)

### Analytical Warehouse & Semantic Metrics Layer
- Engineered a SQLite-native **39-table 3NF analytical warehouse** (`src/warehouse_schema.py`) with inline `FOREIGN KEY` / `CHECK` constraints, surrogate integer keys, ISO-8601 dates/UTC timestamps, zero plaintext password columns, **38 targeted secondary & covering indexes**, and **5 governed SQL business views**.
- Built a deterministic synthetic data generator (`src/seed_warehouse.py`, `random_state = 42`) populating **100% of all 39 tables (20,200 rows, 0 empty tables, 0 FK violations)** across `2023-01` through `2025-12` with anonymized `ACC-XXXX` identifiers and RFC 1918 IP prefixes.
- Published **18 governed bilingual business metrics** (`data/semantic/business_metrics_catalog.json`, `src/semantic_layer.py`) verified under OS-level read-only URI connections (`mode=ro`, `PRAGMA query_only = ON`).

### Self-Correcting LangGraph ChatBI Engine & Dual Read-Only SQL Defense
- Implemented zero-network pure-Python **Okapi BM25 bilingual schema & metric linking** (`src/schema_linker.py`) with live foreign-key join-path extraction.
- Enforced **Dual Read-Only SQL Defense** (`src/sql_guard.py` + `src/semantic_layer.py`): `sqlglot` SQLite AST static allowlist, hard blocking on multi-statement / DDL / DML / admin / system-catalog / dangerous-function payloads, automatic `LIMIT <= 200` injection, and SQLite `mode=ro` with bounded timeout.
- Built a **6-node + self-correction LangGraph `StateGraph`** (`src/chatbi_agent.py`) supporting synchronous (`run_chatbi_query`) and per-node streaming (`stream_chatbi_query`) execution, deterministic Plotly chart recommendation (`src/chart_recommender.py`), and thread-safe redacted JSONL observability (`src/observability.py`).

### Official MCP Server & End-to-End Evaluation Suite
- Built an offline `stdio` server on the official **MCP Python SDK v2** (`mcp_server/server.py`, `mcp==2.3.0`) exposing **5 read-only annotated tools** and **2 JSON resources** (`warehouse://schema/erd`, `warehouse://metrics/catalog`), documented in `docs/MCP_INTEGRATION_GUIDE.md`.
- Created a **30-scenario bilingual Execution Accuracy (EX) & Security benchmark** (`tools/evaluate_chatbi_e2e.py`, `data/eval/chatbi_e2e_scenarios.json`) achieving **100% (20/20) standard EX**, **100% (23/23) all-analytical EX**, **100% (5/5) SQL safety interception**, **100% (3/3) 1-round self-correction recovery**, **100% (2/2) out-of-scope rejection**, **22.8 ms** offline P50 latency, and **100% database SHA-256 immutability**.

### FastAPI Service, Streamlit Executive Workbench & Containerization
- Delivered a **7-endpoint FastAPI microservice** (`api/main.py`) with real Server-Sent Events (`POST /api/v1/chatbi/stream`), Dual Read-Only SQL sandbox execution, live BI overview aggregation, evaluation metrics, and trace observability.
- Delivered a **4-view Streamlit 1.68 executive workbench** (`app/chatbi_workbench.py`) with full-width `st.segmented_control` navigation, executive streaming analytics visualizations, interactive SQL security interception demos, and transparent offline fallback.
- Added non-root `Dockerfile`, multi-service `docker-compose.yml`, Windows local launcher `run_chatbi_stack.bat`, bilingual documentation (`README.md`, `README_ZH.md`), MIT `LICENSE`, and a whitelisted public-release gate exporter (`tools/export_public_release.py`).
