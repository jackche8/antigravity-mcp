"""Pure-stdlib immutable dataclasses and StrEnums for agy_sdk."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class McpTransport(StrEnum):
    STDIO = "stdio"
    HTTP = "http"


class McpCatalogSource(StrEnum):
    GLOBAL = "global"
    PROJECT_AGY = "project_agy"
    PROJECT_MCP = "project_mcp"


class SystemPromptMode(StrEnum):
    # new sessions: default agent + <profile>/GEMINI.md (user_rules), standard rate
    APPEND = "append"
    # new sessions: custom `--agent` replaces the whole system prompt, higher rate
    REPLACE = "replace"


@dataclass(frozen=True)
class ModelOption:
    id: str
    label: str
    is_default: bool = False


@dataclass(frozen=True)
class McpCatalogRef:
    name: str
    source: McpCatalogSource
    enabled: bool = True


@dataclass(frozen=True)
class McpServerConfig:
    """Full MCP server config including raw env/headers for runtime profile generation."""

    name: str
    transport: McpTransport = McpTransport.STDIO
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    enabled: bool = True

    @property
    def env_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self.env.keys()))

    @property
    def header_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self.headers.keys()))


@dataclass(frozen=True)
class McpCatalogEntry:
    """Public redacted MCP catalog entry (secret values NEVER exposed)."""

    name: str
    source: McpCatalogSource
    source_path: str
    transport: McpTransport
    command: str | None = None
    args: tuple[str, ...] = ()
    cwd: str | None = None
    url: str | None = None
    enabled: bool = True
    env_keys: tuple[str, ...] = ()
    header_keys: tuple[str, ...] = ()
    blocked_reason: str | None = None


@dataclass(frozen=True)
class McpCatalogResult:
    """Public redacted 5-file / 3-source MCP discovery result."""

    cwd: str | None
    items: tuple[McpCatalogEntry, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class UsageWindow:
    remaining_pct: int
    resets_at: str
    depleted: bool = False


@dataclass(frozen=True)
class UsageBucket:
    group: str
    short_label: str
    window_5h: UsageWindow | None = None
    window_weekly: UsageWindow | None = None


@dataclass(frozen=True)
class UsageReport:
    fetched_at: str
    cached: bool
    buckets: tuple[UsageBucket, ...]
    raw_lines: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgyUpdaterState:
    """Read-only snapshot parsed from `antigravity-cli/updater/update_status.json`."""

    success: bool | None = None
    message: str = ""
    updated_at: str | None = None


@dataclass(frozen=True)
class AgyUpdateResult:
    """Structured result of executing `agy update`."""

    previous_version: str | None
    current_version: str | None
    changed: bool
    executable_path: str | None
    stdout: str = ""
    stderr: str = ""
    checked_at: str = ""


@dataclass(frozen=True)
class TokenUsageSnapshot:
    input: int = 0
    output: int = 0
    thinking: int = 0
    limit: int = 0


@dataclass(frozen=True)
class ToolCallSnapshot:
    id: str
    tool_name: str
    status: str
    args: str = ""
    output: str = ""
    duration_ms: int = 0


@dataclass(frozen=True)
class AcpPromptResult:
    stop_reason: str
    raw_result: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AcpUpdateEvent:
    """Normalized ACP `session/update` payload shared by AgyAgent and agy_hub."""

    kind: str
    text: str = ""
    tool_call_id: str = ""
    tool_name: str = ""
    tool_status: str = ""
    tool_args: str = ""
    tool_output: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    used_tokens: int = 0
    token_limit: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgyAgentConfig:
    """Declarative configuration for a standalone AgyAgent instance (zero I/O on construction)."""

    cwd: Path | str
    agent_id: str = ""
    name: str = ""
    model: str = "gemini-4-neon-xhigh"
    system_prompt: str = ""
    system_prompt_mode: SystemPromptMode = SystemPromptMode.APPEND
    inherit_mcp: bool = False
    catalog_refs: tuple[McpCatalogRef, ...] = ()
    mcp_servers: tuple[McpServerConfig, ...] = ()
    disabled_inherited_mcps: tuple[str, ...] = ()
    profiles_dir: Path | str | None = None
    global_gemini_dir: Path | str | None = None
    agy_bin: str = "agy"
    session_id: str | None = None
    control_rpc_timeout_sec: float = 30.0
    cancel_grace_timeout_sec: float = 5.0
    terminate_grace_sec: float = 2.0
    command_override: tuple[str, ...] | None = None


@dataclass(frozen=True)
class TurnResult:
    """Terminal result of one AgyAgent prompt turn."""

    status: str
    session_id: str | None
    model: str
    stop_reason: str
    text: str
    thinking: tuple[str, ...]
    tool_calls: tuple[ToolCallSnapshot, ...]
    usage: TokenUsageSnapshot
    duration_ms: int
    error_code: str | None = None
    error_message: str | None = None
