"""stdio MCP server exposing 20 tools backed solely by the local Daemon HTTP API."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from agy_hub.config import HubConfig
from agy_hub.logic.hub_client import HubClient
from agy_hub.logic.models import HubError, Origin


def file_uri_to_path(uri: str) -> str | None:
    """Decode a file:// URI (including percent-encoded CJK segments) to a local path."""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    decoded = unquote(parsed.path)
    return decoded or None


async def resolve_caller_cwd(
    *,
    explicit_cwd: str | None,
    cli_cwd: Path | None,
    ctx: Context[Any, Any] | None,
    startup_cwd: Path,
) -> str:
    """Resolve effective project cwd: explicit -> --cwd -> MCP roots/list -> os.getcwd()."""
    if explicit_cwd and explicit_cwd.strip():
        return explicit_cwd.strip()
    if cli_cwd is not None:
        return str(cli_cwd)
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
                        return local_path
    return str(startup_cwd)


def _format_hub_error(exc: HubError) -> RuntimeError:
    payload = exc.to_envelope().model_dump(mode="json")
    return RuntimeError(json.dumps(payload, ensure_ascii=False))


def build_mcp_server(
    hub_url: str,
    *,
    cli_cwd: Path | None = None,
    startup_cwd: Path | None = None,
) -> MCPServer:
    """Construct the stdio MCP bridge server (20 tools, stamps origin='mcp')."""
    base_cwd = (startup_cwd or Path.cwd()).resolve()
    resolved_cli_cwd = cli_cwd.expanduser().resolve() if cli_cwd is not None else None
    mcp = MCPServer(
        name="antigravity-agent-hub",
        instructions=(
            "Local persistent Agent Hub for Google Antigravity CLI (agy). "
            "Agents default to your project directory and model gemini-4-neon-xhigh; "
            "agent_send defaults to interrupt=true, wait=false and returns wait_command."
        ),
    )

    @mcp.tool(description="Discover available read-only MCP servers (global + project).")
    async def mcp_list_available(
        cwd: str | None = None,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        target_cwd = await resolve_caller_cwd(
            explicit_cwd=cwd, cli_cwd=resolved_cli_cwd, ctx=ctx, startup_cwd=base_cwd
        )
        try:
            async with HubClient(hub_url) as client:
                return (await client.list_mcp_catalog(cwd=target_cwd)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="List reusable Agent role presets.")
    async def preset_list(created_by: str | None = None) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.list_presets(created_by=created_by)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="Create a reusable Agent role preset (tagged created_by='mcp').")
    async def preset_create(
        name: str,
        description: str = "",
        model: str | None = None,
        system_prompt: str = "",
        exclude_default_components: bool = True,
        tools: list[str] | None = None,
        inherit_mcp: bool = False,
        catalog_refs: list[dict[str, Any]] | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        mcp_server_names: list[str] | None = None,
        cwd: str | None = None,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        target_cwd = await resolve_caller_cwd(
            explicit_cwd=cwd, cli_cwd=resolved_cli_cwd, ctx=ctx, startup_cwd=base_cwd
        )
        body: dict[str, Any] = {
            "name": name,
            "description": description,
            "model": model,
            "system_prompt": system_prompt,
            "exclude_default_components": exclude_default_components,
            "tools": tools,
            "inherit_mcp": inherit_mcp,
            "catalog_refs": catalog_refs or [],
            "mcp_servers": mcp_servers or [],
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
            "Create a persistent Agent (defaults to caller cwd or resolves cwd from project_id, "
            "tagged 'mcp')."
        )
    )
    async def agent_create(
        name: str | None = None,
        cwd: str | None = None,
        project_id: str | None = None,
        preset_id: str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        exclude_default_components: bool | None = None,
        tools: list[str] | None = None,
        inherit_mcp: bool | None = None,
        catalog_refs: list[dict[str, Any]] | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        mcp_server_names: list[str] | None = None,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        has_explicit_cwd = bool(cwd and cwd.strip())
        has_project_id = bool(project_id and project_id.strip())
        body: dict[str, Any] = {
            "name": name,
            "preset_id": preset_id,
            "model": model,
            "system_prompt": system_prompt,
            "exclude_default_components": exclude_default_components,
            "tools": tools,
            "inherit_mcp": inherit_mcp,
            "catalog_refs": catalog_refs,
            "mcp_servers": mcp_servers,
            "mcp_server_names": mcp_server_names,
            "created_by": Origin.MCP.value,
        }
        if project_id is not None:
            body["project_id"] = project_id
        if has_explicit_cwd or not has_project_id:
            body["cwd"] = await resolve_caller_cwd(
                explicit_cwd=cwd, cli_cwd=resolved_cli_cwd, ctx=ctx, startup_cwd=base_cwd
            )
        try:
            async with HubClient(hub_url) as client:
                return (await client.create_agent(body)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="List persistent Agents with optional cwd, status, and origin filters.")
    async def agent_list(
        cwd: str | None = None,
        status: str | None = None,
        created_by: str | None = None,
    ) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (
                    await client.list_agents(cwd=cwd, status=status, created_by=created_by)
                ).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(
        description="Send a prompt (default interrupt=true, wait=false; returns wait_command)."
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
            "Update an idle Agent's configuration (name, model, system_prompt, tools, or MCP)."
        )
    )
    async def agent_update(
        agent_id: str,
        name: str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        exclude_default_components: bool | None = None,
        tools: list[str] | None = None,
        inherit_mcp: bool | None = None,
        catalog_refs: list[dict[str, Any]] | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        mcp_server_names: list[str] | None = None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "name": name,
            "model": model,
            "system_prompt": system_prompt,
            "exclude_default_components": exclude_default_components,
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

    @mcp.tool(description="List all registered workspace Projects with agent and running counts.")
    async def project_list() -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.list_projects()).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(
        description=(
            "Ensure a workspace Project exists for cwd (defaults to caller cwd; idempotent)."
        )
    )
    async def project_create(
        cwd: str | None = None,
        name: str | None = None,
        ctx: Context[Any, Any] | None = None,
    ) -> dict[str, Any]:
        target_cwd = await resolve_caller_cwd(
            explicit_cwd=cwd, cli_cwd=resolved_cli_cwd, ctx=ctx, startup_cwd=base_cwd
        )
        try:
            async with HubClient(hub_url) as client:
                return (await client.ensure_project(target_cwd, name=name)).model_dump(mode="json")
        except HubError as exc:
            raise _format_hub_error(exc) from exc

    @mcp.tool(description="Rename a workspace Project display name (cwd stays immutable).")
    async def project_rename(project_id: str, name: str) -> dict[str, Any]:
        try:
            async with HubClient(hub_url) as client:
                return (await client.update_project(project_id, {"name": name})).model_dump(
                    mode="json"
                )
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
