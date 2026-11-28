"""Idempotent SQLite schema DDL and lossless v1 -> ... -> v5 migrations (user_version = 5)."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from agy_hub.logic.models import TokenUsage, new_id, utc_now_iso

V2_SCHEMA_VERSION = 2
V3_SCHEMA_VERSION = 3
V4_SCHEMA_VERSION = 4
SCHEMA_VERSION = 5
DEFAULT_SESSION_TITLE = "新对话"

_CREATE_PROJECTS_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    cwd TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_CREATE_SESSIONS_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
    agy_session_id TEXT,
    title TEXT NOT NULL,
    token_usage_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_activity_at TEXT NOT NULL
)
"""

_CREATE_SESSION_COMPACTS_SQL = """
CREATE TABLE IF NOT EXISTS session_compacts (
    compact_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    after_turn_id TEXT NOT NULL,
    covered_turns INTEGER NOT NULL,
    focus TEXT NOT NULL DEFAULT '',
    tokens_before INTEGER NOT NULL DEFAULT 0,
    tokens_after INTEGER NOT NULL DEFAULT 0,
    summary_markdown TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""

_CREATE_SESSION_COMPACTS_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_session_compacts_session "
    "ON session_compacts(session_id, created_at)"
)

_CREATE_PROJECTS_GUARD_TRIGGER_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_projects_prevent_delete_non_empty
BEFORE DELETE ON projects
FOR EACH ROW
WHEN EXISTS (SELECT 1 FROM agents WHERE project_id = OLD.project_id)
BEGIN
    SELECT RAISE(ABORT, 'PROJECT_NOT_EMPTY');
END
"""

_V2_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_agents_project ON agents(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_agents_active_session ON agents(active_session_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_agent_activity "
    "ON sessions(agent_id, last_activity_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_turns_agent_created ON turns(agent_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_turns_session_created ON turns(session_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_events_agent_seq ON events(agent_id, seq)",
)

_FRESH_V2_TABLE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS meta_flags (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS presets (
        preset_id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL,
        model TEXT NOT NULL,
        exclude_default_components INTEGER NOT NULL,
        system_prompt TEXT NOT NULL,
        tools_json TEXT NOT NULL,
        inherit_mcp INTEGER NOT NULL,
        catalog_refs_json TEXT NOT NULL,
        mcp_servers_json TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    _CREATE_PROJECTS_SQL,
    """
    CREATE TABLE IF NOT EXISTS agents (
        agent_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
        active_session_id TEXT,
        name TEXT NOT NULL,
        cwd TEXT NOT NULL,
        status TEXT NOT NULL,
        model TEXT NOT NULL,
        preset_id TEXT REFERENCES presets(preset_id) ON DELETE SET NULL,
        preset_name TEXT NOT NULL,
        exclude_default_components INTEGER NOT NULL,
        system_prompt TEXT NOT NULL,
        tools_json TEXT NOT NULL,
        inherit_mcp INTEGER NOT NULL,
        catalog_refs_json TEXT NOT NULL,
        mcp_servers_json TEXT NOT NULL,
        active_turn_id TEXT,
        active_step TEXT NOT NULL,
        elapsed_ms INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        last_activity_at TEXT NOT NULL,
        created_by TEXT NOT NULL
    )
    """,
    _CREATE_SESSIONS_SQL,
    """
    CREATE TABLE IF NOT EXISTS turns (
        turn_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
        session_id TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        finished_at TEXT,
        duration_ms INTEGER NOT NULL,
        wait_command TEXT NOT NULL,
        user_prompt TEXT NOT NULL,
        thinking_json TEXT NOT NULL,
        tool_calls_json TEXT NOT NULL,
        assistant_markdown TEXT NOT NULL,
        error_detail_json TEXT,
        token_delta_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        type TEXT NOT NULL,
        agent_id TEXT REFERENCES agents(agent_id) ON DELETE CASCADE,
        turn_id TEXT,
        timestamp TEXT NOT NULL,
        payload_json TEXT NOT NULL
    )
    """,
)


def derive_session_title(prompt: str, *, max_len: int = 40) -> str:
    """Collapse whitespace in a prompt into a concise session title (up to 40 chars)."""
    collapsed = " ".join(prompt.split())
    if not collapsed:
        return DEFAULT_SESSION_TITLE
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[:max_len]


def normalize_cwd_for_migration(raw_cwd: str) -> str:
    """Normalize historical v1 cwd without touching the filesystem (deleted dirs migrate safely)."""
    cleaned = raw_cwd.strip()
    if not cleaned:
        return "/"
    return os.path.normpath(os.path.expanduser(cleaned))


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r[1]) for r in rows}


def _default_project_name(norm_cwd: str) -> str:
    return Path(norm_cwd).name or norm_cwd


