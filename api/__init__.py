"""FastAPI analytics microservice package for Netflix Streaming ChatBI & MCP Platform."""

from api.main import (
    API_TITLE,
    API_VERSION,
    DEFAULT_EVAL_JSON_PATH,
    app,
    build_bi_overview,
    create_app,
    load_eval_summary,
    load_traces_summary,
)

__all__ = [
    "API_TITLE",
    "API_VERSION",
    "DEFAULT_EVAL_JSON_PATH",
    "app",
    "build_bi_overview",
    "create_app",
    "load_eval_summary",
    "load_traces_summary",
]
