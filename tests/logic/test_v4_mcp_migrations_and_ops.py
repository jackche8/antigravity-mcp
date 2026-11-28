"""Unit tests for S1: v3->v4 SQLite migration, pure-logic 4-domain OP registry & HubClient MCP."""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from agy_hub.logic.hub_client import HubClient
from agy_hub.logic.mcp_ops import (
    AGENT_OPS,
    AGENT_SCOPED_OPS,
    HUB_OPS,
    MCP_OP_SPECS,
    MCP_OPS,
    MCP_TOOL_COUNT,
    MCP_TOOL_NAMES,
    SESSION_OPS,
    build_tool_description,
    render_tool_help,
    validate_op_params,
)
from agy_hub.logic.migrations import (
    SCHEMA_VERSION,
    V3_SCHEMA_VERSION,
    migrate_to_v2,
    migrate_to_v3,
    migrate_to_v4,
    migrate_to_v5,
)
from agy_hub.logic.models import (
    AgentMcpReconnectRequest,
    HubError,
    McpActionKind,
    McpBatchReconnectRequest,
    McpCatalogRef,
    McpCatalogSource,
    McpToggleRequest,
    TokenUsage,
    utc_now_iso,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.catalog import DEFAULT_MODEL


def test_v3_to_v4_migration_lossless_idempotent_and_no_downgrade(tmp_path: Path) -> None:
    """Existing v3 DB upgrades cleanly to v4 with disabled_inherited_mcps_json and zero loss."""
    db_path = tmp_path / "legacy_v3.db"
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    now = utc_now_iso()

    # Build authentic v3 DB via migrate_to_v3 before opening SQLiteStore
    raw = sqlite3.connect(str(db_path))
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON;")
    migrate_to_v3(raw)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == V3_SCHEMA_VERSION == 3
    v3_cols = {r[1] for r in raw.execute("PRAGMA table_info(agents)").fetchall()}
    assert "disabled_inherited_mcps_json" not in v3_cols

    raw.execute(
        "INSERT INTO projects (project_id, name, cwd, created_at, updated_at) "
        "VALUES ('prj_v3', 'Proj V3', ?, ?, ?)",
        (str(proj_dir), now, now),
    )
    raw.execute(
        """
        INSERT INTO agents (
            agent_id, project_id, active_session_id, name, cwd, status, model,
            preset_id, preset_name, exclude_default_components, system_prompt,
            tools_json, inherit_mcp, catalog_refs_json, mcp_servers_json,
            active_turn_id, active_step, elapsed_ms, created_at, last_activity_at, created_by
        ) VALUES (
            'agt_v3', 'prj_v3', 'ses_v3', 'Legacy V3 Agent', ?, 'idle', ?,
            NULL, '自定义', 1, 'keep prompt', '["read_file"]', 1,
            '[{"name":"codegraph","source":"global"}]', '[]',
            NULL, 'Ready', 0, ?, ?, 'human'
        )
        """,
        (str(proj_dir), DEFAULT_MODEL, now, now),
    )
    raw.execute(
        """
        INSERT INTO sessions (
            session_id, agent_id, agy_session_id, title, token_usage_json,
            created_at, last_activity_at, pending_compact_summary
        ) VALUES (
            'ses_v3', 'agt_v3', 'agy_conv_v3', 'V3 Chat',
            '{"input":500,"output":200,"thinking":10,"limit":200000}', ?, ?, 'carry-over'
        )
        """,
        (now, now),
    )
    raw.commit()
    raw.close()

    # Opening SQLiteStore triggers lossless v3 -> v4 migration
    store = SQLiteStore(db_path)

    chk = sqlite3.connect(str(db_path))
    chk.execute("PRAGMA foreign_keys = ON;")
    assert chk.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 5
    assert chk.execute("PRAGMA foreign_key_check").fetchall() == []
    v4_cols = {r[1] for r in chk.execute("PRAGMA table_info(agents)").fetchall()}
    assert "disabled_inherited_mcps_json" in v4_cols
    chk.close()

    agt = store.get_agent("agt_v3")
    assert agt is not None
    assert agt.disabled_inherited_mcps == []
    assert agt.catalog_refs == [
        McpCatalogRef(name="codegraph", source=McpCatalogSource.GLOBAL, enabled=True)
    ]
    assert agt.conversation_id == "agy_conv_v3"
    assert agt.token_usage == TokenUsage(input=500, output=200, thinking=10, limit=200000)
    assert store.get_pending_compact_summary("ses_v3") == "carry-over"

    # Non-downgrade guard: calling older migrations on a v5 DB keeps user_version == 5
    with store._tx() as conn:
        migrate_to_v2(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrate_to_v3(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrate_to_v4(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrate_to_v5(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_mcp_ops_registry_validation_bool_rejection_and_help_rendering() -> None:
    """Single-source 4-tool OP registry validates types strictly and renders self-help."""
    assert MCP_TOOL_NAMES == ("agent", "session", "mcp", "hub")
    assert MCP_TOOL_COUNT == 4
    assert tuple(MCP_OP_SPECS["agent"].op_map().keys()) == AGENT_OPS
    assert tuple(MCP_OP_SPECS["session"].op_map().keys()) == SESSION_OPS
    assert tuple(MCP_OP_SPECS["mcp"].op_map().keys()) == MCP_OPS
    assert tuple(MCP_OP_SPECS["hub"].op_map().keys()) == HUB_OPS
    assert len(AGENT_OPS) == 10
    assert len(SESSION_OPS) == 5
    assert len(MCP_OPS) == 6
    assert len(HUB_OPS) == 6
    assert len(AGENT_SCOPED_OPS) == 15

    # Valid calls populate defaults cleanly & support polymorphic mcp_servers
    p_send = validate_op_params("agent", "send", {"agent_id": " agt_1 ", "prompt": " hello "})
    assert p_send == {
        "agent_id": "agt_1",
        "prompt": "hello",
        "interrupt": True,
        "wait": False,
        "timeout_sec": 120.0,
    }
    p_compact = validate_op_params("session", "compact", {"agent_id": "agt_1", "wait": True})
    assert p_compact == {"agent_id": "agt_1", "focus": None, "wait": True, "timeout_sec": 120.0}

    for poly_payload in (
        [{"name": "a", "command": "uvx"}],
        {"mcpServers": {"a": {"command": "uvx"}}},
        '{"mcpServers": {"a": {"command": "uvx"}}}',
    ):
        p_create = validate_op_params("agent", "create", {"mcp_servers": poly_payload})
        assert p_create["mcp_servers"] == poly_payload

    # Invalid polymorphic mcp_servers fails loudly
    for bad_srv in (123, True, 4.5):
        with pytest.raises(HubError) as bad_srv_exc:
            validate_op_params("agent", "create", {"mcp_servers": bad_srv})
        assert bad_srv_exc.value.code == "INVALID_PARAMS"

    # Unknown tool & unknown op fail with INVALID_PARAMS
    with pytest.raises(HubError) as bad_tool:
        validate_op_params("legacy_tool", "list", {})
    assert bad_tool.value.code == "INVALID_PARAMS"

    with pytest.raises(HubError) as bad_op:
        validate_op_params("agent", "unknown_op", {})
    assert bad_op.value.code == "INVALID_PARAMS"

    # Non-dict params, unknown keys, missing required, blank required -> INVALID_PARAMS
    with pytest.raises(HubError) as non_dict:
        validate_op_params("agent", "list", ["bad"])
    assert non_dict.value.code == "INVALID_PARAMS"

    with pytest.raises(HubError) as extra_key:
        validate_op_params("agent", "list", {"cwd": "/other/project"})
    assert extra_key.value.code == "INVALID_PARAMS"
    assert "cwd" in extra_key.value.details["unknown_params"]

    with pytest.raises(HubError) as missing_req:
        validate_op_params("agent", "send", {"agent_id": "agt_1"})
    assert missing_req.value.code == "INVALID_PARAMS"

    with pytest.raises(HubError) as blank_req:
        validate_op_params("agent", "send", {"agent_id": "   ", "prompt": "hi"})
    assert blank_req.value.code == "INVALID_PARAMS"

    # Explicit rejection of bool masquerading as int or float (+ NaN/Inf)
    for bool_val in (True, False):
        with pytest.raises(HubError) as bool_int:
            validate_op_params("agent", "messages", {"agent_id": "agt_1", "limit": bool_val})
        assert bool_int.value.code == "INVALID_PARAMS"

        with pytest.raises(HubError) as bool_num:
            validate_op_params(
                "session", "compact", {"agent_id": "agt_1", "timeout_sec": bool_val}
            )
        assert bool_num.value.code == "INVALID_PARAMS"

    with pytest.raises(HubError) as nan_num:
        validate_op_params("session", "compact", {"agent_id": "agt_1", "timeout_sec": float("nan")})
    assert nan_num.value.code == "INVALID_PARAMS"

    # mcp(op="reconnect") cross-field rule: at least one of agent_id or name required
    with pytest.raises(HubError) as empty_rec:
        validate_op_params("mcp", "reconnect", {"interrupt": True})
    assert empty_rec.value.code == "INVALID_PARAMS"

    assert validate_op_params("mcp", "reconnect", {"agent_id": "agt_1"}) == {
        "agent_id": "agt_1",
        "name": None,
        "interrupt": False,
    }
    assert validate_op_params("mcp", "reconnect", {"name": "ppwiki", "interrupt": True}) == {
        "agent_id": None,
        "name": "ppwiki",
        "interrupt": True,
    }

    # op="help" full & per-op rendering + unknown target op fail-loud
    validate_op_params("mcp", "help", {"op": "reconnect"})
    with pytest.raises(HubError) as bad_help:
        validate_op_params("mcp", "help", {"op": "does_not_exist"})
    assert bad_help.value.code == "INVALID_PARAMS"

    full_help = render_tool_help("session", hub_url="http://127.0.0.1:4319/")
    assert full_help["tool"] == "session"
    assert full_help["tool_count"] == 4
    assert full_help["guide_url"] == "http://127.0.0.1:4319/help"
    assert [item["op"] for item in full_help["ops"]] == list(SESSION_OPS)

    single_help = render_tool_help("session", "compact", hub_url="http://127.0.0.1:4319")
    assert single_help["op"]["op"] == "compact"
    assert "compact(" in build_tool_description("session")

    # Purity check: mcp_ops.py MUST NOT import agy_sdk, frameworks, or os.environ
    ops_path = Path(__file__).resolve().parents[2] / "src" / "agy_hub" / "logic" / "mcp_ops.py"
    tree = ast.parse(ops_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    for forbidden in ("agy_sdk", "fastapi", "starlette", "uvicorn", "mcp", "os"):
        assert all(m != forbidden and not m.startswith(f"{forbidden}.") for m in imported)


async def test_mcp_request_models_and_hub_client_mcp_and_compact_timeouts() -> None:
    """New MCP request schemas enforce extra='forbid' & HubClient sets exact read timeouts."""
    # Request validation
    with pytest.raises(ValidationError):
        McpToggleRequest.model_validate({"name": "ppwiki", "extra_field": 1})
    with pytest.raises(ValidationError):
        McpToggleRequest.model_validate({"name": "   "})
    with pytest.raises(ValidationError):
        AgentMcpReconnectRequest.model_validate({"name": "  "})
    assert AgentMcpReconnectRequest.model_validate({"name": None}).name is None
    with pytest.raises(ValidationError):
        McpBatchReconnectRequest.model_validate({"name": "ppwiki", "project_id": "   "})

    recorded: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        timeout_ext = request.extensions.get("timeout", {})
        recorded.append(
            {
                "method": request.method,
                "path": request.url.path,
                "params": dict(request.url.params),
                "body": body,
                "read_timeout": timeout_ext.get("read"),
            }
        )
        path = request.url.path
        if path == "/api/agents/agt_1/mcps":
            return httpx.Response(
                200,
                json={
                    "agent_id": "agt_1",
                    "agent_status": "idle",
                    "inherit_mcp": False,
                    "acp_pid": 1234,
                    "conversation_id": "conv_1",
                    "last_error": None,
                    "mcps": [],
                },
            )
        if path in (
            "/api/agents/agt_1/mcps/start",
            "/api/agents/agt_1/mcps/stop",
            "/api/agents/agt_1/mcps/reconnect",
        ):
            action = path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    "agent_id": "agt_1",
                    "action": action,
                    "mcp_name": body.get("name"),
                    "interrupted_turn_id": None,
                    "resumed_turn_id": None,
                    "acp_pid": 4321,
                    "conversation_id": "conv_1",
                    "agent_mcps": {
                        "agent_id": "agt_1",
                        "agent_status": "idle",
                        "inherit_mcp": False,
                        "acp_pid": 4321,
                        "conversation_id": "conv_1",
                        "last_error": None,
                        "mcps": [],
                    },
                },
            )
        if path == "/api/mcps/runtime":
            return httpx.Response(200, json={"items": [], "total": 0})
        if path == "/api/mcps/reconnect":
            return httpx.Response(
                200,
                json={
                    "name": body["name"],
                    "interrupt": body["interrupt"],
                    "only_running": body["only_running"],
                    "reconnected_ids": ["agt_1"],
                    "resumed_ids": [],
                    "skipped_running_ids": [],
                    "skipped_closed_ids": [],
                    "failed": [],
                    "results": [],
                    "runtime": {"items": [], "total": 0},
                },
            )
        if path == "/api/agents/agt_1/compact":
            return httpx.Response(
                200,
                json={
                    "agent_id": "agt_1",
                    "session_id": "ses_1",
                    "compact_id": "cmp_1",
                    "status": "completed",
                    "timed_out": False,
                    "checkpoint": None,
                },
            )
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": path}})

    async with HubClient("http://hub.local", transport=httpx.MockTransport(_handler)) as client:
        mcps = await client.get_agent_mcps("agt_1")
        assert mcps.acp_pid == 1234

        started = await client.start_agent_mcp("agt_1", name="ppwiki", interrupt=True, source="mcp")
        assert started.action == McpActionKind.START and started.mcp_name == "ppwiki"

        stopped = await client.stop_agent_mcp("agt_1", name="ppwiki", source="cli")
        assert stopped.action == McpActionKind.STOP

        reconnected = await client.reconnect_agent_mcp("agt_1", name=None, source="mcp")
        assert reconnected.action == McpActionKind.RECONNECT and reconnected.mcp_name is None

        runtime = await client.get_mcps_runtime(cwd="/repo", name="ppwiki")
        assert runtime.total == 0

        batch = await client.batch_reconnect_mcp(
            name="ppwiki", interrupt=True, only_running=True, project_id="prj_1", source="cli"
        )
        assert batch.reconnected_ids == ["agt_1"]

        cmp_async = await client.compact_session("agt_1", focus="keep api", wait=False)
        assert cmp_async.compact_id == "cmp_1"

        cmp_wait = await client.compact_session("agt_1", wait=True, timeout_sec=90.0)
        assert cmp_wait.compact_id == "cmp_1"

    assert [r["read_timeout"] for r in recorded] == [
        30.0,   # get_agent_mcps
        60.0,   # start_agent_mcp
        60.0,   # stop_agent_mcp
        60.0,   # reconnect_agent_mcp
        30.0,   # get_mcps_runtime
        180.0,  # batch_reconnect_mcp
        30.0,   # compact_session(wait=False)
        120.0,  # compact_session(wait=True, timeout_sec=90.0 -> 90 + 30)
    ]
    assert recorded[4]["params"] == {"cwd": "/repo", "name": "ppwiki"}
    assert recorded[5]["body"] == {
        "name": "ppwiki",
        "interrupt": True,
        "only_running": True,
        "project_id": "prj_1",
        "source": "cli",
    }
