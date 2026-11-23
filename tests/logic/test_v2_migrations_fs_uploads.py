"""Unit tests for P2-1: v1->v2 SQLite migration, projects/sessions, fs_browser & upload_store."""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest
from pydantic import ValidationError

from agy_hub.config import HubConfig
from agy_hub.logic.fs_browser import list_directories
from agy_hub.logic.migrations import SCHEMA_VERSION, migrate_to_v2
from agy_hub.logic.models import (
    AgentStatus,
    CreateAgentRequest,
    DeleteProjectResponse,
    DeleteSessionResponse,
    EnsureProjectRequest,
    HubError,
    ModelsResponse,
    Origin,
    TokenUsage,
    Turn,
    TurnStatus,
    UpdateProjectRequest,
    UsageBucketModel,
    UsageResponse,
    UsageWindowModel,
    build_wait_command,
    utc_now_iso,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_hub.logic.upload_store import (
    MAX_UPLOAD_BYTES,
    UPLOAD_CHUNK_BYTES,
    UploadStore,
    sanitize_upload_filename,
)
from agy_sdk.catalog import DEFAULT_MODEL

_V1_SCHEMA_SQL = """
CREATE TABLE meta_flags (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE presets (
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
CREATE TABLE agents (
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
CREATE TABLE turns (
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
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    agent_id TEXT REFERENCES agents(agent_id) ON DELETE CASCADE,
    turn_id TEXT,
    timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
"""


def test_v1_to_v2_migration_lossless_deleted_cwd_idempotent_and_fk_check(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v1.db"
    live_proj = tmp_path / "live_proj"
    live_proj.mkdir()
    now = utc_now_iso()

    # Build authentic v1 database with a deleted historical directory & live turns
    raw = sqlite3.connect(str(db_path))
    raw.executescript(_V1_SCHEMA_SQL)
    raw.execute(
        """
        INSERT INTO agents VALUES (
            'agt_hist', 'Historical Agent', '/nonexistent/old/../deleted-proj/', 'idle', ?,
            NULL, '自定义', 1, '', '["read_file"]', 0, '[]', '[]',
            'agy_conv_legacy_1', NULL, 'Ready', 0, ?, ?, 'human',
            '{"input":1200,"output":340,"thinking":55,"limit":200000}'
        )
        """,
        (DEFAULT_MODEL, now, now),
    )
    raw.execute(
        """
        INSERT INTO agents VALUES (
            'agt_live', 'Live Agent', ?, 'idle', ?,
            NULL, '自定义', 1, '', '[]', 0, '[]', '[]',
            NULL, NULL, 'Ready', 0, ?, ?, 'mcp',
            '{"input":0,"output":0,"thinking":0,"limit":0}'
        )
        """,
        (str(live_proj), DEFAULT_MODEL, now, now),
    )
    raw.execute(
        """
        INSERT INTO turns VALUES (
            'trn_h1', 'agt_hist', 'human', 'completed', ?, ?, 150,
            'agy-agent wait agt_hist --turn trn_h1',
            '  帮我排查   历史迁移  遗留问题  ', '[]', '[]', '已排查完成', NULL,
            '{"input":800,"output":200,"thinking":30}'
        )
        """,
        (now, now),
    )
    raw.execute(
        """
        INSERT INTO turns VALUES (
            'trn_h2', 'agt_hist', 'human', 'completed', ?, ?, 90,
            'agy-agent wait agt_hist --turn trn_h2',
            '第二轮跟进', '[]', '[]', '第二轮完成', NULL,
            '{"input":400,"output":140,"thinking":25}'
        )
        """,
        (now, now),
    )
    raw.commit()
    raw.close()

    # Opening SQLiteStore migrates v1 -> v2 atomically without requiring deleted cwd to exist
    store = SQLiteStore(db_path)

    chk = sqlite3.connect(str(db_path))
    chk.execute("PRAGMA foreign_keys = ON;")
    assert chk.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert chk.execute("PRAGMA foreign_key_check").fetchall() == []
    agent_cols = {r[1] for r in chk.execute("PRAGMA table_info(agents)").fetchall()}
    assert "conversation_id" not in agent_cols
    assert "token_usage_json" not in agent_cols
    chk.close()

    # Deleted historical directory migrated cleanly via os.path.normpath
    hist = store.get_agent("agt_hist")
    assert hist is not None
    assert hist.cwd == "/nonexistent/deleted-proj"
    assert hist.project_id
    assert hist.active_session_id is not None
    assert hist.conversation_id == "agy_conv_legacy_1"
    assert hist.token_usage == TokenUsage(input=1200, output=340, thinking=55, limit=200000)

    hist_turns = store.list_turns("agt_hist")
    assert len(hist_turns) == 2
    assert all(t.session_id == hist.active_session_id for t in hist_turns)

    hist_sessions = store.list_sessions("agt_hist")
    assert len(hist_sessions) == 1
    assert hist_sessions[0].title == "帮我排查 历史迁移 遗留问题"
    assert hist_sessions[0].agy_session_id == "agy_conv_legacy_1"
    assert hist_sessions[0].turn_count == 2
    assert hist_sessions[0].is_active is True

    live_sessions = store.list_sessions("agt_live")
    assert len(live_sessions) == 1
    assert live_sessions[0].title == "新对话"

    # Trigger guards non-empty project deletion even on migrated DB
    with pytest.raises(HubError) as proj_err:
        store.delete_project(hist.project_id)
    assert proj_err.value.code == "PROJECT_NOT_EMPTY"
    assert proj_err.value.status_code == 409

    # Creating a brand-new agent on the migrated DB succeeds cleanly (no legacy NOT NULL breakage)
    created = store.create_agent(
        agent_id="agt_post_mig",
        name="Post Migration",
        cwd=str(live_proj),
        model=DEFAULT_MODEL,
        preset_id=None,
        preset_name="自定义",
        exclude_default_components=True,
        system_prompt="",
        tools=[],
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[],
        created_by=Origin.HUMAN,
        active_step="Ready",
    )
    assert created.project_id == store.get_agent("agt_live").project_id  # type: ignore[union-attr]

    # Idempotency: re-opening SQLiteStore & re-running migrate_to_v2 changes nothing
    store2 = SQLiteStore(db_path)
    with store2._tx() as conn:
        migrate_to_v2(conn)
    assert len(store2.list_projects()) == 2
    assert len(store2.list_sessions("agt_hist")) == 1
    assert store2.get_agent("agt_hist").active_session_id == hist.active_session_id  # type: ignore[union-attr]


def test_projects_sessions_single_source_and_atomic_delete(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "v2_fresh.db")
    proj_a_dir = tmp_path / "proj_a"
    proj_b_dir = tmp_path / "proj_b"
    proj_a_dir.mkdir()
    proj_b_dir.mkdir()

    # ensure_project creates once, never overwrites existing renamed project
    p1, created1 = store.ensure_project(cwd=str(proj_a_dir), name="Alpha")
    assert created1 is True and p1.name == "Alpha" and p1.agent_count == 0
    renamed = store.update_project(p1.project_id, name="Alpha Renamed")
    assert renamed is not None and renamed.name == "Alpha Renamed"
    p1_again, created2 = store.ensure_project(cwd=str(proj_a_dir), name="Overwrite Attempt")
    assert created2 is False and p1_again.name == "Alpha Renamed"

    # Empty project still appears in known_projects (single source = projects table)
    p2, created_p2 = store.ensure_project(cwd=str(proj_b_dir))
    assert created_p2 is True and p2.name == "proj_b"
    assert store.list_known_projects() == sorted([str(proj_a_dir), str(proj_b_dir)])

    # Create agent under p1; check live agent_count & running_count aggregation
    agt = store.create_agent(
        agent_id="agt_s1",
        name="Multi Session Agent",
        cwd=str(proj_a_dir),
        project_id=p1.project_id,
        model=DEFAULT_MODEL,
        preset_id=None,
        preset_name="自定义",
        exclude_default_components=True,
        system_prompt="",
        tools=["read_file"],
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[],
        created_by=Origin.HUMAN,
        active_step="Ready",
    )
    assert agt.project_id == p1.project_id
    assert agt.active_session_id is not None
    sid1 = agt.active_session_id

    store.update_agent_runtime(
        "agt_s1",
        status=AgentStatus.RUNNING,
        conversation_id="agy_sid_one",
        set_conversation_id=True,
        token_usage=TokenUsage(input=500, output=100, thinking=20, limit=200000),
    )
    p1_running = store.get_project(p1.project_id)
    assert p1_running is not None and p1_running.agent_count == 1 and p1_running.running_count == 1

    t1 = store.create_turn(
        Turn(
            turn_id="trn_s1_1",
            agent_id="agt_s1",
            source=Origin.HUMAN,
            status=TurnStatus.COMPLETED,
            created_at=utc_now_iso(),
            finished_at=utc_now_iso(),
            wait_command=build_wait_command("agt_s1", "trn_s1_1"),
            user_prompt="needle in session one",
            assistant_markdown="answer one",
        )
    )
    assert t1.session_id == sid1

    # Create & activate session 2 -> isolated turns, conversation_id=None, fresh usage
    ses2 = store.create_session(agent_id="agt_s1", title="Second Thread", activate=True)
    assert ses2.is_active is True and ses2.turn_count == 0
    agt_after = store.get_agent("agt_s1")
    assert agt_after is not None
    assert agt_after.active_session_id == ses2.session_id
    assert agt_after.conversation_id is None
    assert agt_after.token_usage == TokenUsage()
    assert store.list_turns("agt_s1") == []
    assert store.get_latest_turn("agt_s1") is None
    assert store.count_turns("agt_s1") == 0
    assert len(store.list_turns("agt_s1", session_id=sid1)) == 1

    # Search sessions by title and by turn prompt/markdown
    assert [s.session_id for s in store.list_sessions("agt_s1", q="needle")] == [sid1]
    assert [s.session_id for s in store.list_sessions("agt_s1", q="Second")] == [ses2.session_id]

    # Deleting active session fails 409 SESSION_ACTIVE; deleting inactive removes session + turns
    with pytest.raises(HubError) as act_err:
        store.delete_session("agt_s1", ses2.session_id)
    assert act_err.value.code == "SESSION_ACTIVE" and act_err.value.status_code == 409

    assert store.delete_session("agt_s1", sid1) is True
    assert store.get_session("agt_s1", sid1) is None
    assert store.get_turn("agt_s1", "trn_s1_1") is None
    assert store.count_sessions("agt_s1") == 1

    # Deleting non-empty project fails 409 PROJECT_NOT_EMPTY; after deleting agent it succeeds
    with pytest.raises(HubError) as non_empty:
        store.delete_project(p1.project_id)
    assert non_empty.value.code == "PROJECT_NOT_EMPTY"
    assert store.delete_agent("agt_s1") is True
    assert store.delete_project(p1.project_id) is True
    assert store.get_project(p1.project_id) is None


def test_fs_browser_home_default_indicators_permissions_and_errors(tmp_path: Path) -> None:
    root = tmp_path / "browse_root"
    root.mkdir()
    (root / "Beta_Proj").mkdir()
    (root / "Beta_Proj" / ".git").mkdir()
    (root / "alpha_proj").mkdir()
    (root / "alpha_proj" / ".agents").mkdir()
    (root / "alpha_proj" / ".agents" / "mcp_config.json").write_text("{}", encoding="utf-8")
    (root / "legacy_mcp").mkdir()
    (root / "legacy_mcp" / ".agent").mkdir()
    (root / "legacy_mcp" / ".agent" / "mcp_config.json").write_text("{}", encoding="utf-8")
    (root / ".hidden_dir").mkdir()
    (root / "plain_file.txt").write_text("not a dir", encoding="utf-8")

    # Default root fallback when path is None / blank
    res_default = list_directories(None, default_root=root)
    assert res_default.current_path == str(root.resolve())
    assert res_default.parent_path == str(root.resolve().parent)
    assert [e.name for e in res_default.entries] == ["alpha_proj", "Beta_Proj", "legacy_mcp"]
    by_name = {e.name: e for e in res_default.entries}
    assert by_name["Beta_Proj"].has_git is True and by_name["Beta_Proj"].has_mcp_config is False
    assert by_name["alpha_proj"].has_git is False and by_name["alpha_proj"].has_mcp_config is True
    assert by_name["legacy_mcp"].has_mcp_config is True

    # include_hidden=True includes dotfiles
    res_hidden = list_directories(str(root), include_hidden=True)
    assert ".hidden_dir" in [e.name for e in res_hidden.entries]

    # Filesystem root has parent_path=None
    res_fs_root = list_directories("/")
    assert res_fs_root.parent_path is None

    # Missing dir, regular file, and NUL byte -> 400 INVALID_PATH
    for bad in (str(tmp_path / "does_not_exist"), str(root / "plain_file.txt"), "bad\x00path"):
        with pytest.raises(HubError) as bad_err:
            list_directories(bad)
        assert bad_err.value.code == "INVALID_PATH" and bad_err.value.status_code == 400

    # Permission checks (skip only when running as root uid=0 where chmod 000 is bypassed)
    if os.geteuid() != 0:
        locked = root / "locked_dir"
        locked.mkdir()
        locked.chmod(0o000)
        try:
            # Parent listing still succeeds even if child probe cannot descend
            parent_ok = list_directories(str(root))
            assert any(e.name == "locked_dir" for e in parent_ok.entries)
            # Directly listing unreadable target fails loud with 403 PATH_PERMISSION_DENIED
            with pytest.raises(HubError) as perm_err:
                list_directories(str(locked))
            assert perm_err.value.code == "PATH_PERMISSION_DENIED"
            assert perm_err.value.status_code == 403
        finally:
            locked.chmod(0o700)


async def test_upload_store_streaming_50mib_abort_0byte_sanitize_finalize_and_cleanup(
    tmp_path: Path,
) -> None:
    cfg = HubConfig(data_dir=tmp_path / "hub_data")
    assert cfg.uploads_dir == tmp_path / "hub_data" / "tmp" / "uploads"
    assert MAX_UPLOAD_BYTES == 50 * 1024 * 1024
    assert UPLOAD_CHUNK_BYTES == 64 * 1024

    # Filename sanitization: strips traversal/NUL, preserves CJK & extension, bounds UTF-8 length
    trav = sanitize_upload_filename("../../etc/passwd")
    assert "/" not in trav and "\\" not in trav and ".." not in trav and trav.endswith("_passwd")
    cjk = sanitize_upload_filename("dir/sub/bad\x00name/设计方案 2026.pdf")
    assert "设计方案 2026.pdf" in cjk and "\x00" not in cjk and "/" not in cjk
    long_cjk = sanitize_upload_filename("中" * 200 + ".png")
    assert len(long_cjk.encode("utf-8")) <= 255 and long_cjk.endswith(".png")
    fallback = sanitize_upload_filename("../../../..")
    assert fallback.endswith("_attachment.bin")

    store = UploadStore(cfg.uploads_dir)

    # 1. Valid streaming upload -> .staging (0o600) -> atomic finalize -> cleanup
    payload = b"hello-attachment-bytes"
    chunks = [payload[:10], payload[10:], b""]
    idx = 0

    async def _ok_reader(_n: int) -> bytes:
        nonlocal idx
        out = chunks[idx]
        idx += 1
        return out

    staged = await store.stage_async_reader(
        read_chunk=_ok_reader, filename="报告.txt", content_type="text/plain"
    )
    assert staged.staging_path.is_file()
    assert staged.staging_path.parent == store.staging_dir
    assert stat.S_IMODE(staged.staging_path.stat().st_mode) == 0o600
    assert staged.size_bytes == len(payload)

    finalized = store.finalize_staged_upload(
        staged.staging_path, "agt_up_1", staged.safe_filename, mime_type=staged.mime_type
    )
    final_path = Path(finalized.path)
    assert not staged.staging_path.exists()
    assert final_path.is_file()
    assert final_path.read_bytes() == payload
    assert stat.S_IMODE(final_path.stat().st_mode) == 0o600
    assert finalized.size_bytes == len(payload)
    assert finalized.mime_type == "text/plain"

    store.cleanup_agent_uploads("agt_up_1")
    assert not store.agent_dir("agt_up_1").exists()

    # 2. 0-byte upload -> 400 EMPTY_ATTACHMENT & zero staging leftovers
    async def _empty_reader(_n: int) -> bytes:
        return b""

    with pytest.raises(HubError) as empty_err:
        await store.stage_async_reader(read_chunk=_empty_reader, filename="empty.bin")
    assert empty_err.value.code == "EMPTY_ATTACHMENT" and empty_err.value.status_code == 400
    assert list(store.staging_dir.iterdir()) == []

    # 3. > 50 MiB upload aborts IMMEDIATELY (stops reading early) with 413 & unlinks staging file
    reads = 0
    chunk_64k = b"x" * UPLOAD_CHUNK_BYTES
    max_chunks = (MAX_UPLOAD_BYTES // UPLOAD_CHUNK_BYTES) + 5

    async def _oversized_reader(_n: int) -> bytes:
        nonlocal reads
        if reads >= max_chunks:
            return b""
        reads += 1
        return chunk_64k

    with pytest.raises(HubError) as big_err:
        await store.stage_async_reader(read_chunk=_oversized_reader, filename="huge.bin")
    assert big_err.value.code == "ATTACHMENT_TOO_LARGE" and big_err.value.status_code == 413
    # 50 MiB = 800 * 64 KiB -> aborts on chunk #801 without reading further
    assert reads == (MAX_UPLOAD_BYTES // UPLOAD_CHUNK_BYTES) + 1
    assert list(store.staging_dir.iterdir()) == []

    # 4. Unsafe agent_id rejected fail-closed
    with pytest.raises(HubError) as bad_id_err:
        store.agent_dir("../escape")
    assert bad_id_err.value.code == "INVALID_AGENT_ID"


def test_v2_models_create_agent_request_and_schemas() -> None:
    # CreateAgentRequest accepts cwd-only, project_id-only (cwd omitted/None), rejects neither
    r_cwd = CreateAgentRequest(cwd="/tmp/a")
    assert r_cwd.cwd == "/tmp/a" and r_cwd.project_id is None
    r_prj = CreateAgentRequest(project_id="prj_123")
    assert r_prj.cwd == "" and r_prj.project_id == "prj_123"
    r_prj_none = CreateAgentRequest.model_validate({"cwd": None, "project_id": "prj_123"})
    assert r_prj_none.cwd == "" and r_prj_none.project_id == "prj_123"

    with pytest.raises(ValidationError):
        CreateAgentRequest()
    with pytest.raises(ValidationError):
        CreateAgentRequest(cwd="   ")
    with pytest.raises(ValidationError):
        CreateAgentRequest(cwd="/tmp/a", project_id="   ")

    # Verify v2 request & response models validate cleanly
    assert EnsureProjectRequest(cwd="/tmp/a", name="My Proj").name == "My Proj"
    assert UpdateProjectRequest(name="Renamed").name == "Renamed"
    assert DeleteProjectResponse(project_id="prj_1").deleted is True
    assert DeleteSessionResponse(agent_id="agt_1", session_id="ses_1").deleted is True
    usage = UsageResponse(
        fetched_at=utc_now_iso(),
        cached=False,
        buckets=[
            UsageBucketModel(
                group="Gemini Models",
                short_label="Gemini 5h",
                window_5h=UsageWindowModel(remaining_pct=78, resets_at="2026-11-23"),
            )
        ],
    )
    assert usage.buckets[0].window_5h is not None
    models = ModelsResponse(default_model=DEFAULT_MODEL, models=[], cached=True)
    assert models.cached is True
