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
    scan_task_list, scan_task_save, scan_task_delete, scan_task_run,
    batch_list, batch_get, batch_create, batch_control, batch_append,
    prompt_template_list, prompt_template_save, prompt_template_delete,
    data_page_get, data_page_update, menu_list, menu_save, menu_delete,
    validation_script_list, validation_script_save, validation_script_delete,
    validation_script_test,
    export_script_save, export_script_delete, export_script_test,
    orchestration_def_list, orchestration_def_get, orchestration_publish,
    orchestration_run, orchestration_run_list, orchestration_run_get,
    run_log_tail, operation_log_query, backup_list, backup_create,
    mcp_server_list, mcp_server_save, mcp_server_delete, mcp_credential_refresh,
    writing_asset_get, writing_asset_set,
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
    scan_task_list.NAME: (scan_task_list.TOOL, scan_task_list.handle),
    scan_task_save.NAME: (scan_task_save.TOOL, scan_task_save.handle),
    scan_task_delete.NAME: (scan_task_delete.TOOL, scan_task_delete.handle),
    scan_task_run.NAME: (scan_task_run.TOOL, scan_task_run.handle),
    batch_list.NAME: (batch_list.TOOL, batch_list.handle),
    batch_get.NAME: (batch_get.TOOL, batch_get.handle),
    batch_create.NAME: (batch_create.TOOL, batch_create.handle),
    batch_control.NAME: (batch_control.TOOL, batch_control.handle),
    batch_append.NAME: (batch_append.TOOL, batch_append.handle),
    prompt_template_list.NAME: (prompt_template_list.TOOL, prompt_template_list.handle),
    prompt_template_save.NAME: (prompt_template_save.TOOL, prompt_template_save.handle),
    prompt_template_delete.NAME: (prompt_template_delete.TOOL, prompt_template_delete.handle),
    data_page_get.NAME: (data_page_get.TOOL, data_page_get.handle),
    data_page_update.NAME: (data_page_update.TOOL, data_page_update.handle),
    menu_list.NAME: (menu_list.TOOL, menu_list.handle),
    menu_save.NAME: (menu_save.TOOL, menu_save.handle),
    menu_delete.NAME: (menu_delete.TOOL, menu_delete.handle),
    validation_script_list.NAME: (validation_script_list.TOOL, validation_script_list.handle),
    validation_script_save.NAME: (validation_script_save.TOOL, validation_script_save.handle),
    validation_script_delete.NAME: (validation_script_delete.TOOL, validation_script_delete.handle),
    validation_script_test.NAME: (validation_script_test.TOOL, validation_script_test.handle),
    export_script_save.NAME: (export_script_save.TOOL, export_script_save.handle),
    export_script_delete.NAME: (export_script_delete.TOOL, export_script_delete.handle),
    export_script_test.NAME: (export_script_test.TOOL, export_script_test.handle),
    orchestration_def_list.NAME: (orchestration_def_list.TOOL, orchestration_def_list.handle),
    orchestration_def_get.NAME: (orchestration_def_get.TOOL, orchestration_def_get.handle),
    orchestration_publish.NAME: (orchestration_publish.TOOL, orchestration_publish.handle),
    orchestration_run.NAME: (orchestration_run.TOOL, orchestration_run.handle),
    orchestration_run_list.NAME: (orchestration_run_list.TOOL, orchestration_run_list.handle),
    orchestration_run_get.NAME: (orchestration_run_get.TOOL, orchestration_run_get.handle),
    run_log_tail.NAME: (run_log_tail.TOOL, run_log_tail.handle),
    operation_log_query.NAME: (operation_log_query.TOOL, operation_log_query.handle),
    backup_list.NAME: (backup_list.TOOL, backup_list.handle),
    backup_create.NAME: (backup_create.TOOL, backup_create.handle),
    mcp_server_list.NAME: (mcp_server_list.TOOL, mcp_server_list.handle),
    mcp_server_save.NAME: (mcp_server_save.TOOL, mcp_server_save.handle),
    mcp_server_delete.NAME: (mcp_server_delete.TOOL, mcp_server_delete.handle),
    mcp_credential_refresh.NAME: (mcp_credential_refresh.TOOL, mcp_credential_refresh.handle),
    writing_asset_get.NAME: (writing_asset_get.TOOL, writing_asset_get.handle),
    writing_asset_set.NAME: (writing_asset_set.TOOL, writing_asset_set.handle),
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
