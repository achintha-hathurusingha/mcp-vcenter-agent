from __future__ import annotations

import time
from typing import Any

from app.clients.backend_client import BackendClient
from app.core.config import get_settings
from app.graph.diagnostic_tools import govc_endpoint, rest_endpoint, tool_call

_CATALOG_CACHE: dict[str, Any] = {"expires_at": 0.0, "items": None}


def brain_tool_catalog() -> dict[str, dict[str, Any]]:
    return {
        "get_environment_overview": _entry("get_environment_overview", "/api/v1/context/environment", "Summarize vCenter environment.", {}),
        "list_vms": _entry("list_vms", "/api/v1/inventory/vms", "List virtual machines.", {}),
        "get_vm_details": _entry("get_vm_details", "/api/v1/context/vm-details", "Get VM details.", {"name": "string"}),
        "list_hosts": _entry("list_hosts", "/api/v1/inventory/hosts", "List ESXi hosts.", {}),
        "get_host_details": _entry("get_host_details", "/api/v1/context/host-details", "Get ESXi host details.", {"name": "string"}),
        "list_datastores": _entry("list_datastores", "/api/v1/inventory/datastores", "List datastores.", {}),
        "get_datastore_health": _entry("get_datastore_health", "/api/v1/context/datastore-health", "Check datastore health and capacity.", {}),
        "get_active_alarms": _entry("get_active_alarms", "/api/v1/monitoring/alarms", "List active vCenter alarms.", {}),
        "get_recent_events": _entry("get_recent_events", "/api/v1/monitoring/events", "List recent vCenter events.", {"limit": "integer"}),
        "get_rke2_vms": _entry("get_rke2_vms", "/api/v1/context/rke2-vms", "Detect RKE2 platform VMs.", {}),
        "govc_about": _entry("govc_about", "/api/v1/govc/about", "Read vCenter about info through govc.", {}),
        "govc_vm_info": _entry("govc_vm_info", "/api/v1/govc/vm-info", "Read VM info through govc.", {"name": "string"}),
        "govc_host_info": _entry("govc_host_info", "/api/v1/govc/host-info", "Read host info through govc.", {"name": "string"}),
        "govc_datastore_info": _entry("govc_datastore_info", "/api/v1/govc/datastore-info", "Read datastore info through govc.", {}),
        "govc_events": _entry("govc_events", "/api/v1/govc/events", "Read events through govc.", {}),
        "govc_volume_ls": _entry("govc_volume_ls", "/api/v1/govc/volume-ls", "Read govc volume list.", {}),
        "vsphere_rest_about": _entry("vsphere_rest_about", "/api/v1/vsphere-rest/about", "Read vSphere REST about info.", {}),
        "vsphere_rest_appliance_health": _entry("vsphere_rest_appliance_health", "/api/v1/vsphere-rest/appliance/health", "Read appliance health through REST.", {}),
        "vsphere_rest_list_tag_categories": _entry("vsphere_rest_list_tag_categories", "/api/v1/vsphere-rest/tag-categories", "List vSphere tag categories.", {}),
        "vsphere_rest_list_tags": _entry("vsphere_rest_list_tags", "/api/v1/vsphere-rest/tags", "List vSphere tags.", {}),
        "vsphere_rest_list_attached_tags": _entry("vsphere_rest_list_attached_tags", "/api/v1/vsphere-rest/tags/attached", "List attached tags.", {"object_id": "string"}),
        "vsphere_rest_list_content_libraries": _entry("vsphere_rest_list_content_libraries", "/api/v1/vsphere-rest/content-libraries", "List content libraries.", {}),
        "vsphere_rest_list_library_items": _entry("vsphere_rest_list_library_items", "/api/v1/vsphere-rest/content-libraries/{library_id}/items", "List content library items.", {"library_id": "string"}),
        "vsphere_rest_list_recent_tasks": _entry("vsphere_rest_list_recent_tasks", "/api/v1/vsphere-rest/tasks/recent", "List recent REST tasks.", {}),
        "mcp.default.server_info": _entry("mcp.default.server_info", "/api/v1/internal/mcp/tools/mcp.default.server_info/call", "Read safe MCP server info.", {}),
        "mcp.default.server_time": _entry("mcp.default.server_time", "/api/v1/internal/mcp/tools/mcp.default.server_time/call", "Read safe MCP server time.", {}),
        "mcp.default.echo_text": _entry("mcp.default.echo_text", "/api/v1/internal/mcp/tools/mcp.default.echo_text/call", "Run safe MCP echo.", {"text": "string"}),
        "web_search": {
            "name": "web_search",
            "description": "Search official VMware/Broadcom documentation and KBs.",
            "risk_level": "read_only",
            "backend": "tavily",
            "implemented": True,
            "enabled": True,
            "requires_approval": False,
            "input_schema": {"query": "string", "max_results": "integer"},
            "when_to_use": "VMware/Broadcom KB, docs, release notes, DVS, standard switch, and product guidance questions.",
            "when_not_to_use": "Do not use for live vCenter inventory state.",
        },
    }


