"""Authoritative boundary adapter between pure-stdlib `agy_sdk` and Pydantic `agy_hub` models."""

from __future__ import annotations

from agy_hub.logic.models import (
    BuiltinToolOption,
    HubError,
    McpCatalogItem,
    McpCatalogRef,
    McpCatalogResponse,
    McpCatalogSource,
    McpServerStored,
    McpTransport,
    ModelOption,
    TokenUsage,
    ToolProfileOption,
)
from agy_sdk.errors import AgySdkError
from agy_sdk.types import (
    BuiltinToolOption as SdkBuiltinToolOption,
)
from agy_sdk.types import (
    McpCatalogEntry as SdkMcpCatalogEntry,
)
from agy_sdk.types import (
    McpCatalogRef as SdkMcpCatalogRef,
)
from agy_sdk.types import (
    McpCatalogResult as SdkMcpCatalogResult,
)
from agy_sdk.types import (
    McpCatalogSource as SdkMcpCatalogSource,
)
from agy_sdk.types import (
    McpServerConfig as SdkMcpServerConfig,
)
from agy_sdk.types import (
    McpTransport as SdkMcpTransport,
)
from agy_sdk.types import (
    ModelOption as SdkModelOption,
)
from agy_sdk.types import (
    TokenUsageSnapshot as SdkTokenUsageSnapshot,
)
from agy_sdk.types import (
    ToolProfileOption as SdkToolProfileOption,
)

# Authoritative HTTP status mapping for every structured AgySdkError code.
# Any unmapped SDK error code fails loudly as HTTP 500 via sdk_error_to_hub_error().
SDK_ERROR_STATUS_MAP: dict[str, int] = {
    "INVALID_TOOL": 400,
    "INVALID_CWD": 400,
    "INVALID_AGENT_ID": 400,
    "UNKNOWN_MCP_SERVER": 400,
    "MCP_CATALOG_MISSING": 400,
    "INVALID_MCP_CONFIG": 400,
    "RECURSIVE_MCP_FORBIDDEN": 400,
    "EMPTY_PROMPT": 400,
    "INVALID_MODEL": 400,
    "INVALID_SESSION_ID": 400,
    "AGENT_BUSY": 409,
    "USAGE_QUERY_TIMEOUT": 504,
    "USAGE_QUERY_FAILED": 502,
    "USAGE_PARSE_FAILED": 502,
    "AGY_UPDATE_TIMEOUT": 504,
    "AGY_UPDATE_FAILED": 502,
    "ACP_START_FAILED": 502,
    "ACP_PROCESS_EXITED": 502,
    "ACP_TIMEOUT": 502,
    "ACP_RPC_ERROR": 502,
}


def sdk_error_to_hub_error(exc: AgySdkError) -> HubError:
    """Convert any structured `AgySdkError` into a `HubError` using `SDK_ERROR_STATUS_MAP`."""
    status_code = SDK_ERROR_STATUS_MAP.get(exc.code, 500)
    return HubError(
        exc.code,
        exc.message,
        status_code=status_code,
        details=dict(exc.details),
    )


def sdk_model_to_hub(option: SdkModelOption) -> ModelOption:
    return ModelOption(id=option.id, label=option.label, is_default=option.is_default)


def sdk_builtin_tool_to_hub(option: SdkBuiltinToolOption) -> BuiltinToolOption:
    return BuiltinToolOption(id=option.id, desc=option.desc)


def sdk_tool_profile_to_hub(option: SdkToolProfileOption) -> ToolProfileOption:
    return ToolProfileOption(label=option.label, tools=list(option.tools))


def sdk_catalog_entry_to_hub(entry: SdkMcpCatalogEntry) -> McpCatalogItem:
    return McpCatalogItem(
        name=entry.name,
        source=McpCatalogSource(entry.source.value),
        source_path=entry.source_path,
        transport=McpTransport(entry.transport.value),
        command=entry.command,
        args=list(entry.args),
        cwd=entry.cwd,
        url=entry.url,
        enabled=entry.enabled,
        env_keys=list(entry.env_keys),
        header_keys=list(entry.header_keys),
        blocked_reason=entry.blocked_reason,
    )


def sdk_catalog_result_to_hub(result: SdkMcpCatalogResult) -> McpCatalogResponse:
    return McpCatalogResponse(
        cwd=result.cwd,
        items=[sdk_catalog_entry_to_hub(item) for item in result.items],
        warnings=list(result.warnings),
    )


def hub_catalog_ref_to_sdk(ref: McpCatalogRef) -> SdkMcpCatalogRef:
    return SdkMcpCatalogRef(
        name=ref.name,
        source=SdkMcpCatalogSource(ref.source.value),
        enabled=ref.enabled,
    )


def sdk_catalog_ref_to_hub(ref: SdkMcpCatalogRef) -> McpCatalogRef:
    return McpCatalogRef(
        name=ref.name,
        source=McpCatalogSource(ref.source.value),
        enabled=ref.enabled,
    )


def hub_mcp_server_to_sdk(server: McpServerStored) -> SdkMcpServerConfig:
    return SdkMcpServerConfig(
        name=server.name,
        transport=SdkMcpTransport(server.transport.value),
        command=server.command,
        args=tuple(server.args),
        env=dict(server.env),
        cwd=server.cwd,
        url=server.url,
        headers=dict(server.headers),
        enabled=server.enabled,
    )


def hub_token_usage_to_sdk(usage: TokenUsage) -> SdkTokenUsageSnapshot:
    return SdkTokenUsageSnapshot(
        input=usage.input,
        output=usage.output,
        thinking=usage.thinking,
        limit=usage.limit,
    )


def sdk_token_usage_to_hub(snapshot: SdkTokenUsageSnapshot) -> TokenUsage:
    return TokenUsage(
        input=snapshot.input,
        output=snapshot.output,
        thinking=snapshot.thinking,
        limit=snapshot.limit,
    )
