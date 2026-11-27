"""Authoritative domain models, canonical enums, and unified error envelope."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agy_sdk.mcp_catalog import normalize_mcp_servers_payload

MAX_WAIT_TIMEOUT_SEC = 3600.0
MIN_WAIT_TIMEOUT_SEC = 1.0
ToolProfileName = Literal["pure_chat", "read_only", "full_coder"]


class Origin(StrEnum):
    """Canonical origin of Agent/Preset creation or Turn dispatch (UI renders labels)."""

    MCP = "mcp"
    HUMAN = "human"
    CLI = "cli"


class AgentStatus(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    ERROR = "error"
    CLOSED = "closed"


class TurnStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    ERROR = "error"


class ToolCallStatus(StrEnum):
    RUNNING = "running"
    OK = "ok"
    ERROR = "error"
    CANCELLED = "cancelled"


class TraceMode(StrEnum):
    """Projection granularity for turn thinking/tool_calls trace payloads."""

    SUMMARY = "summary"
    FULL = "full"
    NONE = "none"


class CompactStatus(StrEnum):
    """Canonical lifecycle status for in-place session compaction responses."""

    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class McpTransport(StrEnum):
    STDIO = "stdio"
    HTTP = "http"


class McpCatalogSource(StrEnum):
    GLOBAL = "global"
    PROJECT_AGY = "project_agy"
    PROJECT_MCP = "project_mcp"


class McpMountSourceKind(StrEnum):
    """Authoritative source layer of an Agent's mounted MCP server."""

    CATALOG = "catalog"
    CUSTOM = "custom"
    INHERITED = "inherited"


class McpConnectionState(StrEnum):
    """Live runtime connection state projected for an Agent's mounted MCP server."""

    ENABLED = "enabled"
    STOPPED = "stopped"
    RECONNECTING = "reconnecting"
    ERROR = "error"


class McpActionKind(StrEnum):
    """Per-Agent MCP lifecycle action returned by start/stop/reconnect endpoints."""

    START = "start"
    STOP = "stop"
    RECONNECT = "reconnect"


class McpReconnectOutcome(StrEnum):
    """Per-Agent disposition outcome for batch MCP reconnect by server name."""

    RECONNECTED = "reconnected"
    RESUMED = "resumed"
    SKIPPED = "skipped"
    FAILED = "failed"


class RuntimeUpdateStatus(StrEnum):
    """Canonical lifecycle status for `agy` CLI version check / update."""

    IDLE = "idle"
    UPDATING = "updating"
    UP_TO_DATE = "up_to_date"
    UPDATED = "updated"
    ERROR = "error"


class RuntimeCheckTrigger(StrEnum):
    """Authoritative trigger source for the latest `agy` CLI update check."""

    STARTUP = "startup"
    MANUAL = "manual"


class RuntimeProcessStatus(StrEnum):
    """Runtime execution state of a live pooled `agy acp` subprocess."""

    IDLE = "idle"
    RUNNING = "running"


class ProcessSwitchOutcome(StrEnum):
    """Per-agent disposition outcome for idle recycle or interrupt-and-resume."""

    RECYCLED = "recycled"
    RESUMED = "resumed"
    SKIPPED = "skipped"
    FAILED = "failed"


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def build_wait_command(agent_id: str, turn_id: str | None = None) -> str:
    if turn_id:
        return f"agy-agent wait {agent_id} --turn {turn_id}"
    return f"agy-agent wait {agent_id}"


# ---------------------------------------------------------------------------
# Unified Error Envelope & Domain Exception
# ---------------------------------------------------------------------------


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorEnvelope(BaseModel):
    error: ErrorBody


