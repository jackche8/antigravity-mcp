"""Single-source AI & human usage guide (Markdown + MYAI-styled HTML) and MCP instructions.

Pure logic module: zero `agy_sdk`, web-framework, or `os.environ` imports. Callers inject
authoritative runtime metadata (`hub_url`, `default_model`, `max_system_prompt_bytes`).
"""

from __future__ import annotations

import html
import re

from agy_hub.logic.mcp_ops import (
    MCP_OP_SPECS,
    MCP_TOOL_NAMES,
)
from agy_hub.logic.mcp_ops import (
    MCP_TOOL_COUNT as MCP_TOOL_COUNT,
)

HELP_TITLE = "Antigravity Agent Hub · 使用帮助（AI & 人工通用）"

_INLINE_TOKEN_RE = re.compile(r"(`[^`]+`|\*\*[^*]+\*\*)")


def build_mcp_instructions(
    *,
    hub_url: str,
    default_model: str = "gemini-4-neon-xhigh",
) -> str:
    """Return concise zero-guess instructions for MCP initialize (4 domain OP tools)."""
    base_url = hub_url.rstrip("/")
    tool_list = " / ".join(f"`{name}`" for name in MCP_TOOL_NAMES)
    return "\n".join(
        [
            f"Antigravity Agent Hub (project-scoped stdio MCP, {MCP_TOOL_COUNT} domain OP tools: "
            f"{tool_list}).",
            "1. Uniform OP protocol: Call `<tool>(op='<action>', params={...})`; every tool "
            "supports `op='help'` (optional `params={'op': '<action>'}`) for exact schema.",
            "2. Strict project scope: Every tool is bound to your current project directory (cwd); "
            "cross-project agent_id calls fail with 403 PROJECT_SCOPE_VIOLATION.",
            "3. Start here: Call `agent(op='list')` ONCE first to inspect active project agents, "
            "defaults, presets, and selectable available_mcps; reuse idle agents before creating.",
            f"4. Defaults: model='{default_model}', inherit_mcp=false. Global `system_prompt_mode` "
            "(GET/PUT /api/settings, default 'append') controls new sessions: 'append' layers "
            "`system_prompt` onto agy's native prompt at standard rate; 'replace' launches "
            "`--agent` to replace the full prompt at higher quota rate (new sessions only). "
            "Built-in tools have no per-agent whitelist: express read-only or no-tool limits "
            "once in `system_prompt` (applied to every turn automatically).",
            "5. Async send & compact: `agent(op='send')` defaults to interrupt=true, wait=false "
            "and returns `wait_command` (`agy-agent wait <agent_id> --turn <turn_id>` — run in "
            "shell instead of polling). Use `session(op='compact')` to compress long sessions.",
            "6. External MCP control: Use `mcp(op='catalog|status|start|stop|reconnect')` to "
            "toggle or hot-reconnect Agent MCPs with immediate agy acp prewarm (running agents "
            "stay protected with 409 AGENT_BUSY / skipped_running_ids unless interrupt=true).",
            "   Anti-recursion: self-referencing agy-hub/agy-mcp servers are auto-skipped under "
            "`inherit_mcp=true` and rejected (400 RECURSIVE_MCP_FORBIDDEN) if explicitly mounted.",
            f"7. Full reference: Call `hub(op='guide')` or open {base_url}/help "
            f"({base_url}/help?format=md).",
        ]
    )


def _build_op_table_rows() -> list[str]:
    rows: list[str] = []
    for tool_name in MCP_TOOL_NAMES:
        spec = MCP_OP_SPECS[tool_name]
        for idx, op_spec in enumerate(spec.ops):
            tool_cell = f"**`{tool_name}`** ({len(spec.ops)} op)" if idx == 0 else ""
            param_sig = ", ".join(
                f"`{p.name}`" if p.required else f"`{p.name}?`" for p in op_spec.params
            )
            params_cell = param_sig or "—"
            rows.append(f"| {tool_cell} | `{op_spec.name}` | {params_cell} | {op_spec.summary} |")
    return rows


