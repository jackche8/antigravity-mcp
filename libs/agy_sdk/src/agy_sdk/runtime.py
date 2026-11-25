"""Zero-dependency `agy` CLI version probe, executable lookup, updater reader & update runner."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from agy_sdk.catalog import ANSI_ESCAPE_RE, CommandRunner, default_command_runner
from agy_sdk.errors import AgySdkError
from agy_sdk.types import AgyUpdateResult, AgyUpdaterState, utc_now_iso

_LEADING_V_RE = re.compile(r"^[vV](?=\d)")


def normalize_version_string(raw: str | None) -> str | None:
    """Strip ANSI codes, whitespace, and leading `v` prefix from a version string."""
    if raw is None:
        return None
    cleaned = ANSI_ESCAPE_RE.sub("", raw)
    for line in cleaned.splitlines():
        candidate = line.strip()
        if candidate:
            return _LEADING_V_RE.sub("", candidate)
    return None


def parse_agy_version_output(raw: str) -> str | None:
    """Parse stdout of `agy --version` into a clean version string."""
    return normalize_version_string(raw)


def resolve_agy_executable(agy_bin: str = "agy") -> str | None:
    """Resolve `agy_bin` to a disk executable path without reading `os.environ` directly."""
    cleaned = agy_bin.strip()
    if not cleaned:
        return None
    found = shutil.which(cleaned)
    if found:
        return str(Path(found).expanduser())
    candidate = Path(cleaned).expanduser()
    if candidate.is_file():
        return str(candidate.resolve())
    return None


def read_updater_state(global_gemini_dir: Path | str | None) -> AgyUpdaterState | None:
    """Best-effort read of `<global_gemini_dir>/antigravity-cli/updater/update_status.json`."""
    if global_gemini_dir is None:
        return None
    status_path = (
        Path(global_gemini_dir).expanduser() / "antigravity-cli" / "updater" / "update_status.json"
    )
    if not status_path.is_file():
        return None
    try:
        raw_text = status_path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    raw_success = data.get("success")
    success = raw_success if isinstance(raw_success, bool) else None
    raw_message = data.get("message")
    message = raw_message.strip() if isinstance(raw_message, str) else ""

    raw_updated_at = data.get("updated_at")
    updated_at: str | None
    if isinstance(raw_updated_at, str) and raw_updated_at.strip():
        updated_at = raw_updated_at.strip()
    else:
        try:
            mtime = status_path.stat().st_mtime
            updated_at = datetime.fromtimestamp(mtime, tz=UTC).isoformat().replace("+00:00", "Z")
        except OSError:
            updated_at = None

    return AgyUpdaterState(success=success, message=message, updated_at=updated_at)


async def _terminate_process_group(
    proc: asyncio.subprocess.Process,
    pgid: int | None,
    grace_sec: float,
) -> None:
    """Cleanly terminate an isolated subprocess group (SIGTERM -> grace -> SIGKILL)."""
    if proc.returncode is not None:
        return
    _signal_group(proc, pgid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_sec)
        return
    except TimeoutError:
        pass
    _signal_group(proc, pgid, signal.SIGKILL)
    with suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


def _signal_group(proc: asyncio.subprocess.Process, pgid: int | None, sig: signal.Signals) -> None:
    if proc.returncode is not None:
        return
    if pgid is not None:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, sig)
            return
    with suppress(ProcessLookupError, OSError):
        proc.send_signal(sig)


class AgyRuntimeClient:
    """Live disk version reader and cancellable `agy update` runner (zero permanent cache)."""

    def __init__(
        self,
        agy_bin: str = "agy",
        *,
        global_gemini_dir: Path | str | None = None,
        version_timeout_sec: float = 10.0,
        update_timeout_sec: float = 120.0,
        terminate_grace_sec: float = 2.0,
        runner: CommandRunner = default_command_runner,
        which: Callable[[str], str | None] = resolve_agy_executable,
    ) -> None:
        self._agy_bin = agy_bin
        self._global_gemini_dir = (
            Path(global_gemini_dir) if global_gemini_dir is not None else None
        )
        self._version_timeout_sec = version_timeout_sec
        self._update_timeout_sec = update_timeout_sec
        self._terminate_grace_sec = terminate_grace_sec
        self._runner = runner
        self._which = which

    @property
    def agy_bin(self) -> str:
        return self._agy_bin

    def get_executable_path(self) -> str | None:
        return self._which(self._agy_bin)

    def get_disk_version(self) -> str | None:
        """Probe `[agy_bin, "--version"]` live from disk without permanent lock-in caching."""
        try:
            proc = self._runner([self._agy_bin, "--version"], self._version_timeout_sec)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        return parse_agy_version_output(proc.stdout)

    def get_updater_state(self) -> AgyUpdaterState | None:
        return read_updater_state(self._global_gemini_dir)

    def run_update(self, *, timeout_sec: float | None = None) -> AgyUpdateResult:
        """Execute `agy update` synchronously with DEVNULL stdin and fail-loud errors."""
        effective_timeout = self._update_timeout_sec if timeout_sec is None else timeout_sec
        previous_version = self.get_disk_version()
        try:
            proc = self._runner([self._agy_bin, "update"], effective_timeout)
        except subprocess.TimeoutExpired as exc:
            raise AgySdkError(
                "AGY_UPDATE_TIMEOUT",
                f"'{self._agy_bin} update' timed out after {effective_timeout}s.",
                details={"timeout_sec": effective_timeout},
            ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise AgySdkError(
                "AGY_UPDATE_FAILED",
                f"Failed to execute '{self._agy_bin} update': {exc}",
                details={"cause": str(exc)},
            ) from exc

        stdout_clean = ANSI_ESCAPE_RE.sub("", proc.stdout or "").strip()
        stderr_clean = ANSI_ESCAPE_RE.sub("", proc.stderr or "").strip()
        if proc.returncode != 0:
            detail = stderr_clean or stdout_clean or f"exit {proc.returncode}"
            raise AgySdkError(
                "AGY_UPDATE_FAILED",
                f"'{self._agy_bin} update' exited with {proc.returncode}: {detail}",
                details={
                    "returncode": proc.returncode,
                    "stdout": stdout_clean,
                    "stderr": stderr_clean,
                },
            )

        current_version = self.get_disk_version()
        executable_path = self.get_executable_path()
        changed = bool(
            previous_version and current_version and previous_version != current_version
        )
        return AgyUpdateResult(
            previous_version=previous_version,
            current_version=current_version,
            changed=changed,
            executable_path=executable_path,
            stdout=stdout_clean,
            stderr=stderr_clean,
            checked_at=utc_now_iso(),
        )

    async def run_update_async(self, *, timeout_sec: float | None = None) -> AgyUpdateResult:
        """Execute `agy update` in an isolated cancellable process group (SIGTERM -> SIGKILL)."""
        if self._runner is not default_command_runner:
            return await asyncio.to_thread(self.run_update, timeout_sec=timeout_sec)

        effective_timeout = self._update_timeout_sec if timeout_sec is None else timeout_sec
        previous_version = await asyncio.to_thread(self.get_disk_version)
        try:
            proc = await asyncio.create_subprocess_exec(
                self._agy_bin,
                "update",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise AgySdkError(
                "AGY_UPDATE_FAILED",
                f"Failed to execute '{self._agy_bin} update': {exc}",
                details={"cause": str(exc)},
            ) from exc

        pgid: int | None = None
        with suppress(ProcessLookupError, OSError):
            pgid = os.getpgid(proc.pid)

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=effective_timeout
            )
        except TimeoutError as exc:
            cleanup = asyncio.create_task(
                _terminate_process_group(proc, pgid, self._terminate_grace_sec)
            )
            with suppress(BaseException):
                await asyncio.shield(cleanup)
            raise AgySdkError(
                "AGY_UPDATE_TIMEOUT",
                f"'{self._agy_bin} update' timed out after {effective_timeout}s.",
                details={"timeout_sec": effective_timeout},
            ) from exc
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(
                _terminate_process_group(proc, pgid, self._terminate_grace_sec)
            )
            with suppress(BaseException):
                await asyncio.shield(cleanup)
            raise

        stdout_clean = ANSI_ESCAPE_RE.sub("", stdout_b.decode("utf-8", errors="replace")).strip()
        stderr_clean = ANSI_ESCAPE_RE.sub("", stderr_b.decode("utf-8", errors="replace")).strip()
        if proc.returncode != 0:
            detail = stderr_clean or stdout_clean or f"exit {proc.returncode}"
            raise AgySdkError(
                "AGY_UPDATE_FAILED",
                f"'{self._agy_bin} update' exited with {proc.returncode}: {detail}",
                details={
                    "returncode": proc.returncode,
                    "stdout": stdout_clean,
                    "stderr": stderr_clean,
                },
            )

        current_version = await asyncio.to_thread(self.get_disk_version)
        executable_path = self.get_executable_path()
        changed = bool(
            previous_version and current_version and previous_version != current_version
        )
        return AgyUpdateResult(
            previous_version=previous_version,
            current_version=current_version,
            changed=changed,
            executable_path=executable_path,
            stdout=stdout_clean,
            stderr=stderr_clean,
            checked_at=utc_now_iso(),
        )
