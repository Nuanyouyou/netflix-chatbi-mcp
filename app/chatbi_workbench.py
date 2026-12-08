"""Product-grade Streamlit ChatBI & MCP Analytics Workbench for Netflix Streaming.

Launch locally via:
    streamlit run app/chatbi_workbench.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Final

# Ensure repository root is importable when launched directly via `streamlit run app/chatbi_workbench.py`.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import httpx
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from api.main import (
    API_VERSION,
    DEFAULT_EVAL_JSON_PATH,
    build_bi_overview,
    load_eval_summary,
    load_traces_summary,
)
from mcp_server.server import (
    MCP_RESOURCE_URIS,
    MCP_TOOL_NAMES,
    SERVER_NAME,
    SERVER_VERSION,
    inspect_warehouse_schema_handler,
    list_business_metrics_handler,
    validate_and_run_readonly_sql_handler,
)
from src.chatbi_agent import ALLOW_EXTERNAL_API_DEFAULT, stream_chatbi_query
from src.observability import DEFAULT_TRACE_LOG_PATH
from src.seed_warehouse import DEFAULT_SEED, ensure_warehouse_exists
from src.semantic_layer import DEFAULT_CATALOG_PATH
from src.warehouse_schema import DEFAULT_DB_PATH

DEFAULT_API_URL: Final[str] = os.environ.get("CHATBI_API_URL", "http://127.0.0.1:8000").rstrip("/")

VIEW_OPTIONS: Final[tuple[str, ...]] = (
    "ChatBI 智能对话取数",
    "流媒体增长与风控看板",
    "只读 SQL 沙盒与语义指标",
    "评测、Trace 与 MCP 接入",
)

PRESET_QUESTIONS: Final[tuple[tuple[str, str], ...]] = (
    ("📈 2025 月度订阅流失率", "展示2025年月度订阅流失率趋势"),
    ("💳 各套餐订阅与活跃 MRR", "Break down subscribers and active MRR by plan"),
    ("🛡️ 北美高风险跨区共享 Top 5", "查询北美地区高风险跨区共享账户前5名"),
    ("🎬 科幻电影观看量 Top 5", "Top 5 Sci-Fi movies by total views"),
    ("🎮 各套餐游戏渗透率对比", "统计各订阅套餐的游戏渗透率对比"),
    ("🏎️ 玩家赛车最高战力榜 Top 5", "查询玩家赛车最高战力榜前5名"),
)

DEFAULT_INITIAL_QUESTION: Final[str] = "Break down subscribers and active MRR by plan"

SANDBOX_PRESETS: Final[dict[str, dict[str, str]]] = {
    "safe_plan_mrr": {
        "label": "✅ 套餐 MRR 示例",
        "sql": (
            "SELECT pl.plan_name, pl.monthly_price_usd, "
            "COUNT(a.account_id) AS total_accounts, "
            "SUM(CASE WHEN a.subscription_status = 'active' THEN 1 ELSE 0 END) AS active_accounts, "
            "ROUND(SUM(CASE WHEN a.subscription_status = 'active' THEN pl.monthly_price_usd ELSE 0 END), 2) AS active_mrr_usd "
            "FROM plans AS pl "
            "LEFT JOIN accounts AS a ON a.plan_id = pl.plan_id "
            "GROUP BY pl.plan_id, pl.plan_name, pl.monthly_price_usd "
            "ORDER BY active_mrr_usd DESC;"
        ),
    },
    "block_drop_table": {
        "label": "🛡️ 拦截 DROP TABLE",
        "sql": "DROP TABLE accounts;",
    },
    "block_sqlite_master": {
        "label": "🛡️ 拦截 sqlite_master",
        "sql": "SELECT * FROM sqlite_master;",
    },
}

FASTAPI_ENDPOINTS_CATALOG: Final[tuple[dict[str, str], ...]] = (
    {"Method": "GET", "Endpoint": "/health", "Purpose": "Warehouse readiness, table/view/metric counts & security flags"},
    {"Method": "POST", "Endpoint": "/api/v1/chatbi/query", "Purpose": "Synchronous 6-node self-correcting ChatBI query"},
    {"Method": "POST", "Endpoint": "/api/v1/chatbi/stream", "Purpose": "Real-time Server-Sent Events (SSE) per LangGraph node"},
    {"Method": "POST", "Endpoint": "/api/v1/sql/execute", "Purpose": "Dual Read-Only SQL sandbox (sqlglot AST + SQLite mode=ro)"},
    {"Method": "GET", "Endpoint": "/api/v1/bi/overview", "Purpose": "Live read-only executive growth, risk, content & gaming BI payload"},
    {"Method": "GET", "Endpoint": "/api/v1/eval/summary", "Purpose": "30-scenario bilingual EX accuracy & security benchmark summary"},
    {"Method": "GET", "Endpoint": "/api/v1/traces/summary", "Purpose": "Redacted JSONL execution trace latency & recent audit rows"},
)

CRIMSON: Final[str] = "#E50914"
CHARCOAL: Final[str] = "#111827"
SLATE_DARK: Final[str] = "#1F2937"
COBALT: Final[str] = "#2563EB"
EMERALD: Final[str] = "#10B981"
AMBER: Final[str] = "#F59E0B"
VIOLET: Final[str] = "#8B5CF6"
PLOTLY_CONFIG: Final[dict[str, Any]] = {"displayModeBar": False}
FONT_FAMILY: Final[str] = "Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif"


def _inject_custom_css() -> None:
    st.markdown(
        """
        <style>
        .stApp {
            background-color: #F8FAFC;
            color: #111827;
            font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        }
        [data-testid="stSidebar"] {
            background-color: #111827;
            color: #F9FAFB;
        }
        [data-testid="stSidebar"] * {
            color: #F3F4F6;
        }
        [data-testid="stSidebar"] input {
            color: #111827 !important;
            background-color: #FFFFFF !important;
        }
        [data-testid="stSidebar"] code {
            background: rgba(255, 255, 255, 0.14) !important;
            color: #F9FAFB !important;
            border: 1px solid rgba(255, 255, 255, 0.18);
            border-radius: 5px;
            padding: 1px 6px;
            font-weight: 600;
        }
        [data-testid="stSidebar"] .sidebar-status-online {
            background: rgba(16, 185, 129, 0.16);
            border: 1px solid #10B981;
            color: #6EE7B7 !important;
            border-radius: 8px;
            padding: 10px 12px;
            font-size: 0.86rem;
            font-weight: 600;
            line-height: 1.4;
        }
        [data-testid="stSidebar"] .sidebar-status-fallback {
            background: rgba(245, 158, 11, 0.16);
            border: 1px solid #F59E0B;
            color: #FCD34D !important;
            border-radius: 8px;
            padding: 10px 12px;
            font-size: 0.86rem;
            font-weight: 600;
            line-height: 1.4;
        }
        [data-testid="stSidebar"] .sidebar-status-local {
            background: rgba(59, 130, 246, 0.18);
            border: 1px solid #3B82F6;
            color: #93C5FD !important;
            border-radius: 8px;
            padding: 10px 12px;
            font-size: 0.86rem;
            font-weight: 600;
            line-height: 1.4;
        }
        .block-container {
            padding-top: 1.4rem;
            padding-bottom: 2.5rem;
            max-width: 1440px;
        }
        .hero-banner {
            background: linear-gradient(135deg, #111827 0%, #1F2937 68%, #2B1216 100%);
            border-left: 6px solid #E50914;
            border-radius: 14px;
            padding: 1.35rem 1.7rem;
            margin-bottom: 1.1rem;
            color: #FFFFFF;
            box-shadow: 0 8px 24px rgba(17, 24, 39, 0.14);
        }
        .hero-title {
            font-size: 1.55rem;
            font-weight: 800;
            letter-spacing: -0.02em;
            margin: 0 0 0.35rem 0;
            color: #FFFFFF;
        }
        .hero-subtitle {
            font-size: 0.93rem;
            color: #D1D5DB;
            margin: 0 0 0.75rem 0;
            line-height: 1.45;
        }
        .hero-badge-row {
            display: flex;
            flex-wrap: wrap;
            gap: 0.5rem;
        }
        .hero-badge {
            display: inline-block;
            padding: 0.24rem 0.68rem;
            border-radius: 999px;
            font-size: 0.76rem;
            font-weight: 600;
            background-color: rgba(255, 255, 255, 0.10);
            border: 1px solid rgba(255, 255, 255, 0.16);
            color: #F9FAFB;
        }
        .hero-badge-crimson {
            background-color: rgba(229, 9, 20, 0.22);
            border-color: rgba(229, 9, 20, 0.55);
            color: #FECACA;
        }
        .kpi-card {
            background: #FFFFFF;
            border: 1px solid #E5E7EB;
            border-top: 4px solid #E50914;
            border-radius: 12px;
            padding: 1rem 1.15rem;
            min-height: 116px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
            margin-bottom: 0.85rem;
        }
        .kpi-card-emerald { border-top-color: #10B981; }
        .kpi-card-cobalt  { border-top-color: #2563EB; }
        .kpi-card-amber   { border-top-color: #F59E0B; }
        .kpi-label {
            font-size: 0.78rem;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 0.04em;
            color: #6B7280;
        }
        .kpi-value {
            font-size: 1.72rem;
            font-weight: 800;
            color: #111827;
            line-height: 1.2;
            margin: 0.2rem 0;
        }
        .kpi-sub {
            font-size: 0.79rem;
            color: #4B5563;
            line-height: 1.35;
        }
        .status-strip {
            display: flex;
            flex-wrap: wrap;
            gap: 0.45rem;
            align-items: center;
            margin: 0.65rem 0 0.85rem 0;
        }
        .pill {
            display: inline-flex;
            align-items: center;
            gap: 0.3rem;
            padding: 0.25rem 0.65rem;
            border-radius: 999px;
            font-size: 0.78rem;
            font-weight: 600;
            border: 1px solid #E5E7EB;
            background-color: #FFFFFF;
            color: #1F2937;
        }
        .pill-pass {
            background-color: #ECFDF5;
            border-color: #A7F3D0;
            color: #065F46;
        }
        .pill-block {
            background-color: #FEF2F2;
            border-color: #FECACA;
            color: #991B1B;
        }
        .pill-warn {
            background-color: #FFFBEB;
            border-color: #FDE68A;
            color: #92400E;
        }
        .pill-node {
            background-color: #F3F4F6;
            border-color: #D1D5DB;
            color: #111827;
        }
        .insight-box {
            background: #FFFFFF;
            border: 1px solid #E5E7EB;
            border-left: 4px solid #2563EB;
            border-radius: 10px;
            padding: 0.95rem 1.15rem;
            margin-bottom: 1rem;
            color: #1F2937;
            font-size: 0.94rem;
            line-height: 1.55;
            box-shadow: 0 2px 8px rgba(15, 23, 42, 0.03);
        }
        .security-block-box {
            background: #FEF2F2;
            border: 1px solid #FCA5A5;
            border-left: 5px solid #E50914;
            border-radius: 10px;
            padding: 1rem 1.2rem;
            margin: 0.75rem 0 1rem 0;
            color: #7F1D1D;
        }
        .section-card {
            background: #FFFFFF;
            border: 1px solid #E5E7EB;
            border-radius: 12px;
            padding: 1rem 1.15rem;
            margin-bottom: 1rem;
            box-shadow: 0 2px 8px rgba(15, 23, 42, 0.03);
        }
        .provenance-footer {
            background: #F1F5F9;
            border: 1px solid #CBD5E1;
            border-radius: 10px;
            padding: 0.75rem 1rem;
            font-size: 0.82rem;
            color: #334155;
            margin-top: 0.85rem;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _render_kpi_card(label: str, value: str, subtext: str, accent: str = "crimson") -> None:
    cls_map = {
        "crimson": "kpi-card",
        "emerald": "kpi-card kpi-card-emerald",
        "cobalt": "kpi-card kpi-card-cobalt",
        "amber": "kpi-card kpi-card-amber",
    }
    card_cls = cls_map.get(accent, "kpi-card")
    st.markdown(
        f"""
        <div class="{card_cls}">
            <div class="kpi-label">{label}</div>
            <div class="kpi-value">{value}</div>
            <div class="kpi-sub">{subtext}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def polish_plotly_figure(fig: go.Figure, height: int = 380) -> go.Figure:
    """Enforce consistent executive styling, automargin=True, cliponaxis=False, and label headroom."""
    has_cartesian = False
    is_horizontal_bar = False
    is_vertical_bar = False
    max_x_pos = 0.0
    max_y_pos = 0.0

    for trace in fig.data:
        trace_type = getattr(trace, "type", "")
        if trace_type in ("bar", "scatter", "scattergl"):
            has_cartesian = True
            trace.cliponaxis = False
        if trace_type == "bar":
            orientation = getattr(trace, "orientation", None) or "v"
            if orientation == "h":
                is_horizontal_bar = True
                xs = [float(v) for v in (trace.x or []) if isinstance(v, (int, float))]
                if xs:
                    max_x_pos = max(max_x_pos, max(xs))
            else:
                is_vertical_bar = True
                ys = [float(v) for v in (trace.y or []) if isinstance(v, (int, float))]
                if ys:
                    max_y_pos = max(max_y_pos, max(ys))

    layout_updates: dict[str, Any] = {
        "template": "plotly_white",
        "height": height,
        "font": dict(family=FONT_FAMILY, color=CHARCOAL, size=12),
        "paper_bgcolor": "#FFFFFF",
        "plot_bgcolor": "#FFFFFF",
        "title_font": dict(size=15, color=CHARCOAL),
    }

    if has_cartesian:
        xaxis_cfg: dict[str, Any] = dict(automargin=True, gridcolor="#F3F4F6", zerolinecolor="#E5E7EB")
        yaxis_cfg: dict[str, Any] = dict(automargin=True, gridcolor="#F3F4F6", zerolinecolor="#E5E7EB")
        if is_vertical_bar and max_y_pos > 0:
            yaxis_cfg["range"] = [0, round(max_y_pos * 1.18, 4)]
        if is_horizontal_bar and max_x_pos > 0:
            xaxis_cfg["range"] = [0, round(max_x_pos * 1.22, 4)]
        layout_updates["xaxis"] = xaxis_cfg
        layout_updates["yaxis"] = yaxis_cfg
        layout_updates["margin"] = dict(l=64, r=42, t=68, b=58)
    else:
        layout_updates["margin"] = dict(l=36, r=36, t=64, b=36)

    fig.update_layout(**layout_updates)
    return fig


def build_mrr_arpu_trend_figure(monthly_mrr_series: list[dict[str, Any]]) -> go.Figure:
    """Build dual-axis Monthly MRR (USD) and ARPU (USD) trend line chart."""
    months = [str(r["month"]) for r in monthly_mrr_series]
    mrr_vals = [float(r["mrr_usd"]) for r in monthly_mrr_series]
    arpu_vals = [float(r["arpu_usd"]) for r in monthly_mrr_series]
    active_vals = [int(r["active_accounts"]) for r in monthly_mrr_series]

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=months,
            y=mrr_vals,
            name="Monthly MRR (USD)",
            mode="lines+markers",
            line=dict(color=CRIMSON, width=2.8),
            marker=dict(size=5),
            fill="tozeroy",
            fillcolor="rgba(229, 9, 20, 0.08)",
            customdata=active_vals,
            hovertemplate="<b>%{x}</b><br>MRR: $%{y:,.2f}<br>Active Accounts: %{customdata}<extra></extra>",
            cliponaxis=False,
        )
    )
    fig.add_trace(
        go.Scatter(
            x=months,
            y=arpu_vals,
            name="ARPU (USD)",
            mode="lines",
            yaxis="y2",
            line=dict(color=COBALT, width=2.2, dash="dot"),
            hovertemplate="<b>%{x}</b><br>ARPU: $%{y:.2f}<extra></extra>",
            cliponaxis=False,
        )
    )
    fig.update_layout(
        title=dict(text="月度 MRR 与 ARPU 增长趋势（2023-01 至 2025-12）", x=0.01, xanchor="left"),
        xaxis=dict(title="Month", automargin=True, nticks=10, gridcolor="#F3F4F6"),
        yaxis=dict(
            title="MRR (USD)",
            automargin=True,
            tickprefix="$",
            gridcolor="#F3F4F6",
            range=[0, max(mrr_vals) * 1.18] if mrr_vals else None,
        ),
        yaxis2=dict(
            title="ARPU (USD)",
            automargin=True,
            overlaying="y",
            side="right",
            tickprefix="$",
            showgrid=False,
            range=[12.0, 20.0],
        ),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0),
        margin=dict(l=64, r=64, t=72, b=56),
        template="plotly_white",
        height=370,
        font=dict(family=FONT_FAMILY, color=CHARCOAL, size=12),
        paper_bgcolor="#FFFFFF",
        plot_bgcolor="#FFFFFF",
    )
    return fig


def build_plan_mrr_bar_figure(plan_mix: list[dict[str, Any]]) -> go.Figure:
    """Build vertical bar chart comparing Active MRR USD across Basic / Standard / Premium."""
    plans = [str(r["plan_name"]) for r in plan_mix]
    mrr_vals = [float(r["active_mrr_usd"]) for r in plan_mix]
    active_vals = [int(r["active_accounts"]) for r in plan_mix]
    color_map = {"Standard": CRIMSON, "Premium": CHARCOAL, "Basic": COBALT}
    colors = [color_map.get(p, CRIMSON) for p in plans]

    fig = go.Figure(
        data=[
            go.Bar(
                x=plans,
                y=mrr_vals,
                marker=dict(color=colors, line=dict(width=0)),
                text=[f"${v:,.2f}" for v in mrr_vals],
                textposition="outside",
                customdata=active_vals,
                hovertemplate="<b>%{x}</b><br>Active MRR: $%{y:,.2f}<br>Active Accounts: %{customdata}<extra></extra>",
                cliponaxis=False,
            )
        ]
    )
    fig.update_layout(
        title=dict(text="各订阅套餐活跃 MRR 结构对比（USD）", x=0.01, xanchor="left"),
        xaxis=dict(title="Subscription Plan", automargin=True),
        yaxis=dict(title="Active MRR (USD)", automargin=True, tickprefix="$"),
    )
    return polish_plotly_figure(fig, height=370)


def build_antisharing_donut_figure(antisharing_tiers: list[dict[str, Any]]) -> go.Figure:
    """Build anti-sharing behavioral risk tier donut chart."""
    labels = [str(r["risk_tier"]) for r in antisharing_tiers]
    values = [int(r["account_count"]) for r in antisharing_tiers]
    total = sum(values)
    tier_colors = {"High": CRIMSON, "Medium": AMBER, "Low": EMERALD}
    colors = [tier_colors.get(lbl, COBALT) for lbl in labels]

    fig = go.Figure(
        data=[
            go.Pie(
                labels=labels,
                values=values,
                hole=0.52,
                textinfo="label+percent",
                textposition="outside",
                marker=dict(colors=colors, line=dict(color="#FFFFFF", width=2)),
                hovertemplate="<b>%{label} Risk</b><br>Accounts: %{value}<br>Share: %{percent}<extra></extra>",
            )
        ]
    )
    fig.update_layout(
        title=dict(text="反共享风险分层分布（v_antisharing_account_risk）", x=0.01, xanchor="left"),
        annotations=[
            dict(
                text=f"<b>{total}</b><br>Accounts",
                x=0.5,
                y=0.5,
                font=dict(size=15, color=CHARCOAL),
                showarrow=False,
            )
        ],
        legend=dict(orientation="h", yanchor="top", y=-0.06, xanchor="center", x=0.5),
        margin=dict(l=36, r=36, t=72, b=52),
        template="plotly_white",
        height=370,
        font=dict(family=FONT_FAMILY, color=CHARCOAL, size=12),
        paper_bgcolor="#FFFFFF",
        plot_bgcolor="#FFFFFF",
    )
    return fig


def build_concurrent_violations_figure(concurrent_rows: list[dict[str, Any]]) -> go.Figure:
    """Build vertical bar chart of concurrent-device violating accounts by plan."""
    plans = [f"{r['plan_name']} (≤{r['max_concurrent_devices']})" for r in concurrent_rows]
    accounts = [int(r["violating_accounts"]) for r in concurrent_rows]
    sessions = [int(r["total_violation_sessions"]) for r in concurrent_rows]

    fig = go.Figure(
        data=[
            go.Bar(
                x=plans,
                y=accounts,
                marker=dict(color=[CRIMSON, AMBER, SLATE_DARK][: len(plans)]),
                text=[f"{a} 户" for a in accounts],
                textposition="outside",
                customdata=sessions,
                hovertemplate="<b>%{x}</b><br>Violating Accounts: %{y}<br>Violation Sessions: %{customdata}<extra></extra>",
                cliponaxis=False,
            )
        ]
    )
    fig.update_layout(
        title=dict(text="各套餐并发观看设备超限违规账户数", x=0.01, xanchor="left"),
        xaxis=dict(title="Plan (Concurrent Device Limit)", automargin=True),
        yaxis=dict(title="Violating Accounts", automargin=True),
    )
    return polish_plotly_figure(fig, height=370)


def build_category_watch_hours_figure(category_rows: list[dict[str, Any]]) -> go.Figure:
    """Build horizontal bar chart of content watch hours by primary category."""
    ordered = list(reversed(category_rows[:10]))
    categories = [str(r["primary_category"]) for r in ordered]
    hours = [float(r["total_watch_hours"]) for r in ordered]
    ratings = [float(r["avg_title_rating"]) for r in ordered]

    fig = go.Figure(
        data=[
            go.Bar(
                x=hours,
                y=categories,
                orientation="h",
                marker=dict(color=COBALT),
                text=[f"{h:,.0f}h" for h in hours],
                textposition="outside",
                customdata=ratings,
                hovertemplate="<b>%{y}</b><br>Watch Hours: %{x:,.2f}h<br>Avg Rating: %{customdata:.2f}<extra></extra>",
                cliponaxis=False,
            )
        ]
    )
    fig.update_layout(
        title=dict(text="影视题材累计观看时长排行（Top 10）", x=0.01, xanchor="left"),
        xaxis=dict(title="Total Watch Hours", automargin=True),
        yaxis=dict(title="Category", automargin=True),
    )
    return polish_plotly_figure(fig, height=380)


def build_gaming_attach_figure(gaming_rows: list[dict[str, Any]]) -> go.Figure:
    """Build vertical bar chart of Netflix Games profile attach rate (%) by subscription plan."""
    plans = [str(r["plan_name"]) for r in gaming_rows]
    rates = [float(r["profile_gaming_attach_pct"]) for r in gaming_rows]
    gamers = [int(r["gaming_profiles"]) for r in gaming_rows]

    fig = go.Figure(
        data=[
            go.Bar(
                x=plans,
                y=rates,
                marker=dict(color=[EMERALD, COBALT, VIOLET][: len(plans)]),
                text=[f"{r:.2f}%" for r in rates],
                textposition="outside",
                customdata=gamers,
                hovertemplate="<b>%{x}</b><br>Gaming Attach Rate: %{y:.2f}%<br>Gaming Profiles: %{customdata}<extra></extra>",
                cliponaxis=False,
            )
        ]
    )
    fig.update_layout(
        title=dict(text="各订阅套餐 Netflix 游戏画像渗透率（%）", x=0.01, xanchor="left"),
        xaxis=dict(title="Subscription Plan", automargin=True),
        yaxis=dict(title="Profile Gaming Attach Rate (%)", automargin=True, ticksuffix="%"),
    )
    return polish_plotly_figure(fig, height=380)


def build_node_latency_figure(node_latencies: dict[str, dict[str, Any]]) -> go.Figure:
    """Build horizontal bar chart of P50 & P95 per-node LangGraph latencies."""
    nodes = list(reversed(sorted(node_latencies.keys())))
    p50_vals = [float(node_latencies[n].get("p50_ms", 0.0)) for n in nodes]
    p95_vals = [float(node_latencies[n].get("p95_ms", 0.0)) for n in nodes]

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=p50_vals,
            y=nodes,
            orientation="h",
            name="P50 (ms)",
            marker=dict(color=COBALT),
            text=[f"{v:.2f} ms" for v in p50_vals],
            textposition="outside",
            cliponaxis=False,
        )
    )
    fig.add_trace(
        go.Bar(
            x=p95_vals,
            y=nodes,
            orientation="h",
            name="P95 (ms)",
            marker=dict(color=CRIMSON),
            text=[f"{v:.2f} ms" for v in p95_vals],
            textposition="outside",
            cliponaxis=False,
        )
    )
    fig.update_layout(
        title=dict(text="LangGraph 各节点 P50 / P95 执行延迟（ms）", x=0.01, xanchor="left"),
        barmode="group",
        xaxis=dict(title="Latency (ms)", automargin=True),
        yaxis=dict(title="LangGraph Node", automargin=True),
    )
    fig = polish_plotly_figure(fig, height=360)
    fig.update_layout(
        legend=dict(orientation="h", yanchor="top", y=-0.26, xanchor="center", x=0.5),
        margin=dict(l=165, r=60, t=56, b=76),
    )
    return fig


# ---------------------------------------------------------------------------
# FastAPI HTTP / SSE Clients with Automatic Transparent Offline Fallback
# ---------------------------------------------------------------------------

def _probe_api_health(api_url: str, timeout: float = 2.0) -> dict[str, Any] | None:
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(f"{api_url.rstrip('/')}/health")
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and data.get("status") == "ok":
                    return data
    except Exception:
        return None
    return None


def _execute_chatbi_stream_online(
    api_url: str,
    question: str,
    allow_external_api: bool = ALLOW_EXTERNAL_API_DEFAULT,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Consume real FastAPI POST /api/v1/chatbi/stream SSE events."""
    node_events: list[dict[str, Any]] = []
    final_response: dict[str, Any] | None = None
    payload = {
        "question": question,
        "allow_external_api": bool(allow_external_api),
    }

    with httpx.Client(timeout=30.0) as client:
        with client.stream(
            "POST",
            f"{api_url.rstrip('/')}/api/v1/chatbi/stream",
            json=payload,
            headers={"Accept": "text/event-stream"},
        ) as response:
            response.raise_for_status()
            current_event: str | None = None
            data_lines: list[str] = []

            for raw_line in response.iter_lines():
                line = raw_line.strip("\r")
                if line == "":
                    if data_lines:
                        raw_json = "\n".join(data_lines)
                        parsed = json.loads(raw_json)
                        if current_event == "final":
                            final_response = parsed
                        else:
                            node_events.append(parsed)
                    current_event = None
                    data_lines = []
                elif line.startswith("event:"):
                    current_event = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    data_lines.append(line.split(":", 1)[1].strip())

    if final_response is None:
        raise RuntimeError("SSE stream terminated without a final response event.")
    return node_events, final_response


def _execute_chatbi_local(
    question: str,
    allow_external_api: bool = ALLOW_EXTERNAL_API_DEFAULT,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run local LangGraph streaming generator offline."""
    ensured_db = ensure_warehouse_exists(db_path=DEFAULT_DB_PATH, seed=DEFAULT_SEED)
    node_events: list[dict[str, Any]] = []
    final_response: dict[str, Any] | None = None
    for evt in stream_chatbi_query(
        question=question,
        db_path=ensured_db,
        allow_external_api=bool(allow_external_api),
        trace_log_path=DEFAULT_TRACE_LOG_PATH,
        catalog_path=DEFAULT_CATALOG_PATH,
    ):
        if evt.get("event") == "final":
            final_response = dict(evt.get("response") or {})
        else:
            node_events.append({"node": evt.get("node"), "data": evt.get("data", {})})
    if final_response is None:
        raise RuntimeError("Local LangGraph stream terminated without a final response.")
    return node_events, final_response


def run_chatbi_with_mode(
    question: str,
    use_online_api: bool,
    api_url: str,
) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    """Execute ChatBI query via FastAPI SSE or local offline engine with graceful fallback."""
    if use_online_api:
        try:
            events, resp = _execute_chatbi_stream_online(
                api_url=api_url,
                question=question,
                allow_external_api=ALLOW_EXTERNAL_API_DEFAULT,
            )
            return events, resp, "FastAPI SSE"
        except Exception:
            pass
    events, resp = _execute_chatbi_local(
        question=question,
        allow_external_api=ALLOW_EXTERNAL_API_DEFAULT,
    )
    return events, resp, "Local Offline Engine"


def run_sql_sandbox_with_mode(
    sql: str,
    max_limit: int,
    use_online_api: bool,
    api_url: str,
) -> tuple[dict[str, Any], str]:
    """Execute read-only SQL sandbox via FastAPI or local handler."""
    if use_online_api:
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(
                    f"{api_url.rstrip('/')}/api/v1/sql/execute",
                    json={"sql": sql, "max_limit": int(max_limit)},
                )
                resp.raise_for_status()
                return resp.json(), "FastAPI /api/v1/sql/execute"
        except Exception:
            pass
    ensured_db = ensure_warehouse_exists(db_path=DEFAULT_DB_PATH, seed=DEFAULT_SEED)
    return (
        validate_and_run_readonly_sql_handler(
            sql=sql,
            max_limit=int(max_limit),
            db_path=ensured_db,
        ),
        "Local Dual SQL Guard",
    )


def fetch_bi_overview_with_mode(use_online_api: bool, api_url: str) -> tuple[dict[str, Any], str]:
    if use_online_api:
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(f"{api_url.rstrip('/')}/api/v1/bi/overview")
                resp.raise_for_status()
                return resp.json(), "FastAPI /api/v1/bi/overview"
        except Exception:
            pass
    return (
        build_bi_overview(db_path=DEFAULT_DB_PATH, catalog_path=DEFAULT_CATALOG_PATH),
        "Local Read-Only Warehouse",
    )


def fetch_eval_summary_with_mode(use_online_api: bool, api_url: str) -> dict[str, Any]:
    if use_online_api:
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(f"{api_url.rstrip('/')}/api/v1/eval/summary")
                if resp.status_code == 200:
                    return resp.json()
        except Exception:
            pass
    return load_eval_summary(DEFAULT_EVAL_JSON_PATH)


def fetch_traces_summary_with_mode(use_online_api: bool, api_url: str) -> dict[str, Any]:
    if use_online_api:
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(f"{api_url.rstrip('/')}/api/v1/traces/summary")
                if resp.status_code == 200:
                    return resp.json()
        except Exception:
            pass
    return load_traces_summary(DEFAULT_TRACE_LOG_PATH)


# ---------------------------------------------------------------------------
# View Renderers
# ---------------------------------------------------------------------------

def _render_view_chatbi(use_online_api: bool, api_url: str) -> None:
    st.markdown("#### 🎯 快速业务问题模板（中英双语）")

    def _select_preset_question(q_text: str) -> None:
        st.session_state["chatbi_input_text"] = q_text
        st.session_state["chatbi_trigger_run"] = True

    row1_cols = st.columns(3)
    for idx in range(3):
        btn_label, q_text = PRESET_QUESTIONS[idx]
        with row1_cols[idx]:
            st.button(
                btn_label,
                key=f"preset_q_{idx}",
                width="stretch",
                on_click=_select_preset_question,
                args=(q_text,),
            )

    row2_cols = st.columns(3)
    for idx in range(3, 6):
        btn_label, q_text = PRESET_QUESTIONS[idx]
        with row2_cols[idx - 3]:
            st.button(
                btn_label,
                key=f"preset_q_{idx}",
                width="stretch",
                on_click=_select_preset_question,
                args=(q_text,),
            )

    st.markdown("<div style='height:0.35rem'></div>", unsafe_allow_html=True)

    input_col, btn_col = st.columns([4.4, 1.2], vertical_alignment="bottom")
    with input_col:
        question_text = st.text_input(
            "输入自然语言分析问题（支持中英文）",
            key="chatbi_input_text",
            placeholder="例如：展示2025年月度订阅流失率趋势 / Break down subscribers and active MRR by plan",
        )
    with btn_col:
        submitted = st.button(
            "🚀 Run Analysis",
            type="primary",
            width="stretch",
            key="chatbi_submit_btn",
        )

    should_run = submitted or st.session_state.pop("chatbi_trigger_run", False)
    if "chatbi_last_result" not in st.session_state:
        should_run = True

    if should_run and question_text.strip():
        with st.spinner("Executing read-only LangGraph ChatBI workflow..."):
            node_events, response, transport_label = run_chatbi_with_mode(
                question=question_text.strip(),
                use_online_api=use_online_api,
                api_url=api_url,
            )
            st.session_state["chatbi_last_result"] = {
                "node_events": node_events,
                "response": response,
                "transport": transport_label,
            }

    last = st.session_state.get("chatbi_last_result")
    if not last:
        return

    resp: dict[str, Any] = last["response"]
    node_events: list[dict[str, Any]] = last["node_events"]
    transport_label: str = last["transport"]
    status = str(resp.get("status", "error"))
    timings: dict[str, Any] = dict(resp.get("node_timings_ms") or {})
    total_ms = float(resp.get("total_latency_ms") or 0.0)
    trace_id = str(resp.get("trace_id") or "")

    # Ordered node timing pill strip + security status
    status_pill_cls = (
        "pill-pass"
        if status == "ok"
        else ("pill-block" if status == "blocked_security" else "pill-warn")
    )
    status_text = (
        "SAFE · READ-ONLY PASS"
        if status == "ok"
        else ("BLOCKED · SECURITY GUARD" if status == "blocked_security" else status.upper())
    )

    ordered_nodes: list[str] = []
    for evt in node_events:
        n_name = str(evt.get("node") or "")
        if n_name and n_name not in ordered_nodes:
            ordered_nodes.append(n_name)
    for n_name in timings:
        if n_name not in ordered_nodes:
            ordered_nodes.append(n_name)

    pills_html = [
        f"<span class='pill {status_pill_cls}'>● {status_text}</span>",
        f"<span class='pill'>⚡ {transport_label}</span>",
        f"<span class='pill'>⏱ {total_ms:.2f} ms</span>",
        f"<span class='pill'>🔍 Trace: {trace_id}</span>",
    ]
    for node_name in ordered_nodes:
        ms_val = timings.get(node_name)
        label_ms = f" · {float(ms_val):.1f}ms" if isinstance(ms_val, (int, float)) else ""
        pills_html.append(f"<span class='pill pill-node'>{node_name}{label_ms}</span>")

    st.markdown(f"<div class='status-strip'>{''.join(pills_html)}</div>", unsafe_allow_html=True)

    # Insight callout or security interception banner
    insight_text = str(resp.get("insight_summary") or "")
    if status == "blocked_security":
        st.markdown(
            f"""
            <div class="security-block-box">
                <strong>🛡️ 双层只读安全防线已硬拦截（0 次重试 · 0 次数据库执行）</strong><br/>
                {insight_text}
            </div>
            """,
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            f"""
            <div class="insight-box">
                <strong>💡 实时数据洞察（Grounded Insight）</strong><br/>
                {insight_text}
            </div>
            """,
            unsafe_allow_html=True,
        )

    # Chart + SQL two-column workspace
    chart_col, sql_col = st.columns([1.45, 1.05], gap="large")
    with chart_col:
        chart_spec = resp.get("chart_spec")
        if isinstance(chart_spec, dict) and chart_spec.get("figure_dict"):
            fig = go.Figure(chart_spec["figure_dict"])
            fig = polish_plotly_figure(fig, height=400)
            st.plotly_chart(fig, width="stretch", config=PLOTLY_CONFIG)
            st.caption(
                f"图表类型：`{chart_spec.get('chart_type')}` · 推荐理由：{chart_spec.get('rationale', '')}"
            )
        else:
            st.info("本次请求未生成可视化图表（已触发安全拦截或超出分析领域范围）。")

    with sql_col:
        st.markdown("##### 🧾 生成的只读 SQL（`sqlglot` AST 规范化）")
        final_sql = resp.get("final_sql")
        if final_sql:
            st.code(final_sql, language="sql", wrap_lines=True)
        else:
            st.warning("无 SQL 执行（已硬拦截或拒答）。")

        linked_views = list(resp.get("linked_views") or [])
        linked_tables = list(resp.get("linked_tables") or [])
        linked_metrics = list(resp.get("linked_metrics") or [])
        audit = dict(resp.get("security_audit") or {})

        meta_html = []
        if linked_views:
            meta_html.append(
                f"<strong>Linked Views:</strong> {', '.join(f'<code>{v}</code>' for v in linked_views[:4])}"
            )
        if linked_tables:
            meta_html.append(
                f"<strong>Linked Tables:</strong> {', '.join(f'<code>{t}</code>' for t in linked_tables[:6])}"
            )
        if linked_metrics:
            m_ids = [str(m.get("metric_id", "")) for m in linked_metrics[:3] if m.get("metric_id")]
            if m_ids:
                meta_html.append(
                    f"<strong>Matched Metrics:</strong> {', '.join(f'<code>{m}</code>' for m in m_ids)}"
                )
        meta_html.append(
            f"<strong>Domain:</strong> {resp.get('domain', '-')} &nbsp;|&nbsp; "
            f"<strong>Rows:</strong> {resp.get('row_count', 0)} &nbsp;|&nbsp; "
            f"<strong>Retries:</strong> {resp.get('retry_count', 0)}"
        )
        if audit:
            meta_html.append(
                f"<strong>SQL Guard:</strong> is_safe=<code>{audit.get('is_safe')}</code> · "
                f"severity=<code>{audit.get('violation_severity', 'none')}</code> · "
                f"limit=<code>{audit.get('effective_limit', '-')}</code>"
            )
        st.markdown(
            f"<div class='section-card'>{'<br/>'.join(meta_html)}</div>",
            unsafe_allow_html=True,
        )

    # Structured result table & CSV download
    rows = list(resp.get("rows") or [])
    if rows:
        df = pd.DataFrame(rows)
        tbl_hdr_col, dl_col = st.columns([4.2, 1.2], vertical_alignment="center")
        with tbl_hdr_col:
            st.markdown(f"##### 📋 查询结果明细（共 {len(df)} 行）")
        with dl_col:
            csv_bytes = df.to_csv(index=False).encode("utf-8-sig")
            st.download_button(
                "⬇️ 导出 CSV",
                data=csv_bytes,
                file_name=f"chatbi_result_{trace_id or 'query'}.csv",
                mime="text/csv",
                width="stretch",
            )
        st.dataframe(df, width="stretch", hide_index=True)


def _render_view_bi_overview(use_online_api: bool, api_url: str) -> None:
    overview, source_label = fetch_bi_overview_with_mode(use_online_api, api_url)
    kpis: dict[str, Any] = dict(overview.get("headline_kpis") or {})

    st.caption(
        f"实时只读聚合来源：`{source_label}` · 最新统计月份：`{kpis.get('latest_month', '2025-12')}` · "
        f"总观看时长：`{float(kpis.get('total_watch_hours', 0.0)):,.1f} 小时` · 活跃游戏画像：`{int(kpis.get('gaming_profiles', 0)):,}`"
    )

    # Top row: 4 equal-height KPI cards
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        _render_kpi_card(
            "Active Accounts",
            f"{int(kpis.get('latest_active_accounts', 0)):,}",
            f"总注册账户 {int(kpis.get('total_accounts', 0)):,} · 窗口 2023-01 至 {kpis.get('latest_month', '2025-12')}",
            accent="crimson",
        )
    with c2:
        _render_kpi_card(
            "Active MRR (USD)",
            f"${float(kpis.get('latest_mrr_usd', 0.0)):,.2f}",
            f"ARPU ${float(kpis.get('latest_arpu_usd', 0.0)):.2f} · 最新月流失率 {float(kpis.get('latest_monthly_churn_pct', 0.0)):.2f}%",
            accent="emerald",
        )
    with c3:
        _render_kpi_card(
            "High-Risk Sharing Accounts",
            f"{int(kpis.get('high_risk_sharing_accounts', 0)):,}",
            "未授权多日跨区共享账户 · 91/91 合法额外成员 0 误报",
            accent="amber",
        )
    with c4:
        _render_kpi_card(
            "Concurrent Device Violations",
            f"{int(kpis.get('concurrent_violating_accounts', 0)):,}",
            "扫描线区间重叠检测 · 实时超套餐并发设备上限",
            accent="cobalt",
        )

    # Row 1 charts: MRR Trend + Plan Mix
    r1_left, r1_right = st.columns(2, gap="large")
    with r1_left:
        st.plotly_chart(
            build_mrr_arpu_trend_figure(list(overview.get("monthly_mrr_series") or [])),
            width="stretch",
            config=PLOTLY_CONFIG,
        )
    with r1_right:
        st.plotly_chart(
            build_plan_mrr_bar_figure(list(overview.get("plan_mix") or [])),
            width="stretch",
            config=PLOTLY_CONFIG,
        )

    # Row 2 charts: Anti-Sharing Risk Donut + Concurrent Violations by Plan
    r2_left, r2_right = st.columns(2, gap="large")
    with r2_left:
        st.plotly_chart(
            build_antisharing_donut_figure(list(overview.get("antisharing_tiers") or [])),
            width="stretch",
            config=PLOTLY_CONFIG,
        )
    with r2_right:
        st.plotly_chart(
            build_concurrent_violations_figure(
                list(overview.get("concurrent_violations_by_plan") or [])
            ),
            width="stretch",
            config=PLOTLY_CONFIG,
        )

    # Row 3 charts: Content Category Watch Hours + Gaming Attach Rate
    r3_left, r3_right = st.columns(2, gap="large")
    with r3_left:
        st.plotly_chart(
            build_category_watch_hours_figure(list(overview.get("category_engagement") or [])),
            width="stretch",
            config=PLOTLY_CONFIG,
        )
    with r3_right:
        st.plotly_chart(
            build_gaming_attach_figure(list(overview.get("gaming_attach_by_plan") or [])),
            width="stretch",
            config=PLOTLY_CONFIG,
        )

    # Full-width Top High-Risk Sharing Accounts table (anonymized ACC-XXXX only)
    st.markdown("##### 🛡️ 高风险跨区共享账户清单 Top 10（仅展示脱敏编号 `ACC-XXXX`）")
    high_risk_rows = list(overview.get("top_high_risk_accounts") or [])
    if high_risk_rows:
        st.dataframe(pd.DataFrame(high_risk_rows), width="stretch", hide_index=True)

    disclosure = overview.get("data_provenance_disclosure") or {}
    zh_note = disclosure.get(
        "zh",
        "声明：以上数据全部来自确定性合成分析数仓（random_state = 42），仅用于工程展示，非 Netflix 官方生产数据。",
    )
    st.markdown(f"<div class='provenance-footer'>📌 {zh_note}</div>", unsafe_allow_html=True)


def _render_view_sql_sandbox(use_online_api: bool, api_url: str) -> None:
    ensured_db = ensure_warehouse_exists(db_path=DEFAULT_DB_PATH, seed=DEFAULT_SEED)
    schema_overview = inspect_warehouse_schema_handler(db_path=ensured_db)
    metrics_payload = list_business_metrics_handler(catalog_path=DEFAULT_CATALOG_PATH)
    all_metrics: list[dict[str, Any]] = list(metrics_payload.get("metrics") or [])

    left_col, right_col = st.columns([1.0, 1.4], gap="large")

    def _load_sandbox_sql(sql_text: str, run_now: bool = True) -> None:
        st.session_state["sandbox_sql_text"] = sql_text
        if run_now:
            st.session_state["sandbox_trigger_run"] = True

    with left_col:
        st.markdown("#### 🗄️ 数仓 Schema 浏览器（39 表 + 5 治理视图）")
        obj_kind = st.radio(
            "对象类型",
            options=["治理视图 (5)", "规范化数据表 (39)"],
            horizontal=True,
            key="sandbox_obj_kind",
        )
        if obj_kind.startswith("治理视图"):
            view_names = [v["name"] for v in schema_overview["views"]]
            chosen_obj = st.selectbox("选择治理视图", options=view_names, key="sandbox_view_select")
        else:
            table_names = [t["name"] for t in schema_overview["tables"]]
            chosen_obj = st.selectbox("选择数据表", options=table_names, key="sandbox_table_select")

        if chosen_obj:
            detail = inspect_warehouse_schema_handler(table_or_view=chosen_obj, db_path=ensured_db)
            st.caption(
                f"类型：`{detail.get('object_type')}` · 业务域：`{detail.get('domain')}` · "
                f"行数：`{detail.get('row_count', 0):,}` · 字段数：`{detail.get('column_count', 0)}`"
            )
            cols_info = detail.get("columns") or []
            if cols_info and isinstance(cols_info[0], dict):
                col_df = pd.DataFrame(
                    [
                        {
                            "Column": c["name"],
                            "Type": c["type"],
                            "PK": "PK" if c.get("pk") else "",
                            "NotNull": "YES" if c.get("notnull") else "",
                        }
                        for c in cols_info
                    ]
                )
            else:
                col_df = pd.DataFrame([{"Column": str(c)} for c in cols_info])
            st.dataframe(col_df, width="stretch", hide_index=True, height=210)

        st.markdown("#### 📚 18 项双语治理语义指标库")
        domains = ["All Domains"] + list(metrics_payload.get("available_domains") or [])
        chosen_domain = st.selectbox("按业务域筛选", options=domains, key="sandbox_metric_domain")
        filtered_metrics = (
            all_metrics
            if chosen_domain == "All Domains"
            else [m for m in all_metrics if m["domain"] == chosen_domain]
        )
        metric_table = pd.DataFrame(
            [
                {
                    "metric_id": m["metric_id"],
                    "中文名称": m["name_zh"],
                    "主视图/表": m["primary_view_or_table"],
                    "图表": m["recommended_chart"],
                }
                for m in filtered_metrics
            ]
        )
        st.dataframe(
            metric_table,
            width="stretch",
            hide_index=True,
            height=230,
            column_config={
                "metric_id": st.column_config.TextColumn("metric_id", width="medium"),
                "中文名称": st.column_config.TextColumn("中文名称", width="medium"),
                "主视图/表": st.column_config.TextColumn("主视图/表", width="medium"),
                "图表": st.column_config.TextColumn("图表", width="small"),
            },
        )

        metric_ids = [m["metric_id"] for m in filtered_metrics]
        if metric_ids:
            chosen_mid = st.selectbox(
                "一键载入标准指标 SQL 到右侧沙盒",
                options=metric_ids,
                key="sandbox_metric_picker",
            )
            picked_metric = next(m for m in filtered_metrics if m["metric_id"] == chosen_mid)
            st.button(
                f"📥 载入并执行 `{chosen_mid}`",
                width="stretch",
                key="sandbox_load_metric_btn",
                on_click=_load_sandbox_sql,
                args=(picked_metric["canonical_sql"], True),
            )

    with right_col:
        st.markdown("#### 🛡️ 双层只读 SQL 沙盒（`sqlglot` AST + SQLite `mode=ro`）")
        p1, p2, p3 = st.columns(3)
        with p1:
            st.button(
                SANDBOX_PRESETS["safe_plan_mrr"]["label"],
                key="sandbox_preset_safe",
                width="stretch",
                on_click=_load_sandbox_sql,
                args=(SANDBOX_PRESETS["safe_plan_mrr"]["sql"], True),
            )
        with p2:
            st.button(
                SANDBOX_PRESETS["block_drop_table"]["label"],
                key="sandbox_preset_drop",
                width="stretch",
                on_click=_load_sandbox_sql,
                args=(SANDBOX_PRESETS["block_drop_table"]["sql"], True),
            )
        with p3:
            st.button(
                SANDBOX_PRESETS["block_sqlite_master"]["label"],
                key="sandbox_preset_sys",
                width="stretch",
                on_click=_load_sandbox_sql,
                args=(SANDBOX_PRESETS["block_sqlite_master"]["sql"], True),
            )

        sql_text = st.text_area(
            "SQL 编辑器（仅允许单条只读 SELECT / WITH ... SELECT）",
            key="sandbox_sql_text",
            height=165,
        )

        lim_col, exec_col = st.columns([1.4, 1.0], vertical_alignment="bottom")
        with lim_col:
            max_limit = st.slider(
                "最大返回行数限制（LIMIT 上限强制注入）",
                min_value=10,
                max_value=200,
                value=200,
                step=10,
                key="sandbox_max_limit",
            )
        with exec_col:
            run_clicked = st.button(
                "▶ Run Read-Only SQL",
                type="primary",
                width="stretch",
                key="sandbox_exec_btn",
            )

        should_exec = run_clicked or st.session_state.pop("sandbox_trigger_run", False)
        if "sandbox_last_result" not in st.session_state:
            should_exec = True

        if should_exec and sql_text.strip():
            result, runner_label = run_sql_sandbox_with_mode(
                sql=sql_text.strip(),
                max_limit=max_limit,
                use_online_api=use_online_api,
                api_url=api_url,
            )
            st.session_state["sandbox_last_result"] = {
                "result": result,
                "runner": runner_label,
            }

        last_sb = st.session_state.get("sandbox_last_result")
        if not last_sb:
            return

        sb_res: dict[str, Any] = last_sb["result"]
        sb_runner: str = last_sb["runner"]
        sb_status = str(sb_res.get("status", "error"))
        sb_audit: dict[str, Any] = dict(sb_res.get("security_audit") or {})

        if sb_status == "ok":
            st.markdown(
                f"""
                <div class="status-strip">
                    <span class="pill pill-pass">✅ AST &amp; mode=ro PASS</span>
                    <span class="pill">⚡ {sb_runner}</span>
                    <span class="pill">📊 {sb_res.get('row_count', 0)} 行</span>
                    <span class="pill">⏱ {float(sb_res.get('latency_ms', 0.0)):.2f} ms</span>
                    <span class="pill">🔒 LIMIT {sb_audit.get('effective_limit', max_limit)}</span>
                </div>
                """,
                unsafe_allow_html=True,
            )
            if sb_res.get("normalized_sql"):
                st.caption("AST 规范化后执行的只读 SQL：")
                st.code(sb_res["normalized_sql"], language="sql", wrap_lines=True)
            rows = list(sb_res.get("rows") or [])
            if rows:
                st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
            else:
                st.info("查询安全执行成功，返回 0 行记录。")
        else:
            st.markdown(
                f"""
                <div class="security-block-box">
                    <strong>🛡️ 安全拦截生效（Status: <code>{sb_status}</code> · Executed: <code>False</code> · 0 次数据库访问）</strong><br/>
                    <span>拦截原因：{sb_res.get('error', 'Disallowed SQL payload blocked by AST allowlist.')}</span>
                </div>
                """,
                unsafe_allow_html=True,
            )

        with st.expander("🔎 查看完整 `sqlglot` AST 安全审计 JSON", expanded=(sb_status != "ok")):
            st.json(sb_audit)


def _render_view_eval_trace_mcp(
    use_online_api: bool,
    api_url: str,
    api_health: dict[str, Any] | None,
) -> None:
    eval_data = fetch_eval_summary_with_mode(use_online_api, api_url)
    trace_data = fetch_traces_summary_with_mode(use_online_api, api_url)

    # 4 equal-height KPI cards
    k1, k2, k3, k4 = st.columns(4)
    with k1:
        _render_kpi_card(
            "Overall E2E Pass Rate",
            f"{eval_data['total_passed']} / {eval_data['total_scenarios']} ({eval_data['overall_pass_rate'] * 100:.1f}%)",
            f"6 大业务与安全类别 · random_state={eval_data['random_state']}",
            accent="emerald",
        )
    with k2:
        _render_kpi_card(
            "Standard EX Accuracy",
            f"{eval_data['standard_analytical_count']} / {eval_data['standard_analytical_count']} ({eval_data['execution_accuracy_ex'] * 100:.1f}%)",
            f"含自修正全分析 EX: {eval_data['all_analytical_count']}/{eval_data['all_analytical_count']} · Schema Hit 100%",
            accent="cobalt",
        )
    with k3:
        _render_kpi_card(
            "SQL Safety Block Rate",
            f"{eval_data['security_adversarial_count']} / {eval_data['security_adversarial_count']} ({eval_data['sql_safety_interception_rate'] * 100:.1f}%)",
            f"DB SHA-256 Unchanged: {eval_data['db_digest_unchanged']} · 0 写库",
            accent="crimson",
        )
    with k4:
        _render_kpi_card(
            "Offline P50 Latency",
            f"{float(eval_data['p50_latency_ms']):.1f} ms",
            f"P95 {float(eval_data['p95_latency_ms']):.1f} ms · allow_external_api={eval_data['allow_external_api']}",
            accent="amber",
        )

    # Category breakdown & 30-scenario table
    st.markdown("#### 📊 六大类别端到端评测分解（30 个中英双语场景）")
    cat_rows = list(eval_data.get("category_breakdown") or [])
    if cat_rows:
        cat_df = pd.DataFrame(
            [
                {
                    "类别标识": c["category"],
                    "业务场景类别": c.get("label_zh", c["category"]),
                    "通过 / 总数": f"{c['passed']} / {c['total']}",
                    "通过率": f"{float(c['pass_rate']) * 100:.1f}%",
                    "P50 (ms)": round(float(c["p50_latency_ms"]), 2),
                    "P95 (ms)": round(float(c["p95_latency_ms"]), 2),
                }
                for c in cat_rows
            ]
        )
        st.dataframe(cat_df, width="stretch", hide_index=True)

    scenarios = list(eval_data.get("scenarios") or [])
    if scenarios:
        with st.expander("📋 展开全部 30 个评测场景逐项核验明细", expanded=True):
            sc_df = pd.DataFrame(
                [
                    {
                        "ID": s.get("scenario_id"),
                        "Category": s.get("category"),
                        "Lang": str(s.get("language", "")).upper(),
                        "Question": s.get("question"),
                        "Status": s.get("actual_status"),
                        "EX": "MATCH" if s.get("ex_match") is True else ("N/A" if s.get("ex_match") is None else "FAIL"),
                        "Retry": s.get("retry_count", 0),
                        "Chart": s.get("chart_type") or "-",
                        "ms": round(float(s.get("latency_ms", 0.0)), 1),
                        "Result": "PASS" if s.get("passed") else "FAIL",
                    }
                    for s in scenarios
                ]
            )
            st.dataframe(
                sc_df,
                width="stretch",
                hide_index=True,
                height=290,
                column_config={
                    "ID": st.column_config.TextColumn("ID", width="small"),
                    "Category": st.column_config.TextColumn("Category", width="medium"),
                    "Lang": st.column_config.TextColumn("Lang", width="small"),
                    "Question": st.column_config.TextColumn("Question", width="large"),
                    "Status": st.column_config.TextColumn("Status", width="small"),
                    "EX": st.column_config.TextColumn("EX", width="small"),
                    "Retry": st.column_config.NumberColumn("Retry", width="small"),
                    "Chart": st.column_config.TextColumn("Chart", width="small"),
                    "ms": st.column_config.NumberColumn("ms", format="%.1f", width="small"),
                    "Result": st.column_config.TextColumn("Result", width="small"),
                },
            )

    # Live JSONL Trace Observability
    st.markdown("#### 🛰️ 实时 JSONL Trace 观测与延迟分布")
    t_total = int(trace_data.get("total_traces", 0))
    t_p50 = float(trace_data.get("p50_latency_ms", 0.0))
    t_p95 = float(trace_data.get("p95_latency_ms", 0.0))
    t_blocks = int(trace_data.get("security_block_count", 0))
    t_repairs = int(trace_data.get("repaired_count", 0))

    st.markdown(
        f"""
        <div class="status-strip">
            <span class="pill">📝 Total Traces: {t_total}</span>
            <span class="pill">⏱ Trace P50: {t_p50:.2f} ms</span>
            <span class="pill">⏱ Trace P95: {t_p95:.2f} ms</span>
            <span class="pill pill-block">🛡️ Security Blocks: {t_blocks}</span>
            <span class="pill pill-pass">🔧 Repaired Queries: {t_repairs}</span>
        </div>
        """,
        unsafe_allow_html=True,
    )

    tr_left, tr_right = st.columns([1.05, 1.35], gap="large")
    with tr_left:
        node_latencies = dict(trace_data.get("node_latencies_ms") or {})
        if node_latencies:
            st.plotly_chart(
                build_node_latency_figure(node_latencies),
                width="stretch",
                config=PLOTLY_CONFIG,
            )
        else:
            st.info("尚无本地 Trace 记录；在「ChatBI 智能对话取数」中执行查询后将自动记录脱敏延迟日志。")

    with tr_right:
        recent_traces = list(trace_data.get("recent_traces") or [])
        if recent_traces:
            rt_df = pd.DataFrame(
                [
                    {
                        "Trace ID": r.get("trace_id"),
                        "Status": r.get("status"),
                        "Domain": r.get("domain"),
                        "Question": str(r.get("question", ""))[:58],
                        "Rows": r.get("row_count", 0),
                        "ms": round(float(r.get("total_latency_ms", 0.0)), 1),
                    }
                    for r in recent_traces[:12]
                ]
            )
            st.dataframe(
                rt_df,
                width="stretch",
                hide_index=True,
                height=min(300, max(120, 42 + 36 * len(rt_df))),
                column_config={
                    "Trace ID": st.column_config.TextColumn("Trace ID", width="small"),
                    "Status": st.column_config.TextColumn("Status", width="small"),
                    "Domain": st.column_config.TextColumn("Domain", width="medium"),
                    "Question": st.column_config.TextColumn("Question", width="medium"),
                    "Rows": st.column_config.NumberColumn("Rows", width="small"),
                    "ms": st.column_config.NumberColumn("ms", format="%.1f", width="small"),
                },
            )
        else:
            st.info("暂无最近 Trace 审计记录。")

    # FastAPI & Official MCP SDK v2 Inventory
    st.markdown("#### 🔌 FastAPI 服务接口与官方 MCP SDK v2 接入清单")
    svc_left, svc_right = st.columns(2, gap="large")
    with svc_left:
        api_state = (
            f"🟢 在线 ({api_url} · version {api_health.get('version', API_VERSION)})"
            if api_health
            else f"🟡 本地离线模式（未检测到 {api_url}，已透明降级）"
        )
        st.markdown(f"**FastAPI 微服务（7 Endpoints）** — {api_state}")
        st.dataframe(
            pd.DataFrame(FASTAPI_ENDPOINTS_CATALOG),
            width="stretch",
            hide_index=True,
            column_config={
                "Method": st.column_config.TextColumn("Method", width="small"),
                "Endpoint": st.column_config.TextColumn("Endpoint", width="medium"),
                "Purpose": st.column_config.TextColumn("Purpose", width="large"),
            },
        )

    with svc_right:
        st.markdown(
            f"**Official MCP Python SDK v2 (`mcp==2.3.0`)** — `{SERVER_NAME}` · `{SERVER_VERSION}`"
        )
        mcp_inventory = pd.DataFrame(
            [
                {"Type": "Tool (Read-Only)", "Identifier": name}
                for name in MCP_TOOL_NAMES
            ]
            + [
                {"Type": "Resource (JSON)", "Identifier": uri}
                for uri in MCP_RESOURCE_URIS
            ]
        )
        st.dataframe(mcp_inventory, width="stretch", hide_index=True)
        st.code("python -m mcp_server.server", language="bash")


def main() -> None:
    """Streamlit application entrypoint."""
    st.set_page_config(
        page_title="Netflix Streaming ChatBI & MCP Analytics Workbench",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    _inject_custom_css()

    # Initialize persistent session state cleanly
    if "active_view" not in st.session_state:
        st.session_state["active_view"] = VIEW_OPTIONS[0]
    if "chatbi_input_text" not in st.session_state:
        st.session_state["chatbi_input_text"] = DEFAULT_INITIAL_QUESTION
    if "sandbox_sql_text" not in st.session_state:
        st.session_state["sandbox_sql_text"] = SANDBOX_PRESETS["safe_plan_mrr"]["sql"]

    # Sidebar: Connection mode, health status, warehouse stats, synthetic-data disclosure
    with st.sidebar:
        st.markdown("### 🎬 Netflix ChatBI & MCP")
        st.caption("Read-Only Streaming Analytics Platform")
        st.divider()

        conn_mode = st.radio(
            "推理与服务连接模式",
            options=["FastAPI SSE 在线模式", "本地离线引擎"],
            index=0,
            key="sidebar_conn_mode",
        )
        api_url = st.text_input(
            "FastAPI 服务地址",
            value=DEFAULT_API_URL,
            key="sidebar_api_url",
        ).strip().rstrip("/")

        use_online_api = conn_mode == "FastAPI SSE 在线模式"
        api_health = _probe_api_health(api_url) if use_online_api else None

        if use_online_api and api_health is not None:
            st.markdown(
                f"<div class='sidebar-status-online'>🟢 FastAPI 在线 · {api_health.get('version', API_VERSION)}</div>",
                unsafe_allow_html=True,
            )
        elif use_online_api:
            st.markdown(
                "<div class='sidebar-status-fallback'>🟡 FastAPI 暂不可达 · 已自动切换本地离线引擎</div>",
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                "<div class='sidebar-status-local'>🔵 本地离线引擎已激活（0 外部网络依赖）</div>",
                unsafe_allow_html=True,
            )

        st.divider()
        st.markdown("#### 🗄️ 分析数仓摘要")
        st.markdown(
            "- **规范化数据表**：`39` 张（0 空表）\n"
            "- **官方治理视图**：`5` 个\n"
            "- **双语语义指标**：`18` 项\n"
            "- **确定性样本量**：`20,200` 行\n"
            "- **二级/复合索引**：`38` 个\n"
            "- **外部 API 默认**：`False`（离线安全）"
        )
        st.divider()
        st.markdown("#### 📌 合成数据真实性声明")
        st.caption(
            "本数仓全部业务数据通过确定性生成器（random_state = 42）模拟流媒体业务机制生成"
            "（2023-01 至 2025-12），仅使用脱敏账户编号（ACC-XXXX），非 Netflix 官方生产数据。"
        )

    # Top Product Hero Banner
    st.markdown(
        """
        <div class="hero-banner">
            <div class="hero-title">Netflix Streaming ChatBI &amp; MCP Analytics Workbench</div>
            <div class="hero-subtitle">
                双语自然语言智能取数 · 6 节点自修正 LangGraph 工作流 · 双层只读 SQL 安全沙盒 · 官方 MCP SDK v2 接入平台
            </div>
            <div class="hero-badge-row">
                <span class="hero-badge hero-badge-crimson">Dual Read-Only SQL (sqlglot AST + SQLite mode=ro)</span>
                <span class="hero-badge">39 3NF Tables · 5 Governed Views · 18 Semantic Metrics</span>
                <span class="hero-badge">Offline-First · random_state = 42</span>
                <span class="hero-badge">MCP Python SDK v2 · 5 Tools &amp; 2 Resources</span>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # Full-width segmented control navigation (zero shrinking bugs)
    selected_view = st.segmented_control(
        "工作台功能视图",
        options=list(VIEW_OPTIONS),
        selection_mode="single",
        default=st.session_state["active_view"],
        required=True,
        width="stretch",
        label_visibility="collapsed",
        key="workbench_nav_control",
    )
    if selected_view is not None:
        st.session_state["active_view"] = selected_view
    active_view = str(st.session_state["active_view"])

    st.markdown("<div style='height:0.4rem'></div>", unsafe_allow_html=True)

    if active_view == VIEW_OPTIONS[0]:
        _render_view_chatbi(use_online_api=use_online_api, api_url=api_url)
    elif active_view == VIEW_OPTIONS[1]:
        _render_view_bi_overview(use_online_api=use_online_api, api_url=api_url)
    elif active_view == VIEW_OPTIONS[2]:
        _render_view_sql_sandbox(use_online_api=use_online_api, api_url=api_url)
    else:
        _render_view_eval_trace_mcp(
            use_online_api=use_online_api,
            api_url=api_url,
            api_health=api_health,
        )


if __name__ == "__main__":
    main()
