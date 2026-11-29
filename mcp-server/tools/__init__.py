"""Tool registry. Each tool module exposes NAME, TOOL (spec) and handle(input, ctx).

MCP allows a single list_tools / call_tool handler per server, so registration is
centralized here: list_tools returns every tool, call_tool dispatches by name.
"""

import mcp.types as types
from mcp.server import Server

from tools import (
    list_collections, save_artifact, read_upload, export_collection_excel, run_python,
    query_collection, read_data_file, list_export_scripts, run_export_script,
    memory,
    analyze_trace, query_sessions, download_field_files, register_action_check,
    ai_create_data_page, graph_neighbors, graph_traverse, batch_tool_audit,
    data_create_records, data_update_record, data_delete_record, data_attach_menu,
    batch_children_status, batch_child_changes, batch_children_search,
    dashboard_list, dashboard_get, dashboard_preview_chart, dashboard_save_widget,
)

_TOOLS = {
    list_collections.NAME: (list_collections.TOOL, list_collections.handle),
    save_artifact.NAME: (save_artifact.TOOL, save_artifact.handle),
    read_upload.NAME: (read_upload.TOOL, read_upload.handle),
    export_collection_excel.NAME: (export_collection_excel.TOOL, export_collection_excel.handle),
    run_python.NAME: (run_python.TOOL, run_python.handle),
    query_collection.NAME: (query_collection.TOOL, query_collection.handle),
    read_data_file.NAME: (read_data_file.TOOL, read_data_file.handle),
    list_export_scripts.NAME: (list_export_scripts.TOOL, list_export_scripts.handle),
    run_export_script.NAME: (run_export_script.TOOL, run_export_script.handle),
    memory.SEARCH.name: (memory.SEARCH, memory.handle_search),
    memory.ADD.name: (memory.ADD, memory.handle_add),
    memory.DELETE.name: (memory.DELETE, memory.handle_delete),
    analyze_trace.NAME: (analyze_trace.TOOL, analyze_trace.handle),
    query_sessions.NAME: (query_sessions.TOOL, query_sessions.handle),
    download_field_files.NAME: (download_field_files.TOOL, download_field_files.handle),
    register_action_check.NAME: (register_action_check.TOOL, register_action_check.handle),
    ai_create_data_page.NAME: (ai_create_data_page.TOOL, ai_create_data_page.handle),
    graph_neighbors.NAME: (graph_neighbors.TOOL, graph_neighbors.handle),
    graph_traverse.NAME: (graph_traverse.TOOL, graph_traverse.handle),
    batch_tool_audit.NAME: (batch_tool_audit.TOOL, batch_tool_audit.handle),
    data_create_records.NAME: (data_create_records.TOOL, data_create_records.handle),
    data_update_record.NAME: (data_update_record.TOOL, data_update_record.handle),
    data_delete_record.NAME: (data_delete_record.TOOL, data_delete_record.handle),
    data_attach_menu.NAME: (data_attach_menu.TOOL, data_attach_menu.handle),
    batch_children_status.NAME: (batch_children_status.TOOL, batch_children_status.handle),
    batch_child_changes.NAME: (batch_child_changes.TOOL, batch_child_changes.handle),
    batch_children_search.NAME: (batch_children_search.TOOL, batch_children_search.handle),
    dashboard_list.NAME: (dashboard_list.TOOL, dashboard_list.handle),
    dashboard_get.NAME: (dashboard_get.TOOL, dashboard_get.handle),
    dashboard_preview_chart.NAME: (dashboard_preview_chart.TOOL, dashboard_preview_chart.handle),
    dashboard_save_widget.NAME: (dashboard_save_widget.TOOL, dashboard_save_widget.handle),
}

from .registry import validate_registry
validate_registry(set(_TOOLS))


def tool_specs() -> list[tuple[str, str]]:
    """(name, description) for every available tool (globally disabled tools
    are excluded, mirroring GET /tools)."""
    from rbac import tool_globally_available
    return [(spec.name, spec.description or "") for spec, _ in _TOOLS.values()
            if tool_globally_available(spec.name)]


def _dispatch_tool(name: str, arguments: dict, ctx):
    """Module-level dispatch helper (testable without MCP server).

    Enforces the central tool allowlist before calling the handler.
    Raises ValueError for unknown tools, PermissionError when the caller's
    role is not permitted to invoke the tool.
    """
    from rbac import tool_allowed_for_context
    entry = _TOOLS.get(name)
    if entry is None:
        raise ValueError(f"unknown tool: {name}")
    if not tool_allowed_for_context(name, ctx):
        raise PermissionError(f"tool '{name}' not available for this session")
    result = entry[1](arguments, ctx)
    return [types.TextContent(type="text", text=str(result))]


def register_all(server: Server) -> None:
    @server.list_tools()
    async def _list_tools():
        try:
            from main import _resolve_context  # lazy import to avoid cycle
            from rbac import tool_allowed_for_context
            ctx = _resolve_context()
            return [spec for spec, _ in _TOOLS.values()
                    if tool_allowed_for_context(spec.name, ctx)]
        except Exception:
            # If context resolution fails (e.g. non-kefu session, missing header),
            # fall back to returning specs so legitimate sessions are unaffected —
            # but never resurrect a globally disabled tool (register_action_check
            # is off unless MCP_ENABLE_REGISTER_ACTION_CHECK=1).
            from rbac import tool_globally_available
            return [spec for spec, _ in _TOOLS.values()
                    if tool_globally_available(spec.name)]

    @server.call_tool()
    async def _call(name: str, arguments: dict):
        from main import _resolve_context  # lazy import to avoid cycle
        ctx = _resolve_context()
        return _dispatch_tool(name, arguments or {}, ctx)


def tool_meta() -> list:
    """名称+描述（TOOL spec）+分组/读写元数据（registry）——/tools 端点与
    启动快照同步共用，按 (group_order, name) 排序。全局下架的工具（默认关
    闭的 register_action_check）不进入目录，快照同步会随之删除旧行。"""
    from .registry import GROUPS, meta_of
    from rbac import tool_globally_available
    out = []
    for spec, _ in _TOOLS.values():
        if not tool_globally_available(spec.name):
            continue
        m = meta_of(spec.name)
        if m is None:
            continue  # validate_registry 已确保不会发生
        g = GROUPS[m[0]]
        out.append({'name': spec.name, 'description': spec.description or '',
                    'group': g.id, 'group_name': g.name,
                    'group_order': g.order, 'access': m[1]})
    out.sort(key=lambda d: (d['group_order'], d['name']))
    return out
