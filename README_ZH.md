# Netflix 流媒体 ChatBI 与 MCP 智能数据分析平台

[English](README.md) | **简体中文**

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](#本地安装与快速启动)
[![LangGraph](https://img.shields.io/badge/LangGraph-1.2-1C3C3C?logo=langchain&logoColor=white)](#核心工程亮点)
[![MCP SDK v2](https://img.shields.io/badge/MCP%20SDK-v2%20(2.3.0)-111827)](#mcp-server-接入指南)
[![FastAPI](https://img.shields.io/badge/FastAPI-1.0.0-009688?logo=fastapi&logoColor=white)](#fastapi-分析微服务7-个核心接口)
[![Streamlit](https://img.shields.io/badge/Streamlit-1.68-E50914?logo=streamlit&logoColor=white)](#交互式工作台实景展示)
[![E2E 评测](https://img.shields.io/badge/E2E%20EX%20%26%20安全评测-30%2F30%20全通过-brightgreen)](#实测工程与评测核心指标)
[![Clean-Clone 单测](https://img.shields.io/badge/Clean--Clone%20单测-29%2F29%20零跳过-brightgreen)](#自动化测试评测复现与技术报告)
[![Docker](https://img.shields.io/badge/Docker-Compose%20就绪-2496ED?logo=docker&logoColor=white)](#docker-compose-一键容器化部署)
[![License: MIT](https://img.shields.io/badge/License-MIT-10B981)](LICENSE)

面向流媒体商业智能场景打造的端到端、默认离线安全 **Text-to-SQL ChatBI、双层只读 SQL 安全防护与官方 Model Context Protocol (MCP) 数据分析平台**。底座基于规范化升级的 **39 表 3NF SQLite 分析数仓**，完整覆盖订阅增长与 MRR/流失分析、账号反共享与并发设备限流风控、影视内容消费与协同过滤推荐，以及 Netflix 游戏生态虚拟资产经济四大核心业务域。

> **合成数据真实性声明（Synthetic-Data Honesty Statement）**：本数仓（`data/netflix_warehouse.db`，39 张表共 20,200 行，时间窗口 `2023-01` 至 `2025-12`）中的所有业务记录，均由确定性合成引擎在固定随机种子 **`random_state = 42`** 下基于流媒体业务机制生成；全部账户仅使用脱敏编号（`ACC-0001`–`ACC-0360`）与 RFC 1918 私有网段（`10.x.y`），永久移除明文密码列。本数据集仅用于数据建模、Text-to-SQL 评测与工程展示，**并非 Netflix 官方生产数据或真实用户隐私数据**。系统默认关闭所有外部 LLM API（`allow_external_api = False`）。

---

## 端到端系统架构

```mermaid
flowchart LR
    U["业务分析师 / AI 客户端"] --> WB["Streamlit 1.68 执行分析工作台（4 视图 · :8501）"]
    U --> MCPC["MCP 宿主客户端（Antigravity / Claude Desktop / Cursor）"]

    WB -->|"HTTP & 实时 SSE (/api/v1/chatbi/stream)"| API["FastAPI 分析微服务（7 接口 · :8000）"]
    MCPC -->|"JSON-RPC 2.0 over stdio"| MCPS["官方 MCP Python SDK v2 服务（5 工具 · 2 资源）"]

    API --> LG["LangGraph 6 节点自修正 ChatBI 引擎"]
    MCPS --> LG
    API --> GUARD["双层只读 SQL 安全防线"]
    MCPS --> GUARD

    subgraph Core["离线优先核心分析引擎（allow_external_api = False）"]
        LG --> BM25["纯 Python Okapi BM25 双语 Schema Linking"]
        LG --> GUARD
        GUARD --> AST["第一层：sqlglot SQLite AST 静态白名单 + LIMIT <= 200"]
        AST --> RO["第二层：SQLite URI mode=ro + PRAGMA query_only=ON"]
        RO --> DB[("3NF SQLite 分析数仓：39 表 · 38 索引 · 5 治理视图 · 20,200 行")]
        LG --> CHART["确定性 Plotly 图表推荐 + 数据锚定洞察"]
        LG --> TRACE["脱敏 JSONL Trace 观测日志（logs/chatbi_traces.jsonl）"]
    end
```

---

## 实测工程与评测核心指标

下表所有数据均来自本仓库可一键复现的本地脚本与落盘评测产物（`random_state = 42`，`allow_external_api = False`）：

| 核心维度 | 实测指标 | 核验证据与报告 |
| --- | --- | --- |
| **3NF 分析数仓建模** | **39 / 39** 张表 100% 填充（**0** 空表）、**20,200** 行、**0** 外键违例、**38** 定向索引、**5** 官方治理视图 | `src/warehouse_schema.py`、`src/seed_warehouse.py`、[reports/warehouse_modeling_report_zh.md](reports/warehouse_modeling_report_zh.md) |
| **双语语义指标层** | 4 大业务域共 **18** 项中英双语治理指标；**18 / 18** 标准 SQL 在 SQLite `mode=ro` 下实测通过 | `data/semantic/business_metrics_catalog.json`、`src/semantic_layer.py` |
| **标准分析执行准确率（EX）** | **100.0% (20 / 20)** 与独立 `gold_sql` 结果集逐行逐列精确匹配 | `reports/chatbi_e2e_eval_results.json`、[reports/chatbi_e2e_eval_report_zh.md](reports/chatbi_e2e_eval_report_zh.md) |
| **全分析 EX（含故障自修正）** | **100.0% (23 / 23)**；3 类可控故障注入 **100.0% (3 / 3)** 单轮修复恢复 | `tools/evaluate_chatbi_e2e.py`、`reports/chatbi_e2e_eval_results.json` |
| **BM25 双语 Schema Linking** | **100.0% (23 / 23)** 核心表/视图命中率（表上下文精准压缩 **84.62%**：`39 -> 6` 表） | `src/schema_linker.py`、`reports/chatbi_e2e_eval_results.json` |
| **双层只读 SQL 安全拦截** | **100.0% (5 / 5)** 端到端对抗硬拦截（**0** 重试、**0** 写库、全库 SHA-256 前后完全一致） | `src/sql_guard.py`、`reports/chatbi_e2e_eval_results.json` |
| **超范围拒答与图表有效率** | **100.0% (2 / 2)** 非流媒体问题零 SQL 拒答；**100.0% (23 / 23)** 合法 Plotly 图表规范 | `src/chart_recommender.py`、`reports/chatbi_e2e_eval_results.json` |
| **离线端到端延迟** | 全场景 **P50 = 22.8 ms**（`22.788 ms`），**P95 = 30.3 ms**（`30.261 ms`） | `reports/chatbi_e2e_eval_results.json` |
| **官方 MCP SDK v2 服务** | **5** 项只读标注业务工具 + **2** 项只读 JSON 资源（`mcp==2.3.0`，离线 `stdio`） | `mcp_server/server.py`、[docs/MCP_INTEGRATION_GUIDE.md](docs/MCP_INTEGRATION_GUIDE.md) |
| **FastAPI 分析微服务** | **7** 个生产级只读接口，含逐节点实时 SSE 流式推送（`POST /api/v1/chatbi/stream`） | `api/main.py` |

---

## 交互式工作台实景展示

### 1. ChatBI 中英双语智能对话取数与实时 SSE 节点追踪
![ChatBI 智能对话取数工作台](assets/screenshots/chatbi_workbench/01_chatbi_query.png)

### 2. 流媒体订阅增长、反共享风控、内容消费与游戏生态看板
![流媒体增长与风控执行看板](assets/screenshots/chatbi_workbench/02_bi_overview.png)

### 3. 只读 SQL 沙盒与双语语义指标浏览器（安全查询通过）
![只读 SQL 沙盒安全执行视图](assets/screenshots/chatbi_workbench/03_sql_sandbox_safe.png)

### 4. 双层只读防线安全拦截演示（`DROP TABLE` 在 AST 层直接硬拦截）
![只读 SQL 沙盒安全拦截演示](assets/screenshots/chatbi_workbench/04_sql_sandbox_blocked.png)

### 5. 30 场景评测基准、实时 JSONL Trace 观测与 MCP 接入清单
![评测基准、Trace 观测与 MCP 接入视图](assets/screenshots/chatbi_workbench/05_eval_trace_mcp.png)

---

## 核心工程亮点

1. **39 表 3NF 关系升级与索引实测优化**：彻底治理历史 T-SQL 方言不兼容、明文密码存储、跨账号用户名冲突、拆分日期反模式及 20 张空表缺陷；38 个定向二级与复合覆盖索引经 `EXPLAIN QUERY PLAN` 实测全部命中索引扫描。
2. **LangGraph 6 节点自修正工作流**：由 `parse_and_route_question` → `link_schema_and_metrics` → `generate_sql` → `validate_sql_ast` → `execute_sql_readonly` → `synthesize_chart_and_insight` 构成确定性有向图，对语法/列名等良性软错误提供最多 2 轮 `repair_sql` 自修正闭环，对高危攻击直接硬拦截（0 重试、0 触库）。
3. **双层只读 SQL 安全防线**：
   - **第一层（`sqlglot` SQLite AST 白名单）**：仅放行单条只读 `SELECT` / `WITH ... SELECT`；硬拦截多语句注入、DDL/DML（`DROP`、`DELETE`、`UPDATE`、`INSERT`、`ALTER`、`CREATE`、`REPLACE`）、管理命令（`PRAGMA`、`ATTACH`、`DETACH`、`VACUUM`、`REINDEX`）、系统目录（`sqlite_master`、`sqlite_schema`、`pragma_*`）及危险函数（`load_extension` 等），并自动注入/封顶 `LIMIT <= 200`。
   - **第二层（SQLite OS 级只读 URI）**：强制使用 `file:<path>?mode=ro`（`uri=True`）+ `PRAGMA query_only = ON` + 语句超时进度处理器，并在每次查询后确定性关闭操作系统文件句柄。
4. **反共享防误报与并发设备扫描线检测**：区分合法注册额外成员城市/IP 与未授权跨家庭登录（全库 `91 / 91` 纯合法额外成员账户 100% 判定为 `Low`，0 误报）；通过扫描线区间重叠算法精准定位 `is_watching = 1` 并发超限会话。
5. **默认离线安全与按需外部 LLM 扩展**：无需配置任何 API Key 即可完整运行全部功能；如需接入 OpenAI 兼容大模型，可在本地 `.env` 中配置凭据并将 `ALLOW_EXTERNAL_API` 设为 `true`，若网络或凭据不可用将自动无损回退至本地离线引擎。

---

## 本地安装与快速启动

### 1. 创建独立虚拟环境并安装锁定依赖

```bash
python -m venv .venv

# Windows
.venv\Scripts\python.exe -m pip install -r requirements.txt

# macOS / Linux（过滤 Windows 专用的 pywin32）
grep -v -i '^pywin32==' requirements.txt > /tmp/req-unix.txt
.venv/bin/python -m pip install -r /tmp/req-unix.txt
```

### 2. 一键构建确定性 3NF 分析数仓（`random_state = 42`）

```bash
# Windows
.venv\Scripts\python.exe -m src.seed_warehouse

# macOS / Linux
.venv/bin/python -m src.seed_warehouse
```

### 3. 启动本地完整服务栈（FastAPI + Streamlit）

- **Windows 一键启动脚本**：
  ```bat
  run_chatbi_stack.bat
  ```
- **跨平台手动启动**（macOS / Linux 请使用 `.venv/bin/python`）：
  ```bash
  # 终端 1 — FastAPI 分析微服务 (:8000)
  .venv\Scripts\python.exe -m uvicorn api.main:app --host 127.0.0.1 --port 8000

  # 终端 2 — Streamlit 执行分析工作台 (:8501)
  .venv\Scripts\python.exe -m streamlit run app/chatbi_workbench.py --server.port 8501
  ```

启动后访问 `http://127.0.0.1:8501` 使用交互式工作台，访问 `http://127.0.0.1:8000/docs` 查看 Swagger API 文档。

---

## Docker Compose 一键容器化部署

支持以非 root 容器用户（`appuser`）一键启动 FastAPI 微服务与 Streamlit 工作台，内置数仓自动构建与 `/health` 健康检查编排：

```bash
docker compose up --build
```

默认完全离线启动（`ALLOW_EXTERNAL_API=false`）：
- FastAPI 接口文档：`http://localhost:8000/docs`
- Streamlit 分析工作台：`http://localhost:8501`

---

## FastAPI 分析微服务（7 个核心接口）

| 方法 | 路径 | 功能说明 |
| --- | --- | --- |
| `GET` | `/health` | 服务健康状态、数仓就绪度、39 表 / 5 视图 / 18 指标计数与安全模式标识 |
| `POST` | `/api/v1/chatbi/query` | 同步执行 6 节点自修正 ChatBI 分析工作流并返回结构化 `ChatBIResponse` |
| `POST` | `/api/v1/chatbi/stream` | 逐节点实时推送 LangGraph 执行状态的 Server-Sent Events（SSE）流式接口 |
| `POST` | `/api/v1/sql/execute` | 双层只读 SQL 沙盒执行接口（`sqlglot` AST + SQLite `mode=ro`） |
| `GET` | `/api/v1/bi/overview` | 实时只读聚合 BI 看板全量数据（36 个月 MRR、套餐结构、风控分层、内容与游戏生态） |
| `GET` | `/api/v1/eval/summary` | 30 场景端到端 EX 与安全评测结果汇总接口 |
| `GET` | `/api/v1/traces/summary` | 脱敏 JSONL Trace 延迟分布与最近 25 条查询审计日志接口 |

---

## MCP Server 接入指南

基于官方 Python MCP SDK v2（`mcp==2.3.0`）完全离线运行于 `stdio` 协议：

```bash
# Windows
.venv\Scripts\python.exe -m mcp_server.server

# macOS / Linux
.venv/bin/python -m mcp_server.server
```

- **5 项只读标注工具**：`list_business_metrics`、`inspect_warehouse_schema`、`validate_and_run_readonly_sql`、`ask_streaming_chatbi`、`get_antisharing_risk_brief`
- **2 项只读 JSON 资源**：`warehouse://schema/erd`、`warehouse://metrics/catalog`

完整的 **Antigravity**、**Claude Desktop** 与 **Cursor** 客户端接入模板及工具协议示例请参阅：[docs/MCP_INTEGRATION_GUIDE.md](docs/MCP_INTEGRATION_GUIDE.md)。

---

## 自动化测试、评测复现与技术报告

```bash
# 一键复现 30 场景双语 EX 与安全端到端评测（macOS / Linux 请改用 .venv/bin/python）
.venv\Scripts\python.exe -m tools.evaluate_chatbi_e2e

# 运行全量自动化单元测试（Clean-Clone 29/29 零跳过全通过）
.venv\Scripts\python.exe -m pytest -v
```

- **3NF 数仓建模与索引实测报告（中文）**：[reports/warehouse_modeling_report_zh.md](reports/warehouse_modeling_report_zh.md)
- **30 场景端到端 EX 与安全评测报告（中文）**：[reports/chatbi_e2e_eval_report_zh.md](reports/chatbi_e2e_eval_report_zh.md)
- **MCP 协议外部接入指南（英文）**：[docs/MCP_INTEGRATION_GUIDE.md](docs/MCP_INTEGRATION_GUIDE.md)
- **版本更新日志**：[CHANGELOG.md](CHANGELOG.md)
- **开源许可协议**：[LICENSE](LICENSE)

---

## 仓库目录结构

```text
netflix-chatbi-mcp/
├─ api/
│  └─ main.py                           # FastAPI 1.0.0 分析微服务（7 只读接口 + 实时 SSE）
├─ app/
│  └─ chatbi_workbench.py               # 4 视图 Streamlit 1.68 执行分析工作台 (:8501)
├─ mcp_server/
│  └─ server.py                         # 官方 MCP Python SDK v2 stdio 服务（5 工具 + 2 资源）
├─ src/
│  ├─ warehouse_schema.py               # 39 表 3NF SQLite DDL、38 索引与 5 官方治理视图
│  ├─ seed_warehouse.py                 # 确定性合成数据引擎（random_state = 42，20,200 行）
│  ├─ semantic_layer.py                 # 18 项双语语义指标与 SQLite mode=ro 只读执行器
│  ├─ schema_linker.py                  # 纯 Python Okapi BM25 双语 Schema 与外键路径检索
│  ├─ sql_guard.py                      # sqlglot SQLite AST 静态白名单与 LIMIT <= 200 护栏
│  ├─ chart_recommender.py              # 确定性 Plotly 图表推荐与数据锚定商业洞察
│  ├─ observability.py                  # 线程安全脱敏 JSONL TraceLogger 与 P50/P95 聚合
│  ├─ chatbi_agent.py                   # LangGraph 6 节点 + repair_sql 自修正 ChatBI 状态图
│  └─ evaluate_chatbi_e2e.py            # 30 场景双语黄金 SQL EX 与安全对抗评测引擎
├─ data/
│  ├─ semantic/business_metrics_catalog.json
│  └─ eval/chatbi_e2e_scenarios.json
├─ docs/MCP_INTEGRATION_GUIDE.md        # Antigravity / Claude Desktop / Cursor MCP 接入模板
├─ reports/                             # 3NF 数仓建模报告与 30 场景 E2E 评测产物
├─ tests/                               # 4 套 Clean-Clone pytest 单测（29/29 通过，0 跳过）
├─ tools/                               # CLI 评测复现入口与 7 门禁白名单公开仓导出器
├─ assets/screenshots/chatbi_workbench/ # 5 张 1440px 实景工作台高清截图
├─ Dockerfile / docker-compose.yml / .dockerignore / run_chatbi_stack.bat
└─ .env.example / .gitignore / requirements.txt / CHANGELOG.md / LICENSE / README.md / README_ZH.md
```

---

## 工程边界与诚实局限性声明

1. **确定性合成数仓边界**：全库 20,200 行业务记录（`2023-01` 至 `2025-12`）均基于 `random_state = 42` 确定性合成，采用脱敏账号编码（`ACC-XXXX`）与 RFC 1918 私有网段，用于数据建模与 Text-to-SQL 工程验证，并非 Netflix 官方生产数据或真实用户隐私。
2. **离线优先与外部 LLM 扩展边界**：默认离线模式（`allow_external_api = False`）依托 BM25 语义路由、治理视图模板与 AST 校验修复保障 100% 离线确定性与零密钥复现；如需对任意开放式自由提问进行生成式 Text-to-SQL，可在本地 `.env` 显式开启 `ALLOW_EXTERNAL_API=true` 接入 OpenAI 兼容模型，且所有生成 SQL 仍强制经过 `sqlglot` AST + SQLite `mode=ro` 双层只读防线。
3. **本地作品集工程栈（非云端多租户集群）**：以 SQLite + FastAPI + Streamlit + Docker Compose 实现单机一键复现，未包含企业级多租户 SSO/RBAC 鉴权、分布式列式数仓联邦查询或云端链路追踪集群。
4. **反共享与并发限流规则基线**：账号风险分层（`High` / `Medium` / `Low`）与扫描线并发超限规则采用透明可配置的业务规则基线，兼顾可解释性与合法额外成员零误报（`91 / 91`）。
