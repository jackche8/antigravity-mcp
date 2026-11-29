"""Focused SQLite primitives for global Hub settings persisted in `meta_flags`."""

from __future__ import annotations

import sqlite3

from agy_hub.logic.models import HubError
from agy_sdk.types import SystemPromptMode

SYSTEM_PROMPT_MODE_KEY = "system_prompt_mode"


def read_system_prompt_mode(conn: sqlite3.Connection) -> SystemPromptMode:
    """Return persisted global system prompt mode, defaulting to `append` when unset."""
    row = conn.execute(
        "SELECT value FROM meta_flags WHERE key = ?",
        (SYSTEM_PROMPT_MODE_KEY,),
    ).fetchone()
    if row is None:
        return SystemPromptMode.APPEND
    raw = row["value"]
    try:
        return SystemPromptMode(raw)
    except ValueError as exc:
        expected = [m.value for m in SystemPromptMode]
        raise HubError(
            "INVALID_STORED_SETTING",
            f"meta_flags.{SYSTEM_PROMPT_MODE_KEY}={raw!r}; expected one of {expected}. "
            "Fix it with PUT /api/settings.",
            status_code=500,
            details={"received": raw, "expected": expected},
        ) from exc


def write_system_prompt_mode(conn: sqlite3.Connection, mode: SystemPromptMode) -> None:
    """Persist global system prompt mode into `meta_flags`."""
    conn.execute(
        "INSERT OR REPLACE INTO meta_flags(key, value) VALUES (?, ?)",
        (SYSTEM_PROMPT_MODE_KEY, mode.value),
    )
