"""Authoritative agy built-in tool catalog, tool profiles, and cached model discovery."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections.abc import Callable, Sequence

from agy_sdk.errors import AgyValidationError
from agy_sdk.types import BuiltinToolOption, ModelOption, ToolProfileOption

DEFAULT_MODEL = "gemini-4-neon-xhigh"

# Verified against local `agy` binary (oneharness/internal/tools/*.go)
BUILTIN_TOOLS: tuple[BuiltinToolOption, ...] = (
    BuiltinToolOption(id="read_file", desc="读取文件内容与媒体"),
    BuiltinToolOption(id="edit_file", desc="精确编辑文件"),
    BuiltinToolOption(id="write_file", desc="创建或覆写文件"),
    BuiltinToolOption(id="run_command", desc="执行终端命令"),
    BuiltinToolOption(id="manage_task", desc="管理后台任务"),
    BuiltinToolOption(id="search_web", desc="联网搜索资料"),
    BuiltinToolOption(id="generate_image", desc="生成或编辑图片"),
    BuiltinToolOption(id="ask_question", desc="向用户发起提问"),
    BuiltinToolOption(id="schedule", desc="定时与周期调度"),
    BuiltinToolOption(id="run_workflow", desc="执行工作流"),
    BuiltinToolOption(id="define_subagent", desc="定义子代理"),
    BuiltinToolOption(id="invoke_subagent", desc="调用子代理"),
    BuiltinToolOption(id="manage_subagents", desc="管理子代理状态"),
    BuiltinToolOption(id="send_message", desc="向子代理发送消息"),
)

BUILTIN_TOOL_IDS: frozenset[str] = frozenset(tool.id for tool in BUILTIN_TOOLS)

TOOL_PROFILES: dict[str, ToolProfileOption] = {
    "pure_chat": ToolProfileOption(label="纯对话 (0 工具)", tools=()),
    "read_only": ToolProfileOption(label="只读分析", tools=("read_file", "search_web")),
    "full_coder": ToolProfileOption(
        label="全权编码",
        tools=(
            "read_file",
            "edit_file",
            "write_file",
            "run_command",
            "manage_task",
            "search_web",
        ),
    ),
}

DEFAULT_AGENT_TOOLS: tuple[str, ...] = TOOL_PROFILES["read_only"].tools

# Verified against live `agy models`
FALLBACK_MODELS: tuple[ModelOption, ...] = (
    ModelOption(id="gemini-4-neon-xhigh", label="Gemini 4 Neon (XHigh)", is_default=True),
    ModelOption(id="gemini-4-neon-high", label="Gemini 4 Neon (High)"),
    ModelOption(id="gemini-4-neon-medium", label="Gemini 4 Neon (Medium)"),
    ModelOption(id="gemini-4-neon-low", label="Gemini 4 Neon (Low)"),
    ModelOption(id="gemini-4-carbon-high", label="Gemini 4 Carbon (High)"),
    ModelOption(id="gemini-4-carbon-medium", label="Gemini 4 Carbon (Medium)"),
    ModelOption(id="gemini-4-carbon-low", label="Gemini 4 Carbon (Low)"),
    ModelOption(id="gemini-4-argon-high", label="Gemini 4 Argon (High)"),
    ModelOption(id="gemini-4-argon-medium", label="Gemini 4 Argon (Medium)"),
    ModelOption(id="gemini-4-argon-low", label="Gemini 4 Argon (Low)"),
    ModelOption(id="gemini-4-hydrogen-xhigh", label="Gemini 4 Hydrogen (XHigh)"),
    ModelOption(id="gemini-4-hydrogen-high", label="Gemini 4 Hydrogen (High)"),
    ModelOption(id="gemini-4-hydrogen-medium", label="Gemini 4 Hydrogen (Medium)"),
    ModelOption(id="gemini-4-hydrogen-low", label="Gemini 4 Hydrogen (Low)"),
    ModelOption(id="gemini-pro-orchestrator-neon", label="Orchestrator (Neon)"),
    ModelOption(id="gemini-pro-orchestrator", label="Orchestrator (Carbon)"),
    ModelOption(id="gemini-pro-orchestrator-argon", label="Orchestrator (Argon)"),
    ModelOption(id="gemini-3.8-flash-high", label="Gemini 3.8 Flash (High)"),
    ModelOption(id="gemini-3.8-flash-medium", label="Gemini 3.8 Flash (Medium)"),
    ModelOption(id="gemini-3.8-flash-low", label="Gemini 3.8 Flash (Low)"),
    ModelOption(id="claude-opus-5-5-high", label="Claude Opus 5.5 (High)"),
    ModelOption(id="claude-opus-5-5-medium", label="Claude Opus 5.5 (Medium)"),
    ModelOption(id="claude-opus-5-5-low", label="Claude Opus 5.5 (Low)"),
    ModelOption(id="claude-sonnet-5-5-high", label="Claude Sonnet 5.5 (High)"),
    ModelOption(id="claude-sonnet-5-5-medium", label="Claude Sonnet 5.5 (Medium)"),
    ModelOption(id="claude-sonnet-5-5-low", label="Claude Sonnet 5.5 (Low)"),
    ModelOption(id="gpt-oss-120b-medium", label="GPT-OSS 120B (Medium)"),
)

ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_MODEL_LINE_RE = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9._-]*)\s{2,}(.+)$")

CommandRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]


def default_command_runner(
    cmd: Sequence[str], timeout_sec: float
) -> subprocess.CompletedProcess[str]:
    """Run a bounded CLI command with DEVNULL stdin (immune to PTY SIGTTIN)."""
    return subprocess.run(
        list(cmd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )


def validate_builtin_tools(tools: Sequence[str]) -> list[str]:
    """Validate and deduplicate built-in tool IDs against the canonical agy catalog."""
    deduped: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for raw in tools:
        tool_id = raw.strip()
        if not tool_id:
            invalid.append(raw)
            continue
        if tool_id not in BUILTIN_TOOL_IDS:
            invalid.append(tool_id)
            continue
        if tool_id not in seen:
            seen.add(tool_id)
            deduped.append(tool_id)

    if invalid:
        raise AgyValidationError(
            "INVALID_TOOL",
            f"Unknown agy built-in tool(s): {', '.join(invalid)}. "
            f"Allowed tools: {', '.join(sorted(BUILTIN_TOOL_IDS))}",
            details={"invalid_tools": invalid, "allowed_tools": sorted(BUILTIN_TOOL_IDS)},
        )
    return deduped


def parse_agy_models_output(raw: str) -> list[ModelOption]:
    """Strip ANSI escape codes and CR spinner frames from `agy models`, default first."""
    cleaned = ANSI_ESCAPE_RE.sub("", raw)
    parsed: list[ModelOption] = []
    seen: set[str] = set()

    # str.splitlines() splits on both \r (spinner overwrites) and \n.
    for line in cleaned.splitlines():
        final_segment = line.strip()
        if not final_segment:
            continue
        match = _MODEL_LINE_RE.match(final_segment)
        if not match:
            continue
        model_id = match.group(1).strip()
        label = match.group(2).strip()
        if model_id in seen:
            continue
        seen.add(model_id)
        parsed.append(ModelOption(id=model_id, label=label, is_default=(model_id == DEFAULT_MODEL)))

    if not parsed:
        return []

    default_items = [m for m in parsed if m.id == DEFAULT_MODEL]
    other_items = [m for m in parsed if m.id != DEFAULT_MODEL]
    if not default_items:
        default_items = [
            ModelOption(id=DEFAULT_MODEL, label="Gemini 4 Neon (XHigh)", is_default=True)
        ]
    return [*default_items, *other_items]


class ModelCatalog:
    """Thread-safe TTL-cached reader for `agy models` and `agy --version`."""

    def __init__(
        self,
        agy_bin: str = "agy",
        *,
        cache_ttl_sec: float = 300.0,
        command_timeout_sec: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
        runner: CommandRunner = default_command_runner,
    ) -> None:
        self._agy_bin = agy_bin
        self._cache_ttl_sec = cache_ttl_sec
        self._command_timeout_sec = command_timeout_sec
        self._clock = clock
        self._runner = runner
        self._lock = threading.Lock()
        self._cached_models: list[ModelOption] | None = None
        self._cached_error: str | None = None
        self._cached_at: float | None = None
        self._cached_version: str | None = None
        self._version_loaded = False

    def get_models_with_status(
        self, *, force_refresh: bool = False
    ) -> tuple[list[ModelOption], str | None, bool]:
        """Return (models, error, cached) with single-flight TTL protection."""
        with self._lock:
            now = self._clock()
            if (
                not force_refresh
                and self._cached_models is not None
                and self._cached_at is not None
                and (now - self._cached_at) < self._cache_ttl_sec
            ):
                return list(self._cached_models), self._cached_error, True

            models, error = self._fetch_models()
            self._cached_models = models
            self._cached_error = error
            self._cached_at = self._clock()
            return list(models), error, False

    def get_models(self, *, force_refresh: bool = False) -> tuple[list[ModelOption], str | None]:
        models, error, _cached = self.get_models_with_status(force_refresh=force_refresh)
        return models, error

    def get_agy_version(self) -> str | None:
        with self._lock:
            if self._version_loaded:
                return self._cached_version
            self._version_loaded = True
            try:
                proc = self._runner([self._agy_bin, "--version"], self._command_timeout_sec)
                if proc.returncode == 0:
                    cleaned = ANSI_ESCAPE_RE.sub("", proc.stdout).strip()
                    self._cached_version = cleaned.splitlines()[0].strip() if cleaned else None
            except (OSError, subprocess.SubprocessError):
                self._cached_version = None
            return self._cached_version

    def _fetch_models(self) -> tuple[list[ModelOption], str | None]:
        try:
            proc = self._runner([self._agy_bin, "models"], self._command_timeout_sec)
        except (OSError, subprocess.SubprocessError) as exc:
            return list(FALLBACK_MODELS), f"Failed to execute '{self._agy_bin} models': {exc}"

        if proc.returncode != 0:
            err_detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return (
                list(FALLBACK_MODELS),
                f"'{self._agy_bin} models' exited with {proc.returncode}: {err_detail}",
            )

        parsed = parse_agy_models_output(proc.stdout)
        if not parsed:
            return (
                list(FALLBACK_MODELS),
                f"'{self._agy_bin} models' returned no parseable model entries; using fallback.",
            )
        return parsed, None


def list_models(
    agy_bin: str = "agy",
    *,
    timeout_sec: float = 15.0,
    runner: CommandRunner = default_command_runner,
) -> tuple[list[ModelOption], str | None]:
    """One-shot convenience wrapper around ModelCatalog.get_models()."""
    return ModelCatalog(agy_bin, command_timeout_sec=timeout_sec, runner=runner).get_models(
        force_refresh=True
    )
