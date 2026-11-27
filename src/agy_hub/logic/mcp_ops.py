"""Single-source domain OP specification, parameter validation, and help renderer for agy-mcp.

Pure logic module: zero `agy_sdk`, web/MCP framework, or `os.environ` imports.
Authoritatively defines the 4 domain OP tools (`agent`, `session`, `mcp`, `hub`) shared by
`guide.py` (/help & MCP instructions) and `mcp_bridge/server.py` (runtime dispatch).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

from agy_hub.logic.models import HubError

ParamTypeName = Literal[
    "str",
    "bool",
    "int",
    "number",
    "list_str",
    "list_dict",
    "mcp_servers",
]

AgentOpName = Literal[
    "list",
    "create",
    "update",
    "send",
    "messages",
    "cancel",
    "close",
    "reopen",
    "delete",
    "help",
]
SessionOpName = Literal["list", "create", "switch", "compact", "help"]
McpOpName = Literal["catalog", "status", "start", "stop", "reconnect", "help"]
HubOpName = Literal["guide", "usage", "models", "preset_list", "preset_create", "help"]

MCP_TOOL_NAMES: tuple[str, ...] = ("agent", "session", "mcp", "hub")
MCP_TOOL_COUNT: int = len(MCP_TOOL_NAMES)

AGENT_OPS: tuple[str, ...] = (
    "list",
    "create",
    "update",
    "send",
    "messages",
    "cancel",
    "close",
    "reopen",
    "delete",
    "help",
)
SESSION_OPS: tuple[str, ...] = ("list", "create", "switch", "compact", "help")
MCP_OPS: tuple[str, ...] = ("catalog", "status", "start", "stop", "reconnect", "help")
HUB_OPS: tuple[str, ...] = ("guide", "usage", "models", "preset_list", "preset_create", "help")

# All 15 (tool, op) operations accepting an `agent_id` that MUST pass single-project cwd scope check
AGENT_SCOPED_OPS: frozenset[tuple[str, str]] = frozenset(
    {
        ("agent", "update"),
        ("agent", "send"),
        ("agent", "messages"),
        ("agent", "cancel"),
        ("agent", "close"),
        ("agent", "reopen"),
        ("agent", "delete"),
        ("session", "list"),
        ("session", "create"),
        ("session", "switch"),
        ("session", "compact"),
        ("mcp", "status"),
        ("mcp", "start"),
        ("mcp", "stop"),
        ("mcp", "reconnect"),
    }
)


@dataclass(frozen=True)
class ParamSpec:
    """Declarative parameter schema for one OP input key."""

    name: str
    param_type: ParamTypeName
    required: bool = False
    default: Any = None
    non_empty: bool = False
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "type": self.param_type,
            "required": self.required,
            "description": self.description,
        }
        if not self.required:
            out["default"] = self.default
        return out


@dataclass(frozen=True)
class OpSpec:
    """Declarative operation schema inside a domain OP tool."""

    name: str
    summary: str
    params: tuple[ParamSpec, ...] = ()
    example: dict[str, Any] | None = None
    requires_agent_scope: bool = False

    def param_map(self) -> dict[str, ParamSpec]:
        return {spec.name: spec for spec in self.params}

    def required_param_names(self) -> tuple[str, ...]:
        return tuple(spec.name for spec in self.params if spec.required)

    def optional_param_names(self) -> tuple[str, ...]:
        return tuple(spec.name for spec in self.params if not spec.required)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "op": self.name,
            "summary": self.summary,
            "params": [spec.to_dict() for spec in self.params],
        }
        if self.example is not None:
            out["example"] = self.example
        return out


@dataclass(frozen=True)
class ToolSpec:
    """Declarative specification for one domain OP MCP tool."""

    name: str
    summary: str
    ops: tuple[OpSpec, ...]
    notes: tuple[str, ...] = ()

    def op_map(self) -> dict[str, OpSpec]:
        return {spec.name: spec for spec in self.ops}


def _help_op(tool_name: str, summary: str) -> OpSpec:
    return OpSpec(
        name="help",
        summary=summary,
        params=(
            ParamSpec(
                name="op",
                param_type="str",
                required=False,
                default=None,
                non_empty=True,
                description="Optional specific op name to inspect.",
            ),
        ),
        example={"op": "help", "params": {"op": "list" if tool_name != "hub" else "guide"}},
    )


_AGENT_CONFIG_PARAMS: tuple[ParamSpec, ...] = (
    ParamSpec("name", "str", False, None, False, "Agent display name."),
    ParamSpec("model", "str", False, None, False, "Model ID (defaults to Hub default_model)."),
    ParamSpec("system_prompt", "str", False, None, False, "Custom system prompt text."),
    ParamSpec(
        "exclude_default_components",
        "bool",
        False,
        None,
        False,
        "Strip default agy scaffold components (default true).",
    ),
    ParamSpec(
        "tool_profile",
        "str",
        False,
        None,
        False,
        "Shortcut profile: 'pure_chat' | 'read_only' | 'full_coder'.",
    ),
    ParamSpec("tools", "list_str", False, None, False, "Explicit built-in tool whitelist."),
    ParamSpec(
        "inherit_mcp",
        "bool",
        False,
        None,
        False,
        "Inherit global & workspace MCPs (default false; self-hub always skipped).",
    ),
    ParamSpec(
        "catalog_refs",
        "list_dict",
        False,
        None,
        False,
        "Explicit catalog refs [{name, source, enabled?}].",
    ),
    ParamSpec(
        "mcp_servers",
        "mcp_servers",
        False,
        None,
        False,
        "Custom MCP servers (list, {'mcpServers': {...}} dict, flat dict, or JSONC string).",
    ),
    ParamSpec(
        "mcp_server_names",
        "list_str",
        False,
        None,
        False,
        "Short catalog MCP names resolved by project_agy > project_mcp > global.",
    ),
)

_PRESET_CONFIG_PARAMS: tuple[ParamSpec, ...] = (
    ParamSpec("description", "str", False, "", False, "Short preset description."),
    ParamSpec("model", "str", False, None, False, "Model ID."),
    ParamSpec("system_prompt", "str", False, "", False, "Preset system prompt text."),
    ParamSpec(
        "exclude_default_components",
        "bool",
        False,
        True,
        False,
        "Strip default agy scaffold components (default true).",
    ),
    ParamSpec(
        "tool_profile",
        "str",
        False,
        None,
        False,
        "Shortcut profile: 'pure_chat' | 'read_only' | 'full_coder'.",
    ),
    ParamSpec("tools", "list_str", False, None, False, "Explicit built-in tool whitelist."),
    ParamSpec("inherit_mcp", "bool", False, False, False, "Inherit global & workspace MCPs."),
    ParamSpec("catalog_refs", "list_dict", False, None, False, "Catalog MCP references."),
    ParamSpec(
        "mcp_servers",
        "mcp_servers",
        False,
        None,
        False,
        "Custom MCP servers (list, {'mcpServers': {...}} dict, flat dict, or JSONC string).",
    ),
    ParamSpec(
        "mcp_server_names",
        "list_str",
        False,
        None,
        False,
        "Short catalog MCP names resolved in current project.",
    ),
)


MCP_OP_SPECS: dict[str, ToolSpec] = {
    "agent": ToolSpec(
        name="agent",
        summary=(
            "Manage persistent project-scoped Agents: inspect project overview, create/update "
            "configs, dispatch async prompts, inspect turns, and control Agent lifecycle."
        ),
        notes=(
            "Call agent(op='list') ONCE first to inspect active project agents, defaults, "
            "presets, and available_mcps.",
            "All agent_id operations enforce current project cwd scope "
            "(cross-project calls fail with 403 PROJECT_SCOPE_VIOLATION).",
            "agent(op='send') defaults to interrupt=true, wait=false and returns wait_command.",
        ),
        ops=(
            OpSpec(
                name="list",
                summary=(
                    "Return compact live snapshot of current project's active agents, defaults, "
                    "presets, and selectable available_mcps."
                ),
                params=(
                    ParamSpec("status", "str", False, None, False, "Filter by agent status."),
                    ParamSpec(
                        "created_by", "str", False, None, False, "Filter by origin (mcp|human|cli)."
                    ),
                    ParamSpec(
                        "include_closed",
                        "bool",
                        False,
                        False,
                        False,
                        "Include closed agents (default false).",
                    ),
                ),
                example={"op": "list"},
            ),
            OpSpec(
                name="create",
                summary="Create a persistent Agent strictly bound to the current project cwd.",
                params=(
                    ParamSpec("name", "str", False, None, False, "Agent display name."),
                    ParamSpec("preset_id", "str", False, None, False, "Optional starter preset."),
                    *_AGENT_CONFIG_PARAMS[1:],
                ),
                example={
                    "op": "create",
                    "params": {"name": "Reviewer", "tool_profile": "read_only"},
                },
            ),
            OpSpec(
                name="update",
                summary="Update an idle project Agent's model, prompt, tools, or MCP config.",
                params=(
                    ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),
                    *_AGENT_CONFIG_PARAMS,
                ),
                example={
                    "op": "update",
                    "params": {"agent_id": "agt_xxx", "tool_profile": "full_coder"},
                },
                requires_agent_scope=True,
            ),
            OpSpec(
                name="send",
                summary=(
                    "Dispatch a prompt asynchronously (default interrupt=true, wait=false) "
                    "and return turn_id + wait_command."
                ),
                params=(
                    ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),
                    ParamSpec("prompt", "str", True, None, True, "Prompt text to send."),
                    ParamSpec(
                        "interrupt",
                        "bool",
                        False,
                        True,
                        False,
                        "Cancel active running turn first (default true).",
                    ),
                    ParamSpec(
                        "wait",
                        "bool",
                        False,
                        False,
                        False,
                        "Block until completion (default false; prefer shell wait_command).",
                    ),
                    ParamSpec(
                        "timeout_sec",
                        "number",
                        False,
                        120.0,
                        False,
                        "Wait timeout in seconds when wait=true (default 120.0).",
                    ),
                ),
                example={
                    "op": "send",
                    "params": {"agent_id": "agt_xxx", "prompt": "Review recent changes."},
                },
                requires_agent_scope=True,
            ),
            OpSpec(
                name="messages",
                summary="Read turn history and optional trace records for a project Agent.",
                params=(
                    ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),
                    ParamSpec("session_id", "str", False, None, False, "Optional Hub session ID."),
                    ParamSpec("turn_id", "str", False, None, False, "Optional single turn ID."),
                    ParamSpec(
                        "limit", "int", False, 20, False, "Max turns to return (default 20)."
                    ),
                    ParamSpec(
                        "include_trace",
                        "bool",
                        False,
                        True,
                        False,
                        "Include thinking/tool_calls trace (default true).",
                    ),
                ),
                example={"op": "messages", "params": {"agent_id": "agt_xxx", "limit": 5}},
                requires_agent_scope=True,
            ),
            OpSpec(
                name="cancel",
                summary="Cancel a project Agent's currently running turn.",
                params=(
                    ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),
                    ParamSpec("reason", "str", False, None, False, "Optional cancellation reason."),
                ),
                example={"op": "cancel", "params": {"agent_id": "agt_xxx"}},
                requires_agent_scope=True,
            ),
            OpSpec(
                name="close",
                summary="Close a project Agent (stops agy process & profile, preserves history).",
                params=(ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),),
                example={"op": "close", "params": {"agent_id": "agt_xxx"}},
                requires_agent_scope=True,
            ),
            OpSpec(
                name="reopen",
                summary="Reopen a closed project Agent (rebuilds isolated profile & marks idle).",
                params=(ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),),
                example={"op": "reopen", "params": {"agent_id": "agt_xxx"}},
                requires_agent_scope=True,
            ),
            OpSpec(
                name="delete",
                summary="Permanently delete a project Agent, its isolated profile, and history.",
                params=(ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),),
                example={"op": "delete", "params": {"agent_id": "agt_xxx"}},
                requires_agent_scope=True,
            ),
            _help_op("agent", "Return single-source parameter specs and examples for `agent` ops."),
        ),
    ),
    "session": ToolSpec(
        name="session",
        summary=(
            "Manage multi-session conversation history and in-place context compaction for "
            "Agents in the current project."
        ),
        notes=(
            "Use agent(op='messages', params={'agent_id': ..., 'session_id': ...}) to read turns.",
            "All session operations enforce current project cwd scope "
            "(cross-project calls fail with 403 PROJECT_SCOPE_VIOLATION).",
        ),
        ops=(
            OpSpec(
                name="list",
                summary="List an Agent's Hub-scoped conversation sessions (optional keyword q).",
                params=(
                    ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),
                    ParamSpec("q", "str", False, None, False, "Optional search keyword."),
                ),
                example={"op": "list", "params": {"agent_id": "agt_xxx"}},
                requires_agent_scope=True,
            ),
            OpSpec(
                name="create",
                summary="Create and activate a new blank conversation session for an idle Agent.",
                params=(
                    ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),
                    ParamSpec("title", "str", False, None, False, "Optional session title."),
                ),
                example={
                    "op": "create",
                    "params": {"agent_id": "agt_xxx", "title": "Refactor plan"},
                },
                requires_agent_scope=True,
            ),
            OpSpec(
                name="switch",
                summary="Switch an idle Agent's active conversation session.",
                params=(
                    ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),
                    ParamSpec("session_id", "str", True, None, True, "Target Hub session ID."),
                ),
                example={
                    "op": "switch",
                    "params": {"agent_id": "agt_xxx", "session_id": "ses_yyy"},
                },
                requires_agent_scope=True,
            ),
            OpSpec(
                name="compact",
                summary=(
                    "Compact an idle Agent's active session context in-place into a durable "
                    "checkpoint summary."
                ),
                params=(
                    ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),
                    ParamSpec(
                        "focus",
                        "str",
                        False,
                        None,
                        False,
                        "Optional compaction focus instructions.",
                    ),
                    ParamSpec(
                        "wait",
                        "bool",
                        False,
                        False,
                        False,
                        "Wait for compaction completion (default false).",
                    ),
                    ParamSpec(
                        "timeout_sec",
                        "number",
                        False,
                        120.0,
                        False,
                        "Wait timeout in seconds when wait=true (default 120.0).",
                    ),
                ),
                example={
                    "op": "compact",
                    "params": {"agent_id": "agt_xxx", "wait": True, "focus": "keep API contracts"},
                },
                requires_agent_scope=True,
            ),
            _help_op(
                "session", "Return single-source parameter specs and examples for `session` ops."
            ),
        ),
    ),
    "mcp": ToolSpec(
        name="mcp",
        summary=(
            "Inspect and control external MCP servers mounted on current-project Agents: "
            "5-file catalog discovery, per-MCP start/stop (config preserved), single-Agent "
            "or batch reconnect with immediate agy acp prewarm."
        ),
        notes=(
            "Running Agents are protected by default (409 AGENT_BUSY for single-Agent ops, "
            "skipped_running_ids for batch reconnect); pass interrupt=true to interrupt, "
            "prewarm fresh agy acp preserving conversation_id, and auto-resume.",
            "mcp(op='reconnect') requires at least one of agent_id or name.",
            "All operations are strictly scoped to the caller's current project cwd.",
        ),
        ops=(
            OpSpec(
                name="catalog",
                summary=(
                    "Discover read-only MCP servers across 5 config files for the current project "
                    "(marking self-referencing servers with blocked_reason)."
                ),
                params=(),
                example={"op": "catalog"},
            ),
            OpSpec(
                name="status",
                summary=(
                    "Inspect mounted MCP status: pass agent_id (optional name) for one Agent, "
                    "or omit agent_id (optional name) for current-project runtime groups."
                ),
                params=(
                    ParamSpec("agent_id", "str", False, None, True, "Optional target Agent ID."),
                    ParamSpec("name", "str", False, None, True, "Optional MCP server name filter."),
                ),
                example={"op": "status", "params": {"agent_id": "agt_xxx"}},
                requires_agent_scope=True,
            ),
            OpSpec(
                name="start",
                summary=(
                    "Start a stopped mounted MCP on an Agent, rebuild profile from latest disk "
                    "config, and immediately prewarm fresh agy acp."
                ),
                params=(
                    ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),
                    ParamSpec("name", "str", True, None, True, "Mounted MCP server name."),
                    ParamSpec(
                        "interrupt",
                        "bool",
                        False,
                        False,
                        False,
                        "Interrupt running Agent and auto-resume after prewarm (default false).",
                    ),
                ),
                example={"op": "start", "params": {"agent_id": "agt_xxx", "name": "ppwiki"}},
                requires_agent_scope=True,
            ),
            OpSpec(
                name="stop",
                summary=(
                    "Stop a mounted MCP on an Agent (preserving config), write disabled shadow, "
                    "and immediately prewarm fresh agy acp."
                ),
                params=(
                    ParamSpec("agent_id", "str", True, None, True, "Target Agent ID."),
                    ParamSpec("name", "str", True, None, True, "Mounted MCP server name."),
                    ParamSpec(
                        "interrupt",
                        "bool",
                        False,
                        False,
                        False,
                        "Interrupt running Agent and auto-resume after prewarm (default false).",
                    ),
                ),
                example={"op": "stop", "params": {"agent_id": "agt_xxx", "name": "ppwiki"}},
                requires_agent_scope=True,
            ),
            OpSpec(
                name="reconnect",
                summary=(
                    "Reconnect MCPs with latest disk config & immediate agy acp prewarm: "
                    "(agent_id, name?) for one Agent, or (name) to batch-reconnect current project."
                ),
                params=(
                    ParamSpec(
                        "agent_id",
                        "str",
                        False,
                        None,
                        True,
                        "Target Agent ID (omit for current-project batch reconnect by name).",
                    ),
                    ParamSpec(
                        "name",
                        "str",
                        False,
                        None,
                        True,
                        "MCP server name (omit with agent_id to reconnect whole Agent).",
                    ),
                    ParamSpec(
                        "interrupt",
                        "bool",
                        False,
                        False,
                        False,
                        "Interrupt running Agents and auto-resume after prewarm (default false).",
                    ),
                ),
                example={"op": "reconnect", "params": {"name": "ppwiki", "interrupt": False}},
                requires_agent_scope=True,
            ),
            _help_op("mcp", "Return single-source parameter specs and examples for `mcp` ops."),
        ),
    ),
    "hub": ToolSpec(
        name="hub",
        summary=(
            "Query Hub guide, real-time Antigravity quota usage, available models, and reusable "
            "Agent role presets."
        ),
        notes=(
            "agy CLI binary version updates stay in Web Console / `agy-agent runtime` CLI.",
            "Call hub(op='guide') for the full Markdown manual.",
        ),
        ops=(
            OpSpec(
                name="guide",
                summary="Return the full AI & human usage guide Markdown and tool_count.",
                params=(),
                example={"op": "guide"},
            ),
            OpSpec(
                name="usage",
                summary="Query real-time Antigravity quota usage (5h & Weekly remaining %).",
                params=(
                    ParamSpec(
                        "refresh",
                        "bool",
                        False,
                        False,
                        False,
                        "Bypass TTL cache and re-query live usage (default false).",
                    ),
                ),
                example={"op": "usage", "params": {"refresh": False}},
            ),
            OpSpec(
                name="models",
                summary="List available Antigravity models and the configured default model.",
                params=(
                    ParamSpec(
                        "refresh",
                        "bool",
                        False,
                        False,
                        False,
                        "Bypass TTL cache and refresh model list (default false).",
                    ),
                ),
                example={"op": "models"},
            ),
            OpSpec(
                name="preset_list",
                summary="List reusable Agent role presets (compact summaries by default).",
                params=(
                    ParamSpec(
                        "created_by", "str", False, None, False, "Filter by origin (mcp|human|cli)."
                    ),
                    ParamSpec(
                        "include_prompt",
                        "bool",
                        False,
                        False,
                        False,
                        "Include full system_prompt text (default false).",
                    ),
                ),
                example={"op": "preset_list"},
            ),
            OpSpec(
                name="preset_create",
                summary="Create a reusable Agent role preset in the current project.",
                params=(
                    ParamSpec("name", "str", True, None, True, "Unique preset name."),
                    *_PRESET_CONFIG_PARAMS,
                ),
                example={
                    "op": "preset_create",
                    "params": {"name": "Fast Reviewer", "tool_profile": "read_only"},
                },
            ),
            _help_op("hub", "Return single-source parameter specs and examples for `hub` ops."),
        ),
    ),
}


def _validate_value_type(
    tool_name: str,
    op_name: str,
    spec: ParamSpec,
    value: Any,
) -> Any:
    """Strictly validate one param value; NEVER allows bool to masquerade as int/float."""
    ptype = spec.param_type
    if ptype == "str":
        if not isinstance(value, str):
            raise HubError(
                "INVALID_PARAMS",
                f"Parameter '{spec.name}' for {tool_name}(op='{op_name}') must be a string, "
                f"got {type(value).__name__}.",
                status_code=400,
                details={"tool": tool_name, "op": op_name, "param": spec.name, "expected": "str"},
            )
        if spec.non_empty:
            cleaned = value.strip()
            if not cleaned:
                raise HubError(
                    "INVALID_PARAMS",
                    f"Parameter '{spec.name}' for {tool_name}(op='{op_name}') must not be blank.",
                    status_code=400,
                    details={"tool": tool_name, "op": op_name, "param": spec.name},
                )
            return cleaned
        return value

    if ptype == "bool":
        if not isinstance(value, bool):
            raise HubError(
                "INVALID_PARAMS",
                f"Parameter '{spec.name}' for {tool_name}(op='{op_name}') must be a boolean, "
                f"got {type(value).__name__}.",
                status_code=400,
                details={"tool": tool_name, "op": op_name, "param": spec.name, "expected": "bool"},
            )
        return value

    if ptype == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise HubError(
                "INVALID_PARAMS",
                f"Parameter '{spec.name}' for {tool_name}(op='{op_name}') must be an integer "
                f"(booleans rejected), got {type(value).__name__}.",
                status_code=400,
                details={"tool": tool_name, "op": op_name, "param": spec.name, "expected": "int"},
            )
        return value

    if ptype == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise HubError(
                "INVALID_PARAMS",
                f"Parameter '{spec.name}' for {tool_name}(op='{op_name}') must be a number "
                f"(booleans rejected), got {type(value).__name__}.",
                status_code=400,
                details={
                    "tool": tool_name,
                    "op": op_name,
                    "param": spec.name,
                    "expected": "number",
                },
            )
        num = float(value)
        if not math.isfinite(num):
            raise HubError(
                "INVALID_PARAMS",
                f"Parameter '{spec.name}' for {tool_name}(op='{op_name}') must be a finite number.",
                status_code=400,
                details={"tool": tool_name, "op": op_name, "param": spec.name},
            )
        return num

    if ptype == "list_str":
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise HubError(
                "INVALID_PARAMS",
                f"Parameter '{spec.name}' for {tool_name}(op='{op_name}') must be a list of "
                "strings.",
                status_code=400,
                details={
                    "tool": tool_name,
                    "op": op_name,
                    "param": spec.name,
                    "expected": "list[str]",
                },
            )
        return list(value)

    if ptype == "list_dict":
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise HubError(
                "INVALID_PARAMS",
                f"Parameter '{spec.name}' for {tool_name}(op='{op_name}') must be a list of "
                "objects.",
                status_code=400,
                details={
                    "tool": tool_name,
                    "op": op_name,
                    "param": spec.name,
                    "expected": "list[dict]",
                },
            )
        return list(value)

    if ptype == "mcp_servers":
        if not isinstance(value, (list, dict, str)):
            raise HubError(
                "INVALID_PARAMS",
                f"Parameter '{spec.name}' for {tool_name}(op='{op_name}') must be a list, "
                f"object, or JSON string, got {type(value).__name__}.",
                status_code=400,
                details={
                    "tool": tool_name,
                    "op": op_name,
                    "param": spec.name,
                    "expected": "list | dict | str",
                },
            )
        return value

    raise HubError(
        "INVALID_PARAMS",
        f"Unsupported parameter type '{ptype}' for '{spec.name}'.",
        status_code=400,
    )


def validate_op_params(
    tool_name: str,
    op: str,
    params: Any = None,
) -> dict[str, Any]:
    """Validate `(tool_name, op, params)` against the single-source OP registry or fail loudly."""
    tool_spec = MCP_OP_SPECS.get(tool_name)
    if tool_spec is None:
        raise HubError(
            "INVALID_PARAMS",
            f"Unknown MCP domain tool '{tool_name}'. Allowed tools: {', '.join(MCP_TOOL_NAMES)}.",
            status_code=400,
            details={"tool": tool_name, "allowed_tools": list(MCP_TOOL_NAMES)},
        )

    op_map = tool_spec.op_map()
    if not isinstance(op, str) or op not in op_map:
        allowed_ops = list(op_map.keys())
        raise HubError(
            "INVALID_PARAMS",
            f"Unknown op '{op}' for tool '{tool_name}'. Allowed ops: {', '.join(allowed_ops)}.",
            status_code=400,
            details={"tool": tool_name, "op": op, "allowed_ops": allowed_ops},
        )

    if params is None:
        raw_params: dict[str, Any] = {}
    elif isinstance(params, dict):
        raw_params = dict(params)
    else:
        raise HubError(
            "INVALID_PARAMS",
            f"Parameter 'params' for {tool_name}(op='{op}') must be an object or null, "
            f"got {type(params).__name__}.",
            status_code=400,
            details={"tool": tool_name, "op": op, "expected": "dict | None"},
        )

    op_spec = op_map[op]
    param_specs = op_spec.param_map()

    unknown_keys = sorted(k for k in raw_params if k not in param_specs)
    if unknown_keys:
        raise HubError(
            "INVALID_PARAMS",
            f"Unknown parameter(s) for {tool_name}(op='{op}'): {', '.join(unknown_keys)}. "
            f"Allowed: {', '.join(param_specs.keys()) or 'none'}.",
            status_code=400,
            details={
                "tool": tool_name,
                "op": op,
                "unknown_params": unknown_keys,
                "allowed_params": list(param_specs.keys()),
            },
        )

    normalized: dict[str, Any] = {}
    for pname, pspec in param_specs.items():
        if pname not in raw_params:
            if pspec.required:
                raise HubError(
                    "INVALID_PARAMS",
                    f"Missing required parameter '{pname}' for {tool_name}(op='{op}').",
                    status_code=400,
                    details={"tool": tool_name, "op": op, "missing_param": pname},
                )
            normalized[pname] = pspec.default
            continue

        raw_val = raw_params[pname]
        if raw_val is None:
            if pspec.required or pspec.default is not None:
                raise HubError(
                    "INVALID_PARAMS",
                    f"Parameter '{pname}' for {tool_name}(op='{op}') must not be null.",
                    status_code=400,
                    details={"tool": tool_name, "op": op, "param": pname},
                )
            normalized[pname] = None
            continue

        normalized[pname] = _validate_value_type(tool_name, op, pspec, raw_val)

    # Cross-field rules
    if op == "help" and normalized.get("op") is not None:
        target_op = normalized["op"]
        if target_op not in op_map:
            allowed_ops = list(op_map.keys())
            raise HubError(
                "INVALID_PARAMS",
                f"Unknown help target op '{target_op}' for tool '{tool_name}'. "
                f"Allowed ops: {', '.join(allowed_ops)}.",
                status_code=400,
                details={"tool": tool_name, "op": target_op, "allowed_ops": allowed_ops},
            )

    if (
        tool_name == "mcp"
        and op == "reconnect"
        and not normalized.get("agent_id")
        and not normalized.get("name")
    ):
        raise HubError(
            "INVALID_PARAMS",
            "mcp(op='reconnect') requires at least one of 'agent_id' or 'name'.",
            status_code=400,
            details={"tool": "mcp", "op": "reconnect"},
        )

    return normalized


def render_tool_help(
    tool_name: str,
    op_name: str | None = None,
    *,
    hub_url: str | None = None,
) -> dict[str, Any]:
    """Render structured self-describing help payload for a domain OP tool (or one op)."""
    tool_spec = MCP_OP_SPECS.get(tool_name)
    if tool_spec is None:
        raise HubError(
            "INVALID_PARAMS",
            f"Unknown MCP domain tool '{tool_name}'. Allowed tools: {', '.join(MCP_TOOL_NAMES)}.",
            status_code=400,
            details={"tool": tool_name, "allowed_tools": list(MCP_TOOL_NAMES)},
        )

    op_map = tool_spec.op_map()
    guide_url = f"{hub_url.rstrip('/')}/help" if hub_url else None

    if op_name is not None:
        if op_name not in op_map:
            allowed_ops = list(op_map.keys())
            raise HubError(
                "INVALID_PARAMS",
                f"Unknown help target op '{op_name}' for tool '{tool_name}'. "
                f"Allowed ops: {', '.join(allowed_ops)}.",
                status_code=400,
                details={"tool": tool_name, "op": op_name, "allowed_ops": allowed_ops},
            )
        payload: dict[str, Any] = {
            "tool": tool_spec.name,
            "op": op_map[op_name].to_dict(),
            "tool_count": MCP_TOOL_COUNT,
        }
        if guide_url is not None:
            payload["guide_url"] = guide_url
        return payload

    payload = {
        "tool": tool_spec.name,
        "summary": tool_spec.summary,
        "notes": list(tool_spec.notes),
        "ops": [spec.to_dict() for spec in tool_spec.ops],
        "tool_count": MCP_TOOL_COUNT,
        "all_tools": list(MCP_TOOL_NAMES),
    }
    if guide_url is not None:
        payload["guide_url"] = guide_url
    return payload


def build_tool_description(tool_name: str) -> str:
    """Build concise MCP tool description directly from the single-source ToolSpec."""
    spec = MCP_OP_SPECS[tool_name]
    op_lines: list[str] = []
    for op_spec in spec.ops:
        param_parts: list[str] = []
        for p in op_spec.params:
            param_parts.append(p.name if p.required else f"{p.name}?")
        sig = f"{op_spec.name}({', '.join(param_parts)})" if param_parts else op_spec.name
        op_lines.append(f"- {sig}: {op_spec.summary}")
    return (
        f"{spec.summary}\n"
        f"Call with op=<action>, params={{...}} (use op='help' for full schema):\n"
        + "\n".join(op_lines)
    )