class HubError(Exception):
    """Structured fail-loud domain exception mapped directly to ErrorEnvelope."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details: dict[str, Any] = details or {}

    def to_envelope(self) -> ErrorEnvelope:
        return ErrorEnvelope(
            error=ErrorBody(code=self.code, message=self.message, details=self.details)
        )


# ---------------------------------------------------------------------------
# Metadata & Catalog Schemas
# ---------------------------------------------------------------------------


class ModelOption(BaseModel):
    id: str
    label: str
    is_default: bool = False


class BuiltinToolOption(BaseModel):
    id: str
    desc: str


class ToolProfileOption(BaseModel):
    label: str
    tools: list[str]


class HealthResponse(BaseModel):
    status: str = "ok"
    pid: int
    started_at: str
    db_path: str
    active_sessions: int


class MetaResponse(BaseModel):
    hub_endpoint: str
    hub_status: str = "ok"
    agy_version: str | None = None
    default_model: str
    models: list[ModelOption]
    models_error: str | None = None
    builtin_tools: list[BuiltinToolOption]
    tool_profiles: dict[str, ToolProfileOption]
    origins: list[str]
    agent_statuses: list[str]
    turn_statuses: list[str]
    known_projects: list[str]


class HelpResponse(BaseModel):
    title: str
    markdown: str
    tool_count: int
    hub_url: str


# ---------------------------------------------------------------------------
# MCP Server & Catalog Schemas (Universal Secret Redaction on Public Outputs)
# ---------------------------------------------------------------------------


class McpCatalogRef(BaseModel):
    """Reference to a discovered catalog server resolved from disk at launch time."""

    name: str
    source: McpCatalogSource
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("MCP server name must not be empty")
        return cleaned


class McpCatalogItem(BaseModel):
    """Public read-only catalog item (secrets redacted to keys only)."""

    name: str
    source: McpCatalogSource
    source_path: str
    transport: McpTransport
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    url: str | None = None
    enabled: bool = True
    env_keys: list[str] = Field(default_factory=list)
    header_keys: list[str] = Field(default_factory=list)
    blocked_reason: str | None = None


class McpCatalogResponse(BaseModel):
    cwd: str | None = None
    items: list[McpCatalogItem]
    warnings: list[str] = Field(default_factory=list)


class McpServerPublic(BaseModel):
    """Public projection of a custom MCP server (raw env/header values NEVER returned)."""

    name: str
    transport: McpTransport
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    url: str | None = None
    enabled: bool = True
    env_keys: list[str] = Field(default_factory=list)
    header_keys: list[str] = Field(default_factory=list)


class McpServerInput(BaseModel):
    """Request schema for custom MCP servers (omitted env/headers on PATCH preserves secrets)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    transport: McpTransport = McpTransport.STDIO
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] | None = None
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] | None = None
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("MCP server name must not be empty")
        return cleaned

    @model_validator(mode="after")
    def _validate_transport_fields(self) -> McpServerInput:
        if self.transport == McpTransport.STDIO:
            if not (self.command and self.command.strip()):
                raise ValueError("stdio MCP server requires a non-empty 'command'")
            self.command = self.command.strip()
        elif self.transport == McpTransport.HTTP:
            if not (self.url and self.url.strip()):
                raise ValueError("http MCP server requires a non-empty 'url'")
            cleaned_url = self.url.strip()
            if not (cleaned_url.startswith("http://") or cleaned_url.startswith("https://")):
                raise ValueError("http MCP server 'url' must start with http:// or https://")
            self.url = cleaned_url
        return self


class McpServerStored(BaseModel):
    """Internal representation persisted in SQLite or materialized into isolated config."""

    name: str
    transport: McpTransport = McpTransport.STDIO
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True

    def to_public(self) -> McpServerPublic:
        return McpServerPublic(
            name=self.name,
            transport=self.transport,
            command=self.command,
            args=list(self.args),
            cwd=self.cwd,
            url=self.url,
            enabled=self.enabled,
            env_keys=sorted(self.env.keys()),
            header_keys=sorted(self.headers.keys()),
        )


def merge_custom_mcp_secrets(
    incoming: list[McpServerInput],
    existing: list[McpServerStored],
) -> list[McpServerStored]:
    """Convert incoming custom MCP inputs to stored records, preserving omitted secrets."""
    existing_by_name = {srv.name: srv for srv in existing}
    merged: list[McpServerStored] = []
    seen: set[str] = set()
    for item in incoming:
        if item.name in seen:
            continue
        seen.add(item.name)
        prev = existing_by_name.get(item.name)
        resolved_env = (
            dict(prev.env) if (item.env is None and prev is not None) else dict(item.env or {})
        )
        resolved_headers = (
            dict(prev.headers)
            if (item.headers is None and prev is not None)
            else dict(item.headers or {})
        )
        merged.append(
            McpServerStored(
                name=item.name,
                transport=item.transport,
                command=item.command,
                args=list(item.args),
                env=resolved_env,
                cwd=item.cwd,
                url=item.url,
                headers=resolved_headers,
                enabled=item.enabled,
            )
        )
    return merged


