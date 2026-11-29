"""Zero-pollution per-Agent isolated --gemini-dir profile builder & cleaner."""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agy_sdk.errors import AgyValidationError
from agy_sdk.mcp_catalog import (
    list_workspace_agy_server_names,
    resolve_agent_mcp_mounts,
)
from agy_sdk.types import McpCatalogRef, McpServerConfig, McpTransport, SystemPromptMode

SAFE_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHADOW_DISABLED_ENTRY: dict[str, Any] = {"command": "/bin/false", "disabled": True}

# agy injects `<gemini-dir>/GEMINI.md` as a user rule after its native system prompt and
# silently drops everything beyond this many bytes of a rule file.
MAX_SYSTEM_PROMPT_BYTES = 24_000
PROFILE_RULES_FILENAME = "GEMINI.md"
# Root entries of the global gemini dir that must never leak into an Agent profile:
# `config/` is the per-Agent customization root, and GEMINI.md / AGENTS.md are the user's own
# global rules (agy would load them as rules of every Agent).
_PROFILE_OWNED_ROOT_ENTRIES = frozenset({"config", PROFILE_RULES_FILENAME, "AGENTS.md"})

# Default-agent tools of agy 1.5.19 minus `swarm` (decoded from a real request; `swarm` is not
# registrable for custom agents). A custom agent must list its tools: without `tools` agy grants
# only a small default set.
_CUSTOM_AGENT_TOOLS: tuple[str, ...] = (
    "read_file",
    "run_command",
    "manage_task",
    "update_steps",
    "send_message",
    "schedule",
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "write_file",
    "edit_file",
    "search_web",
    "run_workflow",
    "ask_question",
)


def validate_system_prompt(system_prompt: str) -> str:
    """Return the rule-file body for `system_prompt`; reject bodies agy would truncate."""
    body = system_prompt.strip()
    size = len(body.encode("utf-8"))
    if size > MAX_SYSTEM_PROMPT_BYTES:
        raise AgyValidationError(
            "SYSTEM_PROMPT_TOO_LARGE",
            f"system_prompt is {size} UTF-8 bytes after trimming; the limit is "
            f"{MAX_SYSTEM_PROMPT_BYTES} bytes (agy silently truncates longer rule files).",
            details={"received_bytes": size, "max_bytes": MAX_SYSTEM_PROMPT_BYTES},
        )
    return body


def launch_custom_agent(
    agent_id: str, system_prompt: str, mode: SystemPromptMode
) -> str | None:
    """Custom agent name to pass as `--agent`, or None to launch agy's default agent."""
    has_body = bool(validate_system_prompt(system_prompt))
    return agent_id if mode is SystemPromptMode.REPLACE and has_body else None


def _render_custom_agent(agent_id: str, body: str, inherit_mcp: bool) -> str:
    safe_desc = json.dumps(agent_id, ensure_ascii=False)
    tools_inline = ", ".join(_CUSTOM_AGENT_TOOLS)
    frontmatter = "\n".join(
        [
            "---",
            f"name: {agent_id}",
            f"description: {safe_desc}",
            "hidden: true",
            "mainAgent: true",
            "subagent: false",
            "excludeDefaultComponents: true",
            "inheritCustomizations: false",
            f"inheritMcp: {'true' if inherit_mcp else 'false'}",
            f"tools: [{tools_inline}]",
            "---",
            "",
        ]
    )
    return f"{frontmatter}{body}\n"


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


