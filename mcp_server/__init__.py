"""Official MCP Python SDK v2 read-only server package for Netflix Streaming ChatBI."""

from mcp_server.server import (
    MCP_RESOURCE_URIS,
    MCP_TOOL_NAMES,
    ask_streaming_chatbi_handler,
    create_mcp_server,
    get_antisharing_risk_brief_handler,
    get_metrics_catalog_resource,
    get_warehouse_erd_resource,
    inspect_warehouse_schema_handler,
    list_business_metrics_handler,
    validate_and_run_readonly_sql_handler,
)

__all__ = [
    "MCP_RESOURCE_URIS",
    "MCP_TOOL_NAMES",
    "ask_streaming_chatbi_handler",
    "create_mcp_server",
    "get_antisharing_risk_brief_handler",
    "get_metrics_catalog_resource",
    "get_warehouse_erd_resource",
    "inspect_warehouse_schema_handler",
    "list_business_metrics_handler",
    "validate_and_run_readonly_sql_handler",
]
