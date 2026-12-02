# `agy-sdk`

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](https://www.python.org/downloads/)
[![Dependencies: 0](https://img.shields.io/badge/dependencies-0%20(pure%20stdlib)-2E7D32.svg)](pyproject.toml)

A **zero-dependency**, standalone Python SDK for driving **[Google Antigravity CLI (`agy`)](https://antigravity.google/)** over ACP (Agent Client Protocol) with isolated per-agent profiles, 5-file MCP catalog discovery, hard anti-recursion guards, live model/quota inspection, and `agy` CLI runtime version management.

Part of [antigravity-mcp](https://github.com/jackche8/antigravity-mcp), engineered to be embedded or vendored cleanly into any Python `>= 3.11` project with zero third-party packages and zero implicit `os.environ` reads.

## Design Guarantees

- **Zero external dependencies:** `dependencies = []` — 100% Python standard library (`asyncio`, `dataclasses`, `json`, `pathlib`, `subprocess`, etc.).
- **Zero implicit `os.environ` reads:** All paths and executables (`cwd`, `profiles_dir`, `global_gemini_dir`, `agy_bin`) are passed explicitly via `AgyAgentConfig` or constructor arguments.
- **Side-effect-free construction:** Instantiating `AgyAgent(cfg)` creates no directories, spawns no subprocesses, and starts no threads until the first operation.
- **Strict static typing:** Verified with `mypy --strict` and Ruff.

## Installation

### Editable / Local Install

```bash
pip install -e ./libs/agy_sdk
```

### Direct Vendoring

Because `agy_sdk` uses only the Python standard library, you can also copy `libs/agy_sdk/src/agy_sdk` directly into your project's source tree.

## Quick Start

### 1. Async Agent with Streaming Callbacks & External State Owner

```python
import asyncio
from agy_sdk import (
    AgyAgent,
    AgyAgentConfig,
    CallbackManager,
    SystemPromptMode,
    TurnResult,
)

callbacks = CallbackManager()
callbacks.subscribe("on_text_delta", lambda e: print(e["delta"], end="", flush=True))
callbacks.subscribe("on_tool_call", lambda e: print(f"\n[tool] {e['tool_name']}: {e['tool_status']}"))


class AppStateOwner:
    """Optional duck-typed lifecycle hook for host applications."""

    def on_turn_finished(self, *, agent_id: str, result: TurnResult) -> None:
        print(f"\nDone ({result.status}) in {result.duration_ms}ms | tokens={result.usage}")


async def main() -> None:
    cfg = AgyAgentConfig(
        cwd="/path/to/project",
        model="gemini-4-neon-xhigh",
        system_prompt="You are a careful code reviewer. Cite file:line evidence.",
        system_prompt_mode=SystemPromptMode.APPEND,  # default; standard quota rate
        inherit_mcp=False,
    )
    async with AgyAgent(cfg, callbacks=callbacks, state_owner=AppStateOwner()) as agent:
        result = await agent.send("List the public modules in src/.")
        print(result.text)


asyncio.run(main())
```

### 2. Synchronous Usage (Persistent Multi-Turn Session)

`AgyAgent` lazily manages a dedicated background event-loop thread for `*_sync()` calls so multi-turn ACP sessions stay alive across synchronous calls:

```python
from agy_sdk import AgyAgent, AgyAgentConfig

with AgyAgent(AgyAgentConfig(cwd="/path/to/project")) as agent:
    r1 = agent.send_sync("Remember secret code: DELTA_9")
    r2 = agent.send_sync("What was the secret code?")
    assert r1.session_id == r2.session_id
    print(r2.text)
```

> Calling `*_sync()` inside an already running `asyncio` event loop fails loudly with `AgySdkError("SYNC_CALL_IN_ASYNC_LOOP", ...)`.

### 3. Models, Live Quota Usage & CLI Runtime Inspection

All metadata probes execute outside LLM turns and consume **zero model quota**:

```python
from agy_sdk import AgyRuntimeClient, ModelCatalog, UsageClient

# List available Antigravity models
models, err = ModelCatalog().get_models()
print([(m.id, m.label, m.is_default) for m in models])

# Query real-time 5h / Weekly remaining quota
usage = UsageClient().get_usage()
for bucket in usage.buckets:
    print(bucket.group, bucket.window_5h, bucket.window_weekly)

# Check installed agy binary path and version
runtime = AgyRuntimeClient()
print(runtime.get_executable_path(), runtime.get_version())
```

### 4. 5-File MCP Discovery & Anti-Recursion

```python
from pathlib import Path
from agy_sdk import discover_mcp_catalog, parse_mcp_servers_json

catalog = discover_mcp_catalog(
    cwd=Path("/path/to/project"),
    global_gemini_dir=Path.home() / ".gemini",
)
for item in catalog.items:
    print(item.name, item.source.value, item.transport.value, item.blocked_reason)

# Parse standard {"mcpServers": {...}} JSON snippets (JSONC comments supported)
servers = parse_mcp_servers_json('{"mcpServers": {"docs": {"command": "npx", "args": ["-y", "docs-mcp"]}}}')
```

Discovery searches in deterministic precedence order:
1. `<cwd>/.agents/mcp_config.json` & `<cwd>/.agent/mcp_config.json` (walking up to `.git`)
2. `<cwd>/.gemini/settings.json` (walking up to `.git`)
3. `<cwd>/.mcp.json`
4. `<global_gemini_dir>/config/mcp_config.json`
5. `<global_gemini_dir>/settings.json`

Self-referencing `agy-hub` / `agy-mcp` entries are flagged with `blocked_reason="RECURSIVE_MCP_FORBIDDEN"` and blocked from explicit mounting via `assert_no_self_hub_mcp_servers()`.

## Module Overview

| Module | Responsibility |
|---|---|
| `agy_sdk.agent` | `AgyAgent` high-level async/sync facade with isolated profile lifecycle & hot model/session handling |
| `agy_sdk.acp_client` | Low-level `agy acp` JSON-RPC subprocess client, streaming update parser, usage tracking, cancellation |
| `agy_sdk.profile_store` | Per-agent `--gemini-dir` profile builder (`GEMINI.md` / `config/agents/<id>.md`, 24 KB prompt limit, MCP shadow disabling) |
| `agy_sdk.mcp_catalog` | 5-file read-only MCP discovery, JSONC stripping, `mcpServers` normalization, anti-recursion guard |
| `agy_sdk.catalog` | `ModelCatalog` parser for `agy models` (ANSI & piped single-tab TSV safe) |
| `agy_sdk.usage` | `UsageClient` parser for live 5h & Weekly Antigravity quota buckets |
| `agy_sdk.runtime` | `AgyRuntimeClient` for `agy --version`, executable resolution, updater state, and `agy update` |
| `agy_sdk.callbacks` | `CallbackManager` event bus & duck-typed `StateOwner` notifier |
| `agy_sdk.types` | Immutable dataclasses and enums (`AgyAgentConfig`, `TurnResult`, `SystemPromptMode`, `McpServerConfig`, etc.) |
| `agy_sdk.errors` | Structured exception hierarchy (`AgySdkError`, `AgyValidationError`, `AcpError`, `AcpRpcError`, `AcpTimeoutError`, `AcpProcessExitedError`) |

## License

[MIT License](LICENSE)