# ---------------------------------------------------------------------------
# Turn, Agent, Preset & Event Schemas
# ---------------------------------------------------------------------------


class TokenUsage(BaseModel):
    input: int = 0
    output: int = 0
    thinking: int = 0
    limit: int = 0


class TokenDelta(BaseModel):
    input: int = 0
    output: int = 0
    thinking: int = 0


class ThinkingBlock(BaseModel):
    id: str
    summary: str
    content: str = ""
    duration_ms: int = 0
    streaming: bool = False
    size_bytes: int = 0
    detail_loaded: bool = True


class ToolCallRecord(BaseModel):
    id: str
    tool_name: str
    status: ToolCallStatus = ToolCallStatus.RUNNING
    duration_ms: int = 0
    args: str = ""
    output: str = ""
    summary: str = ""
    size_bytes: int = 0
    detail_loaded: bool = True


class CompactCheckpoint(BaseModel):
    compact_id: str
    agent_id: str
    session_id: str
    after_turn_id: str
    covered_turns: int = 0
    focus: str = ""
    tokens_before: int = 0
    tokens_after: int = 0
    summary_markdown: str
    created_at: str


class ErrorDetail(BaseModel):
    code: str
    message: str
    retryable: bool = True


class Turn(BaseModel):
    turn_id: str
    agent_id: str
    session_id: str = ""
    source: Origin
    status: TurnStatus
    created_at: str
    finished_at: str | None = None
    duration_ms: int = 0
    wait_command: str
    user_prompt: str
    thinking: list[ThinkingBlock] = Field(default_factory=list)
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    assistant_markdown: str = ""
    error_detail: ErrorDetail | None = None
    token_delta: TokenDelta = Field(default_factory=TokenDelta)


class AgentSummary(BaseModel):
    agent_id: str
    project_id: str = ""
    active_session_id: str | None = None
    name: str
    cwd: str
    status: AgentStatus
    model: str
    preset_id: str | None = None
    preset_name: str = "自定义"
    exclude_default_components: bool = True
    system_prompt: str = ""
    tools: list[str] = Field(default_factory=list)
    inherit_mcp: bool = False
    catalog_refs: list[McpCatalogRef] = Field(default_factory=list)
    mcp_servers: list[McpServerPublic] = Field(default_factory=list)
    disabled_inherited_mcps: list[str] = Field(default_factory=list)
    conversation_id: str | None = None
    active_turn_id: str | None = None
    active_step: str = ""
    elapsed_ms: int = 0
    created_at: str
    last_activity_at: str
    created_by: Origin
    last_called_by: Origin | None = None
    token_usage: TokenUsage = Field(default_factory=TokenUsage)


class AgentDetail(AgentSummary):
    active_session_title: str = ""
    session_count: int = 0
    turns: list[Turn] = Field(default_factory=list)
    compacts: list[CompactCheckpoint] = Field(default_factory=list)
    total_turns: int = 0
    has_more_turns: bool = False
    remaining_turns: int = 0
    oldest_turn_id: str | None = None


class AgentListResponse(BaseModel):
    items: list[AgentSummary]
    projects: list[str]
    total: int


class Preset(BaseModel):
    preset_id: str
    name: str
    description: str = ""
    model: str
    exclude_default_components: bool = True
    system_prompt: str = ""
    tools: list[str] = Field(default_factory=list)
    inherit_mcp: bool = False
    catalog_refs: list[McpCatalogRef] = Field(default_factory=list)
    mcp_servers: list[McpServerPublic] = Field(default_factory=list)
    created_by: Origin
    created_at: str
    updated_at: str


class PresetListResponse(BaseModel):
    items: list[Preset]
    total: int


class HubEvent(BaseModel):
    seq: int | None = None
    type: str
    agent_id: str | None = None
    turn_id: str | None = None
    timestamp: str = Field(default_factory=utc_now_iso)
    payload: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# API Request & Action Response Schemas
# ---------------------------------------------------------------------------


