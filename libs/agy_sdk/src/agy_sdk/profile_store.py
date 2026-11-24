"""Zero-pollution per-Agent isolated --gemini-dir profile builder & cleaner."""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agy_sdk.catalog import validate_builtin_tools
from agy_sdk.errors import AgyValidationError
from agy_sdk.mcp_catalog import (
    assert_no_self_hub_mcp_servers,
    discover_mcp_catalog_internal,
    is_self_hub_mcp_server,
    list_workspace_agy_server_names,
    resolve_catalog_refs_for_profile,
)
from agy_sdk.types import McpCatalogRef, McpCatalogSource, McpServerConfig, McpTransport

SAFE_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHADOW_DISABLED_ENTRY: dict[str, Any] = {"command": "/bin/false", "disabled": True}


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _ensure_symlink(link_path: Path, target: Path) -> None:
    if link_path.is_symlink():
        if link_path.readlink() == target:
            return
        link_path.unlink()
    elif link_path.exists():
        if link_path.is_dir():
            shutil.rmtree(link_path)
        else:
            link_path.unlink()
    link_path.symlink_to(target)


def _serialize_mcp_server(spec: McpServerConfig) -> dict[str, Any]:
    if spec.transport == McpTransport.HTTP:
        data: dict[str, Any] = {"url": spec.url}
        if spec.headers:
            data["headers"] = dict(spec.headers)
        return data

    data = {"command": spec.command, "args": list(spec.args)}
    if spec.env:
        data["env"] = dict(spec.env)
    if spec.cwd:
        data["cwd"] = spec.cwd
    return data


def _render_agent_markdown(
    *,
    agent_id: str,
    description: str,
    exclude_default_components: bool,
    frontmatter_inherit_mcp: bool,
    tools: Sequence[str],
    system_prompt: str,
) -> str:
    # JSON string encoding is valid double-quoted YAML scalar and escapes quotes/newlines safely.
    safe_desc = json.dumps(description or agent_id, ensure_ascii=False)
    tools_inline = ", ".join(tools)
    frontmatter = "\n".join(
        [
            "---",
            f"name: {agent_id}",
            f"description: {safe_desc}",
            "hidden: true",
            "mainAgent: true",
            "subagent: false",
            f"excludeDefaultComponents: {'true' if exclude_default_components else 'false'}",
            "inheritCustomizations: false",
            f"inheritMcp: {'true' if frontmatter_inherit_mcp else 'false'}",
            f"tools: [{tools_inline}]",
            "---",
            "",
        ]
    )
    body = system_prompt.strip()
    if body:
        return f"{frontmatter}{body}\n"
    return frontmatter


