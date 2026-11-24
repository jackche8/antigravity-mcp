"""Focused SQLite primitives for cursor turn pagination and in-place session compaction."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from agy_hub.logic.models import (
    AgentStatus,
    CompactCheckpoint,
    HubError,
    TokenUsage,
    Turn,
)


@dataclass(frozen=True)
class TurnPage:
    turns: list[Turn]
    compacts: list[CompactCheckpoint]
    total_turns: int
    has_more: bool
    remaining_turns: int
    oldest_turn_id: str | None


@dataclass(frozen=True)
class SessionCompactState:
    session_id: str
    total_turns: int
    uncovered_turns: int
    latest_turn_id: str | None
    last_compact: CompactCheckpoint | None
    pending_compact_summary: str


def row_to_compact(row: sqlite3.Row) -> CompactCheckpoint:
    return CompactCheckpoint(
        compact_id=str(row["compact_id"]),
        agent_id=str(row["agent_id"]),
        session_id=str(row["session_id"]),
        after_turn_id=str(row["after_turn_id"]),
        covered_turns=int(row["covered_turns"]),
        focus=str(row["focus"]),
        tokens_before=int(row["tokens_before"]),
        tokens_after=int(row["tokens_after"]),
        summary_markdown=str(row["summary_markdown"]),
        created_at=str(row["created_at"]),
    )


def query_turns_page(
    conn: sqlite3.Connection,
    *,
    agent_id: str,
    session_id: str,
    limit: int,
    before_turn_id: str | None,
    row_to_turn: Callable[[sqlite3.Row], Turn],
) -> TurnPage:
    """Fetch a chronological page of turns + window compacts via monotonic rowid cursor."""
    total_row = conn.execute(
        "SELECT COUNT(*) FROM turns WHERE agent_id = ? AND session_id = ?",
        (agent_id, session_id),
    ).fetchone()
    total_turns = int(total_row[0]) if total_row is not None else 0

    anchor_rowid: int | None = None
    if before_turn_id is not None:
        anchor_row = conn.execute(
            "SELECT rowid FROM turns WHERE agent_id = ? AND session_id = ? AND turn_id = ?",
            (agent_id, session_id, before_turn_id),
        ).fetchone()
        if anchor_row is None:
            raise HubError(
                "TURN_NOT_FOUND",
                f"Turn '{before_turn_id}' was not found in session '{session_id}' "
                f"for agent '{agent_id}'.",
                status_code=404,
                details={
                    "agent_id": agent_id,
                    "session_id": session_id,
                    "before_turn_id": before_turn_id,
                },
            )
        anchor_rowid = int(anchor_row[0])
        rows = conn.execute(
            """
            SELECT * FROM (
                SELECT *, rowid AS _rid FROM turns
                WHERE agent_id = ? AND session_id = ? AND rowid < ?
                ORDER BY rowid DESC
                LIMIT ?
            ) ORDER BY _rid ASC
            """,
            (agent_id, session_id, anchor_rowid, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM (
                SELECT *, rowid AS _rid FROM turns
                WHERE agent_id = ? AND session_id = ?
                ORDER BY rowid DESC
                LIMIT ?
            ) ORDER BY _rid ASC
            """,
            (agent_id, session_id, limit),
        ).fetchall()

    if not rows:
        return TurnPage(
            turns=[],
            compacts=[],
            total_turns=total_turns,
            has_more=False,
            remaining_turns=0,
            oldest_turn_id=None,
        )

    oldest_rowid = int(rows[0]["_rid"])
    oldest_turn_id = str(rows[0]["turn_id"])
    rem_row = conn.execute(
        "SELECT COUNT(*) FROM turns WHERE agent_id = ? AND session_id = ? AND rowid < ?",
        (agent_id, session_id, oldest_rowid),
    ).fetchone()
    remaining_turns = int(rem_row[0]) if rem_row is not None else 0

    prev_row = conn.execute(
        "SELECT MAX(rowid) AS prev_rid FROM turns "
        "WHERE agent_id = ? AND session_id = ? AND rowid < ?",
        (agent_id, session_id, oldest_rowid),
    ).fetchone()
    prev_turn_rowid = (
        int(prev_row["prev_rid"])
        if prev_row is not None and prev_row["prev_rid"] is not None
        else 0
    )

    if anchor_rowid is None:
        compact_rows = conn.execute(
            """
            SELECT c.* FROM session_compacts c
            LEFT JOIN turns t
                ON t.agent_id = c.agent_id
               AND t.session_id = c.session_id
               AND t.turn_id = c.after_turn_id
            WHERE c.agent_id = ? AND c.session_id = ?
              AND COALESCE(t.rowid, 0) >= ?
            ORDER BY c.rowid ASC
            """,
            (agent_id, session_id, prev_turn_rowid),
        ).fetchall()
    else:
        compact_rows = conn.execute(
            """
            SELECT c.* FROM session_compacts c
            LEFT JOIN turns t
                ON t.agent_id = c.agent_id
               AND t.session_id = c.session_id
               AND t.turn_id = c.after_turn_id
            WHERE c.agent_id = ? AND c.session_id = ?
              AND COALESCE(t.rowid, 0) >= ?
              AND COALESCE(t.rowid, 0) < ?
            ORDER BY c.rowid ASC
            """,
            (agent_id, session_id, prev_turn_rowid, anchor_rowid),
        ).fetchall()

    return TurnPage(
        turns=[row_to_turn(r) for r in rows],
        compacts=[row_to_compact(c) for c in compact_rows],
        total_turns=total_turns,
        has_more=remaining_turns > 0,
        remaining_turns=remaining_turns,
        oldest_turn_id=oldest_turn_id,
    )


