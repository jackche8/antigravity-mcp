"""Real-time quota usage parser & single-flight TTL client for `agy -p "/usage"`."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections.abc import Callable

from agy_sdk.catalog import ANSI_ESCAPE_RE, CommandRunner, default_command_runner
from agy_sdk.errors import AgySdkError
from agy_sdk.types import UsageBucket, UsageReport, UsageWindow, utc_now_iso

_USAGE_LINE_RE = re.compile(
    r"^(.+?)(?:\t+|\s{2,})(Five\s+Hour|Weekly)\s+Limit\s+Remaining\s+(\d{1,3})%\s*(.*)$",
    re.IGNORECASE,
)


def _derive_short_label(group: str) -> str:
    head = group.strip().split()[0] if group.strip() else group
    return f"{head} 5h" if head else "5h"


def parse_agy_usage_output(raw: str) -> tuple[list[UsageBucket], list[str]]:
    """Parse `agy -p "/usage" --output-format text` output into grouped UsageBucket records."""
    cleaned = ANSI_ESCAPE_RE.sub("", raw)
    raw_lines: list[str] = []
    grouped: dict[str, dict[str, UsageWindow]] = {}
    group_order: list[str] = []

    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        raw_lines.append(stripped)
        match = _USAGE_LINE_RE.match(stripped)
        if not match:
            continue

        group = match.group(1).strip()
        window_kind = " ".join(match.group(2).lower().split())
        pct = max(0, min(100, int(match.group(3))))
        resets_at = match.group(4).strip()

        if group not in grouped:
            grouped[group] = {}
            group_order.append(group)

        window = UsageWindow(remaining_pct=pct, resets_at=resets_at, depleted=(pct == 0))
        if window_kind.startswith("five"):
            grouped[group]["5h"] = window
        else:
            grouped[group]["weekly"] = window

    buckets = [
        UsageBucket(
            group=group,
            short_label=_derive_short_label(group),
            window_5h=grouped[group].get("5h"),
            window_weekly=grouped[group].get("weekly"),
        )
        for group in group_order
    ]
    return buckets, raw_lines


class UsageClient:
    """Thread-safe single-flight TTL client for `agy -p "/usage" --output-format text`.

    Never synthesizes fake fallback quota on failure: timeouts, non-zero exit codes, and
    unparseable outputs always raise structured AgySdkError codes.
    """

    def __init__(
        self,
        agy_bin: str = "agy",
        *,
        cache_ttl_sec: float = 60.0,
        command_timeout_sec: float = 45.0,
        clock: Callable[[], float] = time.monotonic,
        runner: CommandRunner = default_command_runner,
    ) -> None:
        self._agy_bin = agy_bin
        self._cache_ttl_sec = cache_ttl_sec
        self._command_timeout_sec = command_timeout_sec
        self._clock = clock
        self._runner = runner
        self._lock = threading.Lock()
        self._cached_report: UsageReport | None = None
        self._cached_at: float | None = None

    def get_usage(self, *, force_refresh: bool = False) -> UsageReport:
        """Query quota buckets with 60s TTL cache and single-flight lock."""
        with self._lock:
            now = self._clock()
            if (
                not force_refresh
                and self._cached_report is not None
                and self._cached_at is not None
                and (now - self._cached_at) < self._cache_ttl_sec
            ):
                return UsageReport(
                    fetched_at=self._cached_report.fetched_at,
                    cached=True,
                    buckets=self._cached_report.buckets,
                    raw_lines=self._cached_report.raw_lines,
                )

            report = self._fetch_usage()
            self._cached_report = report
            self._cached_at = self._clock()
            return report

    def _fetch_usage(self) -> UsageReport:
        cmd = [self._agy_bin, "-p", "/usage", "--output-format", "text"]
        try:
            proc = self._runner(cmd, self._command_timeout_sec)
        except subprocess.TimeoutExpired as exc:
            raise AgySdkError(
                "USAGE_QUERY_TIMEOUT",
                f"'{self._agy_bin} -p /usage' timed out after {self._command_timeout_sec}s.",
                details={"timeout_sec": self._command_timeout_sec},
            ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise AgySdkError(
                "USAGE_QUERY_FAILED",
                f"Failed to execute '{self._agy_bin} -p /usage': {exc}",
                details={"cause": str(exc)},
            ) from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise AgySdkError(
                "USAGE_QUERY_FAILED",
                f"'{self._agy_bin} -p /usage' exited with {proc.returncode}: {detail}",
                details={"returncode": proc.returncode, "stderr": detail},
            )

        buckets, raw_lines = parse_agy_usage_output(proc.stdout)
        if not buckets:
            raise AgySdkError(
                "USAGE_PARSE_FAILED",
                f"'{self._agy_bin} -p /usage' returned no parseable quota rows.",
                details={"raw_lines": raw_lines},
            )

        return UsageReport(
            fetched_at=utc_now_iso(),
            cached=False,
            buckets=tuple(buckets),
            raw_lines=tuple(raw_lines),
        )


def get_usage(
    agy_bin: str = "agy",
    *,
    timeout_sec: float = 45.0,
    runner: CommandRunner = default_command_runner,
) -> UsageReport:
    """One-shot convenience wrapper around UsageClient.get_usage()."""
    return UsageClient(agy_bin, command_timeout_sec=timeout_sec, runner=runner).get_usage(
        force_refresh=True
    )