def build_help_markdown(
    *,
    hub_url: str,
    default_model: str,
    max_system_prompt_bytes: int,
) -> str:
    """Build the single-source Markdown guide shared by /help, /api/help, and hub(op='guide')."""
    base_url = hub_url.rstrip("/")
    op_rows = _build_op_table_rows()

    sections = [
        f"# {HELP_TITLE}",
        "",
        f"> 本地守护进程地址：`{base_url}` · 网页控制台：`{base_url}/` · "
        f"纯 Markdown：`{base_url}/help?format=md` · JSON 接口：`{base_url}/api/help`",
        "",
        "## 1. 核心原则与零猜测工作流（AI 必读）",
        "",
        f"- **单项目聚焦（{MCP_TOOL_COUNT} 个领域 OP 工具）**：`stdio` MCP 仅暴露 "
        "`agent` / `session` / `mcp` / `hub` 4 个领域工具，统一采用 "
        "`(op, params)` 协议且全部内置 `op=\"help\"`。所有调用严格绑定当前项目目录"
        "（`--cwd` → MCP `roots/list` → `os.getcwd()`），跨项目 `agent_id` "
        "统一拒绝并返回 `403 PROJECT_SCOPE_VIOLATION`。",
        "- **一次全览**：进入项目先调一次 `agent(op=\"list\")`，即可同时获取当前项目活跃 "
        "Agent（含 `created_by` / `status` / `last_called_by` / `mcp_names`，"
        "不倾倒大段 `system_prompt`）、默认配置（`defaults`）、精简预设"
        "（`presets`）与可直接挂载的 MCP 清单（`available_mcps`）。",
        "- **先复用后新建**：已有空闲 Agent 直接 `agent(op=\"send\", params={...})` 续聊；"
        "确实需要新角色再 `agent(op=\"create\", params={...})`（优先选 `preset_id`）。",
        "- **异步派发 + Shell 阻塞等待**：`agent(op=\"send\")` 默认 `interrupt=true, "
        "wait=false`，立刻返回 `turn_id` 与 `wait_command`。直接在终端执行 "
        "`agy-agent wait <agent_id> --turn <turn_id>`，禁止轮询 `agent(op=\"messages\")`。",
        "- **外部 MCP 启停与热重连**：支持通过 `mcp(op=\"start|stop|reconnect\")`、网页控制台"
        "或 `agy-agent mcps` 对三类来源（`catalog` / `custom` / `inherited`）挂载的 MCP "
        "执行启停（保留配置不删除）或按 MCP 名称批量重连；重连后立刻预热新 `agy acp` "
        "并完整保留 `conversation_id` 历史。运行中 Agent 默认受保护（单 Agent 拒 "
        "`409 AGENT_BUSY`，批量跳过记 `skipped_running_ids`），显式传 `interrupt=true` "
        "时才先打断、预热并沿原会话续跑。",
        "",
        "```bash",
        "# 阻塞等待指定回合结束（不消耗额外上下文 Token）",
        "agy-agent wait <agent_id> --turn <turn_id> --timeout 300",
        "# 退出码: 0=已完成  2=已取消/被打断  1=异常/不可达  124=等待超时(不终止运行回合)",
        "```",
        "",
        f"## 2. 完整 {MCP_TOOL_COUNT} 个领域 OP MCP 工具速查",
        "",
        "| 领域工具 | `op` | 参数（`?` 可选） | 说明 |",
        "|---|---|---|---|",
        *op_rows,
        "",
        "## 3. 默认模型与系统提示词（`system_prompt` / 全局模式开关）",
        "",
        f"- **默认模型**：`{default_model}`（未传 `model` 且无预设覆盖时自动生效）。",
        "- **全局系统提示模式（`GET/PUT /api/settings` · 侧栏顶栏开关）**：",
        "  - **追加 `append`（默认，标准倍率）**：以 agy 默认 agent 启动（不带 `--agent`），"
        "agy 原生系统提示词与内置工具保持完整，`system_prompt` 写入隔离 profile 的 "
        "`GEMINI.md` 作为 `user_rules` 叠加在原生提示词之后。",
        "  - **替换 `replace`（高倍率扣费）**：以自定义 `--agent <id>` 启动，整份替换系统提示词"
        "（去掉 agy 原生提示词各节，保留 14 个内置工具与挂载 MCP）；当 `system_prompt` 为空时，"
        "自动回退按默认 agent 启动（标准倍率），不会以空白提示词高倍率运行。",
        "- **仅影响之后新建的会话**：会话的模式在创建时由 agy 固定。切换全局模式后，已有会话"
        "恢复时始终沿用创建时的模式（守护进程重启后也一样）；想要新模式请为 Agent 新建会话。",
        "- **修改提示词的生效时机差异**：追加模式下，修改 `system_prompt` 后下一轮即生效"
        "（每轮重读 `GEMINI.md`）；替换模式下，agy 在会话创建时保存提示词快照，修改 "
        "`system_prompt` 后需**新建会话**才会生效。",
        "- **全局规则隔离与长度上限**：全局 `~/.gemini/GEMINI.md` 与 `AGENTS.md` 绝不注入 Agent。"
        f"`system_prompt` 去除首尾空白后最多 {max_system_prompt_bytes} 个 UTF-8 字节（两种模式"
        "统一校验），超出直接拒绝（`400 SYSTEM_PROMPT_TOO_LARGE`），不会被 agy 静默截断。",
        "- **内置工具与权限约束**：内置工具统一使用官方默认全集（不提供按 Agent 工具白名单）；"
        "如需只读、禁止写文件/执行命令或纯对话约束，请直接写入 `system_prompt`（写入一次即在后续"
        "每轮系统提示中持久生效，无需每轮对话重复附加）。",
        "",
        "## 4. MCP 5 文件自动发现、三源启停、防套娃与同格式 JSON 接入",
        "",
        "### 自动发现来源与优先级（同源内前者覆盖后者）",
        "",
        "1. `project_agy`：`<cwd>/.agents/mcp_config.json` → "
        "`<cwd>/.agent/mcp_config.json` → `<cwd>/.gemini/settings.json`"
        "（向上查找至 `.git` 根目录）",
        "2. `project_mcp`：`<cwd>/.mcp.json`（兼容扁平对象与 `mcpServers` 包装）",
        "3. `global`：`~/.gemini/config/mcp_config.json` → `~/.gemini/settings.json`",
        "",
        "### 三源挂载优先级与停用覆盖规则",
        "",
        "- 优先级：`custom` > `catalog` > `inherited`；高优停用显式屏蔽低优同名项，"
        "`disabled_inherited_mcps` 仅过滤继承层而不影响高优显式启用项。",
        "- 停用任何来源的 MCP 均**保留原配置不删除**，重建隔离 profile 时写入 "
        "`disabled: true` shadow（即使没有任何生效 MCP 也照常写入），"
        "随后立刻预热新 `agy acp` 保持会话历史连续。",
        "",
        "### 硬防套娃规则（防止子 Agent 递归拉起 `agy-hub`）",
        "",
        "- 默认 `inherit_mcp=false`（零泄漏按需勾选）。",
        "- 默认 agent 总会读取工作区 `.agents` / `.agent` MCP 配置，因此重建隔离 profile 时，"
        "工作区中所有未生效的服务（含自身服务）一律写入 `disabled: true` 物理屏蔽。",
        "- 当 `inherit_mcp=true` 时，自动跳过所有指向 `agy-hub` / `agy-mcp` / "
        "`agy-agent mcp` 的服务。",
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
        "多会话历史抽屉与就地压缩、右侧 Inspector 单 MCP 启停/重连、"
        "底部运行环境抽屉按 MCP 名批量重连（空闲/打断续跑）与实时额度查询。",
        "- **CLI 跨项目与运维命令**：",
        "",
        "```bash",
        "agy-agent daemon [--host 127.0.0.1] [--port 4319] [--auto-update | --no-auto-update]",
        "agy-agent mcp [--cwd PATH] [--hub-url URL]  # stdio MCP 桥接（4 领域 OP 工具）",
        "agy-agent hub status [--json]",
        "agy-agent runtime {status | update | recycle [--agent ID ...] "
        "[--all-idle | --interrupt-running]} [--json]",
        "agy-agent mcps catalog [--cwd PATH] [--json]",
        "agy-agent mcps status [--agent ID | --project-id PID | --cwd PATH] [--name NAME] [--json]",
        "agy-agent mcps {start | stop} <agent_id> <name> [--interrupt] [--json]",
        "agy-agent mcps reconnect [--agent ID] [--name NAME] [--interrupt] [--only-running] "
        "[--project-id PID] [--cwd PATH] [--json]",
        "agy-agent list [--cwd PATH] [--origin mcp|human|cli] [--json]",
        "agy-agent send <agent_id> \"<prompt>\" [--no-interrupt] [--wait] [--json]",
        "agy-agent wait <agent_id> [--turn <turn_id>] [--timeout 300] [--json]",
        "agy-agent usage [--refresh] [--json]",
        "agy-agent models [--refresh] [--json]",
        "agy-agent projects {list | add <cwd> [--name NAME] | rename <id> <name> "
        "| delete <id>} [--json]",
        "agy-agent sessions {list <agent_id> [-q KW] | new <agent_id> [--title T] "
        "| switch <agent_id> <sid> | compact <agent_id> [--focus TEXT] [--wait] [--timeout SEC] "
        "| delete <agent_id> <sid>} [--json]",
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
    max_system_prompt_bytes: int,
) -> str:
    """Render the single-source Markdown guide into a MYAI studio-light HTML document."""
    markdown = build_help_markdown(
        hub_url=hub_url,
        default_model=default_model,
        max_system_prompt_bytes=max_system_prompt_bytes,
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