def query_session_compact_state(
    conn: sqlite3.Connection,
    *,
    agent_id: str,
    session_id: str,
) -> SessionCompactState:
    """Inspect a session's compaction eligibility, latest checkpoint, and pending seed."""
    ses_row = conn.execute(
        "SELECT pending_compact_summary FROM sessions WHERE agent_id = ? AND session_id = ?",
        (agent_id, session_id),
    ).fetchone()
    if ses_row is None:
        raise HubError(
            "SESSION_NOT_FOUND",
            f"Session '{session_id}' was not found for agent '{agent_id}'.",
            status_code=404,
            details={"agent_id": agent_id, "session_id": session_id},
        )
    pending_seed = str(ses_row["pending_compact_summary"] or "")

    total_row = conn.execute(
        "SELECT COUNT(*) FROM turns WHERE agent_id = ? AND session_id = ?",
        (agent_id, session_id),
    ).fetchone()
    total_turns = int(total_row[0]) if total_row is not None else 0

    latest_turn_row = conn.execute(
        "SELECT turn_id FROM turns WHERE agent_id = ? AND session_id = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (agent_id, session_id),
    ).fetchone()
    latest_turn_id = str(latest_turn_row["turn_id"]) if latest_turn_row is not None else None

    last_cmp_row = conn.execute(
        "SELECT * FROM session_compacts WHERE agent_id = ? AND session_id = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (agent_id, session_id),
    ).fetchone()
    last_compact = row_to_compact(last_cmp_row) if last_cmp_row is not None else None

    last_after_rowid = 0
    if last_compact is not None:
        rid_row = conn.execute(
            "SELECT rowid FROM turns WHERE agent_id = ? AND session_id = ? AND turn_id = ?",
            (agent_id, session_id, last_compact.after_turn_id),
        ).fetchone()
        if rid_row is not None:
            last_after_rowid = int(rid_row[0])

    uncovered_row = conn.execute(
        "SELECT COUNT(*) FROM turns WHERE agent_id = ? AND session_id = ? AND rowid > ?",
        (agent_id, session_id, last_after_rowid),
    ).fetchone()
    uncovered_turns = int(uncovered_row[0]) if uncovered_row is not None else 0

    return SessionCompactState(
        session_id=session_id,
        total_turns=total_turns,
        uncovered_turns=uncovered_turns,
        latest_turn_id=latest_turn_id,
        last_compact=last_compact,
        pending_compact_summary=pending_seed,
    )


