# antigravity-mcp

将本机 Google Antigravity CLI（`agy 1.5.14`）拆分为零依赖独立库 **`agy_sdk`** 与常驻本地 **Agent 中心（`agy_hub` v2）**：

- **零依赖独立库（`libs/agy_sdk`）**：纯 Python `>=3.11` 标准库，零外部依赖、零 `os.environ` 隐式读取；可直接复制或可编辑安装嵌入外部项目（如 MYAI），提供 `AgyAgent`（async / persistent-loop sync / `CallbackManager` / `StateOwner`）、`ProfileStore`、`AcpClient`、`ModelCatalog`、`UsageClient` 与三源 `discover_mcp_catalog`。
- **本地常驻 Daemon（唯一真相源）**：FastAPI + SSE + SQLite WAL（默认 `127.0.0.1:4319`，数据目录 `~/.local/share/agy-hub/`，支持 `--data-dir` / `AGY_HUB_DATA_DIR` 覆盖）。
- **零污染隔离会话**：每个 Agent 拥有独立 `--gemini-dir`，支持自定义 `system_prompt`、`exclude_default_components`、精确内置工具白名单（14 项 `agy` 真实工具，含 `[]` 纯对话零工具）与独立 MCP Server 挂载（含对未选项目 `.agents/mcp_config.json` 的影子阻断，零污染 `~/.gemini/config/` 与项目配置）。
- **MYAI 极简亮色控制台（v2 `studio-light`）**：可折叠项目树（`localStorage` 持久化、本地目录浏览器与拖拽区、内联重命名、删除空项目、项目内 `+ Agent`）、每 Agent 多会话历史抽屉、输入框底栏免重开热切模型、文件上传写临时目录并插回光标（删 Agent 自动清理）、严格双态 `发送`↔`停止`（`Shift+Enter` 换行 / IME 安全 / 零成功态 Toast）、默认展开 Thinking + GFM 表格 + 沙箱 HTML 预览、5h/Weekly 实时额度与模型抽屉。
- **全量 20 工具 `stdio` MCP 桥接与 `agy-agent` CLI**：统一经 `HubClient` 走本地 Daemon REST（守护进程未启动时显式报 `HUB_UNREACHABLE`），支持多项目目录自动捕获、预设/项目/Agent/会话/模型/额度全链路控制与 `agy-agent wait` 终态退出码。

## 1. 快速开始

```bash
# 1. 安装依赖（Python 3.12 via uv，自动可编辑安装 libs/agy_sdk）
uv sync --python 3.12

# 2. 启动本地常驻 Daemon（默认监听 http://127.0.0.1:4319/）
uv run agy-agent daemon

# 3. 浏览器打开控制台或用 CLI 校验守护进程健康
uv run agy-agent hub status
```

## 2. 独立库 `libs/agy_sdk`（移植与 MYAI 接入）

`libs/agy_sdk` 为纯 Python 标准库包（`dependencies = []`），无需安装 `fastapi`、`pydantic`、`httpx` 或 `mcp`，可直接移植到外部 Python 项目：

```bash
# 方式 A：可编辑安装到本地虚拟环境
pip install -e ./libs/agy_sdk

# 方式 B：直接拷贝 libs/agy_sdk/src/agy_sdk 到目标项目源码路径
```

### Python 嵌入示例（Async / Sync / 回调 / MYAI `StateOwner` / 额度查询）

```python
import asyncio
from agy_sdk import (
    AgyAgent,
    AgyAgentConfig,
    CallbackManager,
    ModelCatalog,
    TurnResult,
    UsageClient,
)

# 1. 异步调用 + 事件回调 + 外部状态宿主（如 MYAI）
callbacks = CallbackManager()
callbacks.subscribe("on_text_delta", lambda payload: print(payload["delta"], end="", flush=True))


class MyaiStateOwner:
    def on_turn_finished(self, *, agent_id: str, result: TurnResult) -> None:
        print(f"\n[MYAI] {agent_id} {result.status} in {result.duration_ms}ms")


async def run_async() -> None:
    cfg = AgyAgentConfig(
        cwd="/path/to/workspace",
        model="gemini-4-neon-xhigh",
        system_prompt="You are a concise engineering assistant.",
        tools=("read_file", "search_web"),
        inherit_mcp=False,
    )
    async with AgyAgent(cfg, callbacks=callbacks, state_owner=MyaiStateOwner()) as agent:
        result = await agent.send("Summarize README.md in 3 bullets.")
        print(result.text, result.usage)


# 2. 同步调用（内部维护单一懒启动后台事件循环线程，复用持久化会话）
def run_sync() -> None:
    cfg = AgyAgentConfig(cwd="/path/to/workspace", tools=())
    with AgyAgent(cfg) as agent:
        r1 = agent.send_sync("Remember token: ALPHA_42")
        r2 = agent.send_sync("Repeat the token.")
        print(r1.session_id == r2.session_id, r2.text)


# 3. 独立查询模型列表与实时额度（0 模型配额消耗）
models, _err = ModelCatalog().get_models()
usage = UsageClient().get_usage()
print([m.id for m in models], [(b.group, b.window_5h) for b in usage.buckets])

asyncio.run(run_async())
```

## 3. 跨项目 `stdio` MCP 桥接（20 工具）

在任意 MCP 客户端配置中接入：

```json
{
  "mcpServers": {
    "agy-hub": {
      "command": "uv",
      "args": ["--directory", "/path/to/antigravity-mcp", "run", "agy-agent", "mcp"]
    }
  }
}
```

