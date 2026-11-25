"""Single-source AI & human usage guide (Markdown + MYAI-styled HTML) and MCP instructions.

Pure logic module: zero `agy_sdk`, web-framework, or `os.environ` imports. Callers inject
authoritative runtime metadata (`hub_url`, `default_model`, `tool_profiles`, `builtin_tools`).
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence

MCP_TOOL_COUNT = 18
HELP_TITLE = "Antigravity Agent Hub · 使用帮助（AI & 人工通用）"

_INLINE_TOKEN_RE = re.compile(r"(`[^`]+`|\*\*[^*]+\*\*)")


def build_mcp_instructions(
    *,
    hub_url: str,
    default_model: str = "gemini-4-neon-xhigh",
) -> str:
    """Return concise (~12-line) zero-guess instructions for MCP initialize."""
    base_url = hub_url.rstrip("/")
    return "\n".join(
        [
            "Antigravity Agent Hub (project-scoped stdio MCP, 18 tools).",
            "1. Scope: Every tool is strictly bound to your current project directory (cwd).",
            "   Cross-project management lives in Web Console, REST API, and `agy-agent` CLI.",
            "2. Start here: Call `agent_list()` ONCE first to inspect active project agents "
            "(status, created_by, last_called_by), defaults, presets, and selectable MCPs.",
            "3. Reuse before creating: Reuse an idle project agent before calling `agent_create`.",
            f"4. Defaults: model='{default_model}', tool_profile='read_only', "
            "exclude_default_components=true, inherit_mcp=false.",
            "   Use `tool_profile` ('pure_chat' | 'read_only' | 'full_coder') or explicit `tools`.",
            "5. Async send: `agent_send` defaults to interrupt=true, wait=false and returns "
            "`wait_command`. Run `agy-agent wait <agent_id> --turn <turn_id>` in shell "
            "(exit 0=done, 2=cancelled, 1=error, 124=timeout) instead of polling.",
            "6. Custom MCPs: `mcp_servers` accepts standard `{\"mcpServers\": {...}}` JSON.",
            "   Anti-recursion: self-referencing agy-hub/agy-mcp servers are auto-skipped under "
            "`inherit_mcp=true` and rejected (400 RECURSIVE_MCP_FORBIDDEN) if explicitly mounted.",
            f"7. Full reference: Call `help()` or open {base_url}/help "
            f"({base_url}/help?format=md).",
        ]
    )


def build_help_markdown(
    *,
    hub_url: str,
    default_model: str,
    tool_profiles: Mapping[str, tuple[str, Sequence[str]]],
    builtin_tools: Sequence[tuple[str, str]],
) -> str:
    """Build the single-source Markdown guide shared by /help, /api/help, and MCP help()."""
    base_url = hub_url.rstrip("/")
    profile_rows = [
        f"| `{key}` | {label} | "
        f"{', '.join(f'`{t}`' for t in tools) if tools else '`[]`（零工具纯对话）'} |"
        for key, (label, tools) in tool_profiles.items()
    ]
    tool_rows = [f"| `{tool_id}` | {desc} |" for tool_id, desc in builtin_tools]

    sections = [
        f"# {HELP_TITLE}",
        "",
        f"> 本地守护进程地址：`{base_url}` · 网页控制台：`{base_url}/` · "
        f"纯 Markdown：`{base_url}/help?format=md` · JSON 接口：`{base_url}/api/help`",
        "",
        "## 1. 核心原则与零猜测工作流（AI 必读）",
        "",
        "- **单项目聚焦（18 工具）**：`stdio` MCP 严格绑定调用方当前项目目录"
        "（`--cwd` → MCP `roots/list` → `os.getcwd()`），不提供跨项目管理"
        "（项目增删改留在网页控制台、REST 与 `agy-agent projects` CLI）。",
        "- **一次全览**：进入项目先调一次 `agent_list()`，即可同时获取当前项目活跃 "
        "Agent（含 `created_by` / `status` / `last_called_by` / `mcp_names`，"
        "不倾倒大段 `system_prompt`）、默认配置（`defaults`）、精简预设"
        "（`presets`）与可直接挂载的 MCP 清单（`available_mcps`）。",
        "- **先复用后新建**：已有空闲 Agent 直接 `agent_send` 续聊；确实需要新角色"
        "再 `agent_create`（优先选 `preset_id` 或 `tool_profile`）。",
        "- **异步派发 + Shell 阻塞等待**：`agent_send` 默认 `interrupt=true, "
        "wait=false`，立刻返回 `turn_id` 与 `wait_command`。直接在终端执行 "
        "`agy-agent wait <agent_id> --turn <turn_id>`，禁止轮询 `agent_get_messages`。",
        "",
        "```bash",
        "# 阻塞等待指定回合结束（不消耗额外上下文 Token）",
        "agy-agent wait <agent_id> --turn <turn_id> --timeout 300",
        "# 退出码: 0=已完成  2=已取消/被打断  1=异常/不可达  124=等待超时(不终止运行回合)",
        "```",
        "",
        "## 2. 完整 18 个 MCP 工具速查",
        "",
        "| 分类 | 工具名 | 核心参数与说明 |",
        "|---|---|---|",
        "| **帮助与目录** | `help` | 返回本指南全文与 `tool_count=18` |",
        "| | `mcp_list_available` | 列出当前项目与全局 5 文件发现的全部 MCP"
        "（含 `blocked_reason` 标注） |",
        "| **角色预设** | `preset_list` | `(created_by?, include_prompt=false)` "
        "默认返回精简摘要与 `system_prompt_chars` |",
        "| | `preset_create` | 创建当前项目可用预设；支持 `tool_profile` 与"
        "同款 `mcpServers` JSON |",
        "| **Agent 全览与配置** | `agent_list` | `(status?, created_by?, "
        "include_closed=false)` 返回 `project_cwd`、`defaults`、活跃 `agents`、"
        "`closed_count`、`presets`、`available_mcps` |",
        "| | `agent_create` | 当前项目新建持久 Agent；支持 `preset_id`、"
        "`tool_profile`、`tools`、`mcp_server_names`、`mcp_servers` |",
        "| | `agent_update` | 更新空闲 Agent 的名称、模型、提示词、"
        "`tool_profile`、`tools` 或 MCP 配置 |",
        "| | `agent_cancel` | 中止正在运行的回合 |",
        "| | `agent_close` / `agent_reopen` | 关闭释放进程（保留历史） / "
        "重新激活回空闲态 |",
        "| | `agent_delete` | 永久删除 Agent、隔离配置与历史 |",
        "| **对话与多会话** | `agent_send` | `(agent_id, prompt, interrupt=true, "
        "wait=false, timeout_sec=120)` 返回 `wait_command` |",
        "| | `agent_get_messages` | `(agent_id, session_id?, turn_id?, "
        "limit=20, include_trace=true)` 读取回合与追踪 |",
        "| | `agent_session_list` | `(agent_id, q?)` 列出并检索该 Agent 的历史会话 |",
        "| | `agent_session_create` | `(agent_id, title?)` 新建并激活空白会话 |",
        "| | `agent_session_switch` | `(agent_id, session_id)` 切换空闲 Agent 当前会话 |",
        "| **额度与模型** | `usage_get` | `(refresh=false)` 查询实时 5h / Weekly "
        "剩余配额（0 模型额度消耗） |",
        "| | `models_list` | `(refresh=false)` 列出可用模型及默认模型 |",
        "",
        "## 3. 默认模型与工具权限档位（`tool_profile`）",
        "",
        f"- **默认模型**：`{default_model}`（未传 `model` 且无预设覆盖时自动生效）。",
        "- **工具权限优先级**：显式 `tools` > `tool_profile` > `preset.tools` > "
        "默认最小权限 `read_only`。",
        "- **默认提示词隔离**：`exclude_default_components=true`，"
        "减少首轮默认脚手架 Token 占用。",
        "",
        "| `tool_profile` | 档位说明 | 包含内置工具 |",
        "|---|---|---|",
        *profile_rows,
        "",
        "### 可选内置工具白名单",
        "",
        "| 工具 ID | 说明 |",
        "|---|---|",
        *tool_rows,
        "",
        "## 4. MCP 5 文件自动发现、防套娃与同格式 JSON 接入",
        "",
        "### 自动发现来源与优先级（同源内前者覆盖后者）",
        "",
        "1. `project_agy`：`<cwd>/.agents/mcp_config.json` → "
        "`<cwd>/.agent/mcp_config.json` → `<cwd>/.gemini/settings.json`"
        "（向上查找至 `.git` 根目录）",
        "2. `project_mcp`：`<cwd>/.mcp.json`（兼容扁平对象与 `mcpServers` 包装）",
        "3. `global`：`~/.gemini/config/mcp_config.json` → `~/.gemini/settings.json`",
        "",
        "### 硬防套娃规则（防止子 Agent 递归拉起 `agy-hub`）",
        "",
        "- 默认 `inherit_mcp=false`（零泄漏按需勾选）。",
        "- 当 `inherit_mcp=true` 时，自动跳过所有指向 `agy-hub` / `agy-mcp` / "
        "`agy-agent mcp` 的服务，并对工作区同名条目写入 `disabled: true` 物理屏蔽。",
        "- 若通过 `catalog_refs`、`mcp_server_names` 或 `mcp_servers` 显式挂载自身服务，"
        "后端在落盘/入库前直接拒绝并返回 `HTTP 400 RECURSIVE_MCP_FORBIDDEN`。",
        "",
        "### 同格式自定义 MCP JSON（网页粘贴导入、MCP 与 REST 通用）",
        "",
        "支持直接粘贴或传入 `.agents/mcp_config.json` / `.mcp.json` / "
        "`.gemini/settings.json` 同款格式（支持 `mcpServers` 包装、扁平映射或列表，"
        "以及 JSONC 注释）：",
        "",
        "```json",
        "{",
        '  "mcpServers": {',
        '    "my-stdio-tool": {',
        '      "command": "uvx",',
        '      "args": ["my-mcp-server"],',
        '      "env": { "API_KEY": "replace-me" }',
        "    },",
        '    "my-http-tool": {',
        '      "url": "http://127.0.0.1:4102/mcp",',
        '      "headers": { "Authorization": "Bearer replace-me" }',
        "    }",
        "  }",
        "}",
        "```",
        "",
        "## 5. 网页控制台与 `agy-agent` CLI 常用命令",
        "",
        "- **网页控制台**：支持可折叠项目树、本地目录浏览器与拖拽添加项目、"
        "多会话历史抽屉、输入框底栏热切模型、上传附件插回绝对路径、"
        "`粘贴 JSON 导入` 自定义 MCP，以及实时额度与模型抽屉。",
        "- **CLI 跨项目与运维命令**：",
        "",
        "```bash",
        "agy-agent daemon [--host 127.0.0.1] [--port 4319] [--auto-update | --no-auto-update]",
        "agy-agent hub status [--json]",
        "agy-agent runtime {status | update | recycle [--agent ID ...] "
        "[--all-idle | --interrupt-running]} [--json]",
        "agy-agent list [--cwd PATH] [--origin mcp|human|cli] [--json]",
        "agy-agent send <agent_id> \"<prompt>\" [--no-interrupt] [--wait] [--json]",
        "agy-agent wait <agent_id> [--turn <turn_id>] [--timeout 300] [--json]",
        "agy-agent usage [--refresh] [--json]",
        "agy-agent models [--refresh] [--json]",
        "agy-agent projects {list | add <cwd> [--name NAME] | rename <id> <name> "
        "| delete <id>} [--json]",
        "agy-agent sessions {list <agent_id> [-q KW] | new <agent_id> [--title T] "
        "| switch <agent_id> <sid> | delete <agent_id> <sid>} [--json]",
        "```",
    ]
    return "\n".join(sections) + "\n"


def _render_inline_md(text: str) -> str:
    parts: list[str] = []
    last = 0
    for match in _INLINE_TOKEN_RE.finditer(text):
        if match.start() > last:
            parts.append(html.escape(text[last : match.start()]))
        tok = match.group(0)
        if tok.startswith("`"):
            parts.append(f"<code>{html.escape(tok[1:-1])}</code>")
        else:
            parts.append(f"<strong>{html.escape(tok[2:-2])}</strong>")
        last = match.end()
    if last < len(text):
        parts.append(html.escape(text[last:]))
    return "".join(parts)


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_sep(line: str) -> bool:
    cells = _split_table_row(line)
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c) is not None for c in cells)


def _markdown_to_safe_html(markdown: str) -> str:
    """Minimal, XSS-safe Markdown-to-HTML renderer for the single-source guide."""
    lines = markdown.splitlines()
    blocks: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        if stripped.startswith("```"):
            lang = stripped[3:].strip()
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            lang_attr = f' data-lang="{html.escape(lang)}"' if lang else ""
            blocks.append(
                f'<pre class="help-code"{lang_attr}><code>'
                f"{html.escape(chr(10).join(code_lines))}</code></pre>"
            )
            continue

        heading_match = re.match(r"^(#{1,3})\s+(.*)$", stripped)
        if heading_match:
            level = len(heading_match.group(1))
            blocks.append(f"<h{level}>{_render_inline_md(heading_match.group(2))}</h{level}>")
            i += 1
            continue

        if stripped.startswith("> "):
            quote_lines: list[str] = []
            while i < n and lines[i].strip().startswith("> "):
                quote_lines.append(lines[i].strip()[2:])
                i += 1
            blocks.append(
                '<blockquote class="help-callout">'
                + "<br/>".join(_render_inline_md(q) for q in quote_lines)
                + "</blockquote>"
            )
            continue

        if "|" in stripped and i + 1 < n and _is_table_sep(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip().startswith("|"):
                rows.append(_split_table_row(lines[i]))
                i += 1
            thead = "".join(f"<th>{_render_inline_md(h)}</th>" for h in headers)
            tbody = "".join(
                "<tr>" + "".join(f"<td>{_render_inline_md(c)}</td>" for c in row) + "</tr>"
                for row in rows
            )
            blocks.append(
                '<div class="help-table-wrap"><table class="help-table">'
                f"<thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table></div>"
            )
            continue

        if stripped.startswith("- "):
            items: list[str] = []
            while i < n and lines[i].strip().startswith("- "):
                items.append(f"<li>{_render_inline_md(lines[i].strip()[2:])}</li>")
                i += 1
            blocks.append("<ul>" + "".join(items) + "</ul>")
            continue

        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n and re.match(r"^\d+\.\s+", lines[i].strip()):
                body = re.sub(r"^\d+\.\s+", "", lines[i].strip(), count=1)
                items.append(f"<li>{_render_inline_md(body)}</li>")
                i += 1
            blocks.append("<ol>" + "".join(items) + "</ol>")
            continue

        para_lines: list[str] = []
        while i < n and lines[i].strip() and not lines[i].strip().startswith(
            ("#", "> ", "- ", "```")
        ):
            para_lines.append(lines[i].strip())
            i += 1
        blocks.append(f"<p>{_render_inline_md(' '.join(para_lines))}</p>")

    return "\n".join(blocks)


def render_help_html(
    *,
    hub_url: str,
    default_model: str,
    tool_profiles: Mapping[str, tuple[str, Sequence[str]]],
    builtin_tools: Sequence[tuple[str, str]],
) -> str:
    """Render the single-source Markdown guide into a MYAI studio-light HTML document."""
    markdown = build_help_markdown(
        hub_url=hub_url,
        default_model=default_model,
        tool_profiles=tool_profiles,
        builtin_tools=builtin_tools,
    )
    body_html = _markdown_to_safe_html(markdown)
    safe_title = html.escape(HELP_TITLE)
    md_link = (
        '<a class="btn btn-outline btn-sm help-link-btn" '
        'href="/help?format=md">查看 Markdown</a>'
    )
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '  <meta charset="utf-8" />\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        '  <link rel="icon" href="data:," />\n'
        f"  <title>{safe_title}</title>\n"
        '  <link rel="stylesheet" href="/static/styles/theme.css" />\n'
        "  <style>\n"
        "    body { overflow: auto; background: var(--bg-base); color: var(--text-primary); }\n"
        "    .help-shell { max-width: 960px; margin: 0 auto; padding: 24px 20px 56px; }\n"
        "    .help-topbar { display: flex; align-items: center; justify-content: space-between;"
        " gap: 12px; flex-wrap: wrap; margin-bottom: 18px; padding-bottom: 12px;"
        " border-bottom: 1px solid var(--border-subtle); }\n"
        "    .help-topbar-actions { display: inline-flex; gap: 8px; align-items: center; }\n"
        "    .help-article { background: var(--bg-elevated);"
        " border: 1px solid var(--border-subtle);"
        " border-radius: var(--radius-base); padding: 24px 28px; }\n"
        "    .help-article h1 { font-size: 20px; margin: 0 0 12px; color: var(--text-primary); }\n"
        "    .help-article h2 { font-size: 16px; margin: 24px 0 10px; padding-top: 14px;"
        " border-top: 1px solid var(--border-subtle); color: var(--text-primary); }\n"
        "    .help-article h3 { font-size: 14px; margin: 16px 0 8px;"
        " color: var(--text-primary); }\n"
        "    .help-article p, .help-article li { font-size: 13.5px; line-height: 1.65;"
        " color: var(--text-secondary); }\n"
        "    .help-article ul, .help-article ol { padding-left: 20px; margin: 8px 0 12px; }\n"
        "    .help-article code { font-family: var(--font-mono); font-size: 12.5px;"
        " background: var(--bg-secondary); color: var(--accent-primary);"
        " padding: 1px 5px; border-radius: 4px; }\n"
        "    .help-callout { margin: 12px 0; padding: 10px 14px; border-radius: var(--radius-sm);"
        " border-left: 3px solid var(--accent-primary); background: var(--bg-secondary);"
        " font-size: 13px; color: var(--text-secondary); }\n"
        "    .help-code { margin: 10px 0 14px; padding: 12px 14px; overflow-x: auto;"
        " border-radius: var(--radius-sm); border: 1px solid var(--border-subtle);"
        " background: var(--bg-secondary); }\n"
        "    .help-code code { background: transparent; color: var(--text-primary);"
        " padding: 0; }\n"
        "    .help-table-wrap { overflow-x: auto; margin: 10px 0 14px; }\n"
        "    .help-table { width: 100%; border-collapse: collapse; font-size: 13px; }\n"
        "    .help-table th, .help-table td { text-align: left; padding: 8px 10px;"
        " border-bottom: 1px solid var(--border-subtle); vertical-align: top; }\n"
        "    .help-table th { background: var(--bg-secondary); color: var(--text-primary);"
        " font-weight: 600; }\n"
        "    .help-link-btn { text-decoration: none; }\n"
        "  </style>\n"
        "</head>\n"
        "<body>\n"
        '  <main class="help-shell">\n'
        '    <header class="help-topbar">\n'
        '      <strong class="brand-title">Antigravity Agent Hub · 使用帮助</strong>\n'
        '      <div class="help-topbar-actions">\n'
        f"        {md_link}\n"
        '        <a class="btn btn-primary btn-sm help-link-btn" href="/">返回控制台</a>\n'
        "      </div>\n"
        "    </header>\n"
        f'    <article class="help-article">\n{body_html}\n    </article>\n'
        "  </main>\n"
        "</body>\n"
        "</html>\n"
    )
