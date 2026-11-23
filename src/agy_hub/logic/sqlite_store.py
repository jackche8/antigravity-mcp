"""SQLite WAL persistent store for agents, turns, durable events, and presets."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agy_hub.logic.models import (
    AgentStatus,
    AgentSummary,
    ErrorDetail,
    HubError,
    HubEvent,
    McpCatalogRef,
    McpServerStored,
    Origin,
    Preset,
    ThinkingBlock,
    TokenDelta,
    TokenUsage,
    ToolCallRecord,
    ToolCallStatus,
    Turn,
    TurnStatus,
    utc_now_iso,
)
from agy_sdk.catalog import DEFAULT_MODEL, TOOL_PROFILES

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta_flags (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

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
);

CREATE TABLE IF NOT EXISTS agents (
    agent_id TEXT PRIMARY KEY,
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
    conversation_id TEXT,
    active_turn_id TEXT,
    active_step TEXT NOT NULL,
    elapsed_ms INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    last_activity_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    token_usage_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS turns (
    turn_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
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
);

CREATE INDEX IF NOT EXISTS idx_turns_agent_created ON turns(agent_id, created_at);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    agent_id TEXT REFERENCES agents(agent_id) ON DELETE CASCADE,
    turn_id TEXT,
    timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_agent_seq ON events(agent_id, seq);
"""


@dataclass(frozen=True)
class AgentRecordWithSecrets:
    summary: AgentSummary
    stored_mcp_servers: list[McpServerStored]


@dataclass(frozen=True)
class PresetRecordWithSecrets:
    preset: Preset
    stored_mcp_servers: list[McpServerStored]


def _dump_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _parse_catalog_refs(raw: str) -> list[McpCatalogRef]:
    return [McpCatalogRef.model_validate(item) for item in json.loads(raw)]


def _parse_stored_mcps(raw: str) -> list[McpServerStored]:
    return [McpServerStored.model_validate(item) for item in json.loads(raw)]