> 调用方目录解析顺序：`显式 cwd` → `--cwd` → MCP `roots/list` → 进程启动 `os.getcwd()`。当 `agent_create` 仅传 `project_id` 且省略 `cwd` 时，后端自动绑定该项目目录。破坏性删除项目与删除会话故意仅保留在 REST / Web / CLI，不通过 MCP 暴露。

| 分类 | 工具名 | 说明 |
|---|---|---|
| **目录与预设** | `mcp_list_available` | 只读发现 3 源 MCP（全局 / 项目 `.agents` / `.mcp.json`） |
| | `preset_list` / `preset_create` | 列出 / 创建可复用角色预设（自动标注 `created_by="mcp"`） |
| **项目管理** | `project_list` | 列出全部已注册工作区项目及 Agent/运行数 |
| | `project_create` | 幂等注册项目（省略 `cwd` 时自动捕获调用方目录） |
| | `project_rename` | 重命名项目展示名（`cwd` 保持不可变） |
| **Agent 生命周期** | `agent_create` | 创建持久 Agent（支持 `cwd` 或 `project_id` 与 `preset_id`） |
| | `agent_list` | 按 `cwd` / `status` / `created_by` 过滤列表 |
| | `agent_update` | 局部更新空闲 Agent 配置（名称、模型、提示词、工具、MCP） |
| | `agent_cancel` / `agent_close` / `agent_reopen` / `agent_delete` | 中止运行回合 / 关闭释放进程 / 重新打开 / 永久删除 |
| **对话与多会话** | `agent_send` | 发送消息（默认 `interrupt=true, wait=false`，返回 `wait_command`） |
| | `agent_get_messages` | 读取对话历史与追踪（支持可选 `session_id` 与 `turn_id`） |
| | `agent_session_list` | 列出 Agent 历史会话（支持 `q` 关键词过滤） |
| | `agent_session_create` | 为空闲 Agent 新建并激活空白会话 |
| | `agent_session_switch` | 切换空闲 Agent 当前活跃会话并返回 `AgentDetail` |
| **额度与模型** | `usage_get` | 查询实时 5h / Weekly 剩余额度（支持 `refresh=true`） |
| | `models_list` | 列出可用模型及默认模型（支持 `refresh=true`） |

## 4. `agy-agent` CLI 命令参考

所有客户端命令均支持 `--json` 与 `--hub-url <url>`（或环境变量 `AGY_HUB_URL`）：

```bash
# Daemon 与健康检查
uv run agy-agent daemon [--host 127.0.0.1] [--port 4319] [--data-dir PATH]
uv run agy-agent hub status [--json]
uv run agy-agent mcp [--cwd PATH] [--hub-url URL]

# Agent 发送与阻塞等待
uv run agy-agent list [--cwd PATH] [--origin mcp|human|cli] [--status STATUS] [--json]
uv run agy-agent send <agent_id> "<prompt>" [--no-interrupt] [--wait] [--timeout 120] [--json]
uv run agy-agent wait <agent_id> [--turn <turn_id>] [--timeout 300] [--json]
# wait 退出码: 0=completed  2=cancelled  1=error/unreachable  124=timeout(不中止运行回合)

# 额度与模型
uv run agy-agent usage [--refresh] [--json]
uv run agy-agent models [--refresh] [--json]

# 工作区项目与多会话管理
uv run agy-agent projects list [--json]
uv run agy-agent projects add <cwd> [--name NAME] [--json]
uv run agy-agent projects rename <project_id> <name> [--json]
uv run agy-agent projects delete <project_id> [--json]

uv run agy-agent sessions list <agent_id> [-q KEYWORD] [--json]
uv run agy-agent sessions new <agent_id> [--title TITLE] [--json]
uv run agy-agent sessions switch <agent_id> <session_id> [--json]
uv run agy-agent sessions delete <agent_id> <session_id> [--json]
```

## 5. 架构分层

```text
libs/agy_sdk/       [零依赖独立库: AgyAgent, AcpClient, ProfileStore, ModelCatalog, UsageClient, mcp_catalog]
       ▲
src/agy_hub/
├── logic/          [逻辑层: models, migrations, sqlite_store, event_bus, fs_browser, upload_store, sdk_adapter, hub_client]
├── biz/            [业务层: agent_service, preset_service, project_service, session_service]
├── api/            [REST + SSE 接入层: app, routes_meta, routes_projects, routes_presets, routes_agents, routes_sessions]
├── mcp_bridge/     [20 工具 stdio MCP 桥接: server.py -> 仅经 HubClient 访问 Daemon]
├── cli.py          [CLI 接入层: agy-agent -> 仅经 HubClient 访问 Daemon]
└── web/            [v2 MYAI studio-light 控制台: ui/ 纯渲染 ← biz/ REST+SSE+Store 接线]
```

## 6. 统一门禁

```bash
# 运行全部离线静态检查（ruff / mypy / node --check）、架构守卫、SDK 单测、后端/API/MCP/CLI 与 Playwright 浏览器 E2E
uv run python scripts/gate.py

# 额外执行真机 agy 1.5.14 隔离多轮恢复与 /usage 实时额度烟测
uv run python scripts/gate.py --live-agy
```

门禁报告写入 `.pp/gate/latest.json`（`.pp/tmp/` 与 `.pp/gate/` 均已在 `.gitignore` 中忽略）。
