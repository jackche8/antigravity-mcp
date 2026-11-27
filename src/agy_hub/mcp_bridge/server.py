"""Project-scoped stdio MCP server exposing 4 domain OP tools backed solely by Daemon HTTP API."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from agy_hub.config import HubConfig
from agy_hub.logic.guide import build_mcp_instructions
from agy_hub.logic.hub_client import HubClient
from agy_hub.logic.mcp_ops import (
    AgentOpName,
    HubOpName,
    McpOpName,
    SessionOpName,
    build_tool_description,
    render_tool_help,
    validate_op_params,
)
from agy_hub.logic.models import (
    AgentDetail,
    AgentStatus,
    AgentSummary,
    HubError,
    Origin,
    Preset,
)


def file_uri_to_path(uri: str) -> str | None:
    """Decode a file:// URI (including percent-encoded CJK segments) to a local path."""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    decoded = unquote(parsed.path)
    return decoded or None


def _normalize_cwd(raw_cwd: str) -> str:
    try:
        return str(Path(raw_cwd).expanduser().resolve())
    except OSError:
        return raw_cwd


async def resolve_caller_cwd(
    *,
    explicit_cwd: str | None,
    cli_cwd: Path | None,
    ctx: Context[Any, Any] | None,
    startup_cwd: Path,
) -> str:
    """Resolve effective project cwd: explicit -> --cwd -> MCP roots/list -> os.getcwd()."""
    if explicit_cwd and explicit_cwd.strip():
        return _normalize_cwd(explicit_cwd.strip())
    if cli_cwd is not None:
        return _normalize_cwd(str(cli_cwd))
    if ctx is not None:
        caps = getattr(ctx, "client_capabilities", None)
        roots_cap = getattr(caps, "roots", None) if caps is not None else None
        if roots_cap is not None:
            with suppress(Exception):
                result = await ctx.session.list_roots()
                for root in getattr(result, "roots", []) or []:
                    uri = str(getattr(root, "uri", ""))
                    local_path = file_uri_to_path(uri)
                    if local_path:
                        return _normalize_cwd(local_path)
    return _normalize_cwd(str(startup_cwd))


def _format_hub_error(exc: HubError) -> ToolError:
    payload = exc.to_envelope().model_dump(mode="json")
    return ToolError(json.dumps(payload, ensure_ascii=False))


def _collect_mcp_names(agent_or_preset: AgentSummary | Preset) -> list[str]:
    """Return deduplicated names of enabled catalog & custom MCPs on an Agent or Preset."""
    names: list[str] = []
    seen: set[str] = set()
    for ref in agent_or_preset.catalog_refs:
        if ref.enabled and ref.name not in seen:
            seen.add(ref.name)
            names.append(ref.name)
    for srv in agent_or_preset.mcp_servers:
        if srv.enabled and srv.name not in seen:
            seen.add(srv.name)
            names.append(srv.name)
    return names


def _compact_agent(agent: AgentSummary) -> dict[str, Any]:
    """Compact Agent projection omitting raw system_prompt walls."""
    return {
        "agent_id": agent.agent_id,
        "name": agent.name,
        "status": agent.status.value,
        "active_step": agent.active_step,
        "active_turn_id": agent.active_turn_id,
        "elapsed_ms": agent.elapsed_ms,
        "model": agent.model,
        "preset_name": agent.preset_name,
        "created_by": agent.created_by.value,
        "last_called_by": agent.last_called_by.value if agent.last_called_by is not None else None,
        "active_session_id": agent.active_session_id,
        "tools": list(agent.tools),
        "mcp_names": _collect_mcp_names(agent),
        "last_activity_at": agent.last_activity_at,
    }


def _compact_preset(preset: Preset) -> dict[str, Any]:
    """Compact Preset projection with system_prompt_chars instead of full prompt dump."""
    return {
        "preset_id": preset.preset_id,
        "name": preset.name,
        "description": preset.description,
        "model": preset.model,
        "tools": list(preset.tools),
        "mcp_names": _collect_mcp_names(preset),
        "created_by": preset.created_by.value,
        "system_prompt_chars": len(preset.system_prompt),
    }


