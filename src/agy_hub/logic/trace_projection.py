"""Single-source turn trace projection (`summary` / `full` / `none`) & tool-call summarizer."""

from __future__ import annotations

import json
from collections.abc import Sequence

from agy_hub.logic.models import (
    ThinkingBlock,
    ToolCallRecord,
    TraceMode,
    Turn,
    TurnStatus,
)

_SUMMARY_ARG_KEYS: tuple[str, ...] = (
    "path",
    "Path",
    "file_path",
    "filePath",
    "target",
    "CommandLine",
    "command",
    "cmd",
    "query",
    "url",
    "pattern",
    "name",
    "prompt",
    "agent_id",
    "session_id",
)


def utf8_byte_size(*parts: str) -> int:
    """Return total UTF-8 byte length across one or more text segments."""
    return sum(len(part.encode("utf-8")) for part in parts if part)


def _collapse_and_truncate(raw: str, *, max_len: int = 80) -> str:
    collapsed = " ".join(raw.split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[:max_len] + "…"


def _extract_scalar_preview(value: object) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned if cleaned else None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list) and value:
        scalars: list[str] = []
        for item in value[:4]:
            if isinstance(item, (str, int, float, bool)):
                text = str(item).strip()
                if text:
                    scalars.append(text)
            else:
                return None
        if scalars:
            return ", ".join(scalars)
    return None


def summarize_tool_call(tool_name: str, args: str, *, max_len: int = 80) -> str:
    """Extract a concise single-line preview from serialized tool arguments."""
    del tool_name  # Signature keeps tool_name for uniform caller ergonomics & future dispatch.
    cleaned = args.strip()
    if not cleaned:
        return ""

    try:
        parsed: object = json.loads(cleaned)
    except ValueError:
        return _collapse_and_truncate(cleaned, max_len=max_len)

    if isinstance(parsed, dict):
        for key in _SUMMARY_ARG_KEYS:
            if key in parsed:
                preview = _extract_scalar_preview(parsed[key])
                if preview is not None:
                    return _collapse_and_truncate(preview, max_len=max_len)
        for val in parsed.values():
            preview = _extract_scalar_preview(val)
            if preview is not None:
                return _collapse_and_truncate(preview, max_len=max_len)
        return _collapse_and_truncate(cleaned, max_len=max_len)

    scalar = _extract_scalar_preview(parsed)
    if scalar is not None:
        return _collapse_and_truncate(scalar, max_len=max_len)
    return _collapse_and_truncate(cleaned, max_len=max_len)


def project_thinking_block(block: ThinkingBlock, *, strip_body: bool) -> ThinkingBlock:
    """Populate exact UTF-8 `size_bytes` and optionally strip `content` for summary mode."""
    size_bytes = utf8_byte_size(block.content) if block.content else block.size_bytes
    if strip_body:
        return block.model_copy(
            update={
                "content": "",
                "size_bytes": size_bytes,
                "detail_loaded": size_bytes == 0,
            }
        )
    return block.model_copy(update={"size_bytes": size_bytes, "detail_loaded": True})


def project_tool_call(call: ToolCallRecord, *, strip_body: bool) -> ToolCallRecord:
    """Populate `summary` and UTF-8 `size_bytes`, optionally stripping `args` and `output`."""
    has_payload = bool(call.args or call.output)
    size_bytes = utf8_byte_size(call.args, call.output) if has_payload else call.size_bytes
    summary = call.summary.strip() or summarize_tool_call(call.tool_name, call.args)
    if strip_body:
        return call.model_copy(
            update={
                "args": "",
                "output": "",
                "summary": summary,
                "size_bytes": size_bytes,
                "detail_loaded": size_bytes == 0,
            }
        )
    return call.model_copy(
        update={
            "summary": summary,
            "size_bytes": size_bytes,
            "detail_loaded": True,
        }
    )


def project_turn(turn: Turn, mode: TraceMode) -> Turn:
    """Project a single Turn to `summary`, `full`, or `none` without mutating the input."""
    if mode == TraceMode.NONE:
        return turn.model_copy(update={"thinking": [], "tool_calls": []})

    # Active running turns always retain live trace bodies so reload mid-stream stays live.
    strip_body = mode == TraceMode.SUMMARY and turn.status != TurnStatus.RUNNING
    return turn.model_copy(
        update={
            "thinking": [project_thinking_block(th, strip_body=strip_body) for th in turn.thinking],
            "tool_calls": [
                project_tool_call(tc, strip_body=strip_body) for tc in turn.tool_calls
            ],
        }
    )


def project_turns(turns: Sequence[Turn], mode: TraceMode) -> list[Turn]:
    """Project a sequence of turns with `project_turn`."""
    return [project_turn(turn, mode) for turn in turns]