def _row_to_preset_with_secrets(row: sqlite3.Row) -> PresetRecordWithSecrets:
    stored = _parse_stored_mcps(row["mcp_servers_json"])
    preset = Preset(
        preset_id=row["preset_id"],
        name=row["name"],
        description=row["description"],
        model=row["model"],
        exclude_default_components=bool(row["exclude_default_components"]),
        system_prompt=row["system_prompt"],
        tools=json.loads(row["tools_json"]),
        inherit_mcp=bool(row["inherit_mcp"]),
        catalog_refs=_parse_catalog_refs(row["catalog_refs_json"]),
        mcp_servers=[s.to_public() for s in stored],
        created_by=Origin(row["created_by"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
    return PresetRecordWithSecrets(preset=preset, stored_mcp_servers=stored)


def _row_to_agent_with_secrets(row: sqlite3.Row) -> AgentRecordWithSecrets:
    stored = _parse_stored_mcps(row["mcp_servers_json"])
    summary = AgentSummary(
        agent_id=row["agent_id"],
        name=row["name"],
        cwd=row["cwd"],
        status=AgentStatus(row["status"]),
        model=row["model"],
        preset_id=row["preset_id"],
        preset_name=row["preset_name"],
        exclude_default_components=bool(row["exclude_default_components"]),
        system_prompt=row["system_prompt"],
        tools=json.loads(row["tools_json"]),
        inherit_mcp=bool(row["inherit_mcp"]),
        catalog_refs=_parse_catalog_refs(row["catalog_refs_json"]),
        mcp_servers=[s.to_public() for s in stored],
        conversation_id=row["conversation_id"],
        active_turn_id=row["active_turn_id"],
        active_step=row["active_step"],
        elapsed_ms=int(row["elapsed_ms"]),
        created_at=row["created_at"],
        last_activity_at=row["last_activity_at"],
        created_by=Origin(row["created_by"]),
        token_usage=TokenUsage.model_validate_json(row["token_usage_json"]),
    )
    return AgentRecordWithSecrets(summary=summary, stored_mcp_servers=stored)


def _row_to_turn(row: sqlite3.Row) -> Turn:
    err_raw = row["error_detail_json"]
    return Turn(
        turn_id=row["turn_id"],
        agent_id=row["agent_id"],
        source=Origin(row["source"]),
        status=TurnStatus(row["status"]),
        created_at=row["created_at"],
        finished_at=row["finished_at"],
        duration_ms=int(row["duration_ms"]),
        wait_command=row["wait_command"],
        user_prompt=row["user_prompt"],
        thinking=[ThinkingBlock.model_validate(x) for x in json.loads(row["thinking_json"])],
        tool_calls=[ToolCallRecord.model_validate(x) for x in json.loads(row["tool_calls_json"])],
        assistant_markdown=row["assistant_markdown"],
        error_detail=ErrorDetail.model_validate_json(err_raw) if err_raw else None,
        token_delta=TokenDelta.model_validate_json(row["token_delta_json"]),
    )


def _row_to_event(row: sqlite3.Row) -> HubEvent:
    return HubEvent(
        seq=int(row["seq"]),
        type=row["type"],
        agent_id=row["agent_id"],
        turn_id=row["turn_id"],
        timestamp=row["timestamp"],
        payload=json.loads(row["payload_json"]),
    )


class SQLiteStore:
    """Single authoritative SQLite WAL persistence layer (explicit db_path, FK ON)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.RLock()
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        existed = self._db_path.exists()
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        if not existed and self._db_path.exists():
            os.chmod(self._db_path, 0o600)
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._tx() as conn:
            conn.executescript(_SCHEMA_SQL)

    def seed_default_presets_if_empty(self) -> list[Preset]:
        """Seed 3 starter presets once on a brand-new database (never re-seeds if user deletes)."""
        now = utc_now_iso()
        starters = [
            (
                "preset-reviewer",
                "只读代码审查员",
                "仅读取和检索信息，严禁改写文件或执行命令，专注架构与边界风险核查。",
                DEFAULT_MODEL,
                1,
                "你是资深软件架构审查员。只读取代码并给出基于 file:line 的具体缺陷与改进建议。",
                list(TOOL_PROFILES["read_only"].tools),
            ),
            (
                "preset-coder",
                "全权代码工程师",
                "具备完整读写与命令验证权限，适合独立负责子模块开发与测试修复。",
                DEFAULT_MODEL,
                1,
                "你是严谨的工程开发者。先读调用链与测试，再做最小化根因修复，每次改动后执行验证。",
                list(TOOL_PROFILES["full_coder"].tools),
            ),
            (
                "preset-pure-chat",
                "零工具纯对话顾问",
                "关闭所有内置工具与默认脚手架，低 Token 占用，适合高频方案推演。",
                DEFAULT_MODEL,
                1,
                "你是直接、犀利的技术决策顾问。直奔问题本质与权衡，不寒暄，不编造事实。",
                list(TOOL_PROFILES["pure_chat"].tools),
            ),
        ]
        created: list[Preset] = []
        with self._tx() as conn:
            flag = conn.execute(
                "SELECT value FROM meta_flags WHERE key = 'starter_presets_seeded'"
            ).fetchone()
            if flag is not None:
                return []
            existing_count = int(conn.execute("SELECT COUNT(*) FROM presets").fetchone()[0])
            if existing_count == 0:
                for pid, name, desc, model, excl, prompt, tools in starters:
                    conn.execute(
                        """
                        INSERT INTO presets (
                            preset_id, name, description, model, exclude_default_components,
                            system_prompt, tools_json, inherit_mcp, catalog_refs_json,
                            mcp_servers_json, created_by, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            pid,
                            name,
                            desc,
                            model,
                            excl,
                            prompt,
                            _dump_json(tools),
                            0,
                            "[]",
                            "[]",
                            Origin.HUMAN.value,
                            now,
                            now,
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM presets WHERE preset_id = ?", (pid,)
                    ).fetchone()
                    if row is not None:
                        created.append(_row_to_preset_with_secrets(row).preset)
            conn.execute(
                "INSERT OR REPLACE INTO meta_flags(key, value) "
                "VALUES ('starter_presets_seeded', '1')"
            )
        return created

    # ------------------------------------------------------------------
    # Presets CRUD
    # ------------------------------------------------------------------

    def create_preset(
        self,
        *,
        preset_id: str,
        name: str,
        description: str,
        model: str,
        exclude_default_components: bool,
        system_prompt: str,
        tools: list[str],
        inherit_mcp: bool,
        catalog_refs: list[McpCatalogRef],
        mcp_servers: list[McpServerStored],
        created_by: Origin,
    ) -> Preset:
        now = utc_now_iso()
        try:
            with self._tx() as conn:
                conn.execute(
                    """
                    INSERT INTO presets (
                        preset_id, name, description, model, exclude_default_components,
                        system_prompt, tools_json, inherit_mcp, catalog_refs_json,
                        mcp_servers_json, created_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        preset_id,
                        name,
                        description,
                        model,
                        int(exclude_default_components),
                        system_prompt,
                        _dump_json(tools),
                        int(inherit_mcp),
                        _dump_json([r.model_dump(mode="json") for r in catalog_refs]),
                        _dump_json([s.model_dump(mode="json") for s in mcp_servers]),
                        created_by.value,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM presets WHERE preset_id = ?", (preset_id,)
                ).fetchone()
                assert row is not None
                return _row_to_preset_with_secrets(row).preset
        except sqlite3.IntegrityError as exc:
            raise HubError(
                "PRESET_NAME_CONFLICT",
                f"A preset named '{name}' already exists.",
                status_code=409,
                details={"name": name},
            ) from exc

    def get_preset_with_secrets(self, preset_id: str) -> PresetRecordWithSecrets | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM presets WHERE preset_id = ?", (preset_id,)
            ).fetchone()
            return _row_to_preset_with_secrets(row) if row is not None else None

    def get_preset(self, preset_id: str) -> Preset | None:
        rec = self.get_preset_with_secrets(preset_id)
        return rec.preset if rec is not None else None

    def list_presets(self, *, created_by: Origin | None = None) -> list[Preset]:
        with self._tx() as conn:
            if created_by is not None:
                rows = conn.execute(
                    "SELECT * FROM presets WHERE created_by = ? ORDER BY created_at ASC",
                    (created_by.value,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM presets ORDER BY created_at ASC"
                ).fetchall()
            return [_row_to_preset_with_secrets(r).preset for r in rows]

    def update_preset(
        self,
        preset_id: str,
        *,
        name: str,
        description: str,
        model: str,
        exclude_default_components: bool,
        system_prompt: str,
        tools: list[str],
        inherit_mcp: bool,
        catalog_refs: list[McpCatalogRef],
        mcp_servers: list[McpServerStored],
    ) -> Preset | None:
        now = utc_now_iso()
        try:
            with self._tx() as conn:
                cur = conn.execute(
                    """
                    UPDATE presets SET
                        name = ?, description = ?, model = ?, exclude_default_components = ?,
                        system_prompt = ?, tools_json = ?, inherit_mcp = ?,
                        catalog_refs_json = ?, mcp_servers_json = ?, updated_at = ?
                    WHERE preset_id = ?
                    """,
                    (
                        name,
                        description,
                        model,
                        int(exclude_default_components),
                        system_prompt,
                        _dump_json(tools),
                        int(inherit_mcp),
                        _dump_json([r.model_dump(mode="json") for r in catalog_refs]),
                        _dump_json([s.model_dump(mode="json") for s in mcp_servers]),
                        now,
                        preset_id,
                    ),
                )
                if cur.rowcount == 0:
                    return None
                row = conn.execute(
                    "SELECT * FROM presets WHERE preset_id = ?", (preset_id,)
                ).fetchone()
                return _row_to_preset_with_secrets(row).preset if row is not None else None
        except sqlite3.IntegrityError as exc:
            raise HubError(
                "PRESET_NAME_CONFLICT",
                f"A preset named '{name}' already exists.",
                status_code=409,
                details={"name": name},
            ) from exc

    def delete_preset(self, preset_id: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM presets WHERE preset_id = ?", (preset_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Agents CRUD
    # ------------------------------------------------------------------

    def create_agent(
        self,
        *,
        agent_id: str,
        name: str,
        cwd: str,
        model: str,
        preset_id: str | None,
        preset_name: str,
        exclude_default_components: bool,
        system_prompt: str,
        tools: list[str],
        inherit_mcp: bool,
        catalog_refs: list[McpCatalogRef],
        mcp_servers: list[McpServerStored],
        created_by: Origin,
        active_step: str,
    ) -> AgentSummary:
        now = utc_now_iso()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO agents (
                    agent_id, name, cwd, status, model, preset_id, preset_name,
                    exclude_default_components, system_prompt, tools_json, inherit_mcp,
                    catalog_refs_json, mcp_servers_json, conversation_id, active_turn_id,
                    active_step, elapsed_ms, created_at, last_activity_at, created_by,
                    token_usage_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent_id,
                    name,
                    cwd,
                    AgentStatus.IDLE.value,
                    model,
                    preset_id,
                    preset_name,
                    int(exclude_default_components),
                    system_prompt,
                    _dump_json(tools),
                    int(inherit_mcp),
                    _dump_json([r.model_dump(mode="json") for r in catalog_refs]),
                    _dump_json([s.model_dump(mode="json") for s in mcp_servers]),
                    None,
                    None,
                    active_step,
                    0,
                    now,
                    now,
                    created_by.value,
                    TokenUsage().model_dump_json(),
                ),
            )
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            assert row is not None
            return _row_to_agent_with_secrets(row).summary

    def get_agent_with_secrets(self, agent_id: str) -> AgentRecordWithSecrets | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            return _row_to_agent_with_secrets(row) if row is not None else None

    def get_agent(self, agent_id: str) -> AgentSummary | None:
        rec = self.get_agent_with_secrets(agent_id)
        return rec.summary if rec is not None else None

    def list_agents(
        self,
        *,
        cwd: str | None = None,
        status: AgentStatus | None = None,
        created_by: Origin | None = None,
        q: str | None = None,
    ) -> list[AgentSummary]:
        clauses: list[str] = []
        params: list[Any] = []
        if cwd:
            clauses.append("cwd = ?")
            params.append(cwd)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if created_by is not None:
            clauses.append("created_by = ?")
            params.append(created_by.value)
        if q and q.strip():
            like = f"%{q.strip().lower()}%"
            clauses.append(
                "(LOWER(name) LIKE ? OR LOWER(agent_id) LIKE ? "
                "OR LOWER(cwd) LIKE ? OR LOWER(model) LIKE ?)"
            )
            params.extend([like, like, like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM agents {where} ORDER BY last_activity_at DESC, created_at DESC"
        with self._tx() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [_row_to_agent_with_secrets(r).summary for r in rows]

    def list_known_projects(self) -> list[str]:
        with self._tx() as conn:
            rows = conn.execute("SELECT DISTINCT cwd FROM agents ORDER BY cwd ASC").fetchall()
            return [str(r["cwd"]) for r in rows]

    def update_agent_config(
        self,
        agent_id: str,
        *,
        name: str,
        model: str,
        exclude_default_components: bool,
        system_prompt: str,
        tools: list[str],
        inherit_mcp: bool,
        catalog_refs: list[McpCatalogRef],
        mcp_servers: list[McpServerStored],
    ) -> AgentSummary | None:
        now = utc_now_iso()
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE agents SET
                    name = ?, model = ?, exclude_default_components = ?, system_prompt = ?,
                    tools_json = ?, inherit_mcp = ?, catalog_refs_json = ?, mcp_servers_json = ?,
                    last_activity_at = ?
                WHERE agent_id = ?
                """,
                (
                    name,
                    model,
                    int(exclude_default_components),
                    system_prompt,
                    _dump_json(tools),
                    int(inherit_mcp),
                    _dump_json([r.model_dump(mode="json") for r in catalog_refs]),
                    _dump_json([s.model_dump(mode="json") for s in mcp_servers]),
                    now,
                    agent_id,
                ),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            return _row_to_agent_with_secrets(row).summary if row is not None else None

    def update_agent_runtime(
        self,
        agent_id: str,
        *,
        status: AgentStatus | None = None,
        conversation_id: str | None = None,
        set_conversation_id: bool = False,
        active_turn_id: str | None = None,
        set_active_turn_id: bool = False,
        active_step: str | None = None,
        elapsed_ms: int | None = None,
        token_usage: TokenUsage | None = None,
    ) -> AgentSummary | None:
        sets: list[str] = ["last_activity_at = ?"]
        params: list[Any] = [utc_now_iso()]
        if status is not None:
            sets.append("status = ?")
            params.append(status.value)
        if set_conversation_id:
            sets.append("conversation_id = ?")
            params.append(conversation_id)
        if set_active_turn_id:
            sets.append("active_turn_id = ?")
            params.append(active_turn_id)
        if active_step is not None:
            sets.append("active_step = ?")
            params.append(active_step)
        if elapsed_ms is not None:
            sets.append("elapsed_ms = ?")
            params.append(int(elapsed_ms))
        if token_usage is not None:
            sets.append("token_usage_json = ?")
            params.append(token_usage.model_dump_json())

        params.append(agent_id)
        with self._tx() as conn:
            cur = conn.execute(f"UPDATE agents SET {', '.join(sets)} WHERE agent_id = ?", params)
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            return _row_to_agent_with_secrets(row).summary if row is not None else None

    def delete_agent(self, agent_id: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM agents WHERE agent_id = ?", (agent_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Turns CRUD
    # ------------------------------------------------------------------

    def create_turn(self, turn: Turn) -> Turn:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO turns (
                    turn_id, agent_id, source, status, created_at, finished_at, duration_ms,
                    wait_command, user_prompt, thinking_json, tool_calls_json,
                    assistant_markdown, error_detail_json, token_delta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    turn.turn_id,
                    turn.agent_id,
                    turn.source.value,
                    turn.status.value,
                    turn.created_at,
                    turn.finished_at,
                    turn.duration_ms,
                    turn.wait_command,
                    turn.user_prompt,
                    _dump_json([t.model_dump(mode="json") for t in turn.thinking]),
                    _dump_json([tc.model_dump(mode="json") for tc in turn.tool_calls]),
                    turn.assistant_markdown,
                    turn.error_detail.model_dump_json() if turn.error_detail else None,
                    turn.token_delta.model_dump_json(),
                ),
            )
        return turn

    def update_turn(self, turn: Turn) -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE turns SET
                    status = ?, finished_at = ?, duration_ms = ?, thinking_json = ?,
                    tool_calls_json = ?, assistant_markdown = ?, error_detail_json = ?,
                    token_delta_json = ?
                WHERE turn_id = ?
                """,
                (
                    turn.status.value,
                    turn.finished_at,
                    turn.duration_ms,
                    _dump_json([t.model_dump(mode="json") for t in turn.thinking]),
                    _dump_json([tc.model_dump(mode="json") for tc in turn.tool_calls]),
                    turn.assistant_markdown,
                    turn.error_detail.model_dump_json() if turn.error_detail else None,
                    turn.token_delta.model_dump_json(),
                    turn.turn_id,
                ),
            )
            return cur.rowcount > 0

    def get_turn(self, agent_id: str, turn_id: str) -> Turn | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM turns WHERE agent_id = ? AND turn_id = ?",
                (agent_id, turn_id),
            ).fetchone()
            return _row_to_turn(row) if row is not None else None

    def get_latest_turn(self, agent_id: str) -> Turn | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM turns WHERE agent_id = ? ORDER BY rowid DESC LIMIT 1",
                (agent_id,),
            ).fetchone()
            return _row_to_turn(row) if row is not None else None

    def count_turns(self, agent_id: str) -> int:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM turns WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            return int(row[0]) if row is not None else 0

    def list_turns(self, agent_id: str, *, limit: int = 50, offset: int = 0) -> list[Turn]:
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT *, rowid AS _rid FROM turns
                    WHERE agent_id = ?
                    ORDER BY rowid DESC
                    LIMIT ? OFFSET ?
                ) ORDER BY _rid ASC
                """,
                (agent_id, limit, offset),
            ).fetchall()
            return [_row_to_turn(r) for r in rows]

    # ------------------------------------------------------------------
    # Durable Events & Atomic Startup Recovery
    # ------------------------------------------------------------------

    def append_event(self, event: HubEvent) -> HubEvent:
        with self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO events (type, agent_id, turn_id, timestamp, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    event.type,
                    event.agent_id,
                    event.turn_id,
                    event.timestamp,
                    _dump_json(event.payload),
                ),
            )
            seq = cur.lastrowid
            assert seq is not None
            return event.model_copy(update={"seq": int(seq)})

    def list_events_after(
        self,
        last_seq: int,
        *,
        agent_id: str | None = None,
        limit: int = 500,
    ) -> list[HubEvent]:
        with self._tx() as conn:
            if agent_id is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM events
                    WHERE seq > ? AND (agent_id = ? OR agent_id IS NULL)
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (last_seq, agent_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                    (last_seq, limit),
                ).fetchall()
            return [_row_to_event(r) for r in rows]

    def recover_running_on_startup(self) -> list[HubEvent]:
        """Atomically settle orphan running turns, in-flight tool calls & running agents."""
        now = utc_now_iso()
        recovery_err = ErrorDetail(
            code="DAEMON_RESTARTED",
            message="守护进程重启导致该回合中断",
            retryable=True,
        )
        recovery_step = "守护进程重启后已恢复空闲"
        persisted_events: list[HubEvent] = []

        with self._tx() as conn:
            running_turn_rows = conn.execute(
                "SELECT * FROM turns WHERE status = ?", (TurnStatus.RUNNING.value,)
            ).fetchall()
            settled_turn_ids: list[str] = []

            for row in running_turn_rows:
                turn = _row_to_turn(row)
                settled_turn_ids.append(turn.turn_id)
                for th in turn.thinking:
                    if th.streaming:
                        th.streaming = False
                for tc in turn.tool_calls:
                    if tc.status == ToolCallStatus.RUNNING:
                        tc.status = ToolCallStatus.ERROR
                        sep = "\n" if tc.output else ""
                        tc.output = f"{tc.output}{sep}[守护进程重启中断]"
                turn.status = TurnStatus.ERROR
                turn.finished_at = now
                turn.error_detail = recovery_err

                conn.execute(
                    """
                    UPDATE turns SET
                        status = ?, finished_at = ?, thinking_json = ?,
                        tool_calls_json = ?, error_detail_json = ?
                    WHERE turn_id = ?
                    """,
                    (
                        turn.status.value,
                        turn.finished_at,
                        _dump_json([t.model_dump(mode="json") for t in turn.thinking]),
                        _dump_json([tc.model_dump(mode="json") for tc in turn.tool_calls]),
                        recovery_err.model_dump_json(),
                        turn.turn_id,
                    ),
                )
                payload = {
                    "turn": turn.model_dump(mode="json"),
                    "agent_status": AgentStatus.IDLE.value,
                    "active_step": recovery_step,
                }
                cur = conn.execute(
                    """
                    INSERT INTO events (type, agent_id, turn_id, timestamp, payload_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    ("turn.error", turn.agent_id, turn.turn_id, now, _dump_json(payload)),
                )
                assert cur.lastrowid is not None
                persisted_events.append(
                    HubEvent(
                        seq=int(cur.lastrowid),
                        type="turn.error",
                        agent_id=turn.agent_id,
                        turn_id=turn.turn_id,
                        timestamp=now,
                        payload=payload,
                    )
                )

            conn.execute(
                """
                UPDATE agents SET
                    status = ?, active_turn_id = NULL, active_step = ?,
                    elapsed_ms = 0, last_activity_at = ?
                WHERE status = ?
                """,
                (AgentStatus.IDLE.value, recovery_step, now, AgentStatus.RUNNING.value),
            )
            if settled_turn_ids:
                placeholders = ",".join("?" for _ in settled_turn_ids)
                conn.execute(
                    f"""
                    UPDATE agents SET active_turn_id = NULL, last_activity_at = ?
                    WHERE active_turn_id IN ({placeholders})
                    """,
                    [now, *settled_turn_ids],
                )

        return persisted_events