async def catalog_for_prompt_cached() -> list[dict[str, Any]]:
    settings = get_settings()
    now = time.monotonic()
    cached = _CATALOG_CACHE.get("items")
    if cached is not None and now < float(_CATALOG_CACHE.get("expires_at") or 0):
        return cached

    catalog = brain_tool_catalog()
    try:
        payload = await BackendClient().get("/api/v1/tools")
        raw_tools = payload.get("data") if isinstance(payload, dict) else payload
        if isinstance(raw_tools, list):
            _merge_backend_metadata(catalog, raw_tools)
    except Exception:
        # Planning must not fail just because metadata discovery is unavailable.
        pass

    items = [_compact_catalog_item(item) for item in catalog.values()]
    _CATALOG_CACHE["items"] = items
    _CATALOG_CACHE["expires_at"] = now + max(1, settings.brain_tool_catalog_cache_seconds)
    return items


def tool_call_from_step(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if tool_name.startswith("mcp.default."):
        return tool_call(tool_name, f"/api/v1/internal/mcp/tools/{tool_name}/call", arguments)
    if tool_name.startswith("govc_"):
        if tool_name in {"govc_vm_info", "govc_host_info"}:
            return govc_endpoint(tool_name, str(arguments.get("name") or ""))
        return govc_endpoint(tool_name)
    if tool_name.startswith("vsphere_rest_"):
        value = arguments.get("object_id") or arguments.get("library_id")
        return rest_endpoint(tool_name, str(value) if value else None)
    catalog = brain_tool_catalog()
    item = catalog[tool_name]
    endpoint = str(item["endpoint"])
    if "{library_id}" in endpoint:
        endpoint = endpoint.replace("{library_id}", str(arguments.get("library_id") or ""))
        arguments = {}
    return tool_call(tool_name, endpoint, arguments)


def catalog_for_prompt() -> list[dict[str, Any]]:
    return [_compact_catalog_item(item) for item in brain_tool_catalog().values()]


def _entry(name: str, endpoint: str, description: str, input_schema: dict[str, str]) -> dict[str, Any]:
    return {
        "name": name,
        "endpoint": endpoint,
        "description": description,
        "risk_level": "read_only",
        "backend": _backend_for(name),
        "implemented": True,
        "enabled": True,
        "requires_approval": False,
        "input_schema": input_schema,
        "when_to_use": description,
        "when_not_to_use": "Do not use for destructive or write operations.",
    }


def _merge_backend_metadata(catalog: dict[str, dict[str, Any]], raw_tools: list[Any]) -> None:
    for raw in raw_tools:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "")
        if name not in catalog:
            continue
        item = catalog[name]
        item["description"] = str(raw.get("description") or item["description"])
        item["risk_level"] = str(raw.get("risk_level") or item["risk_level"])
        item["backend"] = str(raw.get("backend") or raw.get("owner") or item["backend"])
        item["implemented"] = bool(raw.get("implemented", item["implemented"]))
        item["enabled"] = bool(raw.get("enabled", item["enabled"]))
        item["requires_approval"] = bool(raw.get("requires_approval", item["requires_approval"]))
        schema = raw.get("input_schema")
        if isinstance(schema, dict) and schema:
            item["input_schema"] = schema


def _compact_catalog_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": item["name"],
        "description": item["description"],
        "risk_level": item["risk_level"],
        "backend": item["backend"],
        "implemented": item.get("implemented", True),
        "enabled": item.get("enabled", True),
        "required_arguments": _required_arguments(item.get("input_schema")),
        "input_schema": item.get("input_schema") or {},
        "examples": _examples_for(str(item["name"])),
        "when_to_use": item.get("when_to_use") or item["description"],
        "when_not_to_use": item.get("when_not_to_use") or "Do not use outside its described purpose.",
    }


def _required_arguments(schema: Any) -> list[str]:
    if isinstance(schema, dict) and isinstance(schema.get("required"), list):
        return [str(value) for value in schema["required"]]
    if isinstance(schema, dict):
        return [str(key) for key in schema.keys() if key in {"name", "query", "object_id", "library_id", "text"}]
    return []


def _examples_for(name: str) -> list[dict[str, Any]]:
    if name in {"get_vm_details", "govc_vm_info"}:
        return [{"arguments": {"name": "roshellevm02"}}]
    if name == "web_search":
        return [{"arguments": {"query": "site:knowledge.broadcom.com vSphere HA failover failed", "max_results": 5}}]
    if name == "mcp.default.echo_text":
        return [{"arguments": {"text": "test"}}]
    return [{"arguments": {}}]


def _backend_for(name: str) -> str:
    if name.startswith("govc_"):
        return "govc"
    if name.startswith("vsphere_rest_"):
        return "vsphere_rest"
    if name.startswith("mcp.default."):
        return "mcp"
    return "pyvmomi"
