"""SQLite WAL persistent store for projects, agents, sessions, turns, durable events & presets."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agy_hub.logic.migrations import DEFAULT_SESSION_TITLE, migrate_to_v4
from agy_hub.logic.models import (
    AgentStatus,
    AgentSummary,
    CompactCheckpoint,
    ErrorDetail,
    HubError,
    HubEvent,
    McpCatalogRef,
    McpServerStored,
    Origin,
    Preset,
    Project,
    SessionSummary,
    ThinkingBlock,
    TokenDelta,
    TokenUsage,
    ToolCallRecord,
    ToolCallStatus,
    Turn,
    TurnStatus,
    new_id,
    utc_now_iso,
)
from agy_hub.logic.store_compacts import (
    SessionCompactState,
    TurnPage,
    clear_pending_compact_summary_tx,
    commit_session_compact_tx,
    get_pending_compact_summary_tx,
    list_session_compacts_tx,
    query_session_compact_state,
    query_turns_page,
    query_uncovered_turns,
)
from agy_sdk.catalog import DEFAULT_MODEL, TOOL_PROFILES

_AGENT_SELECT_SQL = """
SELECT
    a.agent_id,
    a.project_id,
    a.active_session_id,
    a.name,
    a.cwd,
    a.status,
    a.model,
    a.preset_id,
    a.preset_name,
    a.exclude_default_components,
    a.system_prompt,
    a.tools_json,
    a.inherit_mcp,
    a.catalog_refs_json,
    a.mcp_servers_json,
    a.disabled_inherited_mcps_json,
    s.agy_session_id AS conversation_id,
    a.active_turn_id,
    a.active_step,
    a.elapsed_ms,
    a.created_at,
    a.last_activity_at,
    a.created_by,
    (
        SELECT t.source FROM turns t
        WHERE t.agent_id = a.agent_id
        ORDER BY t.rowid DESC
        LIMIT 1
    ) AS last_called_by,
    COALESCE(s.token_usage_json, '{}') AS session_token_usage_json
FROM agents a
LEFT JOIN sessions s ON a.active_session_id = s.session_id
"""

_PROJECT_SELECT_SQL = """
SELECT
    p.project_id,
    p.name,
    p.cwd,
    p.created_at,
    p.updated_at,
    COUNT(a.agent_id) AS agent_count,
    COALESCE(SUM(CASE WHEN a.status = 'running' THEN 1 ELSE 0 END), 0) AS running_count
FROM projects p
LEFT JOIN agents a ON a.project_id = p.project_id
"""

_SESSION_SELECT_SQL = """
SELECT
    s.session_id,
    s.agent_id,
    s.agy_session_id,
    s.title,
    s.token_usage_json,
    s.created_at,
    s.last_activity_at,
    CASE WHEN a.active_session_id = s.session_id THEN 1 ELSE 0 END AS is_active,
    (
        SELECT COUNT(*) FROM turns t
        WHERE t.agent_id = s.agent_id AND t.session_id = s.session_id
    ) AS turn_count,
    (
        SELECT COUNT(*) FROM session_compacts c
        WHERE c.agent_id = s.agent_id AND c.session_id = s.session_id
    ) AS compact_count,
    COALESCE(
        (
            SELECT t.assistant_markdown FROM turns t
            WHERE t.agent_id = s.agent_id AND t.session_id = s.session_id
              AND t.assistant_markdown != ''
            ORDER BY t.rowid DESC LIMIT 1
        ),
        (
            SELECT t.user_prompt FROM turns t
            WHERE t.agent_id = s.agent_id AND t.session_id = s.session_id
            ORDER BY t.rowid DESC LIMIT 1
        ),
        ''
    ) AS raw_preview
FROM sessions s
JOIN agents a ON a.agent_id = s.agent_id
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


def _dedupe_strings(items: Sequence[str] | None) -> list[str]:
    if not items:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        cleaned = str(raw).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _parse_string_list(raw: str) -> list[str]:
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        return []
    return _dedupe_strings([str(item) for item in parsed])


