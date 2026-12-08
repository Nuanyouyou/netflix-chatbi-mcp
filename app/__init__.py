"""Streamlit executive analytics workbench package for Netflix Streaming ChatBI & MCP Platform."""

from app.chatbi_workbench import (
    DEFAULT_API_URL,
    PRESET_QUESTIONS,
    SANDBOX_PRESETS,
    VIEW_OPTIONS,
    build_antisharing_donut_figure,
    build_category_watch_hours_figure,
    build_concurrent_violations_figure,
    build_gaming_attach_figure,
    build_mrr_arpu_trend_figure,
    build_node_latency_figure,
    build_plan_mrr_bar_figure,
    polish_plotly_figure,
)

__all__ = [
    "DEFAULT_API_URL",
    "PRESET_QUESTIONS",
    "SANDBOX_PRESETS",
    "VIEW_OPTIONS",
    "build_antisharing_donut_figure",
    "build_category_watch_hours_figure",
    "build_concurrent_violations_figure",
    "build_gaming_attach_figure",
    "build_mrr_arpu_trend_figure",
    "build_node_latency_figure",
    "build_plan_mrr_bar_figure",
    "polish_plotly_figure",
]
