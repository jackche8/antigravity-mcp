"""Pure prompt builders and token estimator for in-place Hub session compaction."""

from __future__ import annotations

import math
from collections.abc import Sequence

from agy_hub.logic.models import Turn
from agy_hub.logic.trace_projection import summarize_tool_call

FALLBACK_PROMPT_MAX_CHARS = 120_000
_PRIOR_SUMMARY_MAX_RATIO = 0.25


def estimate_tokens(text: str) -> int:
    """Estimate token count deterministically (ASCII ~4 chars/tok, non-ASCII ~1.5 chars/tok)."""
    cleaned = text.strip()
    if not cleaned:
        return 0
    ascii_chars = sum(1 for ch in cleaned if ord(ch) < 128)
    non_ascii_chars = len(cleaned) - ascii_chars
    estimated = math.ceil(ascii_chars / 4.0 + non_ascii_chars / 1.5)
    return max(1, estimated)


def build_compact_prompt(focus: str | None = None) -> str:
    """Build the in-session compaction instruction prompt (strictly forbids tool calls)."""
    lines = [
        "请将当前会话至今为止的全部上下文压缩为简洁、结构化的 Markdown 交接摘要，"
        "供全新底层会话无缝续接。",
        "严格要求：",
        "- 严禁调用任何工具、读取或修改任何文件、执行任何命令，仅直接输出 Markdown 摘要文本。",
        "- 不要客套或复述本指令，直接以 Markdown 列表或小节输出。",
        "- 必须覆盖：",
        "  1. **核心目标与已确认决策**：当前任务目标、已拍板约束与边界条件。",
        "  2. **已完成变更与关键契约**：涉及的文件路径、接口签名、数据结构或关键结论。",
        "  3. **当前状态与未完成待办**：下一步需要继续推进的具体事项与已知风险。",
    ]
    cleaned_focus = focus.strip() if focus else ""
    if cleaned_focus:
        lines.append(f"- **用户指定优先保留侧重点**：{cleaned_focus}")
    return "\n".join(lines)


def _format_turn_for_fallback(turn: Turn) -> str:
    """Render one turn using prompt + assistant prose + brief tool summaries (never raw outputs)."""
    parts: list[str] = [f"### Turn {turn.turn_id} ({turn.status.value})"]
    if turn.user_prompt.strip():
        parts.append(f"用户：{turn.user_prompt.strip()}")
    if turn.tool_calls:
        tool_lines: list[str] = []
        for tc in turn.tool_calls:
            preview = tc.summary.strip() or summarize_tool_call(tc.tool_name, tc.args)
            suffix = f": {preview}" if preview else ""
            tool_lines.append(f"- {tc.tool_name} [{tc.status.value}]{suffix}")
        parts.append("工具调用摘要：\n" + "\n".join(tool_lines))
    if turn.assistant_markdown.strip():
        parts.append(f"助手：{turn.assistant_markdown.strip()}")
    elif turn.error_detail is not None:
        parts.append(f"错误：[{turn.error_detail.code}] {turn.error_detail.message}")
    return "\n".join(parts)


def build_fallback_compact_prompt(
    turns: Sequence[Turn],
    *,
    prior_summary: str | None = None,
    focus: str | None = None,
    max_chars: int = FALLBACK_PROMPT_MAX_CHARS,
) -> str:
    """Build a bounded SQLite-backed fallback compaction prompt when ACP resume is unavailable.

    Prepends the latest prior checkpoint summary (if any) and selects the newest uncovered turns
    that fit within `max_chars` (using only user_prompt, assistant_markdown, and brief tool
    summaries — never raw tool outputs or raw thinking bodies).
    """
    budget = max(512, int(max_chars))
    header = (
        "底层会话无法恢复，以下提供本会话保存的历史摘要与近期轮次记录。\n"
        + build_compact_prompt(focus=focus)
    )
    if len(header) >= budget:
        return header[:budget]

    sections: list[str] = [header]
    used = len(header)

    cleaned_prior = prior_summary.strip() if prior_summary else ""
    if cleaned_prior:
        prior_cap = max(256, int((budget - used) * _PRIOR_SUMMARY_MAX_RATIO))
        prior_prefix = "\n\n<prior_compact_summary>\n"
        prior_suffix = "\n</prior_compact_summary>"
        overhead = len(prior_prefix) + len(prior_suffix)
        if used + overhead + 16 < budget:
            body_cap = min(prior_cap, budget - used - overhead)
            body = (
                cleaned_prior
                if len(cleaned_prior) <= body_cap
                else cleaned_prior[: max(0, body_cap - 1)] + "…"
            )
            block = f"{prior_prefix}{body}{prior_suffix}"
            sections.append(block)
            used += len(block)

    transcript_open = "\n\n<conversation_turns>\n"
    transcript_close = "\n</conversation_turns>"
    remaining_for_turns = budget - used - len(transcript_open) - len(transcript_close)

    if turns and remaining_for_turns > 32:
        selected_newest_first: list[str] = []
        turn_sep = "\n\n"
        acc = 0
        for turn in reversed(turns):
            rendered = _format_turn_for_fallback(turn)
            extra = len(rendered) + (len(turn_sep) if selected_newest_first else 0)
            if acc + extra <= remaining_for_turns:
                selected_newest_first.append(rendered)
                acc += extra
            elif not selected_newest_first:
                # Guarantee at least the newest turn fits even if individually oversized.
                clipped = rendered[: max(0, remaining_for_turns - 1)] + "…"
                selected_newest_first.append(clipped)
                break
            else:
                break
        if selected_newest_first:
            selected_newest_first.reverse()
            sections.append(
                f"{transcript_open}{turn_sep.join(selected_newest_first)}{transcript_close}"
            )

    return "".join(sections)[:budget]


def build_seeded_prompt(summary_markdown: str, user_prompt: str) -> str:
    """Wrap a pending compact summary once for the next ACP prompt without altering DB prompt."""
    cleaned_summary = summary_markdown.strip()
    if not cleaned_summary:
        return user_prompt
    return (
        "<compacted_context_summary>\n"
        "以下为本会话此前多轮对话的压缩摘要，请将其作为既有上下文直接承接后续任务，"
        "不要重复复述摘要内容：\n\n"
        f"{cleaned_summary}\n"
        "</compacted_context_summary>\n\n"
        f"{user_prompt}"
    )