async def _assert_agent_in_project(
    client: HubClient,
    agent_id: str,
    project_cwd: str,
) -> AgentDetail:
    """Enforce single-project cwd scope for every MCP op targeting an `agent_id`."""
    detail = await client.get_agent(agent_id, include_turns=False)
    if _normalize_cwd(detail.cwd) != _normalize_cwd(project_cwd):
        raise HubError(
            "PROJECT_SCOPE_VIOLATION",
            f"Agent '{agent_id}' belongs to a different project directory and cannot be "
            f"accessed from '{project_cwd}'.",
            status_code=403,
            details={"agent_id": agent_id, "project_cwd": project_cwd},
        )
    return detail


def build_mcp_server(
    hub_url: str,
    *,
    cli_cwd: Path | None = None,
    startup_cwd: Path | None = None,
) -> MCPServer:
    """Construct project-scoped stdio MCP bridge server (4 domain OP tools, origin='mcp')."""
    base_cwd = (startup_cwd or Path.cwd()).resolve()
    resolved_cli_cwd = cli_cwd.expanduser().resolve() if cli_cwd is not None else None
    server = MCPServer(
        name="antigravity-agent-hub",
        instructions=build_mcp_instructions(hub_url=hub_url),
    )

    async def _project_cwd(ctx: Context[Any, Any] | None) -> str:
        return await resolve_caller_cwd(
            explicit_cwd=None, cli_cwd=resolved_cli_cwd, ctx=ctx, startup_cwd=base_cwd
        )

    @server.tool(description=build_tool_description("agent"))
    async def agent(
        op: AgentOpName,
        params: dict[str, Any] | None = None,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            p = validate_op_params("agent", op, params)
            if op == "help":
                return render_tool_help("agent", p["op"], hub_url=hub_url)

            project_cwd = await _project_cwd(ctx)
            async with HubClient(hub_url) as client:
                if op == "list":
                    agents_resp, presets_resp, catalog_resp, meta_resp = await asyncio.gather(
                        client.list_agents(cwd=project_cwd, created_by=p["created_by"]),
                        client.list_presets(),
                        client.list_mcp_catalog(cwd=project_cwd),
                        client.get_meta(),
                    )
                    all_agents = agents_resp.items
                    closed_count = sum(1 for a in all_agents if a.status == AgentStatus.CLOSED)
                    status_filter = p["status"]
                    if status_filter is not None and status_filter.strip():
                        wanted = status_filter.strip().lower()
                        filtered = [a for a in all_agents if a.status.value == wanted]
                    elif p["include_closed"]:
                        filtered = list(all_agents)
                    else:
                        filtered = [a for a in all_agents if a.status != AgentStatus.CLOSED]

                    available_mcps = [
                        {
                            "name": item.name,
                            "source": item.source.value,
                            "transport": item.transport.value,
                            "enabled": item.enabled,
                        }
                        for item in catalog_resp.items
                        if not item.blocked_reason
                    ]
                    defaults = {
                        "model": meta_resp.default_model,
                        "tool_profile": "read_only",
                        "tool_profiles": {
                            k: list(v.tools) for k, v in meta_resp.tool_profiles.items()
                        },
                        "exclude_default_components": True,
                        "inherit_mcp": False,
                        "anti_recursion": (
                            "Self-referencing agy-hub/agy-mcp servers are auto-skipped under "
                            "inherit_mcp=true and rejected (400 RECURSIVE_MCP_FORBIDDEN) if "
                            "explicitly mounted."
                        ),
                    }
                    compact_agents = [_compact_agent(a) for a in filtered]
                    return {
                        "project_cwd": project_cwd,
                        "defaults": defaults,
                        "agents": compact_agents,
                        "total": len(compact_agents),
                        "closed_count": closed_count,
                        "presets": [_compact_preset(pr) for pr in presets_resp.items],
                        "available_mcps": available_mcps,
                    }

                if op == "create":
                    body: dict[str, Any] = {
                        "name": p["name"],
                        "cwd": project_cwd,
                        "preset_id": p["preset_id"],
                        "model": p["model"],
                        "system_prompt": p["system_prompt"],
                        "exclude_default_components": p["exclude_default_components"],
                        "tool_profile": p["tool_profile"],
                        "tools": p["tools"],
                        "inherit_mcp": p["inherit_mcp"],
                        "catalog_refs": p["catalog_refs"],
                        "mcp_servers": p["mcp_servers"],
                        "mcp_server_names": p["mcp_server_names"],
                        "created_by": Origin.MCP.value,
                    }
                    return (await client.create_agent(body)).model_dump(mode="json")

                agent_id = p["agent_id"]
                await _assert_agent_in_project(client, agent_id, project_cwd)

                if op == "update":
                    update_body = {
                        k: v for k, v in p.items() if k != "agent_id" and v is not None
                    }
                    return (await client.update_agent(agent_id, update_body)).model_dump(
                        mode="json"
                    )
                if op == "send":
                    send_body: dict[str, Any] = {
                        "prompt": p["prompt"],
                        "source": Origin.MCP.value,
                        "interrupt": p["interrupt"],
                        "wait": p["wait"],
                        "timeout_sec": p["timeout_sec"],
                    }
                    return (await client.send_message(agent_id, send_body)).model_dump(mode="json")
                if op == "messages":
                    return (
                        await client.get_messages(
                            agent_id,
                            session_id=p["session_id"],
                            turn_id=p["turn_id"],
                            limit=p["limit"],
                            include_trace=p["include_trace"],
                        )
                    ).model_dump(mode="json")
                if op == "cancel":
                    return (
                        await client.cancel_agent(agent_id, reason=p["reason"])
                    ).model_dump(mode="json")
                if op == "close":
                    return (await client.close_agent(agent_id)).model_dump(mode="json")
                if op == "reopen":
                    return (await client.reopen_agent(agent_id)).model_dump(mode="json")
                if op == "delete":
                    return (await client.delete_agent(agent_id)).model_dump(mode="json")
                raise HubError("INVALID_PARAMS", f"Unsupported agent op '{op}'.", status_code=400)
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @server.tool(description=build_tool_description("session"))
    async def session(
        op: SessionOpName,
        params: dict[str, Any] | None = None,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            p = validate_op_params("session", op, params)
            if op == "help":
                return render_tool_help("session", p["op"], hub_url=hub_url)

            project_cwd = await _project_cwd(ctx)
            agent_id = p["agent_id"]
            async with HubClient(hub_url) as client:
                await _assert_agent_in_project(client, agent_id, project_cwd)
                if op == "list":
                    return (await client.list_sessions(agent_id, q=p["q"])).model_dump(mode="json")
                if op == "create":
                    return (
                        await client.create_session(agent_id, title=p["title"])
                    ).model_dump(mode="json")
                if op == "switch":
                    return (
                        await client.activate_session(agent_id, p["session_id"])
                    ).model_dump(mode="json")
                if op == "compact":
                    return (
                        await client.compact_session(
                            agent_id,
                            focus=p["focus"],
                            wait=p["wait"],
                            timeout_sec=p["timeout_sec"],
                        )
                    ).model_dump(mode="json")
                raise HubError(
                    "INVALID_PARAMS", f"Unsupported session op '{op}'.", status_code=400
                )
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @server.tool(description=build_tool_description("mcp"))
    async def mcp(
        op: McpOpName,
        params: dict[str, Any] | None = None,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            p = validate_op_params("mcp", op, params)
            if op == "help":
                return render_tool_help("mcp", p["op"], hub_url=hub_url)

            project_cwd = await _project_cwd(ctx)
            async with HubClient(hub_url) as client:
                if op == "catalog":
                    return (await client.list_mcp_catalog(cwd=project_cwd)).model_dump(mode="json")

                if op == "status":
                    agent_id = p["agent_id"]
                    name_filter = p["name"]
                    if agent_id is not None:
                        await _assert_agent_in_project(client, agent_id, project_cwd)
                        view = await client.get_agent_mcps(agent_id)
                        if name_filter is None:
                            return view.model_dump(mode="json")
                        matched = next((m for m in view.mcps if m.name == name_filter), None)
                        if matched is None:
                            raise HubError(
                                "MCP_NOT_MOUNTED",
                                f"MCP server '{name_filter}' is not mounted on agent "
                                f"'{agent_id}'.",
                                status_code=404,
                                details={"agent_id": agent_id, "name": name_filter},
                            )
                        return {
                            "agent_id": view.agent_id,
                            "agent_status": view.agent_status.value,
                            "inherit_mcp": view.inherit_mcp,
                            "acp_pid": view.acp_pid,
                            "conversation_id": view.conversation_id,
                            "last_error": (
                                view.last_error.model_dump(mode="json")
                                if view.last_error is not None
                                else None
                            ),
                            "mcp": matched.model_dump(mode="json"),
                        }
                    return (
                        await client.get_mcps_runtime(cwd=project_cwd, name=name_filter)
                    ).model_dump(mode="json")

                if op == "start":
                    agent_id = p["agent_id"]
                    await _assert_agent_in_project(client, agent_id, project_cwd)
                    return (
                        await client.start_agent_mcp(
                            agent_id,
                            name=p["name"],
                            interrupt=p["interrupt"],
                            source=Origin.MCP.value,
                        )
                    ).model_dump(mode="json")

                if op == "stop":
                    agent_id = p["agent_id"]
                    await _assert_agent_in_project(client, agent_id, project_cwd)
                    return (
                        await client.stop_agent_mcp(
                            agent_id,
                            name=p["name"],
                            interrupt=p["interrupt"],
                            source=Origin.MCP.value,
                        )
                    ).model_dump(mode="json")

                if op == "reconnect":
                    agent_id = p["agent_id"]
                    target_name = p["name"]
                    if agent_id is not None:
                        await _assert_agent_in_project(client, agent_id, project_cwd)
                        return (
                            await client.reconnect_agent_mcp(
                                agent_id,
                                name=target_name,
                                interrupt=p["interrupt"],
                                source=Origin.MCP.value,
                            )
                        ).model_dump(mode="json")
                    assert target_name is not None
                    return (
                        await client.batch_reconnect_mcp(
                            name=target_name,
                            interrupt=p["interrupt"],
                            cwd=project_cwd,
                            source=Origin.MCP.value,
                        )
                    ).model_dump(mode="json")

                raise HubError("INVALID_PARAMS", f"Unsupported mcp op '{op}'.", status_code=400)
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @server.tool(description=build_tool_description("hub"))
    async def hub(
        op: HubOpName,
        params: dict[str, Any] | None = None,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            p = validate_op_params("hub", op, params)
            if op == "help":
                return render_tool_help("hub", p["op"], hub_url=hub_url)

            async with HubClient(hub_url) as client:
                if op == "guide":
                    return (await client.get_help()).model_dump(mode="json")
                if op == "usage":
                    return (await client.get_usage(refresh=p["refresh"])).model_dump(mode="json")
                if op == "models":
                    return (await client.get_models(refresh=p["refresh"])).model_dump(mode="json")
                if op == "preset_list":
                    resp = await client.list_presets(created_by=p["created_by"])
                    include_prompt = bool(p["include_prompt"])
                    if include_prompt:
                        items = [
                            {
                                **pr.model_dump(mode="json"),
                                "system_prompt_chars": len(pr.system_prompt),
                            }
                            for pr in resp.items
                        ]
                    else:
                        items = [_compact_preset(pr) for pr in resp.items]
                    return {
                        "items": items,
                        "total": resp.total,
                        "include_prompt": include_prompt,
                    }
                if op == "preset_create":
                    project_cwd = await _project_cwd(ctx)
                    body: dict[str, Any] = {
                        "name": p["name"],
                        "description": p["description"],
                        "model": p["model"],
                        "system_prompt": p["system_prompt"],
                        "exclude_default_components": p["exclude_default_components"],
                        "tool_profile": p["tool_profile"],
                        "tools": p["tools"],
                        "inherit_mcp": p["inherit_mcp"],
                        "catalog_refs": (
                            p["catalog_refs"] if p["catalog_refs"] is not None else []
                        ),
                        "mcp_servers": p["mcp_servers"] if p["mcp_servers"] is not None else [],
                        "mcp_server_names": p["mcp_server_names"],
                        "cwd": project_cwd,
                        "created_by": Origin.MCP.value,
                    }
                    return (await client.create_preset(body)).model_dump(mode="json")
                raise HubError("INVALID_PARAMS", f"Unsupported hub op '{op}'.", status_code=400)
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    return server


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="agy-mcp",
        description="Antigravity Persistent Agent Hub stdio MCP bridge (4 domain OP tools)",
    )
    parser.add_argument("--cwd", type=Path, default=None, help="Override default project cwd")
    parser.add_argument("--hub-url", type=str, default=None, help="Daemon HTTP URL")
    args = parser.parse_args(list(argv) if argv is not None else None)

    cfg = HubConfig.from_env(hub_url=args.hub_url)
    startup_cwd = Path(os.getcwd()).resolve()
    server = build_mcp_server(cfg.hub_url, cli_cwd=args.cwd, startup_cwd=startup_cwd)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
