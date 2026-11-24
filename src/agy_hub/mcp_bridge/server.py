"""Project-scoped stdio MCP server exposing 18 tools backed solely by the local Daemon HTTP API."""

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
from agy_hub.logic.models import (
    AgentStatus,
    AgentSummary,
    HubError,
    Origin,
    Preset,
    ToolProfileName,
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
    names: list[str] = []
    seen: set[str] = set()
    for ref in agent_or_preset.catalog_refs:
        if ref.name not in seen:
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


def build_mcp_server(
    hub_url: str,
    *,
    cli_cwd: Path | None = None,
    startup_cwd: Path | None = None,
) -> MCPServer:
    """Construct the project-scoped stdio MCP bridge server (18 tools, stamps origin='mcp')."""
    base_cwd = (startup_cwd or Path.cwd()).resolve()
    resolved_cli_cwd = cli_cwd.expanduser().resolve() if cli_cwd is not None else None
    mcp = MCPServer(
        name="antigravity-agent-hub",
        instructions=build_mcp_instructions(hub_url=hub_url),
    )

    async def _project_cwd(ctx: Context[Any, Any] | None) -> str:
        return await resolve_caller_cwd(
            explicit_cwd=None, cli_cwd=resolved_cli_cwd, ctx=ctx, startup_cwd=base_cwd
        )

    @mcp.tool(
        description=(
            "Return the complete AI & human usage guide (18-tool reference, async wait workflow, "
            "tool_profile shortcuts, 5-file MCP discovery, and standard mcpServers JSON format)."
        )
    )
    async def help() -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.get_help()).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(
        description=(
            "Discover read-only MCP servers for the current project across 5 config files "
            "(global + .agents/.agent/.gemini/settings.json + .mcp.json), transparently marking "
            "self-referencing servers with blocked_reason='RECURSIVE_MCP_FORBIDDEN'."
        )
    )
    async def mcp_list_available(
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        target_cwd = await _project_cwd(ctx)
        try:
            async with HubClient(hub_url) as client:
                return (await client.list_mcp_catalog(cwd=target_cwd)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(
        description=(
            "List reusable Agent role presets. Compact summaries with system_prompt_chars by "
            "default; pass include_prompt=true only when full system_prompt text is needed."
        )
    )
    async def preset_list(
        created_by: str | None = None,
        include_prompt: bool = False,
    ) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                resp = await client.list_presets(created_by=created_by)
        except HubError as exc:
            raise _format_hub_error(exc) from exc

        if include_prompt:
            items = [
                {**p.model_dump(mode="json"), "system_prompt_chars": len(p.system_prompt)}
                for p in resp.items
            ]
        else:
            items = [_compact_preset(p) for p in resp.items]
        return {
            "items": items,
            "total": resp.total,
            "include_prompt": include_prompt,
        }

    @mcp.tool(
        description=(
            "Create a reusable Agent role preset in the current project (tagged created_by='mcp'). "
            "Supports tool_profile ('pure_chat'|'read_only'|'full_coder') and standard "
            "{'mcpServers': {...}} JSON in mcp_servers."
        )
    )
    async def preset_create(
        name: str,
        description: str = "",
        model: str | None = None,
        system_prompt: str = "",
        exclude_default_components: bool = True,
        tool_profile: ToolProfileName | None = None,
        tools: list[str] | None = None,
        inherit_mcp: bool = False,
        catalog_refs: list[dict[str, Any]] | None = None,
        mcp_servers: Any = None,
        mcp_server_names: list[str] | None = None,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        target_cwd = await _project_cwd(ctx)
        body: dict[str, Any] = {
            "name": name,
            "description": description,
            "model": model,
            "system_prompt": system_prompt,
            "exclude_default_components": exclude_default_components,
            "tool_profile": tool_profile,
            "tools": tools,
            "inherit_mcp": inherit_mcp,
            "catalog_refs": catalog_refs if catalog_refs is not None else [],
            "mcp_servers": mcp_servers if mcp_servers is not None else [],
            "mcp_server_names": mcp_server_names,
            "cwd": target_cwd,
            "created_by": Origin.MCP.value,
        }
        try:
            async with HubClient(hub_url) as client:
                return (await client.create_preset(body)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(
        description=(
            "Create a persistent Agent bound strictly to the current project directory "
            "(default model='gemini-4-neon-xhigh', tool_profile='read_only', "
            "exclude_default_components=true, inherit_mcp=false). Precedence: explicit tools > "
            "tool_profile > preset.tools > read_only. mcp_servers accepts list or standard "
            "{'mcpServers': {...}} JSON; self-referencing agy-hub/agy-mcp is rejected (400)."
        )
    )
    async def agent_create(
        name: str | None = None,
        preset_id: str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        exclude_default_components: bool | None = None,
        tool_profile: ToolProfileName | None = None,
        tools: list[str] | None = None,
        inherit_mcp: bool | None = None,
        catalog_refs: list[dict[str, Any]] | None = None,
        mcp_servers: Any = None,
        mcp_server_names: list[str] | None = None,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        target_cwd = await _project_cwd(ctx)
        body: dict[str, Any] = {
            "name": name,
            "cwd": target_cwd,
            "preset_id": preset_id,
            "model": model,
            "system_prompt": system_prompt,
            "exclude_default_components": exclude_default_components,
            "tool_profile": tool_profile,
            "tools": tools,
            "inherit_mcp": inherit_mcp,
            "catalog_refs": catalog_refs,
            "mcp_servers": mcp_servers,
            "mcp_server_names": mcp_server_names,
            "created_by": Origin.MCP.value,
        }
        try:
            async with HubClient(hub_url) as client:
                return (await client.create_agent(body)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(
        description=(
            "Call ONCE first: returns a compact live snapshot of the current project's active "
            "agents (excluding closed unless include_closed=true), defaults, compact presets, and "
            "selectable available_mcps (self-blocked agy-hub excluded)."
        )
    )
    async def agent_list(
        status: str | None = None,
        created_by: str | None = None,
        include_closed: bool = False,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        project_cwd = await _project_cwd(ctx)
        try:
            async with HubClient(hub_url) as client:
                agents_resp, presets_resp, catalog_resp, meta_resp = await asyncio.gather(
                    client.list_agents(cwd=project_cwd, created_by=created_by),
                    client.list_presets(),
                    client.list_mcp_catalog(cwd=project_cwd),
                    client.get_meta(),
                )
        except HubError as exc:
            raise _format_hub_error(exc) from exc

        all_agents = agents_resp.items
        closed_count = sum(1 for a in all_agents if a.status == AgentStatus.CLOSED)
        if status is not None and status.strip():
            wanted = status.strip().lower()
            filtered = [a for a in all_agents if a.status.value == wanted]
        elif include_closed:
            filtered = list(all_agents)
        else:
            filtered = [a for a in all_agents if a.status != AgentStatus.CLOSED]

        compact_agents = [_compact_agent(a) for a in filtered]
        compact_presets = [_compact_preset(p) for p in presets_resp.items]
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
            "tool_profiles": {k: list(v.tools) for k, v in meta_resp.tool_profiles.items()},
            "exclude_default_components": True,
            "inherit_mcp": False,
            "anti_recursion": (
                "Self-referencing agy-hub/agy-mcp servers are auto-skipped under "
                "inherit_mcp=true and rejected (400 RECURSIVE_MCP_FORBIDDEN) if explicitly "
                "mounted."
            ),
        }
        return {
            "project_cwd": project_cwd,
            "defaults": defaults,
            "agents": compact_agents,
            "total": len(compact_agents),
            "closed_count": closed_count,
            "presets": compact_presets,
            "available_mcps": available_mcps,
        }

    @mcp.tool(
        description=(
            "Send a prompt asynchronously (default interrupt=true, wait=false). Returns turn_id "
            "and wait_command (`agy-agent wait <agent_id> --turn <turn_id>`) — run wait_command "
            "in shell instead of polling."
        )
    )
    async def agent_send(
        agent_id: str,
        prompt: str,
        interrupt: bool = True,
        wait: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "prompt": prompt,
            "source": Origin.MCP.value,
            "interrupt": interrupt,
            "wait": wait,
            "timeout_sec": timeout_sec,
        }
        try:
            async with HubClient(hub_url) as client:
                return (await client.send_message(agent_id, body)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(
        description=(
            "Retrieve turn history and assistant messages for an Agent "
            "(optional session_id selects a specific Hub session)."
        )
    )
    async def agent_get_messages(
        agent_id: str,
        session_id: str | None = None,
        turn_id: str | None = None,
        limit: int = 20,
        include_trace: bool = True,
    ) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (
                    await client.get_messages(
                        agent_id,
                        session_id=session_id,
                        turn_id=turn_id,
                        limit=limit,
                        include_trace=include_trace,
                    )
                ).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="Cancel an Agent's currently running turn.")
    async def agent_cancel(agent_id: str, reason: str | None = None) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.cancel_agent(agent_id, reason=reason)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="Close an Agent (stops agy process & cleans profile, preserves history).")
    async def agent_close(agent_id: str) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.close_agent(agent_id)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="Reopen a closed Agent (rebuilds isolated profile and marks idle).")
    async def agent_reopen(agent_id: str) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.reopen_agent(agent_id)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="Permanently delete an Agent, its isolated profile, and history.")
    async def agent_delete(agent_id: str) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.delete_agent(agent_id)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(
        description=(
            "Update an idle Agent's configuration (name, model, system_prompt, tool_profile, "
            "tools, or MCP; mcp_servers accepts list or standard {'mcpServers': {...}} JSON)."
        )
    )
    async def agent_update(
        agent_id: str,
        name: str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        exclude_default_components: bool | None = None,
        tool_profile: ToolProfileName | None = None,
        tools: list[str] | None = None,
        inherit_mcp: bool | None = None,
        catalog_refs: list[dict[str, Any]] | None = None,
        mcp_servers: Any = None,
        mcp_server_names: list[str] | None = None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "name": name,
            "model": model,
            "system_prompt": system_prompt,
            "exclude_default_components": exclude_default_components,
            "tool_profile": tool_profile,
            "tools": tools,
            "inherit_mcp": inherit_mcp,
            "catalog_refs": catalog_refs,
            "mcp_servers": mcp_servers,
            "mcp_server_names": mcp_server_names,
        }
        body = {k: v for k, v in fields.items() if v is not None}
        try:
            async with HubClient(hub_url) as client:
                return (await client.update_agent(agent_id, body)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="Query real-time Antigravity quota usage (5h & Weekly remaining %).")
    async def usage_get(refresh: bool = False) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.get_usage(refresh=refresh)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="List available Antigravity models and the configured default model.")
    async def models_list(refresh: bool = False) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.get_models(refresh=refresh)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="List an Agent's Hub-scoped conversation sessions (optional keyword q).")
    async def agent_session_list(
        agent_id: str,
        q: str | None = None,
    ) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.list_sessions(agent_id, q=q)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="Create and activate a new blank conversation session for an idle Agent.")
    async def agent_session_create(
        agent_id: str,
        title: str | None = None,
    ) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.create_session(agent_id, title=title)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(
        description="Switch an idle Agent's active conversation session and return AgentDetail."
    )
    async def agent_session_switch(agent_id: str, session_id: str) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.activate_session(agent_id, session_id)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    return mcp


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="agy-mcp",
        description="Antigravity Persistent Agent Hub stdio MCP bridge",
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
