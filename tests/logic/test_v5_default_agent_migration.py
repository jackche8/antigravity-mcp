"""Schema v5: obsolete custom-agent columns are dropped while all other data is preserved."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from agy_hub.logic.migrations import V4_SCHEMA_VERSION, migrate_to_v4
from agy_hub.logic.models import utc_now_iso
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.catalog import DEFAULT_MODEL

_OBSOLETE = {"exclude_default_components", "tools_json"}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def test_v4_to_v5_drops_tool_columns_and_preserves_prompts(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v4.db"
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    now = utc_now_iso()

    raw = sqlite3.connect(str(db_path))
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON;")
    migrate_to_v4(raw)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == V4_SCHEMA_VERSION
    assert _columns(raw, "agents") >= _OBSOLETE and _columns(raw, "presets") >= _OBSOLETE
    raw.execute(
        """
        INSERT INTO presets (
            preset_id, name, description, model, exclude_default_components, system_prompt,
            tools_json, inherit_mcp, catalog_refs_json, mcp_servers_json, created_by,
            created_at, updated_at
        ) VALUES ('preset_v4', 'V4 Preset', 'desc', ?, 1, 'preset prompt', '["read_file"]',
            1, '[{"name":"codegraph","source":"global"}]', '[]', 'human', ?, ?)
        """,
        (DEFAULT_MODEL, now, now),
    )
    raw.execute(
        "INSERT INTO projects (project_id, name, cwd, created_at, updated_at) "
        "VALUES ('prj_v4', 'Proj', ?, ?, ?)",
        (str(proj_dir), now, now),
    )
    raw.execute(
        """
        INSERT INTO agents (
            agent_id, project_id, active_session_id, name, cwd, status, model,
            preset_id, preset_name, exclude_default_components, system_prompt,
            tools_json, inherit_mcp, catalog_refs_json, mcp_servers_json,
            disabled_inherited_mcps_json, active_turn_id, active_step, elapsed_ms,
            created_at, last_activity_at, created_by
        ) VALUES (
            'agt_v4', 'prj_v4', 'ses_v4', 'V4 Agent', ?, 'idle', ?,
            'preset_v4', 'V4 Preset', 0, 'agent prompt', '[]', 1, '[]', '[]',
            '["ppwiki"]', NULL, 'Ready', 0, ?, ?, 'mcp'
        )
        """,
        (str(proj_dir), DEFAULT_MODEL, now, now),
    )
    raw.execute(
        """
        INSERT INTO sessions (
            session_id, agent_id, agy_session_id, title, token_usage_json,
            created_at, last_activity_at
        ) VALUES ('ses_v4', 'agt_v4', 'agy_conv_v4', 'Chat', '{}', ?, ?)
        """,
        (now, now),
    )
    raw.commit()
    raw.close()

    store = SQLiteStore(db_path)

    chk = sqlite3.connect(str(db_path))
    assert chk.execute("PRAGMA user_version").fetchone()[0] == 5
    assert not _OBSOLETE & _columns(chk, "agents")
    assert not _OBSOLETE & _columns(chk, "presets")
    assert chk.execute("PRAGMA foreign_key_check").fetchall() == []
    chk.close()

    agent = store.get_agent("agt_v4")
    assert agent is not None
    assert agent.system_prompt == "agent prompt"
    assert agent.inherit_mcp is True
    assert agent.disabled_inherited_mcps == ["ppwiki"]
    assert agent.conversation_id == "agy_conv_v4"
    assert agent.preset_id == "preset_v4"
    preset = store.get_preset("preset_v4")
    assert preset is not None
    assert preset.system_prompt == "preset prompt"
    assert preset.description == "desc"
    assert [r.name for r in preset.catalog_refs] == ["codegraph"]

    # Re-opening is idempotent
    SQLiteStore(db_path)
