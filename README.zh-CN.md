# Antigravity Agent Hub (`antigravity-mcp`)

> [English](README.md) | **简体中文**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](https://www.python.org/downloads/)
[![MCP Protocol](https://img.shields.io/badge/MCP-4%20%E9%A2%86%E5%9F%9F%20OP%20%E5%B7%A5%E5%85%B7-0B8284.svg)](#4-个领域-op-mcp-工具共-27-项操作)
[![Project Isolation](https://img.shields.io/badge/%E9%A1%B9%E7%9B%AE%E9%9A%94%E7%A6%BB-%E4%B8%A5%E6%A0%BC%E6%8C%89%E9%A1%B9%E7%9B%AE%E4%B8%8E%E7%8B%AC%E7%AB%8BProfile-0B8284.svg)](#严格项目隔离设计)
[![Zero-Dep SDK](https://img.shields.io/badge/agy__sdk-%E9%9B%B6%E5%A4%96%E9%83%A8%E4%BE%9D%E8%B5%96-2E7D32.svg)](libs/agy_sdk/README.md)

**面向 [Google Antigravity CLI (`agy`)](https://antigravity.google/) 的常驻本地 Agent 中心、实时 Web 控制台、严格项目隔离的 4 工具 `stdio` MCP 桥接、Shell CLI 与零依赖 Python SDK。**

将本机 Google Antigravity CLI（`agy`）变成一组隔离、常驻、多会话的编码 Agent 集群，可直接从 **Claude Code**、**Claude Desktop**、**Cursor**、**Windsurf**、**Codex**、**Antigravity**、**浏览器控制台** 或任意 **Python 应用** 调度——严格项目边界隔离、零轮询 Token 浪费、三层硬防 MCP 套娃、绝不污染全局配置。

![Antigravity Agent Hub Web 控制台预览](docs/assets/console-preview.png)

---

## 一键安装 MCP 提示词（直接发给 Claude Code / Cursor / Codex / Antigravity）

在你需要接入 `agy-hub` 的**目标项目目录**下，直接复制以下提示词发给 **Claude Code**（或任意带终端能力的 AI 编程助手），即可自动完成拉取、安装、启动守护进程与**项目级隔离挂载**：

```text
请帮我把 Antigravity Agent Hub（https://github.com/jackche8/antigravity-mcp）安装并配置为当前工作区的「严格项目隔离」MCP 服务：

1. 检查前置环境：确认 PATH 中已安装 `git`、`uv` 与 `agy --version`，若缺少任一项请先提示我。
2. 将仓库安装到当前项目外部的统一目录 `~/.local/share/antigravity-mcp`（不存在则 clone，已存在则 `git pull --ff-only`），随后在该目录内运行 `uv sync --python 3.12`。
3. 检查 `http://127.0.0.1:4319/api/health` 是否健康；若守护进程未启动，以后台脱离方式启动 `~/.local/share/antigravity-mcp/.venv/bin/agy-agent daemon`（日志写入 `~/.local/share/agy-hub/daemon.log`），并校验 `agy-agent hub status` 返回 `status=ok`。
4. 将 `agy-hub` 以「项目级隔离」方式注册到我当前所在的项目目录（`$PWD`），确保本项目的 Agent 与其他项目完全隔离：
   - 如果你是 Claude Code，请执行：
     `claude mcp add --scope project agy-hub -- "$HOME/.local/share/antigravity-mcp/.venv/bin/agy-mcp" --cwd "$PWD" --hub-url http://127.0.0.1:4319`
   - 否则，在当前项目根目录的 `.mcp.json` 中写入 `"agy-hub"`，使用 `"command": "<HOME>/.local/share/antigravity-mcp/.venv/bin/agy-mcp"` 与 `"args": ["--cwd", "<当前项目绝对路径>", "--hub-url", "http://127.0.0.1:4319"]`。
   - 如果当前仓库是多人共享仓库，不要把含本机绝对路径的 `.mcp.json` 提交到 git（可按需加入 `.git/info/exclude`）。
5. MCP 重载后调用一次 `agent(op="list")` 验证 `project_cwd` 精确绑定到当前项目目录，并输出 Web 控制台地址 `http://127.0.0.1:4319/`。
```

### Claude Code 一行命令快速接入

完成仓库克隆同步并启动守护进程后，在目标项目根目录执行：

```bash
# 严格绑定到当前项目目录，不跨项目越界
claude mcp add --scope project agy-hub -- \
  "$HOME/.local/share/antigravity-mcp/.venv/bin/agy-mcp" \
  --cwd "$PWD" \
  --hub-url http://127.0.0.1:4319
```

> **多项目使用建议：** 请始终使用 `--scope project` 并配合 `--cwd "$PWD"`（或依赖客户端 MCP `roots/list` 自动识别），保证每个仓库拥有完全独立的 Agent 池。

---

## 严格项目隔离设计

多 Agent 编排最容易踩的三个坑是：跨项目误操作、全局个人配置串味、子 Agent 套娃拉起自己。Antigravity Agent Hub 通过**三层硬隔离**从根源杜绝：

| 隔离层级 | 实现机制 | 带来的安全与体验保障 |
|---|---|---|
| **1. 严格项目 `cwd` 作用域隔离** | 每次 `stdio` MCP 连接按 `--cwd` → MCP `roots/list` → `os.getcwd()` 锁定单一项目目录；所有带 `agent_id` 的调用强校验 `_normalize_cwd(agent.cwd) == project_cwd`。 | 在 **项目 A** 中运行的 Claude Code 只能查看、对话、压缩或管理 **项目 A** 的 Agent；任何跨项目 `agent_id` 调用直接硬拒绝并返回 **`403 PROJECT_SCOPE_VIOLATION`**。跨项目统一管理仅保留在 Web 控制台、REST API 与 `agy-agent projects` CLI。 |
| **2. 每 Agent 独立 `--gemini-dir` 环境隔离** | 每个常驻 Agent 拥有独立 Profile 目录（`~/.local/share/agy-hub/profiles/<agent_id>/`），仅复用认证态，不复制个人规则文件。 | 全局 `~/.gemini/GEMINI.md` 与 `AGENTS.md` **绝不注入**到托管 Agent 中；未勾选的工作区/全局 MCP 服务会被显式写入禁用屏蔽项（`{"command": "/bin/false", "disabled": true}`），每个 Agent 只能看到你精确分配给它的 MCP。 |
| **3. 三层硬防套娃（Anti-Recursion）** | 默认 `inherit_mcp=false`；5 文件 MCP 发现自动标记自身 `agy-hub`/`agy-mcp`；即使开启 `inherit_mcp=true` 也会自动跳过并物理屏蔽自身；显式挂载自身直接拦截。 | 子 Agent **不可能**反向挂载 `agy-hub` 无限递归派生子 Agent（直接报 `400 RECURSIVE_MCP_FORBIDDEN`）。 |

---

## 核心特性

| 能力模块 | 说明 |
|---|---|
| **零依赖独立 Python SDK（`libs/agy_sdk`）** | 纯 Python `>=3.11` 标准库（`dependencies = []`，零隐式 `os.environ` 读取）。可直接安装或拷贝源码嵌入任意外部 Python 项目，提供 `AgyAgent`（async + 持久化后台循环 sync）、`CallbackManager`、`StateOwner`、`ProfileStore`、`AcpClient`、`ModelCatalog`、`UsageClient`、`AgyRuntimeClient` 与 5 文件 `discover_mcp_catalog`。 |
| **本地常驻单一真相源 Daemon** | FastAPI + SSE + SQLite WAL（默认 `127.0.0.1:4319`，数据目录 `~/.local/share/agy-hub/`）。Web 控制台、MCP 桥接与 CLI 全部经由同一守护进程通信，无 SQLite 锁竞争与孤儿 `agy` 进程。 |
| **精简 4 领域 OP MCP 桥接（27 项操作）** | 仅暴露 `agent` / `session` / `mcp` / `hub` 4 个领域工具，统一 `(op, params)` 协议且全内置 `op="help"`，避免几十个平铺工具挤爆主模型上下文窗口。 |
| **异步派发 + Shell 零 Token 阻塞等待** | `agent(op="send")` 默认非阻塞派发并返回 `turn_id` 与 `wait_command`（`agy-agent wait <agent_id> --turn <turn_id>`），调用方在终端阻塞等待结果，彻底告别消耗 Token 的轮询循环。 |
| **全局 `system_prompt_mode` 倍率切换** | 通过 `GET/PUT /api/settings` 或控制台顶栏控制**新建会话**模式：默认 **`append`（追加，标准倍率）**走 `agy` 默认 Agent 将提示词叠加在原生提示词之后；可选 **`replace`（替换）**带 `--agent <id>` 整份替换原生提示词。 |
| **5 文件 MCP 发现与在线热重连** | 自动扫描全局与项目 5 处配置文件，支持按单 Agent 或按名称批量 `start` / `stop` / `reconnect`，重连后立即预热新 `agy acp` 并完整保留 `conversation_id` 对话历史。 |
| **实时双语 Web 控制台（`EN / 中文`）与运行环境管理** | 默认英文界面，顶栏一键切换 `EN / 中文` 并自动持久化；支持实时 SSE 流式渲染思考与工具追踪、可折叠项目→Agent 树、每 Agent 多会话抽屉、6 条斜杠命令（`/new`、`/compact`、`/model`、`/history`、`/usage`、`/help`）、免重开热切模型、沙箱 HTML 预览、5h/Weekly 实时额度与 `agy` 版本/旧进程回收管理。 |

---

## 系统架构

```mermaid
flowchart LR
    MCP["MCP 客户端<br/>(Claude Code / Cursor / Codex 等)"] -->|stdio JSON-RPC · 严格锁定项目 cwd| Bridge["agy-mcp / agy-agent mcp<br/>(4 领域 OP 工具)"]
    CLI["Shell / 脚本"] --> CliBin["agy-agent CLI"]
    Browser["浏览器"] -->|REST + SSE| WebUI["Web 控制台<br/>(src/agy_hub/web/)"]

    Bridge -->|HubClient HTTP| Daemon
    CliBin -->|HubClient HTTP| Daemon
    WebUI -->|REST + SSE| Daemon

    subgraph Daemon["本地常驻守护进程 (FastAPI · 127.0.0.1:4319)"]
        API["api/ (REST + SSE + /help)"] --> BIZ["biz/ (Agent / Session / MCP / Preset / Project / Runtime / Settings)"]
        BIZ --> LOGIC["logic/ (SQLite WAL / EventBus / Uploads / Migrations)"]
    end

    Daemon --> SDK["libs/agy_sdk (零依赖纯标准库 SDK)"]
    SDK --> ACP1["项目 A · 独立 agy acp<br/>(--gemini-dir profile_a)"]
    SDK --> ACP2["项目 B · 独立 agy acp<br/>(--gemini-dir profile_b)"]
```

---

## 手动快速开始

### 前置依赖

- **Python `>= 3.11`**（推荐通过 [`uv`](https://docs.astral.sh/uv/) 使用 Python 3.12）
- 本机已安装并登录 **[Google Antigravity CLI (`agy`)](https://antigravity.google/)**（可执行 `agy --version`）
- **Node.js**（仅在运行全量门禁 JS 语法检查时需要）

### 安装并启动本地守护进程

```bash
# 1. 克隆到独立公共目录（避免与具体业务项目混放）
git clone https://github.com/jackche8/antigravity-mcp.git ~/.local/share/antigravity-mcp
cd ~/.local/share/antigravity-mcp

# 2. 安装依赖（自动以可编辑模式安装 libs/agy_sdk）
uv sync --python 3.12

# 3. 启动常驻守护进程（默认监听 http://127.0.0.1:4319/）
uv run agy-agent daemon

# 4. 在另一终端校验健康状态，或浏览器打开 http://127.0.0.1:4319/
uv run agy-agent hub status
```

Linux 桌面环境也可直接运行脚本后台拉起守护进程并打开控制台：

```bash
./scripts/desktop_launch.sh
```

---

## 4 个领域 OP MCP 工具（共 27 项操作）

| 领域工具 | 支持操作（`op`） | 核心用途 |
|---|---|---|
| **`agent`** *（10 项）* | `list`, `create`, `update`, `send`, `messages`, `cancel`, `close`, `reopen`, `delete`, `help` | 当前项目内常驻 Agent 的全生命周期管理与消息派发（`send` 默认 `interrupt=true, wait=false` 并返回 `wait_command`）。 |
| **`session`** *（5 项）* | `list`, `create`, `switch`, `compact`, `help` | 管理单 Agent 多会话历史及原地上下文压缩检查点。 |
| **`mcp`** *（6 项）* | `catalog`, `status`, `start`, `stop`, `reconnect`, `help` | 发现 5 文件 MCP 目录、查看挂载状态、无损启停或立即预热 `agy acp` 批量热重连。 |
| **`hub`** *（6 项）* | `guide`, `usage`, `models`, `preset_list`, `preset_create`, `help` | 获取完整使用指南、查询 5h/Weekly 实时额度、列出可用模型与管理角色预设。 |

---

## 独立零依赖 Python SDK（`libs/agy_sdk`）

```bash
pip install -e ./libs/agy_sdk
```

完整异步/同步调用、`CallbackManager`、`StateOwner`、`ModelCatalog`、`UsageClient` 与 `AgyRuntimeClient` API 文档请参阅 [libs/agy_sdk/README.md](libs/agy_sdk/README.md)。

---

## `agy-agent` CLI 与统一门禁

所有客户端命令均支持 `--json` 与 `--hub-url <url>`（或 `AGY_HUB_URL`）：

```bash
# 守护进程、健康检查与 MCP 桥接
uv run agy-agent daemon [--host 127.0.0.1] [--port 4319] [--data-dir PATH] [--auto-update]
uv run agy-agent hub status [--json]
uv run agy-agent mcp [--cwd PATH] [--hub-url URL]

# Agent 对话与零 Token 阻塞等待（退出码: 0完成 / 2取消 / 1异常 / 124超时不中断）
uv run agy-agent list [--cwd PATH] [--origin mcp|human|cli] [--status STATUS] [--json]
uv run agy-agent send <agent_id> "<prompt>" [--no-interrupt] [--wait] [--timeout 120] [--json]
uv run agy-agent wait <agent_id> [--turn <turn_id>] [--timeout 300] [--json]

# 额度、模型、项目、多会话、外部 MCP 与 agy 运行环境
uv run agy-agent usage [--refresh] [--json]
uv run agy-agent models [--refresh] [--json]
uv run agy-agent projects list|add|rename|delete ...
uv run agy-agent sessions list|new|switch|compact|delete ...
uv run agy-agent mcps catalog|status|start|stop|reconnect ...
uv run agy-agent runtime status|update|recycle ...
```

运行全量离线统一门禁（Ruff、`mypy --strict`、`node --check`、AST 架构守卫、SDK/后端/API/MCP/CLI 与 Playwright 浏览器 E2E）：

```bash
uv run python scripts/gate.py
```

---

## 参与贡献与开源协议

欢迎提交 Issue、文档改进与更多语种国际化 PR，详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

本项目基于 [MIT License](LICENSE) 开源。