def _remove_entry(path: Path) -> None:
    """Remove a profile entry without ever following a symlink into the global dir."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _ensure_symlink(link_path: Path, target: Path) -> None:
    if link_path.is_symlink() and link_path.readlink() == target:
        return
    _remove_entry(link_path)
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


class ProfileStore:
    """Materializes and cleans isolated --gemini-dir profiles without touching global config.

    Profile materialization is mode-independent: when `system_prompt` is non-empty, both
    `<profile>/GEMINI.md` (for `append` mode) and `<profile>/config/agents/<id>.md` (for `replace`
    mode) are written atomically; `launch_custom_agent(...)` decides whether `--agent` is passed.
    """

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
        cwd: Path,
        system_prompt: str,
        inherit_mcp: bool,
        catalog_refs: Sequence[McpCatalogRef],
        mcp_servers: Sequence[McpServerConfig],
        disabled_inherited_mcps: Sequence[str] = (),
    ) -> Path:
        """Create/refresh isolated --gemini-dir profile enforcing CASE D_disabled_override."""
        resolved_cwd = cwd.expanduser().resolve()
        if not resolved_cwd.is_dir():
            raise AgyValidationError(
                "INVALID_CWD",
                f"Agent cwd does not exist or is not a directory: {cwd}",
                details={"cwd": str(cwd)},
            )

        rules_body = validate_system_prompt(system_prompt)

        # Single-source 3-layer MCP resolution (fail-closed before any profile writes).
        plan = resolve_agent_mcp_mounts(
            self._global_gemini_dir,
            resolved_cwd,
            inherit_mcp=inherit_mcp,
            catalog_refs=catalog_refs,
            mcp_servers=mcp_servers,
            disabled_inherited_mcps=disabled_inherited_mcps,
            strict=True,
        )
        effective_servers = plan.effective_servers

        prof_dir = self.profile_dir(agent_id)
        prof_dir.mkdir(parents=True, exist_ok=True)

        # Symlink shared global ~/.gemini entries (auth & sessions stay shared read/write);
        # profile-owned entries are never linked.
        if self._global_gemini_dir.is_dir():
            for item in self._global_gemini_dir.iterdir():
                if item.name in _PROFILE_OWNED_ROOT_ENTRIES:
                    continue
                _ensure_symlink(prof_dir / item.name, item)

        _remove_entry(prof_dir / "AGENTS.md")
        rules_path = prof_dir / PROFILE_RULES_FILENAME
        if rules_body:
            # os.replace swaps a stale global-GEMINI.md symlink entry without touching its target.
            _atomic_write_text(rules_path, rules_body, mode=0o644)
        else:
            _remove_entry(rules_path)

        cfg_dir = prof_dir / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        agents_dir = cfg_dir / "agents"
        _remove_entry(agents_dir)
        if rules_body:
            agents_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(
                agents_dir / f"{agent_id}.md",
                _render_custom_agent(agent_id, rules_body, bool(effective_servers)),
                mode=0o644,
            )

        global_cfg_dir = self._global_gemini_dir / "config"
        for shared_cfg_name in ("config.json", "projects"):
            src_item = global_cfg_dir / shared_cfg_name
            if src_item.exists():
                _ensure_symlink(cfg_dir / shared_cfg_name, src_item)

        # Empty .migrated marker prevents agy from re-running global migration logic.
        migrated_marker = cfg_dir / ".migrated"
        if not migrated_marker.exists():
            migrated_marker.write_text("", encoding="utf-8")

        # CASE D_disabled_override isolation + anti-recursion physical shield: the default agent
        # always loads workspace `.agents` MCP configs (which may contain agy-hub itself), so every
        # workspace server and every explicitly disabled server outside `effective_servers` is
        # shadow-disabled, even when no server is effective.
        mcp_payload: dict[str, Any] = {
            srv_name: _serialize_mcp_server(srv_spec)
            for srv_name, srv_spec in effective_servers.items()
        }
        shadow_names = list_workspace_agy_server_names(resolved_cwd) | set(
            plan.explicitly_disabled_names
        )
        for ws_name in sorted(shadow_names):
            if ws_name not in effective_servers:
                mcp_payload[ws_name] = dict(_SHADOW_DISABLED_ENTRY)

        _atomic_write_text(
            cfg_dir / "mcp_config.json",
            json.dumps({"mcpServers": mcp_payload}, indent=2, ensure_ascii=False) + "\n",
            mode=0o600,
        )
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
