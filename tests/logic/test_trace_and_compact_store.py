"""Unit tests for S1: trace projection, compact prompts, v2->v3 migration & compact store."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from agy_hub.logic.compact_prompt import (
    FALLBACK_PROMPT_MAX_CHARS,
    build_compact_prompt,
    build_fallback_compact_prompt,
    build_seeded_prompt,
    estimate_tokens,
)
from agy_hub.logic.migrations import (
    SCHEMA_VERSION,
    V2_SCHEMA_VERSION,
    V3_SCHEMA_VERSION,
    migrate_to_v2,
    migrate_to_v3,
    migrate_to_v4,
    migrate_to_v5,
)
from agy_hub.logic.models import (
    AgentStatus,
    CompactCheckpoint,
    CompactSessionRequest,
    CompactStatus,
    ErrorDetail,
    HubError,
    Origin,
    ThinkingBlock,
    TokenUsage,
    ToolCallRecord,
    ToolCallStatus,
    TraceMode,
    Turn,
    TurnStatus,
    build_wait_command,
    utc_now_iso,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_hub.logic.trace_projection import (
    project_turn,
    project_turns,
    summarize_tool_call,
    utf8_byte_size,
)
from agy_sdk.catalog import DEFAULT_MODEL


def _make_turn(
    turn_id: str,
    *,
    agent_id: str = "agt_1",
    session_id: str = "ses_1",
    status: TurnStatus = TurnStatus.COMPLETED,
    user_prompt: str = "检查模块结构",
    assistant_markdown: str = "已完成检查。",
    thinking: list[ThinkingBlock] | None = None,
    tool_calls: list[ToolCallRecord] | None = None,
    error_detail: ErrorDetail | None = None,
) -> Turn:
    now = utc_now_iso()
    return Turn(
        turn_id=turn_id,
        agent_id=agent_id,
        session_id=session_id,
        source=Origin.HUMAN,
        status=status,
        created_at=now,
        finished_at=None if status == TurnStatus.RUNNING else now,
        duration_ms=1200,
        wait_command=build_wait_command(agent_id, turn_id),
        user_prompt=user_prompt,
        thinking=thinking if thinking is not None else [],
        tool_calls=tool_calls if tool_calls is not None else [],
        assistant_markdown=assistant_markdown,
        error_detail=error_detail,
    )


def test_trace_projection_modes_utf8_sizes_running_preservation_and_payload_drop() -> None:
    # 1. Tool argument summarizer across priority keys, fallback JSON, plain text & truncation
    assert summarize_tool_call("read_file", '{"path": "src/agy_hub/api/app.py"}') == (
        "src/agy_hub/api/app.py"
    )
    assert summarize_tool_call("run_command", '{"CommandLine": "uv run pytest -q"}') == (
        "uv run pytest -q"
    )
    assert summarize_tool_call("custom_tool", '{"foo": "bar"}') == "bar"
    assert summarize_tool_call("raw_tool", "plain   multi\nline  text") == "plain multi line text"
    long_summary = summarize_tool_call("raw_tool", "x" * 120, max_len=20)
    assert len(long_summary) == 21 and long_summary.endswith("…")
    assert summarize_tool_call("empty_tool", "   ") == ""

    # 2. Summary vs Full vs None projection with multi-byte UTF-8 CJK sizing
    th_text = "分析中文路径与思考过程内容" * 10
    tc_args = json.dumps({"path": "src/agy_hub/web/ui/workspace.js", "line": 42})
    tc_out = "输出日志内容\n" * 400
    expected_th_bytes = utf8_byte_size(th_text)
    expected_tc_bytes = utf8_byte_size(tc_args, tc_out)
    assert expected_th_bytes > len(th_text)  # Multi-byte UTF-8 verified

    completed_turn = _make_turn(
        "trn_done",
        status=TurnStatus.COMPLETED,
        thinking=[
            ThinkingBlock(id="th_1", summary="分析中", content=th_text, duration_ms=500),
            ThinkingBlock(id="th_empty", summary="空思考", content="", duration_ms=0),
        ],
        tool_calls=[
            ToolCallRecord(
                id="tc_1",
                tool_name="read_file",
                status=ToolCallStatus.OK,
                duration_ms=120,
                args=tc_args,
                output=tc_out,
            ),
            ToolCallRecord(
                id="tc_empty",
                tool_name="ping",
                status=ToolCallStatus.ERROR,
                duration_ms=50,
                args="",
                output="",
            ),
        ],
    )

    summary_turn = project_turn(completed_turn, TraceMode.SUMMARY)
    # Input turn MUST NOT be mutated
    assert completed_turn.thinking[0].content == th_text
    assert completed_turn.tool_calls[0].output == tc_out

    assert summary_turn.thinking[0].content == ""
    assert summary_turn.thinking[0].size_bytes == expected_th_bytes
    assert summary_turn.thinking[0].detail_loaded is False
    assert summary_turn.thinking[1].size_bytes == 0
    assert summary_turn.thinking[1].detail_loaded is True

    assert summary_turn.tool_calls[0].args == ""
    assert summary_turn.tool_calls[0].output == ""
    assert summary_turn.tool_calls[0].summary == "src/agy_hub/web/ui/workspace.js"
    assert summary_turn.tool_calls[0].size_bytes == expected_tc_bytes
    assert summary_turn.tool_calls[0].detail_loaded is False
    assert summary_turn.tool_calls[1].size_bytes == 0
    assert summary_turn.tool_calls[1].detail_loaded is True

    # FULL mode keeps full bodies AND populates size_bytes + summary + detail_loaded=True
    full_turn = project_turn(completed_turn, TraceMode.FULL)
    assert full_turn.thinking[0].content == th_text
    assert full_turn.thinking[0].size_bytes == expected_th_bytes
    assert full_turn.thinking[0].detail_loaded is True
    assert full_turn.tool_calls[0].args == tc_args
    assert full_turn.tool_calls[0].output == tc_out
    assert full_turn.tool_calls[0].summary == "src/agy_hub/web/ui/workspace.js"
    assert full_turn.tool_calls[0].size_bytes == expected_tc_bytes
    assert full_turn.tool_calls[0].detail_loaded is True

    # NONE mode removes all trace arrays
    none_turn = project_turn(completed_turn, TraceMode.NONE)
    assert none_turn.thinking == []
    assert none_turn.tool_calls == []

    # Active RUNNING turn retains live bodies even in SUMMARY mode
    running_turn = _make_turn(
        "trn_live",
        status=TurnStatus.RUNNING,
        thinking=[ThinkingBlock(id="th_r", summary="实时推理", content=th_text, streaming=True)],
        tool_calls=[
            ToolCallRecord(
                id="tc_r",
                tool_name="run_command",
                status=ToolCallStatus.RUNNING,
                args='{"command": "pytest -q"}',
                output="running...",
            )
        ],
    )
    projected_running = project_turn(running_turn, TraceMode.SUMMARY)
    assert projected_running.thinking[0].content == th_text
    assert projected_running.thinking[0].detail_loaded is True
    assert projected_running.thinking[0].size_bytes == expected_th_bytes
    assert projected_running.tool_calls[0].output == "running..."
    assert projected_running.tool_calls[0].summary == "pytest -q"
    assert projected_running.tool_calls[0].detail_loaded is True

    # 3. 15-turn heavy-trace session: latest 10 turns in SUMMARY drops serialized payload >= 90%
    heavy_turns = [
        _make_turn(
            f"trn_{i:02d}",
            user_prompt=f"请分析第 {i} 个模块的调用链与潜在风险",
            assistant_markdown=f"第 {i} 轮分析结论：接口与存储层边界清晰，已列出 3 处改动点。",
            thinking=[ThinkingBlock(id=f"th_{i}", summary="深度推理", content="思考详情" * 2000)],
            tool_calls=[
                ToolCallRecord(
                    id=f"tc_{i}",
                    tool_name="read_file",
                    status=ToolCallStatus.OK,
                    args=json.dumps({"path": f"src/module_{i}.py"}),
                    output=("line content payload " * 6000),
                )
            ],
        )
        for i in range(1, 16)
    ]
    full_bytes = len(
        json.dumps([t.model_dump(mode="json") for t in heavy_turns], ensure_ascii=False).encode(
            "utf-8"
        )
    )
    latest_10_summary = project_turns(heavy_turns[-10:], TraceMode.SUMMARY)
    summary_bytes = len(
        json.dumps(
            [t.model_dump(mode="json") for t in latest_10_summary], ensure_ascii=False
        ).encode("utf-8")
    )
    reduction_ratio = 1.0 - (summary_bytes / full_bytes)
    assert reduction_ratio >= 0.90, f"Expected >= 90% payload drop, got {reduction_ratio:.2%}"


def test_compact_prompt_builders_tool_ban_fallback_budget_and_seed_wrapper() -> None:
    # 1. In-session prompt explicitly forbids tool usage and embeds focus when provided
    base_prompt = build_compact_prompt()
    assert "严禁调用任何工具" in base_prompt
    assert "用户指定优先保留侧重点" not in base_prompt

    focused_prompt = build_compact_prompt(focus="  保留接口契约与未完成子任务  ")
    assert "严禁调用任何工具" in focused_prompt
    assert "保留接口契约与未完成子任务" in focused_prompt

    # 2. Fallback prompt includes prior summary + brief tool summary, excludes raw output/thinking
    turns = [
        _make_turn(
            f"trn_{i:02d}",
            user_prompt=f"问题 {i}: 检查路由接线",
            assistant_markdown=f"结论 {i}: 路由已核对。",
            thinking=[ThinkingBlock(id=f"th_{i}", summary="内部思考", content=f"SECRET_THINK_{i}")],
            tool_calls=[
                ToolCallRecord(
                    id=f"tc_{i}",
                    tool_name="read_file",
                    status=ToolCallStatus.OK,
                    args=json.dumps({"path": f"src/file_{i}.py"}),
                    output=f"RAW_SECRET_OUTPUT_{i}" * 200,
                )
            ],
        )
        for i in range(1, 6)
    ]
    fb_prompt = build_fallback_compact_prompt(
        turns,
        prior_summary="既有压缩结论：v3 方案锁定。",
        focus="保留回退边界",
    )
    assert "严禁调用任何工具" in fb_prompt
    assert "既有压缩结论：v3 方案锁定。" in fb_prompt
    assert "保留回退边界" in fb_prompt
    assert "src/file_5.py" in fb_prompt
    assert "RAW_SECRET_OUTPUT_5" not in fb_prompt
    assert "SECRET_THINK_5" not in fb_prompt

    # 3. Hard character budget enforcement (both tight budget and > 120K default limit)
    tight = build_fallback_compact_prompt(
        turns, prior_summary="历史摘要" * 100, max_chars=1200
    )
    assert len(tight) <= 1200
    assert "问题 5" in tight  # Prioritizes newest turn over oldest

    oversized_turns = [
        _make_turn(
            f"trn_big_{i}",
            user_prompt=f"大轮次 {i}",
            assistant_markdown=("正文" * 20_000) + f" END_MARKER_{i}",
        )
        for i in range(1, 6)
    ]
    bounded = build_fallback_compact_prompt(oversized_turns)
    assert len(bounded) <= FALLBACK_PROMPT_MAX_CHARS
    assert "END_MARKER_5" in bounded

    # 4. Seed prompt wrapper & token estimator
    seeded = build_seeded_prompt("## 摘要\n- 关键结论", "继续下一步")
    assert "<compacted_context_summary>" in seeded
    assert "## 摘要" in seeded
    assert seeded.endswith("继续下一步")
    assert build_seeded_prompt("   ", "原始问题") == "原始问题"

    assert estimate_tokens("") == 0
    assert estimate_tokens("   ") == 0
    assert estimate_tokens("hello world") >= 1
    assert estimate_tokens("中文压缩摘要测试") > estimate_tokens("ascii")

    # 5. Request/status model constraints
    req = CompactSessionRequest(focus="  保留契约  ")
    assert req.focus == "保留契约"
    assert CompactSessionRequest(focus="   ").focus is None
    with pytest.raises(ValidationError):
        CompactSessionRequest.model_validate({"unknown_field": 1})
    assert {s.value for s in CompactStatus} == {"running", "completed", "cancelled"}


def test_v2_to_v3_lossless_migration_index_idempotency_and_v2_no_downgrade(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "existing_v2.db"
    proj_dir = tmp_path / "workspace_v2"
    proj_dir.mkdir()
    now = utc_now_iso()

    # Construct an authentic schema v2 DB (user_version=2, NO v3 column/table)
    raw = sqlite3.connect(str(db_path))
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON;")
    migrate_to_v2(raw)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == V2_SCHEMA_VERSION
    raw.execute(
        "INSERT INTO projects (project_id, name, cwd, created_at, updated_at) "
        "VALUES ('prj_v2', 'V2 Proj', ?, ?, ?)",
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
            'agt_v2', 'prj_v2', 'ses_v2', 'V2 Agent', ?, 'idle', ?,
            NULL, '自定义', 1, '', '["read_file"]', 0, '[]', '[]',
            NULL, 'Ready', 0, ?, ?, 'human'
        )
        """,
        (str(proj_dir), DEFAULT_MODEL, now, now),
    )
    raw.execute(
        """
        INSERT INTO sessions (
            session_id, agent_id, agy_session_id, title,
            token_usage_json, created_at, last_activity_at
        ) VALUES (
            'ses_v2', 'agt_v2', 'agy_v2_conv', '存量对话',
            '{"input":2400,"output":600,"thinking":100,"limit":200000}', ?, ?
        )
        """,
        (now, now),
    )
    raw.execute(
        """
        INSERT INTO turns (
            turn_id, agent_id, session_id, source, status, created_at, finished_at,
            duration_ms, wait_command, user_prompt, thinking_json, tool_calls_json,
            assistant_markdown, error_detail_json, token_delta_json
        ) VALUES (
            'trn_v2_1', 'agt_v2', 'ses_v2', 'human', 'completed', ?, ?,
            150, 'agy-agent wait agt_v2 --turn trn_v2_1', '存量问题', '[]', '[]',
            '存量回复', NULL, '{"input":100,"output":50,"thinking":0}'
        )
        """,
        (now, now),
    )
    raw.commit()
    raw.close()

    # Opening SQLiteStore triggers lossless v2 -> v3 migration
    store = SQLiteStore(db_path)

    chk = sqlite3.connect(str(db_path))
    chk.execute("PRAGMA foreign_keys = ON;")
    assert V3_SCHEMA_VERSION == 3
    assert chk.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 5
    assert chk.execute("PRAGMA foreign_key_check").fetchall() == []

    ses_cols = {r[1] for r in chk.execute("PRAGMA table_info(sessions)").fetchall()}
    assert "pending_compact_summary" in ses_cols

    cmp_cols = {r[1] for r in chk.execute("PRAGMA table_info(session_compacts)").fetchall()}
    assert cmp_cols == {
        "compact_id",
        "agent_id",
        "session_id",
        "after_turn_id",
        "covered_turns",
        "focus",
        "tokens_before",
        "tokens_after",
        "summary_markdown",
        "created_at",
    }

    # Verify FKs: cascades on agents & sessions, NO FK on turns (protects delete_session order)
    fk_targets = {
        (str(r[2]), str(r[6]).upper())
        for r in chk.execute("PRAGMA foreign_key_list(session_compacts)").fetchall()
    }
    assert ("agents", "CASCADE") in fk_targets
    assert ("sessions", "CASCADE") in fk_targets
    assert all(target != "turns" for target, _ in fk_targets)

    # Verify exact index columns: (session_id, created_at)
    idx_rows = chk.execute("PRAGMA index_info('idx_session_compacts_session')").fetchall()
    idx_cols = [str(r[2]) for r in idx_rows]
    assert idx_cols == ["session_id", "created_at"]
    chk.close()

    # Pre-existing v2 data preserved losslessly
    agt = store.get_agent("agt_v2")
    assert agt is not None and agt.conversation_id == "agy_v2_conv"
    assert agt.token_usage == TokenUsage(input=2400, output=600, thinking=100, limit=200000)
    assert store.get_pending_compact_summary("ses_v2") == ""
    assert [t.turn_id for t in store.list_turns("agt_v2")] == ["trn_v2_1"]

    # Calling older migrations directly on a v5 DB MUST NOT downgrade user_version;
    # re-running migrate_to_v5 is idempotent.
    with store._tx() as conn:
        migrate_to_v2(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrate_to_v3(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrate_to_v4(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrate_to_v5(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_cursor_pagination_window_compacts_atomic_commit_and_cascade_delete(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "compacts.db")
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()

    agt = store.create_agent(
        agent_id="agt_cmp",
        name="Compact Store Agent",
        cwd=str(proj_dir),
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
    ses1_id = agt.active_session_id
    assert ses1_id is not None

    # Create turns 1..5 -> commit compact #1
    for i in range(1, 6):
        store.create_turn(
            _make_turn(f"trn_{i:02d}", agent_id=agt.agent_id, session_id=ses1_id)
        )
    store.update_agent_runtime(
        agt.agent_id,
        status=AgentStatus.RUNNING,
        conversation_id="agy_old_1",
        set_conversation_id=True,
        token_usage=TokenUsage(input=80_000, output=4_000, thinking=1_000, limit=200_000),
    )

    st_before_1 = store.get_session_compact_state(agt.agent_id, ses1_id)
    assert st_before_1.total_turns == 5
    assert st_before_1.uncovered_turns == 5
    assert st_before_1.latest_turn_id == "trn_05"
    assert st_before_1.last_compact is None

    cmp1 = CompactCheckpoint(
        compact_id="cmp_01",
        agent_id=agt.agent_id,
        session_id=ses1_id,
        after_turn_id="trn_05",
        covered_turns=5,
        focus="第一阶段契约",
        tokens_before=85_000,
        tokens_after=1_200,
        summary_markdown="## 第一阶段摘要\n- 覆盖前 5 轮",
        created_at=utc_now_iso(),
    )
    saved1, count1, agt_after_1 = store.commit_session_compact(
        checkpoint=cmp1,
        pending_compact_summary=cmp1.summary_markdown,
        new_token_usage=TokenUsage(input=1_200, output=0, thinking=0, limit=200_000),
        active_step="上下文已压缩，新上下文就绪",
    )
    assert saved1.compact_id == "cmp_01" and count1 == 1
    assert agt_after_1.status == AgentStatus.IDLE
    assert agt_after_1.conversation_id is None
    assert agt_after_1.token_usage == TokenUsage(input=1_200, output=0, thinking=0, limit=200_000)
    assert store.get_pending_compact_summary(ses1_id) == cmp1.summary_markdown

    # Immediately after compact #1: uncovered_turns == 0; clearing seed is one-shot
    st_after_1 = store.get_session_compact_state(agt.agent_id, ses1_id)
    assert st_after_1.uncovered_turns == 0
    assert st_after_1.last_compact is not None and st_after_1.last_compact.compact_id == "cmp_01"
    assert store.clear_pending_compact_summary(ses1_id) is True
    assert store.clear_pending_compact_summary(ses1_id) is False
    assert store.get_pending_compact_summary(ses1_id) == ""

    # Create turns 6..10 -> verify get_uncovered_turns -> commit compact #2 -> create turns 11..15
    for i in range(6, 11):
        store.create_turn(
            _make_turn(f"trn_{i:02d}", agent_id=agt.agent_id, session_id=ses1_id)
        )
    prev_cmp, uncovered = store.get_uncovered_turns(agt.agent_id, ses1_id)
    assert prev_cmp is not None and prev_cmp.compact_id == "cmp_01"
    assert [t.turn_id for t in uncovered] == ["trn_06", "trn_07", "trn_08", "trn_09", "trn_10"]

    cmp2 = CompactCheckpoint(
        compact_id="cmp_02",
        agent_id=agt.agent_id,
        session_id=ses1_id,
        after_turn_id="trn_10",
        covered_turns=5,
        focus="第二阶段路由",
        tokens_before=92_000,
        tokens_after=1_500,
        summary_markdown="## 第二阶段摘要\n- 覆盖 6-10 轮",
        created_at=utc_now_iso(),
    )
    _saved2, count2, _agt_after_2 = store.commit_session_compact(
        checkpoint=cmp2,
        pending_compact_summary=cmp2.summary_markdown,
        new_token_usage=TokenUsage(input=1_500, output=0, thinking=0, limit=200_000),
        active_step="上下文已压缩，新上下文就绪",
    )
    assert count2 == 2
    for i in range(11, 16):
        store.create_turn(
            _make_turn(f"trn_{i:02d}", agent_id=agt.agent_id, session_id=ses1_id)
        )

    # SessionSummary exposes compact_count == 2
    ses1_summary = store.get_session(agt.agent_id, ses1_id)
    assert ses1_summary is not None and ses1_summary.compact_count == 2

    # Cursor pagination walks 15 turns in 3 pages of 5 with exact remaining_turns & compact windows
    page1 = store.list_turns_page(agt.agent_id, session_id=ses1_id, limit=5)
    assert [t.turn_id for t in page1.turns] == ["trn_11", "trn_12", "trn_13", "trn_14", "trn_15"]
    assert page1.total_turns == 15
    assert page1.remaining_turns == 10
    assert page1.has_more is True
    assert page1.oldest_turn_id == "trn_11"
    assert [c.compact_id for c in page1.compacts] == ["cmp_02"]

    page2 = store.list_turns_page(
        agt.agent_id, session_id=ses1_id, limit=5, before_turn_id=page1.oldest_turn_id
    )
    assert [t.turn_id for t in page2.turns] == ["trn_06", "trn_07", "trn_08", "trn_09", "trn_10"]
    assert page2.remaining_turns == 5
    assert page2.has_more is True
    assert page2.oldest_turn_id == "trn_06"
    assert [c.compact_id for c in page2.compacts] == ["cmp_01", "cmp_02"]

    page3 = store.list_turns_page(
        agt.agent_id, session_id=ses1_id, limit=5, before_turn_id=page2.oldest_turn_id
    )
    assert [t.turn_id for t in page3.turns] == ["trn_01", "trn_02", "trn_03", "trn_04", "trn_05"]
    assert page3.remaining_turns == 0
    assert page3.has_more is False
    assert page3.oldest_turn_id == "trn_01"
    assert [c.compact_id for c in page3.compacts] == ["cmp_01"]

    # Cursor at very first turn returns empty page cleanly
    page4 = store.list_turns_page(
        agt.agent_id, session_id=ses1_id, limit=5, before_turn_id=page3.oldest_turn_id
    )
    assert page4.turns == []
    assert page4.remaining_turns == 0
    assert page4.has_more is False
    assert page4.oldest_turn_id is None

    # Invalid / cross-session before_turn_id fails loud with 404 TURN_NOT_FOUND
    ses2 = store.create_session(agent_id=agt.agent_id, title="Second", activate=True)
    with pytest.raises(HubError) as missing_cursor:
        store.list_turns_page(agt.agent_id, session_id=ses2.session_id, before_turn_id="trn_11")
    assert missing_cursor.value.code == "TURN_NOT_FOUND"
    assert missing_cursor.value.status_code == 404

    # Deleting inactive compacted session removes turns first then sessions -> cascades compacts!
    assert len(store.list_session_compacts(agt.agent_id, session_id=ses1_id)) == 2
    assert store.delete_session(agt.agent_id, ses1_id) is True
    assert store.list_session_compacts(agt.agent_id, session_id=ses1_id) == []