def _summarize_preview(raw: str, *, max_len: int = 120) -> str:
    collapsed = " ".join(raw.split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[:max_len] + "…"


def _row_to_project(row: sqlite3.Row) -> Project:
    return Project(
        project_id=row["project_id"],
        name=row["name"],
        cwd=row["cwd"],
        agent_count=int(row["agent_count"]),
        running_count=int(row["running_count"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_session(row: sqlite3.Row) -> SessionSummary:
    return SessionSummary(
        session_id=row["session_id"],
        agent_id=row["agent_id"],
        agy_session_id=row["agy_session_id"],
        title=row["title"],
        preview=_summarize_preview(str(row["raw_preview"] or "")),
        turn_count=int(row["turn_count"]),
        compact_count=int(row["compact_count"]),
        is_active=bool(row["is_active"]),
        token_usage=TokenUsage.model_validate_json(row["token_usage_json"]),
        created_at=row["created_at"],
        last_activity_at=row["last_activity_at"],
    )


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
        project_id=row["project_id"],
        active_session_id=row["active_session_id"],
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
        disabled_inherited_mcps=_parse_string_list(row["disabled_inherited_mcps_json"]),
        conversation_id=row["conversation_id"],
        active_turn_id=row["active_turn_id"],
        active_step=row["active_step"],
        elapsed_ms=int(row["elapsed_ms"]),
        created_at=row["created_at"],
        last_activity_at=row["last_activity_at"],
        created_by=Origin(row["created_by"]),
        last_called_by=Origin(row["last_called_by"]) if row["last_called_by"] else None,
        token_usage=TokenUsage.model_validate_json(row["session_token_usage_json"]),
    )
    return AgentRecordWithSecrets(summary=summary, stored_mcp_servers=stored)


def _row_to_turn(row: sqlite3.Row) -> Turn:
    err_raw = row["error_detail_json"]
    return Turn(
        turn_id=row["turn_id"],
        agent_id=row["agent_id"],
        session_id=row["session_id"],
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
            migrate_to_v4(conn)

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
    # Projects CRUD
    # ------------------------------------------------------------------

    def _get_project_conn(self, conn: sqlite3.Connection, project_id: str) -> Project | None:
        row = conn.execute(
            f"{_PROJECT_SELECT_SQL} WHERE p.project_id = ? GROUP BY p.project_id",
            (project_id,),
        ).fetchone()
        return _row_to_project(row) if row is not None else None

    def _ensure_project_conn(
        self,
        conn: sqlite3.Connection,
        *,
        cwd: str,
        name: str | None = None,
        project_id: str | None = None,
    ) -> tuple[Project, bool]:
        existing = conn.execute(
            "SELECT project_id FROM projects WHERE cwd = ?", (cwd,)
        ).fetchone()
        if existing is not None:
            proj = self._get_project_conn(conn, str(existing["project_id"]))
            assert proj is not None
            return proj, False

        now = utc_now_iso()
        pid = project_id or new_id("prj")
        resolved_name = name.strip() if name and name.strip() else (Path(cwd).name or cwd)
        try:
            conn.execute(
                """
                INSERT INTO projects (project_id, name, cwd, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (pid, resolved_name, cwd, now, now),
            )
            proj = self._get_project_conn(conn, pid)
            assert proj is not None
            return proj, True
        except sqlite3.IntegrityError:
            existing = conn.execute(
                "SELECT project_id FROM projects WHERE cwd = ?", (cwd,)
            ).fetchone()
            assert existing is not None
            proj = self._get_project_conn(conn, str(existing["project_id"]))
            assert proj is not None
            return proj, False

    def ensure_project(
        self,
        *,
        cwd: str,
        name: str | None = None,
        project_id: str | None = None,
    ) -> tuple[Project, bool]:
        """Idempotently ensure a project for `cwd`; NEVER overwrites an existing project's name."""
        with self._tx() as conn:
            return self._ensure_project_conn(conn, cwd=cwd, name=name, project_id=project_id)

    def get_project(self, project_id: str) -> Project | None:
        with self._tx() as conn:
            return self._get_project_conn(conn, project_id)

    def get_project_by_cwd(self, cwd: str) -> Project | None:
        with self._tx() as conn:
            row = conn.execute(
                f"{_PROJECT_SELECT_SQL} WHERE p.cwd = ? GROUP BY p.project_id", (cwd,)
            ).fetchone()
            return _row_to_project(row) if row is not None else None

    def list_projects(self) -> list[Project]:
        with self._tx() as conn:
            rows = conn.execute(
                f"{_PROJECT_SELECT_SQL} GROUP BY p.project_id "
                "ORDER BY p.updated_at DESC, p.created_at DESC"
            ).fetchall()
            return [_row_to_project(r) for r in rows]

    def update_project(self, project_id: str, *, name: str) -> Project | None:
        now = utc_now_iso()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE projects SET name = ?, updated_at = ? WHERE project_id = ?",
                (name, now, project_id),
            )
            if cur.rowcount == 0:
                return None
            return self._get_project_conn(conn, project_id)

    def delete_project(self, project_id: str) -> bool:
        try:
            with self._tx() as conn:
                cur = conn.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))
                return cur.rowcount > 0
        except sqlite3.IntegrityError as exc:
            raise HubError(
                "PROJECT_NOT_EMPTY",
                f"Project '{project_id}' still contains agents; delete or move them first.",
                status_code=409,
                details={"project_id": project_id},
            ) from exc

    # ------------------------------------------------------------------
    # Sessions CRUD (sole authoritative write path for agy_session_id & token_usage)
    # ------------------------------------------------------------------

    def _get_session_conn(
        self, conn: sqlite3.Connection, agent_id: str, session_id: str
    ) -> SessionSummary | None:
        row = conn.execute(
            f"{_SESSION_SELECT_SQL} WHERE s.agent_id = ? AND s.session_id = ?",
            (agent_id, session_id),
        ).fetchone()
        return _row_to_session(row) if row is not None else None

    def create_session(
        self,
        *,
        agent_id: str,
        session_id: str | None = None,
        title: str | None = None,
        activate: bool = True,
        status: AgentStatus | None = None,
        active_step: str | None = None,
    ) -> SessionSummary:
        now = utc_now_iso()
        sid = session_id or new_id("ses")
        clean_title = title.strip() if title and title.strip() else DEFAULT_SESSION_TITLE
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, agent_id, agy_session_id, title,
                    token_usage_json, created_at, last_activity_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?)
                """,
                (sid, agent_id, clean_title, TokenUsage().model_dump_json(), now, now),
            )
            if activate:
                sets = ["active_session_id = ?", "last_activity_at = ?", "elapsed_ms = 0"]
                params: list[Any] = [sid, now]
                if status is not None:
                    sets.append("status = ?")
                    params.append(status.value)
                if active_step is not None:
                    sets.append("active_step = ?")
                    params.append(active_step)
                params.append(agent_id)
                conn.execute(f"UPDATE agents SET {', '.join(sets)} WHERE agent_id = ?", params)
            created = self._get_session_conn(conn, agent_id, sid)
            assert created is not None
            return created

    def get_session(self, agent_id: str, session_id: str) -> SessionSummary | None:
        with self._tx() as conn:
            return self._get_session_conn(conn, agent_id, session_id)

    def count_sessions(self, agent_id: str) -> int:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            return int(row[0]) if row is not None else 0

    def list_sessions(self, agent_id: str, *, q: str | None = None) -> list[SessionSummary]:
        clauses = ["s.agent_id = ?"]
        params: list[Any] = [agent_id]
        if q and q.strip():
            like = f"%{q.strip().lower()}%"
            clauses.append(
                "(LOWER(s.title) LIKE ? OR EXISTS ("
                "SELECT 1 FROM turns t "
                "WHERE t.agent_id = s.agent_id AND t.session_id = s.session_id "
                "AND (LOWER(t.user_prompt) LIKE ? OR LOWER(t.assistant_markdown) LIKE ?)"
                "))"
            )
            params.extend([like, like, like])
        sql = (
            f"{_SESSION_SELECT_SQL} WHERE {' AND '.join(clauses)} "
            "ORDER BY is_active DESC, s.last_activity_at DESC, s.created_at DESC"
        )
        with self._tx() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [_row_to_session(r) for r in rows]

    def update_session_title(
        self, agent_id: str, session_id: str, title: str
    ) -> SessionSummary | None:
        cleaned = title.strip() or DEFAULT_SESSION_TITLE
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE sessions SET title = ? WHERE agent_id = ? AND session_id = ?",
                (cleaned, agent_id, session_id),
            )
            if cur.rowcount == 0:
                return None
            return self._get_session_conn(conn, agent_id, session_id)

    def activate_session(
        self,
        agent_id: str,
        session_id: str,
        *,
        status: AgentStatus | None = None,
        active_step: str | None = None,
    ) -> SessionSummary | None:
        now = utc_now_iso()
        with self._tx() as conn:
            exists = conn.execute(
                "SELECT 1 FROM sessions WHERE agent_id = ? AND session_id = ?",
                (agent_id, session_id),
            ).fetchone()
            if exists is None:
                return None
            sets = ["active_session_id = ?", "last_activity_at = ?", "elapsed_ms = 0"]
            params: list[Any] = [session_id, now]
            if status is not None:
                sets.append("status = ?")
                params.append(status.value)
            if active_step is not None:
                sets.append("active_step = ?")
                params.append(active_step)
            params.append(agent_id)
            conn.execute(f"UPDATE agents SET {', '.join(sets)} WHERE agent_id = ?", params)
            conn.execute(
                "UPDATE sessions SET last_activity_at = ? WHERE session_id = ?",
                (now, session_id),
            )
            return self._get_session_conn(conn, agent_id, session_id)

    def delete_session(self, agent_id: str, session_id: str) -> bool:
        """Atomically delete turns + session inside a single transaction (rejects active)."""
        with self._tx() as conn:
            agent_row = conn.execute(
                "SELECT active_session_id FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            if agent_row is not None and agent_row["active_session_id"] == session_id:
                raise HubError(
                    "SESSION_ACTIVE",
                    f"Session '{session_id}' is currently active and cannot be deleted.",
                    status_code=409,
                    details={"agent_id": agent_id, "session_id": session_id},
                )
            conn.execute(
                "DELETE FROM turns WHERE agent_id = ? AND session_id = ?",
                (agent_id, session_id),
            )
            cur = conn.execute(
                "DELETE FROM sessions WHERE agent_id = ? AND session_id = ?",
                (agent_id, session_id),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Agents CRUD
    # ------------------------------------------------------------------

    def _get_agent_row_conn(
        self, conn: sqlite3.Connection, agent_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = conn.execute(
            f"{_AGENT_SELECT_SQL} WHERE a.agent_id = ?", (agent_id,)
        ).fetchone()
        return row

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
        disabled_inherited_mcps: list[str] | None = None,
        project_id: str | None = None,
        initial_session_id: str | None = None,
    ) -> AgentSummary:
        now = utc_now_iso()
        session_id = initial_session_id or new_id("ses")
        cleaned_disabled_inherited = _dedupe_strings(disabled_inherited_mcps)
        with self._tx() as conn:
            if project_id is None:
                proj, _created = self._ensure_project_conn(conn, cwd=cwd)
                resolved_project_id = proj.project_id
            else:
                resolved_project_id = project_id

            conn.execute(
                """
                INSERT INTO agents (
                    agent_id, project_id, active_session_id, name, cwd, status, model,
                    preset_id, preset_name, exclude_default_components, system_prompt,
                    tools_json, inherit_mcp, catalog_refs_json, mcp_servers_json,
                    disabled_inherited_mcps_json, active_turn_id, active_step, elapsed_ms,
                    created_at, last_activity_at, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent_id,
                    resolved_project_id,
                    session_id,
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
                    _dump_json(cleaned_disabled_inherited),
                    None,
                    active_step,
                    0,
                    now,
                    now,
                    created_by.value,
                ),
            )
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, agent_id, agy_session_id, title,
                    token_usage_json, created_at, last_activity_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    agent_id,
                    DEFAULT_SESSION_TITLE,
                    TokenUsage().model_dump_json(),
                    now,
                    now,
                ),
            )
            conn.execute(
                "UPDATE projects SET updated_at = ? WHERE project_id = ?",
                (now, resolved_project_id),
            )
            row = self._get_agent_row_conn(conn, agent_id)
            assert row is not None
            return _row_to_agent_with_secrets(row).summary

    def get_agent_with_secrets(self, agent_id: str) -> AgentRecordWithSecrets | None:
        with self._tx() as conn:
            row = self._get_agent_row_conn(conn, agent_id)
            return _row_to_agent_with_secrets(row) if row is not None else None

    def get_agent(self, agent_id: str) -> AgentSummary | None:
        rec = self.get_agent_with_secrets(agent_id)
        return rec.summary if rec is not None else None

    def list_agents(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        status: AgentStatus | None = None,
        created_by: Origin | None = None,
        q: str | None = None,
    ) -> list[AgentSummary]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("a.project_id = ?")
            params.append(project_id)
        if cwd:
            clauses.append("a.cwd = ?")
            params.append(cwd)
        if status is not None:
            clauses.append("a.status = ?")
            params.append(status.value)
        if created_by is not None:
            clauses.append("a.created_by = ?")
            params.append(created_by.value)
        if q and q.strip():
            like = f"%{q.strip().lower()}%"
            clauses.append(
                "(LOWER(a.name) LIKE ? OR LOWER(a.agent_id) LIKE ? "
                "OR LOWER(a.cwd) LIKE ? OR LOWER(a.model) LIKE ?)"
            )
            params.extend([like, like, like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"{_AGENT_SELECT_SQL} {where} "
            "ORDER BY a.last_activity_at DESC, a.created_at DESC"
        )
        with self._tx() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [_row_to_agent_with_secrets(r).summary for r in rows]

    def list_known_projects(self) -> list[str]:
        """Single source: project paths derived directly from the `projects` table."""
        with self._tx() as conn:
            rows = conn.execute("SELECT cwd FROM projects ORDER BY cwd ASC").fetchall()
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
        disabled_inherited_mcps: list[str] | None = None,
    ) -> AgentSummary | None:
        now = utc_now_iso()
        sets = [
            "name = ?",
            "model = ?",
            "exclude_default_components = ?",
            "system_prompt = ?",
            "tools_json = ?",
            "inherit_mcp = ?",
            "catalog_refs_json = ?",
            "mcp_servers_json = ?",
            "last_activity_at = ?",
        ]
        params: list[Any] = [
            name,
            model,
            int(exclude_default_components),
            system_prompt,
            _dump_json(tools),
            int(inherit_mcp),
            _dump_json([r.model_dump(mode="json") for r in catalog_refs]),
            _dump_json([s.model_dump(mode="json") for s in mcp_servers]),
            now,
        ]
        if disabled_inherited_mcps is not None:
            sets.append("disabled_inherited_mcps_json = ?")
            params.append(_dump_json(_dedupe_strings(disabled_inherited_mcps)))
        params.append(agent_id)
        with self._tx() as conn:
            cur = conn.execute(
                f"UPDATE agents SET {', '.join(sets)} WHERE agent_id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
            row = self._get_agent_row_conn(conn, agent_id)
            return _row_to_agent_with_secrets(row).summary if row is not None else None

    def update_agent_mcp_state(
        self,
        agent_id: str,
        *,
        catalog_refs: list[McpCatalogRef],
        mcp_servers: list[McpServerStored],
        disabled_inherited_mcps: list[str],
    ) -> AgentSummary | None:
        """Single authoritative write path for persisting per-Agent MCP toggle state."""
        now = utc_now_iso()
        cleaned_disabled = _dedupe_strings(disabled_inherited_mcps)
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE agents SET
                    catalog_refs_json = ?,
                    mcp_servers_json = ?,
                    disabled_inherited_mcps_json = ?,
                    last_activity_at = ?
                WHERE agent_id = ?
                """,
                (
                    _dump_json([r.model_dump(mode="json") for r in catalog_refs]),
                    _dump_json([s.model_dump(mode="json") for s in mcp_servers]),
                    _dump_json(cleaned_disabled),
                    now,
                    agent_id,
                ),
            )
            if cur.rowcount == 0:
                return None
            row = self._get_agent_row_conn(conn, agent_id)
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
        now = utc_now_iso()
        sets: list[str] = ["last_activity_at = ?"]
        params: list[Any] = [now]
        if status is not None:
            sets.append("status = ?")
            params.append(status.value)
        if set_active_turn_id:
            sets.append("active_turn_id = ?")
            params.append(active_turn_id)
        if active_step is not None:
            sets.append("active_step = ?")
            params.append(active_step)
        if elapsed_ms is not None:
            sets.append("elapsed_ms = ?")
            params.append(int(elapsed_ms))

        params.append(agent_id)
        with self._tx() as conn:
            cur = conn.execute(f"UPDATE agents SET {', '.join(sets)} WHERE agent_id = ?", params)
            if cur.rowcount == 0:
                return None

            # Sole authoritative write path for agy_session_id & token_usage_json: `sessions`.
            if set_conversation_id or token_usage is not None:
                sid_row = conn.execute(
                    "SELECT active_session_id FROM agents WHERE agent_id = ?", (agent_id,)
                ).fetchone()
                active_sid = sid_row["active_session_id"] if sid_row is not None else None
                if active_sid:
                    ses_sets: list[str] = ["last_activity_at = ?"]
                    ses_params: list[Any] = [now]
                    if set_conversation_id:
                        ses_sets.append("agy_session_id = ?")
                        ses_params.append(conversation_id)
                    if token_usage is not None:
                        ses_sets.append("token_usage_json = ?")
                        ses_params.append(token_usage.model_dump_json())
                    ses_params.append(active_sid)
                    conn.execute(
                        f"UPDATE sessions SET {', '.join(ses_sets)} WHERE session_id = ?",
                        ses_params,
                    )

            row = self._get_agent_row_conn(conn, agent_id)
            return _row_to_agent_with_secrets(row).summary if row is not None else None

    def delete_agent(self, agent_id: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM agents WHERE agent_id = ?", (agent_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Turns CRUD (session-scoped by explicit session_id or active_session_id)
    # ------------------------------------------------------------------

    def _resolve_session_id_conn(
        self, conn: sqlite3.Connection, agent_id: str, session_id: str | None
    ) -> str | None:
        if session_id is not None:
            return session_id
        row = conn.execute(
            "SELECT active_session_id FROM agents WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        if row is None or not row["active_session_id"]:
            return None
        return str(row["active_session_id"])

    def create_turn(self, turn: Turn) -> Turn:
        with self._tx() as conn:
            resolved_sid = turn.session_id
            if not resolved_sid:
                active_sid = self._resolve_session_id_conn(conn, turn.agent_id, None)
                resolved_sid = active_sid or ""
            turn.session_id = resolved_sid
            conn.execute(
                """
                INSERT INTO turns (
                    turn_id, agent_id, session_id, source, status, created_at, finished_at,
                    duration_ms, wait_command, user_prompt, thinking_json, tool_calls_json,
                    assistant_markdown, error_detail_json, token_delta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    turn.turn_id,
                    turn.agent_id,
                    resolved_sid,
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
            if resolved_sid:
                conn.execute(
                    "UPDATE sessions SET last_activity_at = ? WHERE session_id = ?",
                    (turn.created_at, resolved_sid),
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

    def get_latest_turn(
        self, agent_id: str, *, session_id: str | None = None
    ) -> Turn | None:
        with self._tx() as conn:
            target_sid = self._resolve_session_id_conn(conn, agent_id, session_id)
            if target_sid is None:
                return None
            row = conn.execute(
                """
                SELECT * FROM turns
                WHERE agent_id = ? AND session_id = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (agent_id, target_sid),
            ).fetchone()
            return _row_to_turn(row) if row is not None else None

    def count_turns(self, agent_id: str, *, session_id: str | None = None) -> int:
        with self._tx() as conn:
            target_sid = self._resolve_session_id_conn(conn, agent_id, session_id)
            if target_sid is None:
                return 0
            row = conn.execute(
                "SELECT COUNT(*) FROM turns WHERE agent_id = ? AND session_id = ?",
                (agent_id, target_sid),
            ).fetchone()
            return int(row[0]) if row is not None else 0

    def list_turns(
        self,
        agent_id: str,
        *,
        session_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Turn]:
        with self._tx() as conn:
            target_sid = self._resolve_session_id_conn(conn, agent_id, session_id)
            if target_sid is None:
                return []
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT *, rowid AS _rid FROM turns
                    WHERE agent_id = ? AND session_id = ?
                    ORDER BY rowid DESC
                    LIMIT ? OFFSET ?
                ) ORDER BY _rid ASC
                """,
                (agent_id, target_sid, limit, offset),
            ).fetchall()
            return [_row_to_turn(r) for r in rows]

    def list_turns_page(
        self,
        agent_id: str,
        *,
        session_id: str | None = None,
        limit: int = 10,
        before_turn_id: str | None = None,
    ) -> TurnPage:
        with self._tx() as conn:
            target_sid = self._resolve_session_id_conn(conn, agent_id, session_id)
            if target_sid is None:
                return TurnPage(
                    turns=[],
                    compacts=[],
                    total_turns=0,
                    has_more=False,
                    remaining_turns=0,
                    oldest_turn_id=None,
                )
            return query_turns_page(
                conn,
                agent_id=agent_id,
                session_id=target_sid,
                limit=limit,
                before_turn_id=before_turn_id,
                row_to_turn=_row_to_turn,
            )

    # ------------------------------------------------------------------
    # In-Place Session Compaction Primitives (delegated to store_compacts)
    # ------------------------------------------------------------------

    def get_session_compact_state(self, agent_id: str, session_id: str) -> SessionCompactState:
        with self._tx() as conn:
            return query_session_compact_state(conn, agent_id=agent_id, session_id=session_id)

    def get_uncovered_turns(
        self, agent_id: str, session_id: str
    ) -> tuple[CompactCheckpoint | None, list[Turn]]:
        with self._tx() as conn:
            return query_uncovered_turns(
                conn, agent_id=agent_id, session_id=session_id, row_to_turn=_row_to_turn
            )

    def commit_session_compact(
        self,
        *,
        checkpoint: CompactCheckpoint,
        pending_compact_summary: str,
        new_token_usage: TokenUsage,
        active_step: str,
    ) -> tuple[CompactCheckpoint, int, AgentSummary]:
        with self._tx() as conn:
            saved, compact_count = commit_session_compact_tx(
                conn,
                checkpoint=checkpoint,
                pending_compact_summary=pending_compact_summary,
                new_token_usage=new_token_usage,
                active_step=active_step,
            )
            row = self._get_agent_row_conn(conn, checkpoint.agent_id)
            assert row is not None
            return saved, compact_count, _row_to_agent_with_secrets(row).summary

    def get_pending_compact_summary(self, session_id: str) -> str:
        with self._tx() as conn:
            return get_pending_compact_summary_tx(conn, session_id)

    def clear_pending_compact_summary(self, session_id: str) -> bool:
        with self._tx() as conn:
            return clear_pending_compact_summary_tx(conn, session_id)

    def list_session_compacts(
        self, agent_id: str, *, session_id: str | None = None
    ) -> list[CompactCheckpoint]:
        with self._tx() as conn:
            target_sid = self._resolve_session_id_conn(conn, agent_id, session_id)
            if target_sid is None:
                return []
            return list_session_compacts_tx(conn, agent_id=agent_id, session_id=target_sid)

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