def migrate_to_v2(conn: sqlite3.Connection) -> None:
    """Initialize fresh v2 schema or losslessly migrate an existing v1 database to v2.

    Must be invoked inside an active transaction (uses individual `conn.execute` statements,
    never `executescript`, so rollback remains atomic on error).
    """
    existing_tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])

    # Case 1: Brand-new empty database -> install clean v2 schema directly.
    if "agents" not in existing_tables:
        for stmt in _FRESH_V2_TABLE_STATEMENTS:
            conn.execute(stmt)
        for idx_stmt in _V2_INDEX_STATEMENTS:
            conn.execute(idx_stmt)
        conn.execute(_CREATE_PROJECTS_GUARD_TRIGGER_SQL)
        conn.execute(f"PRAGMA user_version = {V2_SCHEMA_VERSION}")
        return

    # Case 2: Existing database (v1, v2, or v3) -> ensure idempotent v2 tables/trigger/indexes.
    conn.execute(_CREATE_PROJECTS_SQL)
    conn.execute(_CREATE_SESSIONS_SQL)

    agent_cols = _table_columns(conn, "agents")
    if "project_id" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN project_id TEXT NOT NULL DEFAULT ''")
        agent_cols.add("project_id")
    if "active_session_id" not in agent_cols:
        conn.execute("ALTER TABLE agents ADD COLUMN active_session_id TEXT")
        agent_cols.add("active_session_id")

    turn_cols = _table_columns(conn, "turns")
    if "session_id" not in turn_cols:
        conn.execute("ALTER TABLE turns ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
        turn_cols.add("session_id")

    for idx_stmt in _V2_INDEX_STATEMENTS:
        conn.execute(idx_stmt)
    conn.execute(_CREATE_PROJECTS_GUARD_TRIGGER_SQL)

    if user_version >= V2_SCHEMA_VERSION:
        return

    has_legacy_conv = "conversation_id" in agent_cols
    has_legacy_usage = "token_usage_json" in agent_cols
    default_usage_json = TokenUsage().model_dump_json()

    select_cols = [
        "agent_id",
        "cwd",
        "project_id",
        "active_session_id",
        "created_at",
        "last_activity_at",
    ]
    if has_legacy_conv:
        select_cols.append("conversation_id")
    if has_legacy_usage:
        select_cols.append("token_usage_json")

    agent_rows = conn.execute(f"SELECT {', '.join(select_cols)} FROM agents").fetchall()

    for row in agent_rows:
        agent_id = str(row["agent_id"])
        created_at = str(row["created_at"] or utc_now_iso())
        last_activity_at = str(row["last_activity_at"] or created_at)

        # 1. Backfill projects row via os.path.normpath (NEVER requires directory to exist on disk)
        cur_project_id = str(row["project_id"] or "").strip()
        if not cur_project_id:
            norm_cwd = normalize_cwd_for_migration(str(row["cwd"] or ""))
            proj_row = conn.execute(
                "SELECT project_id FROM projects WHERE cwd = ?", (norm_cwd,)
            ).fetchone()
            if proj_row is not None:
                project_id = str(proj_row["project_id"])
            else:
                project_id = new_id("prj")
                conn.execute(
                    """
                    INSERT INTO projects (project_id, name, cwd, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        _default_project_name(norm_cwd),
                        norm_cwd,
                        created_at,
                        last_activity_at,
                    ),
                )
            conn.execute(
                "UPDATE agents SET project_id = ?, cwd = ? WHERE agent_id = ?",
                (project_id, norm_cwd, agent_id),
            )

        # 2. Transfer v1 conversation_id & token_usage_json into initial sessions row + link turns
        cur_session_id = str(row["active_session_id"] or "").strip()
        if not cur_session_id:
            existing_ses = conn.execute(
                "SELECT session_id FROM sessions WHERE agent_id = ? "
                "ORDER BY created_at ASC LIMIT 1",
                (agent_id,),
            ).fetchone()
            if existing_ses is not None:
                session_id = str(existing_ses["session_id"])
            else:
                session_id = new_id("ses")
                legacy_conv = row["conversation_id"] if has_legacy_conv else None
                raw_usage = row["token_usage_json"] if has_legacy_usage else None
                usage_json = (
                    str(raw_usage)
                    if isinstance(raw_usage, str) and raw_usage.strip()
                    else default_usage_json
                )
                first_turn = conn.execute(
                    "SELECT user_prompt FROM turns WHERE agent_id = ? ORDER BY rowid ASC LIMIT 1",
                    (agent_id,),
                ).fetchone()
                title = (
                    derive_session_title(str(first_turn["user_prompt"]))
                    if first_turn is not None
                    else DEFAULT_SESSION_TITLE
                )
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, agent_id, agy_session_id, title,
                        token_usage_json, created_at, last_activity_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        agent_id,
                        legacy_conv,
                        title,
                        usage_json,
                        created_at,
                        last_activity_at,
                    ),
                )
            conn.execute(
                "UPDATE agents SET active_session_id = ? WHERE agent_id = ?",
                (session_id, agent_id),
            )
            conn.execute(
                """
                UPDATE turns SET session_id = ?
                WHERE agent_id = ? AND (session_id IS NULL OR session_id = '')
                """,
                (session_id, agent_id),
            )

    # Physically drop legacy v1 columns so `sessions` is the sole authoritative store on both
    # fresh and migrated databases (and `agents` matches fresh v2 column layout exactly).
    if has_legacy_conv:
        conn.execute("ALTER TABLE agents DROP COLUMN conversation_id")
    if has_legacy_usage:
        conn.execute("ALTER TABLE agents DROP COLUMN token_usage_json")

    fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_violations:
        details = [tuple(v) for v in fk_violations]
        raise RuntimeError(f"SQLite v2 migration failed PRAGMA foreign_key_check: {details}")

    conn.execute(f"PRAGMA user_version = {V2_SCHEMA_VERSION}")


def migrate_to_v3(conn: sqlite3.Connection) -> None:
    """Losslessly initialize or migrate a database to schema v3 (`PRAGMA user_version = 3`).

    Chains `migrate_to_v2(conn)` first, then idempotently adds `sessions.pending_compact_summary`
    and `session_compacts` (with `idx_session_compacts_session` on `(session_id, created_at)`).
    Must be invoked inside an active transaction.
    """
    migrate_to_v2(conn)

    session_cols = _table_columns(conn, "sessions")
    if "pending_compact_summary" not in session_cols:
        conn.execute(
            "ALTER TABLE sessions ADD COLUMN pending_compact_summary TEXT NOT NULL DEFAULT ''"
        )

    conn.execute(_CREATE_SESSION_COMPACTS_SQL)
    conn.execute(_CREATE_SESSION_COMPACTS_INDEX_SQL)

    user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if user_version >= V3_SCHEMA_VERSION:
        return

    fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_violations:
        details = [tuple(v) for v in fk_violations]
        raise RuntimeError(f"SQLite v3 migration failed PRAGMA foreign_key_check: {details}")

    conn.execute(f"PRAGMA user_version = {V3_SCHEMA_VERSION}")


def migrate_to_v4(conn: sqlite3.Connection) -> None:
    """Losslessly initialize or migrate a database to schema v4 (`PRAGMA user_version >= 4`).

    Chains `migrate_to_v3(conn)` first, then idempotently adds
    `agents.disabled_inherited_mcps_json TEXT NOT NULL DEFAULT '[]'`.
    Must be invoked inside an active transaction.
    """
    migrate_to_v3(conn)

    agent_cols = _table_columns(conn, "agents")
    if "disabled_inherited_mcps_json" not in agent_cols:
        conn.execute(
            "ALTER TABLE agents ADD COLUMN disabled_inherited_mcps_json TEXT NOT NULL DEFAULT '[]'"
        )

    user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if user_version >= V4_SCHEMA_VERSION:
        return

    fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_violations:
        details = [tuple(v) for v in fk_violations]
        raise RuntimeError(f"SQLite v4 migration failed PRAGMA foreign_key_check: {details}")

    conn.execute(f"PRAGMA user_version = {V4_SCHEMA_VERSION}")


# Tool whitelists and `excludeDefaultComponents` only existed for custom `--agent` launches,
# which agy bills at a higher quota rate; every Agent now runs as the default agent.
_OBSOLETE_AGENT_CONFIG_COLUMNS: tuple[str, ...] = ("exclude_default_components", "tools_json")


def migrate_to_v5(conn: sqlite3.Connection) -> None:
    """Losslessly initialize or migrate a database to schema v5 (`PRAGMA user_version = 5`).

    Chains `migrate_to_v4(conn)` first, then idempotently drops the obsolete
    `exclude_default_components` and `tools_json` columns from `agents` and `presets`
    (every other column, including `system_prompt`, is preserved).
    Must be invoked inside an active transaction.
    """
    migrate_to_v4(conn)

    for table_name in ("agents", "presets"):
        existing_cols = _table_columns(conn, table_name)
        for column in _OBSOLETE_AGENT_CONFIG_COLUMNS:
            if column in existing_cols:
                conn.execute(f"ALTER TABLE {table_name} DROP COLUMN {column}")

    user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if user_version >= SCHEMA_VERSION:
        return

    fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_violations:
        details = [tuple(v) for v in fk_violations]
        raise RuntimeError(f"SQLite v5 migration failed PRAGMA foreign_key_check: {details}")

    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