def query_uncovered_turns(
    conn: sqlite3.Connection,
    *,
    agent_id: str,
    session_id: str,
    row_to_turn: Callable[[sqlite3.Row], Turn],
) -> tuple[CompactCheckpoint | None, list[Turn]]:
    """Return `(last_compact, uncovered_turns_asc)` for SQLite-backed fallback summarization."""
    last_cmp_row = conn.execute(
        "SELECT * FROM session_compacts WHERE agent_id = ? AND session_id = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (agent_id, session_id),
    ).fetchone()
    last_compact = row_to_compact(last_cmp_row) if last_cmp_row is not None else None

    last_after_rowid = 0
    if last_compact is not None:
        rid_row = conn.execute(
            "SELECT rowid FROM turns WHERE agent_id = ? AND session_id = ? AND turn_id = ?",
            (agent_id, session_id, last_compact.after_turn_id),
        ).fetchone()
        if rid_row is not None:
            last_after_rowid = int(rid_row[0])

    rows = conn.execute(
        "SELECT * FROM turns WHERE agent_id = ? AND session_id = ? AND rowid > ? "
        "ORDER BY rowid ASC",
        (agent_id, session_id, last_after_rowid),
    ).fetchall()
    return last_compact, [row_to_turn(r) for r in rows]


def commit_session_compact_tx(
    conn: sqlite3.Connection,
    *,
    checkpoint: CompactCheckpoint,
    pending_compact_summary: str,
    new_token_usage: TokenUsage,
    active_step: str,
) -> tuple[CompactCheckpoint, int]:
    """Atomically insert checkpoint, reset session ACP/usage, store pending seed & idle agent."""
    conn.execute(
        """
        INSERT INTO session_compacts (
            compact_id, agent_id, session_id, after_turn_id, covered_turns,
            focus, tokens_before, tokens_after, summary_markdown, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            checkpoint.compact_id,
            checkpoint.agent_id,
            checkpoint.session_id,
            checkpoint.after_turn_id,
            checkpoint.covered_turns,
            checkpoint.focus,
            checkpoint.tokens_before,
            checkpoint.tokens_after,
            checkpoint.summary_markdown,
            checkpoint.created_at,
        ),
    )
    ses_cur = conn.execute(
        """
        UPDATE sessions SET
            agy_session_id = NULL,
            pending_compact_summary = ?,
            token_usage_json = ?,
            last_activity_at = ?
        WHERE agent_id = ? AND session_id = ?
        """,
        (
            pending_compact_summary,
            new_token_usage.model_dump_json(),
            checkpoint.created_at,
            checkpoint.agent_id,
            checkpoint.session_id,
        ),
    )
    if ses_cur.rowcount != 1:
        raise HubError(
            "SESSION_NOT_FOUND",
            f"Session '{checkpoint.session_id}' was not found for agent '{checkpoint.agent_id}'.",
            status_code=404,
            details={"agent_id": checkpoint.agent_id, "session_id": checkpoint.session_id},
        )
    conn.execute(
        """
        UPDATE agents SET
            status = ?,
            active_turn_id = NULL,
            active_step = ?,
            elapsed_ms = 0,
            last_activity_at = ?
        WHERE agent_id = ?
        """,
        (
            AgentStatus.IDLE.value,
            active_step,
            checkpoint.created_at,
            checkpoint.agent_id,
        ),
    )
    cnt_row = conn.execute(
        "SELECT COUNT(*) FROM session_compacts WHERE agent_id = ? AND session_id = ?",
        (checkpoint.agent_id, checkpoint.session_id),
    ).fetchone()
    compact_count = int(cnt_row[0]) if cnt_row is not None else 1
    return checkpoint, compact_count


def get_pending_compact_summary_tx(conn: sqlite3.Connection, session_id: str) -> str:
    row = conn.execute(
        "SELECT pending_compact_summary FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return ""
    return str(row["pending_compact_summary"] or "")


def clear_pending_compact_summary_tx(conn: sqlite3.Connection, session_id: str) -> bool:
    cur = conn.execute(
        "UPDATE sessions SET pending_compact_summary = '' "
        "WHERE session_id = ? AND pending_compact_summary != ''",
        (session_id,),
    )
    return cur.rowcount > 0


def list_session_compacts_tx(
    conn: sqlite3.Connection, *, agent_id: str, session_id: str
) -> list[CompactCheckpoint]:
    rows = conn.execute(
        "SELECT * FROM session_compacts WHERE agent_id = ? AND session_id = ? ORDER BY rowid ASC",
        (agent_id, session_id),
    ).fetchall()
    return [row_to_compact(r) for r in rows]
