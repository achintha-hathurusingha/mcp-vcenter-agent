from __future__ import annotations

from typing import Any


def update_known_entities(state_entities: dict[str, Any] | None, tool_responses: list[dict[str, Any]]) -> dict[str, Any]:
    known = dict(state_entities or {})
    known.setdefault("known_entities", {"vm": [], "host": [], "datastore": []})
    known.setdefault("recent_tool_summaries", [])
    for result in tool_responses:
        tool_name = str(result.get("tool_name") or "")
        data = result.get("response", {}).get("data") if isinstance(result.get("response"), dict) else None
        if tool_name in {"get_vm_details", "govc_vm_info"}:
            name = _name_from_data(data)
            if name:
                known["vm"] = name
                known["last_focus"] = {"type": "vm", "name": name}
                _remember(known, "vm", name)
        if tool_name in {"get_host_details", "govc_host_info"}:
            name = _name_from_data(data)
            if name:
                known["host"] = name
                known["last_focus"] = {"type": "host", "name": name}
                _remember(known, "host", name)
        if "datastore" in tool_name:
            name = _name_from_data(data)
            if name:
                known["datastore"] = name
                known["last_focus"] = {"type": "datastore", "name": name}
                _remember(known, "datastore", name)
        known["recent_tool_summaries"].append({"tool_name": tool_name, "summary": _summary(result.get("response"))})
    known["recent_tool_summaries"] = known["recent_tool_summaries"][-10:]
    return known


def _name_from_data(data: Any) -> str | None:
    if isinstance(data, dict):
        value = data.get("name") or data.get("Name") or data.get("host") or data.get("datastore")
        return str(value) if value else None
    if isinstance(data, list) and data and isinstance(data[0], dict):
        value = data[0].get("name") or data[0].get("Name")
        return str(value) if value else None
    return None


def _remember(known: dict[str, Any], kind: str, name: str) -> None:
    bucket = known.setdefault("known_entities", {}).setdefault(kind, [])
    if name not in bucket:
        bucket.append(name)
    del bucket[:-10]


def _summary(response: Any) -> str:
    if isinstance(response, dict):
        if response.get("ok") is False:
            return str(response.get("error_code") or response.get("message") or "failed")
        data = response.get("data")
        if isinstance(data, list):
            return f"{len(data)} item(s)"
        if isinstance(data, dict):
            return f"{len(data)} field(s)"
    return "result"