def _coerce_mcp_servers_optional(value: object) -> object:
    """Normalize standard mcpServers dict/JSON/list payloads while preserving None & PATCH omits."""
    if value is None:
        return None
    if isinstance(value, list) and all(isinstance(item, McpServerInput) for item in value):
        return value
    if isinstance(value, list):
        raw_items: list[Any] = [
            item.model_dump(exclude_none=True) if isinstance(item, McpServerInput) else item
            for item in value
        ]
        return normalize_mcp_servers_payload(raw_items)
    return normalize_mcp_servers_payload(value)


def _coerce_mcp_servers_list(value: object) -> object:
    if value is None:
        return []
    return _coerce_mcp_servers_optional(value)


class CreateAgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    cwd: str = ""
    project_id: str | None = None
    preset_id: str | None = None
    model: str | None = None
    system_prompt: str | None = None
    exclude_default_components: bool | None = None
    tool_profile: ToolProfileName | None = None
    tools: list[str] | None = None
    inherit_mcp: bool | None = None
    catalog_refs: list[McpCatalogRef] | None = None
    mcp_servers: list[McpServerInput] | None = None
    mcp_server_names: list[str] | None = None
    created_by: Origin = Origin.HUMAN

    @field_validator("mcp_servers", mode="before")
    @classmethod
    def _normalize_mcp_servers(cls, v: object) -> object:
        return _coerce_mcp_servers_optional(v)

    @field_validator("cwd", mode="before")
    @classmethod
    def _coerce_optional_cwd(cls, v: object) -> object:
        if v is None:
            return ""
        if isinstance(v, str):
            return v.strip()
        return v

    @field_validator("name")
    @classmethod
    def _validate_optional_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("name must not be blank when provided")
        return cleaned

    @model_validator(mode="after")
    def _require_cwd_or_project_id(self) -> CreateAgentRequest:
        if self.project_id is not None:
            cleaned_pid = self.project_id.strip()
            if not cleaned_pid:
                raise ValueError("project_id must not be blank when provided")
            self.project_id = cleaned_pid
        if not self.cwd and not self.project_id:
            raise ValueError("Either 'cwd' or 'project_id' must be provided")
        return self


class UpdateAgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    cwd: str | None = None
    model: str | None = None
    system_prompt: str | None = None
    exclude_default_components: bool | None = None
    tool_profile: ToolProfileName | None = None
    tools: list[str] | None = None
    inherit_mcp: bool | None = None
    catalog_refs: list[McpCatalogRef] | None = None
    mcp_servers: list[McpServerInput] | None = None
    mcp_server_names: list[str] | None = None

    @field_validator("mcp_servers", mode="before")
    @classmethod
    def _normalize_mcp_servers(cls, v: object) -> object:
        return _coerce_mcp_servers_optional(v)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned


class CloneAgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    cwd: str | None = None
    created_by: Origin = Origin.HUMAN


class SendMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str
    source: Origin = Origin.HUMAN
    interrupt: bool = True
    wait: bool = False
    timeout_sec: float = Field(default=120.0, ge=MIN_WAIT_TIMEOUT_SEC, le=MAX_WAIT_TIMEOUT_SEC)

    @field_validator("prompt")
    @classmethod
    def _validate_prompt(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("prompt must not be empty")
        return cleaned


class CancelAgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = None


class RetryTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Origin = Origin.HUMAN
    interrupt: bool = True
    wait: bool = False
    timeout_sec: float = Field(default=120.0, ge=MIN_WAIT_TIMEOUT_SEC, le=MAX_WAIT_TIMEOUT_SEC)


class CreatePresetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    model: str | None = None
    system_prompt: str = ""
    exclude_default_components: bool = True
    tool_profile: ToolProfileName | None = None
    tools: list[str] | None = None
    inherit_mcp: bool = False
    catalog_refs: list[McpCatalogRef] = Field(default_factory=list)
    mcp_servers: list[McpServerInput] = Field(default_factory=list)
    mcp_server_names: list[str] | None = None
    cwd: str | None = None
    created_by: Origin = Origin.HUMAN

    @field_validator("mcp_servers", mode="before")
    @classmethod
    def _normalize_mcp_servers(cls, v: object) -> object:
        return _coerce_mcp_servers_list(v)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("preset name must not be empty")
        return cleaned


class UpdatePresetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    model: str | None = None
    system_prompt: str | None = None
    exclude_default_components: bool | None = None
    tool_profile: ToolProfileName | None = None
    tools: list[str] | None = None
    inherit_mcp: bool | None = None
    catalog_refs: list[McpCatalogRef] | None = None
    mcp_servers: list[McpServerInput] | None = None
    mcp_server_names: list[str] | None = None
    cwd: str | None = None

    @field_validator("mcp_servers", mode="before")
    @classmethod
    def _normalize_mcp_servers(cls, v: object) -> object:
        return _coerce_mcp_servers_optional(v)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("preset name must not be blank")
        return cleaned


class SendMessageResponse(BaseModel):
    agent_id: str
    turn_id: str
    status: TurnStatus
    interrupted_turn_id: str | None = None
    timed_out: bool = False
    wait_command: str
    turn: Turn


class CancelAgentResponse(BaseModel):
    agent_id: str
    cancelled_turn_id: str | None = None
    status: AgentStatus


class WaitTurnResponse(BaseModel):
    agent_id: str
    turn_id: str
    status: TurnStatus
    timed_out: bool = False
    wait_command: str
    turn: Turn


class MessagesResponse(BaseModel):
    agent_id: str
    session_id: str | None = None
    status: AgentStatus
    conversation_id: str | None = None
    active_turn_id: str | None = None
    turns: list[Turn]
    total: int
    compacts: list[CompactCheckpoint] = Field(default_factory=list)
    has_more: bool = False
    remaining_turns: int = 0
    oldest_turn_id: str | None = None


class DeleteAgentResponse(BaseModel):
    deleted: bool = True
    agent_id: str


class DeletePresetResponse(BaseModel):
    deleted: bool = True
    preset_id: str


# ---------------------------------------------------------------------------
# v2 Schemas: Projects, FS Browser, Multi-Sessions, Usage, Models & Uploads
# ---------------------------------------------------------------------------


class Project(BaseModel):
    project_id: str
    name: str
    cwd: str
    agent_count: int = 0
    running_count: int = 0
    created_at: str
    updated_at: str


class ProjectListResponse(BaseModel):
    items: list[Project]
    total: int


class EnsureProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cwd: str
    name: str | None = None

    @field_validator("cwd")
    @classmethod
    def _validate_cwd(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("cwd must not be empty")
        return cleaned

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("project name must not be blank when provided")
        return cleaned


class EnsureProjectResponse(BaseModel):
    project: Project
    created: bool


class UpdateProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    cwd: str | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("project name must not be blank")
        return cleaned

    @field_validator("cwd")
    @classmethod
    def _validate_cwd(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("cwd must not be blank")
        return cleaned


class DeleteProjectResponse(BaseModel):
    deleted: Literal[True] = True
    project_id: str


class FsDirEntry(BaseModel):
    name: str
    path: str
    has_git: bool = False
    has_mcp_config: bool = False


class FsListResponse(BaseModel):
    current_path: str
    parent_path: str | None = None
    entries: list[FsDirEntry]


class SessionSummary(BaseModel):
    session_id: str
    agent_id: str
    agy_session_id: str | None = None
    title: str
    preview: str = ""
    turn_count: int = 0
    compact_count: int = 0
    is_active: bool = False
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    created_at: str
    last_activity_at: str


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None

    @field_validator("title")
    @classmethod
    def _normalize_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned if cleaned else None


class SessionListResponse(BaseModel):
    agent_id: str
    active_session_id: str | None = None
    items: list[SessionSummary]
    total: int


class DeleteSessionResponse(BaseModel):
    deleted: Literal[True] = True
    agent_id: str
    session_id: str


class CompactSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    focus: str | None = None
    wait: bool = False
    timeout_sec: float = Field(default=120.0, ge=MIN_WAIT_TIMEOUT_SEC, le=MAX_WAIT_TIMEOUT_SEC)

    @field_validator("focus")
    @classmethod
    def _normalize_focus(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned if cleaned else None


class CompactSessionResponse(BaseModel):
    agent_id: str
    session_id: str
    compact_id: str
    status: CompactStatus
    timed_out: bool = False
    checkpoint: CompactCheckpoint | None = None


class UsageWindowModel(BaseModel):
    remaining_pct: int
    resets_at: str = ""
    depleted: bool = False


class UsageBucketModel(BaseModel):
    group: str
    short_label: str
    window_5h: UsageWindowModel | None = None
    window_weekly: UsageWindowModel | None = None


class UsageResponse(BaseModel):
    fetched_at: str
    cached: bool = False
    buckets: list[UsageBucketModel]
    raw_lines: list[str] = Field(default_factory=list)


class ModelsResponse(BaseModel):
    default_model: str
    models: list[ModelOption]
    models_error: str | None = None
    cached: bool = False


class UploadAttachmentResponse(BaseModel):
    path: str
    filename: str
    size_bytes: int
    mime_type: str


# ---------------------------------------------------------------------------
# v4 Schemas: agy CLI Version Management & Live ACP Process Switching
# ---------------------------------------------------------------------------


def _validate_optional_agent_ids(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    if len(value) == 0:
        raise ValueError("agent_ids must not be an empty list; omit the field for batch targeting")
    deduped: list[str] = []
    seen: set[str] = set()
    for raw in value:
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError("agent_ids must not contain blank agent IDs")
        if cleaned not in seen:
            seen.add(cleaned)
            deduped.append(cleaned)
    return deduped


class RuntimeUpdaterState(BaseModel):
    success: bool | None = None
    message: str = ""
    updated_at: str | None = None


class RuntimeProcessInfo(BaseModel):
    agent_id: str
    agent_name: str
    project_id: str = ""
    project_name: str = ""
    pid: int
    acp_version: str | None = None
    is_outdated: bool = False
    status: RuntimeProcessStatus
    elapsed_ms: int = 0
    last_activity_at: str


class RuntimeSnapshot(BaseModel):
    disk_version: str | None = None
    previous_version: str | None = None
    executable_path: str | None = None
    auto_update_on_startup: bool = False
    update_status: RuntimeUpdateStatus = RuntimeUpdateStatus.IDLE
    last_check_at: str | None = None
    last_check_trigger: RuntimeCheckTrigger | None = None
    update_error: ErrorBody | None = None
    updater_state: RuntimeUpdaterState | None = None
    total_processes: int = 0
    outdated_count: int = 0
    outdated_idle_count: int = 0
    outdated_running_count: int = 0
    processes: list[RuntimeProcessInfo] = Field(default_factory=list)


class ProcessSwitchItem(BaseModel):
    agent_id: str
    agent_name: str = ""
    outcome: ProcessSwitchOutcome
    reason: str = ""
    previous_version: str | None = None
    previous_pid: int | None = None
    cancelled_turn_id: str | None = None
    resumed_turn_id: str | None = None
    error: ErrorBody | None = None


class RuntimeUpdateResponse(BaseModel):
    changed: bool = False
    previous_version: str | None = None
    current_version: str | None = None
    recycled_count: int = 0
    recycled_results: list[ProcessSwitchItem] = Field(default_factory=list)
    runtime: RuntimeSnapshot


class RecycleProcessesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_ids: list[str] | None = None

    @field_validator("agent_ids")
    @classmethod
    def _validate_agent_ids(cls, v: list[str] | None) -> list[str] | None:
        return _validate_optional_agent_ids(v)


class InterruptResumeProcessesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_ids: list[str] | None = None
    source: Origin = Origin.HUMAN

    @field_validator("agent_ids")
    @classmethod
    def _validate_agent_ids(cls, v: list[str] | None) -> list[str] | None:
        return _validate_optional_agent_ids(v)


class ProcessActionResponse(BaseModel):
    results: list[ProcessSwitchItem] = Field(default_factory=list)
    recycled_count: int = 0
    resumed_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    runtime: RuntimeSnapshot


# ---------------------------------------------------------------------------
# v5 Schemas: Per-Agent MCP Lifecycle Controls & Batch Reconnect Runtime
# ---------------------------------------------------------------------------


def _validate_required_non_blank(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty")
    return cleaned


def _validate_optional_non_blank(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank when provided")
    return cleaned


class McpToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    interrupt: bool = False
    source: Origin = Origin.HUMAN

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        return _validate_required_non_blank(v, "name")


class AgentMcpReconnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    interrupt: bool = False
    source: Origin = Origin.HUMAN

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str | None) -> str | None:
        return _validate_optional_non_blank(v, "name")


class McpBatchReconnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    interrupt: bool = False
    only_running: bool = False
    project_id: str | None = None
    cwd: str | None = None
    source: Origin = Origin.HUMAN

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        return _validate_required_non_blank(v, "name")

    @field_validator("project_id")
    @classmethod
    def _validate_project_id(cls, v: str | None) -> str | None:
        return _validate_optional_non_blank(v, "project_id")

    @field_validator("cwd")
    @classmethod
    def _validate_cwd(cls, v: str | None) -> str | None:
        return _validate_optional_non_blank(v, "cwd")


class AgentMcpItem(BaseModel):
    """Authoritative redacted view of one mounted MCP server on an Agent."""

    name: str
    source_kind: McpMountSourceKind
    catalog_source: McpCatalogSource | None = None
    source_path: str | None = None
    transport: McpTransport = McpTransport.STDIO
    command_summary: str = ""
    env_keys: list[str] = Field(default_factory=list)
    header_keys: list[str] = Field(default_factory=list)
    enabled: bool = True
    connection_state: McpConnectionState = McpConnectionState.ENABLED
    connected_at: str | None = None
    last_error: ErrorBody | None = None
    can_toggle: bool = True
    blocked_reason: str | None = None


class AgentMcpListResponse(BaseModel):
    agent_id: str
    agent_status: AgentStatus
    inherit_mcp: bool = False
    acp_pid: int | None = None
    conversation_id: str | None = None
    last_error: ErrorBody | None = None
    mcps: list[AgentMcpItem] = Field(default_factory=list)


class AgentMcpActionResponse(BaseModel):
    agent_id: str
    action: McpActionKind
    mcp_name: str | None = None
    interrupted_turn_id: str | None = None
    resumed_turn_id: str | None = None
    acp_pid: int | None = None
    conversation_id: str | None = None
    agent_mcps: AgentMcpListResponse


class McpRuntimeAgentItem(BaseModel):
    agent_id: str
    agent_name: str
    project_id: str = ""
    project_name: str = ""
    status: AgentStatus
    enabled: bool = True
    connection_state: McpConnectionState
    last_error: ErrorBody | None = None


class McpBatchFailureItem(BaseModel):
    agent_id: str
    agent_name: str = ""
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class McpBatchResultSummary(BaseModel):
    timestamp: str
    interrupt: bool = False
    reconnected_ids: list[str] = Field(default_factory=list)
    resumed_ids: list[str] = Field(default_factory=list)
    skipped_running_ids: list[str] = Field(default_factory=list)
    skipped_closed_ids: list[str] = Field(default_factory=list)
    failed: list[McpBatchFailureItem] = Field(default_factory=list)


class McpRuntimeGroup(BaseModel):
    name: str
    source_kind: McpMountSourceKind
    catalog_source: McpCatalogSource | None = None
    transport: McpTransport = McpTransport.STDIO
    command_summary: str = ""
    total_agents: int = 0
    idle_count: int = 0
    running_count: int = 0
    closed_count: int = 0
    stopped_count: int = 0
    error_count: int = 0
    agents: list[McpRuntimeAgentItem] = Field(default_factory=list)
    last_batch_result: McpBatchResultSummary | None = None


class McpRuntimeResponse(BaseModel):
    items: list[McpRuntimeGroup] = Field(default_factory=list)
    total: int = 0


class McpBatchReconnectItem(BaseModel):
    agent_id: str
    agent_name: str = ""
    outcome: McpReconnectOutcome
    reason: str = ""
    acp_pid: int | None = None
    conversation_id: str | None = None
    cancelled_turn_id: str | None = None
    resumed_turn_id: str | None = None
    error: ErrorBody | None = None


class McpBatchReconnectResponse(BaseModel):
    name: str
    interrupt: bool = False
    only_running: bool = False
    reconnected_ids: list[str] = Field(default_factory=list)
    resumed_ids: list[str] = Field(default_factory=list)
    skipped_running_ids: list[str] = Field(default_factory=list)
    skipped_closed_ids: list[str] = Field(default_factory=list)
    failed: list[McpBatchFailureItem] = Field(default_factory=list)
    results: list[McpBatchReconnectItem] = Field(default_factory=list)
    runtime: McpRuntimeResponse
