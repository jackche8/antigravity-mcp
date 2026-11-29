"""Unit tests for SQLiteStore (WAL, FK cascades, startup recovery) and EventBus ordering."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    AgentStatus,
    HubError,
    HubEvent,
    McpCatalogRef,
    McpCatalogSource,
    McpServerStored,
    McpTransport,
    Origin,
    SystemPromptMode,
    ThinkingBlock,
    ToolCallRecord,
    ToolCallStatus,
    Turn,
    TurnStatus,
    build_wait_command,
    utc_now_iso,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.catalog import DEFAULT_MODEL


def test_sqlite_store_fk_cascades_unique_presets_and_seed_once(tmp_path: Path) -> None:
    db_path = tmp_path / "hub.db"
    store = SQLiteStore(db_path)

    # WAL mode & FK enabled
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
    conn.close()

    # Seed starter presets exactly once; deleting all must NOT resurrect on restart
    seeded = store.seed_default_presets_if_empty()
    assert len(seeded) == 3
    assert store.seed_default_presets_if_empty() == []
    for p in seeded:
        assert store.delete_preset(p.preset_id) is True
    assert store.list_presets() == []
    assert store.seed_default_presets_if_empty() == []

    # Create preset + duplicate name conflict (UNIQUE -> 409)
    preset = store.create_preset(
        preset_id="preset_custom",
        name="Security Auditor",
        description="Checks boundaries",
        model=DEFAULT_MODEL,
        system_prompt="Audit carefully",
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[
            McpServerStored(
                name="vault",
                transport=McpTransport.HTTP,
                url="https://vault.local/mcp",
                headers={"X-Token": "raw-secret-never-public"},
            )
        ],
        created_by=Origin.MCP,
    )
    assert preset.created_by == Origin.MCP
    assert preset.mcp_servers[0].header_keys == ["X-Token"]
    assert "raw-secret-never-public" not in preset.model_dump_json()

    with pytest.raises(HubError) as dup_exc:
        store.create_preset(
            preset_id="preset_dup",
            name="Security Auditor",
            description="",
            model=DEFAULT_MODEL,
            system_prompt="",
            inherit_mcp=False,
            catalog_refs=[],
            mcp_servers=[],
            created_by=Origin.HUMAN,
        )
    assert dup_exc.value.code == "PRESET_NAME_CONFLICT"
    assert dup_exc.value.status_code == 409

    # Create agent referencing preset + turn + event
    agent = store.create_agent(
        agent_id="agt_1",
        name="Auditor #1",
        cwd=str(tmp_path),
        model=DEFAULT_MODEL,
        preset_id=preset.preset_id,
        preset_name=preset.name,
        system_prompt="Audit carefully",
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[
            McpServerStored(
                name="cli_srv",
                transport=McpTransport.STDIO,
                command="uvx",
                env={"API_KEY": "agent-secret-xyz"},
            )
        ],
        created_by=Origin.MCP,
        active_step="Ready",
    )
    assert "agent-secret-xyz" not in agent.model_dump_json()
    assert agent.project_id
    assert agent.active_session_id is not None
    assert agent.last_called_by is None
    with_sec = store.get_agent_with_secrets("agt_1")
    assert with_sec is not None
    assert with_sec.stored_mcp_servers[0].env == {"API_KEY": "agent-secret-xyz"}

    turn = Turn(
        turn_id="trn_1",
        agent_id="agt_1",
        source=Origin.MCP,
        status=TurnStatus.COMPLETED,
        created_at=utc_now_iso(),
        finished_at=utc_now_iso(),
        duration_ms=100,
        wait_command=build_wait_command("agt_1", "trn_1"),
        user_prompt="hi",
        assistant_markdown="hello",
    )
    created_turn = store.create_turn(turn)
    assert created_turn.session_id == agent.active_session_id
    ev = store.append_event(HubEvent(type="agent.created", agent_id="agt_1", payload={"ok": True}))
    assert ev.seq is not None and ev.seq >= 1

    # Deleting preset sets agents.preset_id -> NULL (ON DELETE SET NULL)
    assert store.delete_preset(preset.preset_id) is True
    after_preset_del = store.get_agent("agt_1")
    assert after_preset_del is not None
    assert after_preset_del.preset_id is None

    # Deleting agent cascades to sessions, turns & events (ON DELETE CASCADE, no circular FK lock)
    assert store.delete_agent("agt_1") is True
    assert store.get_turn("agt_1", "trn_1") is None
    assert store.list_sessions("agt_1") == []
    assert store.list_events_after(0, agent_id="agt_1") == []


def test_sqlite_recover_running_on_startup_closes_turns_tools_and_thinking(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "recover.db")
    store.create_agent(
        agent_id="agt_run",
        name="Runner",
        cwd=str(tmp_path),
        model=DEFAULT_MODEL,
        preset_id=None,
        preset_name="自定义",
        system_prompt="",
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[],
        created_by=Origin.HUMAN,
        active_step="Running tool",
    )
    store.update_agent_runtime(
        "agt_run",
        status=AgentStatus.RUNNING,
        active_turn_id="trn_orphan",
        set_active_turn_id=True,
        elapsed_ms=4200,
    )
    store.create_turn(
        Turn(
            turn_id="trn_orphan",
            agent_id="agt_run",
            source=Origin.HUMAN,
            status=TurnStatus.RUNNING,
            created_at=utc_now_iso(),
            wait_command=build_wait_command("agt_run", "trn_orphan"),
            user_prompt="long command",
            thinking=[
                ThinkingBlock(id="th_1", summary="plan", content="...", streaming=True),
            ],
            tool_calls=[
                ToolCallRecord(
                    id="tc_1",
                    tool_name="run_command",
                    status=ToolCallStatus.RUNNING,
                    args="{}",
                    output="partial line",
                )
            ],
        )
    )

    events = store.recover_running_on_startup()
    assert len(events) == 1
    assert events[0].type == "turn.error"
    assert events[0].turn_id == "trn_orphan"

    recovered_turn = store.get_turn("agt_run", "trn_orphan")
    assert recovered_turn is not None
    assert recovered_turn.status == TurnStatus.ERROR
    assert recovered_turn.finished_at is not None
    assert recovered_turn.error_detail is not None
    assert recovered_turn.error_detail.code == "DAEMON_RESTARTED"
    assert recovered_turn.thinking[0].streaming is False
    assert recovered_turn.tool_calls[0].status == ToolCallStatus.ERROR
    assert "[守护进程重启中断]" in recovered_turn.tool_calls[0].output

    recovered_agent = store.get_agent("agt_run")
    assert recovered_agent is not None
    assert recovered_agent.status == AgentStatus.IDLE
    assert recovered_agent.active_turn_id is None
    assert recovered_agent.elapsed_ms == 0


async def test_event_bus_persist_before_publish_dedup_replay_and_overflow(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "events.db")
    bus = EventBus(store, subscriber_queue_size=2)

    ev1 = bus.publish_durable(HubEvent(type="preset.created", payload={"n": 1}))
    ev2 = bus.publish_durable(HubEvent(type="preset.created", payload={"n": 2}))
    assert ev1.seq is not None and ev2.seq == ev1.seq + 1

    # Reconnect from last_event_id=ev1.seq while a concurrent event publishes mid-query:
    # subscribe-before-query catches ev_concurrent AND seq dedup delivers it exactly once.
    orig_list_after = store.list_events_after
    concurrent_ev: list[HubEvent] = []

    def _list_with_concurrent_publish(
        last_seq: int, *, agent_id: str | None = None, limit: int = 500
    ) -> list[HubEvent]:
        ev_mid = bus.publish_durable(HubEvent(type="preset.created", payload={"n": 3}))
        concurrent_ev.append(ev_mid)
        return orig_list_after(last_seq, agent_id=agent_id, limit=limit)

    store.list_events_after = _list_with_concurrent_publish  # type: ignore[method-assign]
    stream = bus.subscribe(last_event_id=ev1.seq)
    first = await anext(stream)
    second = await anext(stream)
    store.list_events_after = orig_list_after  # type: ignore[method-assign]
    assert first.seq == ev2.seq
    assert second.seq == concurrent_ev[0].seq

    # Publish next live event while subscribed -> must arrive cleanly without duplicating ev_mid
    ev4 = bus.publish_durable(HubEvent(type="preset.created", payload={"n": 4}))
    third = await anext(stream)
    assert third.seq == ev4.seq

    # Overflow bounded queue (maxsize=2): 5 & 6 fill, 7 overflows -> resync_required,
    # 8 arrives BEFORE resync is consumed and MUST be dropped (not mixed behind resync).
    for idx in range(5, 9):
        bus.publish_durable(HubEvent(type="preset.created", payload={"n": idx}))

    overflow_ev = await anext(stream)
    assert overflow_ev.type == "stream.resync_required"
    assert overflow_ev.seq is None

    # After resync is consumed, next live event arrives cleanly (no stale idx=8/9 behind resync!)
    ev_after = bus.publish_durable(HubEvent(type="preset.created", payload={"n": 100}))
    resumed_ev = await anext(stream)
    assert resumed_ev.seq == ev_after.seq
    assert resumed_ev.payload == {"n": 100}
    await stream.aclose()
    assert bus.subscriber_count == 0

    # Verify subscriber_queue_size=1 under repeated overflow NEVER loses stream.resync_required
    bus_one = EventBus(store, subscriber_queue_size=1)
    assert ev_after.seq is not None
    stream_one = bus_one.subscribe(last_event_id=ev_after.seq - 1)
    assert (await anext(stream_one)).seq == ev_after.seq
    # Repeatedly overflow queue of size 1 without reading (4 publishes -> multiple overflows)
    for idx in range(202, 206):
        bus_one.publish_durable(HubEvent(type="preset.created", payload={"n": idx}))
    ev_resync_one = await anext(stream_one)
    assert ev_resync_one.type == "stream.resync_required"
    assert ev_resync_one.seq is None
    e_fresh = bus_one.publish_durable(HubEvent(type="preset.created", payload={"n": 299}))
    assert (await anext(stream_one)).seq == e_fresh.seq
    await stream_one.aclose()
    assert bus_one.subscriber_count == 0


def test_sqlite_store_last_called_by_projection(tmp_path: Path) -> None:
    """AgentSummary.last_called_by tracks latest turns.source with zero DB migration."""
    store = SQLiteStore(tmp_path / "last_caller.db")
    created = store.create_agent(
        agent_id="agt_lc",
        name="Caller Tracker",
        cwd=str(tmp_path),
        model=DEFAULT_MODEL,
        preset_id=None,
        preset_name="自定义",
        system_prompt="",
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[],
        created_by=Origin.HUMAN,
        active_step="Ready",
    )
    assert created.last_called_by is None
    assert created.active_session_id is not None

    for idx, src in enumerate((Origin.MCP, Origin.HUMAN, Origin.CLI), start=1):
        store.create_turn(
            Turn(
                turn_id=f"trn_{idx}",
                agent_id="agt_lc",
                session_id=created.active_session_id,
                source=src,
                status=TurnStatus.COMPLETED,
                created_at=utc_now_iso(),
                wait_command=build_wait_command("agt_lc", f"trn_{idx}"),
                user_prompt=f"hello {src.value}",
            )
        )
        refreshed = store.get_agent("agt_lc")
        assert refreshed is not None
        assert refreshed.last_called_by == src
        listed = store.list_agents(cwd=str(tmp_path))
        assert listed[0].last_called_by == src


def test_sqlite_store_mcp_state_persistence_and_legacy_catalog_refs(tmp_path: Path) -> None:
    """update_agent_mcp_state persists all 3 mount layers across restart & reads legacy refs."""
    db_path = tmp_path / "mcp_state.db"
    store = SQLiteStore(db_path)

    created = store.create_agent(
        agent_id="agt_mcp_state",
        name="MCP Persistence",
        cwd=str(tmp_path),
        model=DEFAULT_MODEL,
        preset_id=None,
        preset_name="自定义",
        system_prompt="",
        inherit_mcp=True,
        catalog_refs=[
            McpCatalogRef(name="codegraph", source=McpCatalogSource.GLOBAL, enabled=True)
        ],
        mcp_servers=[
            McpServerStored(
                name="custom_api",
                transport=McpTransport.HTTP,
                url="https://api.example/mcp",
                headers={"Authorization": "Bearer secret"},
                enabled=True,
            )
        ],
        created_by=Origin.HUMAN,
        active_step="Ready",
        disabled_inherited_mcps=["ppwiki", "ppwiki", "  "],
    )
    assert created.disabled_inherited_mcps == ["ppwiki"]

    # update_agent_config preserves disabled_inherited_mcps when omitted (None)
    renamed = store.update_agent_config(
        "agt_mcp_state",
        name="MCP Persistence Renamed",
        model=DEFAULT_MODEL,
        system_prompt="",
        inherit_mcp=True,
        catalog_refs=created.catalog_refs,
        mcp_servers=[
            McpServerStored(
                name="custom_api",
                transport=McpTransport.HTTP,
                url="https://api.example/mcp",
                headers={"Authorization": "Bearer secret"},
                enabled=True,
            )
        ],
    )
    assert renamed is not None
    assert renamed.disabled_inherited_mcps == ["ppwiki"]

    # update_agent_mcp_state persists stopped catalog, stopped custom, and disabled inherited
    updated = store.update_agent_mcp_state(
        "agt_mcp_state",
        catalog_refs=[
            McpCatalogRef(name="codegraph", source=McpCatalogSource.GLOBAL, enabled=False)
        ],
        mcp_servers=[
            McpServerStored(
                name="custom_api",
                transport=McpTransport.HTTP,
                url="https://api.example/mcp",
                headers={"Authorization": "Bearer secret"},
                enabled=False,
            )
        ],
        disabled_inherited_mcps=["ppwiki", "legacy_ws"],
    )
    assert updated is not None
    assert updated.catalog_refs[0].enabled is False
    assert updated.mcp_servers[0].enabled is False
    assert updated.disabled_inherited_mcps == ["ppwiki", "legacy_ws"]

    # Reopen store from disk -> state survives restart and secrets remain intact
    reopened = SQLiteStore(db_path)
    rec = reopened.get_agent_with_secrets("agt_mcp_state")
    assert rec is not None
    assert rec.summary.catalog_refs[0].enabled is False
    assert rec.summary.mcp_servers[0].enabled is False
    assert rec.stored_mcp_servers[0].headers == {"Authorization": "Bearer secret"}
    assert rec.summary.disabled_inherited_mcps == ["ppwiki", "legacy_ws"]

    # Legacy catalog_refs_json without "enabled" field deserializes to enabled=True
    with reopened._tx() as conn:
        conn.execute(
            "UPDATE agents SET catalog_refs_json = ? WHERE agent_id = ?",
            ('[{"name":"codegraph","source":"global"}]', "agt_mcp_state"),
        )
    legacy_read = reopened.get_agent("agt_mcp_state")
    assert legacy_read is not None
    assert legacy_read.catalog_refs == [
        McpCatalogRef(name="codegraph", source=McpCatalogSource.GLOBAL, enabled=True)
    ]
    assert reopened.update_agent_mcp_state(
        "agt_missing", catalog_refs=[], mcp_servers=[], disabled_inherited_mcps=[]
    ) is None


def test_sqlite_store_system_prompt_mode_roundtrip_and_invalid_value(tmp_path: Path) -> None:
    db_path = tmp_path / "settings.db"
    store = SQLiteStore(db_path)

    assert store.get_system_prompt_mode() is SystemPromptMode.APPEND

    store.set_system_prompt_mode(SystemPromptMode.REPLACE)
    assert store.get_system_prompt_mode() is SystemPromptMode.REPLACE

    reopened = SQLiteStore(db_path)
    assert reopened.get_system_prompt_mode() is SystemPromptMode.REPLACE

    reopened.set_system_prompt_mode(SystemPromptMode.APPEND)
    assert reopened.get_system_prompt_mode() is SystemPromptMode.APPEND

    # Corrupt stored value fails loud with 500 INVALID_STORED_SETTING
    with reopened._tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta_flags(key, value) VALUES ('system_prompt_mode', 'bogus')"
        )
    with pytest.raises(HubError) as exc_info:
        reopened.get_system_prompt_mode()
    err = exc_info.value
    assert err.code == "INVALID_STORED_SETTING"
    assert err.status_code == 500
    assert err.details == {"received": "bogus", "expected": ["append", "replace"]}
