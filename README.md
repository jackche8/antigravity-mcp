# antigravity-mcp

将本机 Google Antigravity CLI（`agy 1.5.14`）封装为常驻的本地**持久 Agent 中心**：

- **本地常驻 Daemon（唯一真相源）**：FastAPI + SSE + SQLite WAL（默认 `127.0.0.1:4319`，数据目录 `~/.local/share/agy-hub/`，支持 `--data-dir` / `AGY_HUB_DATA_DIR` 覆盖）。
- **零污染隔离会话**：每个 Agent 拥有独立 `--gemini-dir`，支持自定义 `system_prompt`、`exclude_default_components`、精确内置工具白名单（14 项 `agy 1.5.14` 真实工具，含 `[]` 纯对话零工具）与独立 MCP Server 挂载（含对未选项目 `.agents/mcp_config.json` 的影子阻断，零污染 `~/.gemini/config/` 与项目配置）。
- **默认模型**：`gemini-4-neon-xhigh`（创建/编辑 Agent 时可覆盖为 `agy models` 任意可用型号，并在 `session/new` 与 `session/resume` 后显式调用 `session/set_model` 生效）。
- **跨项目 `stdio` MCP 桥接（`agy-agent mcp` / `agy-mcp`）**：自动捕获调用方项目目录（`--cwd` → MCP `roots/list` → `os.getcwd()`），支持只读加载 3 源 MCP 目录（全局 + 项目 `.agents/.agent/mcp_config.json` + `.mcp.json`）、预设与 Agent 全生命周期控制，自动标注 `created_by="mcp"` / `source="mcp"`。
- **默认打断发送与 Shell 阻塞等待（`agy-agent wait`）**：`send` 默认 `interrupt=true, wait=false`，立刻返回 `turn_id` 与 `agy-agent wait <agent_id> --turn <turn_id>`；`wait` 退出码严格区分终态（`0` completed / `2` cancelled / `1` error / `124` timeout 且不中止正在运行的回合）。
- **可视化控制台（Phase 2）**：基于 `design/template-a-minimal.html` 极简双栏冷岩灰工作台，实时 SSE 观测与人工介入控制（标注 `MCP调用` / `人工` / `CLI`）。

## 1. 快速开始

```bash
# 1. 安装依赖（Python 3.12 via uv）
uv sync --python 3.12

# 2. 启动本地常驻 Daemon（默认绑定 127.0.0.1:4319）
uv run agy-agent daemon

# 3. 检查 Daemon 状态
uv run agy-agent hub status
```

### 在任意项目接入 `stdio` MCP Server

```json
{
  "mcpServers": {
    "agy-hub": {
      "command": "uv",
      "args": ["--directory", "/home/spp/桌面/antigravity-mcp", "run", "agy-agent", "mcp"]
    }
  }
}
```

> 若从目标项目目录直接运行已安装的 `agy-mcp` 或传 `--cwd /path/to/project`，调用 `agent_create` 未显式指定 `cwd` 时会自动落入该项目目录。

### Shell 阻塞等待示例

```bash
# 异步派发或 MCP 派发后会返回现成命令：
uv run agy-agent wait <agent_id> --turn <turn_id> --timeout 300
# 退出码: 0=已完成  2=已打断  1=异常/不存在/不可达  124=等待超时(不杀回合)
```

## 2. 架构分层

```text
api/ (FastAPI REST + SSE) + mcp_bridge/ (stdio MCP) + cli.py (agy-agent CLI)   [接入层]
                                    │
                                    ▼
biz/ (agent_service.py, preset_service.py)                                     [业务装配层]
                                    │
                                    ▼
logic/ (models, catalog, mcp_catalog, profile_store, sqlite_store,             [逻辑层]
        event_bus, acp_client, hub_client)
```

## 3. 统一门禁

```bash
# 运行全部离线静态检查、架构/路由守卫、单测、业务测试与真进程 MCP/CLI 端到端测试
uv run python scripts/gate.py

# 额外执行真机 agy 1.5.14 隔离多轮与恢复烟测
uv run python scripts/gate.py --live-agy
```

门禁结果写入 `.pp/gate/latest.json`（临时产物目录 `.pp/tmp/` 与 `.pp/gate/` 均已在 `.gitignore` 忽略）。