class ProfileStore:
    """Materializes and cleans isolated --gemini-dir profiles without touching global config."""

    def __init__(self, profiles_dir: Path, global_gemini_dir: Path) -> None:
        self._profiles_dir = profiles_dir
        self._global_gemini_dir = global_gemini_dir

    def profile_dir(self, agent_id: str) -> Path:
        if not SAFE_AGENT_ID_RE.match(agent_id):
            raise AgyValidationError(
                "INVALID_AGENT_ID",
                f"Invalid agent_id '{agent_id}': must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$",
                details={"agent_id": agent_id},
            )
        return self._profiles_dir / agent_id

    def build_profile(
        self,
        *,
        agent_id: str,
        name: str,
        cwd: Path,
        system_prompt: str,
        exclude_default_components: bool,
        tools: Sequence[str],
        inherit_mcp: bool,
        catalog_refs: Sequence[McpCatalogRef],
        mcp_servers: Sequence[McpServerConfig],
    ) -> Path:
        """Create/refresh isolated --gemini-dir profile enforcing CASE D_disabled_override."""
        resolved_cwd = cwd.expanduser().resolve()
        if not resolved_cwd.is_dir():
            raise AgyValidationError(
                "INVALID_CWD",
                f"Agent cwd does not exist or is not a directory: {cwd}",
                details={"cwd": str(cwd)},
            )

        validated_tools = validate_builtin_tools(tools)

        # Resolve catalog_refs & reject self-referencing MCP servers FIRST (fail-closed before I/O).
        resolved_catalog_servers = resolve_catalog_refs_for_profile(
            catalog_refs, self._global_gemini_dir, resolved_cwd
        )
        assert_no_self_hub_mcp_servers(resolved_catalog_servers)
        assert_no_self_hub_mcp_servers(mcp_servers)

        # Compute effective enabled MCP server map.
        effective_servers: dict[str, McpServerConfig] = {}
        if inherit_mcp:
            discovered = discover_mcp_catalog_internal(self._global_gemini_dir, resolved_cwd)
            # Load global first, then project_agy so workspace definitions override global,
            # while skipping self-referencing agy-hub/agy-mcp entries to prevent recursion.
            for src in (McpCatalogSource.GLOBAL, McpCatalogSource.PROJECT_AGY):
                for entry in discovered.entries:
                    if (
                        entry.source == src
                        and entry.server.enabled
                        and not is_self_hub_mcp_server(
                            entry.server.name, entry.server.command, entry.server.args
                        )
                    ):
                        effective_servers[entry.server.name] = entry.server

        # Explicitly selected catalog_refs are mounted unconditionally even if disabled globally.
        for srv in resolved_catalog_servers:
            effective_servers[srv.name] = srv
        for srv in mcp_servers:
            if srv.enabled:
                effective_servers[srv.name] = srv

        prof_dir = self.profile_dir(agent_id)
        prof_dir.mkdir(parents=True, exist_ok=True)

        # Symlink global ~/.gemini entries EXCEPT config/ so auth & sessions stay shared read/write
        # while config/ remains 100% isolated per Agent.
        if self._global_gemini_dir.is_dir():
            for item in self._global_gemini_dir.iterdir():
                if item.name == "config":
                    continue
                _ensure_symlink(prof_dir / item.name, item)

        cfg_dir = prof_dir / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)

        global_cfg_dir = self._global_gemini_dir / "config"
        for shared_cfg_name in ("config.json", "projects"):
            src_item = global_cfg_dir / shared_cfg_name
            if src_item.exists():
                _ensure_symlink(cfg_dir / shared_cfg_name, src_item)

        # Empty .migrated marker prevents agy from re-running global migration logic.
        migrated_marker = cfg_dir / ".migrated"
        if not migrated_marker.exists():
            migrated_marker.write_text("", encoding="utf-8")

        # CASE D_disabled_override isolation + anti-recursion physical shield:
        # - 0 effective enabled servers => inheritMcp: false strips call_mcp_tool completely.
        # - >=1 effective enabled server => inheritMcp: true + explicit mcp_config.json, AND
        #   shadow-disable every workspace .agents/.agent server not in effective_servers
        #   (covers unselected servers when inherit_mcp=False AND skipped self-hub servers
        #   when inherit_mcp=True).
        mcp_payload: dict[str, Any] = {}
        if not effective_servers:
            frontmatter_inherit_mcp = False
        else:
            frontmatter_inherit_mcp = True
            for srv_name, srv_spec in effective_servers.items():
                mcp_payload[srv_name] = _serialize_mcp_server(srv_spec)
            workspace_agy_names = list_workspace_agy_server_names(resolved_cwd)
            for ws_name in sorted(workspace_agy_names):
                if ws_name not in effective_servers:
                    mcp_payload[ws_name] = dict(_SHADOW_DISABLED_ENTRY)

        _atomic_write_text(
            cfg_dir / "mcp_config.json",
            json.dumps({"mcpServers": mcp_payload}, indent=2, ensure_ascii=False) + "\n",
            mode=0o600,
        )

        agents_dir = cfg_dir / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        for existing_md in agents_dir.glob("*.md"):
            if existing_md.name != f"{agent_id}.md":
                existing_md.unlink(missing_ok=True)

        agent_md = _render_agent_markdown(
            agent_id=agent_id,
            description=name,
            exclude_default_components=exclude_default_components,
            frontmatter_inherit_mcp=frontmatter_inherit_mcp,
            tools=validated_tools,
            system_prompt=system_prompt,
        )
        _atomic_write_text(agents_dir / f"{agent_id}.md", agent_md, mode=0o644)
        return prof_dir

    def remove_profile(self, agent_id: str) -> None:
        """Delete isolated profile dir without following symlinks into global ~/.gemini."""
        prof_dir = self.profile_dir(agent_id)
        if not prof_dir.exists() and not prof_dir.is_symlink():
            return
        if prof_dir.is_symlink():
            prof_dir.unlink()
            return
        shutil.rmtree(prof_dir)
