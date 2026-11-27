"""Unit tests for Subtask 1: models, catalog, 3-source mcp_catalog, and zero-leak ProfileStore."""

from __future__ import annotations

import json
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import ValidationError

from agy_hub.config import HubConfig
from agy_hub.logic.guide import (
    HELP_TITLE,
    MCP_TOOL_COUNT,
    build_help_markdown,
    build_mcp_instructions,
    render_help_html,
)
from agy_hub.logic.models import (
    CreateAgentRequest,
    CreatePresetRequest,
    McpCatalogRef,
    McpCatalogSource,
    McpServerInput,
    McpServerStored,
    McpTransport,
    Origin,
    UpdateAgentRequest,
    UpdatePresetRequest,
    build_wait_command,
    merge_custom_mcp_secrets,
)
from agy_hub.logic.sdk_adapter import (
    SDK_ERROR_STATUS_MAP,
    hub_catalog_ref_to_sdk,
    sdk_catalog_ref_to_hub,
    sdk_catalog_result_to_hub,
    sdk_error_to_hub_error,
)
from agy_sdk.catalog import (
    BUILTIN_TOOL_IDS,
    BUILTIN_TOOLS,
    DEFAULT_MODEL,
    TOOL_PROFILES,
    ModelCatalog,
    parse_agy_models_output,
    validate_builtin_tools,
)
from agy_sdk.errors import AgySdkError, AgyValidationError
from agy_sdk.mcp_catalog import (
    discover_mcp_catalog,
    find_project_agy_mcp_configs,
    resolve_catalog_refs_for_profile,
    resolve_mcp_server_names,
    strip_jsonc_comments,
)
from agy_sdk.profile_store import ProfileStore
from agy_sdk.types import (
    McpCatalogRef as SdkMcpCatalogRef,
)
from agy_sdk.types import (
    McpCatalogSource as SdkMcpCatalogSource,
)
from agy_sdk.types import (
    McpTransport as SdkMcpTransport,
)


def _make_fake_gemini(tmp_path: Path) -> Path:
    gemini = tmp_path / "fake_gemini"
    (gemini / "config" / "projects").mkdir(parents=True)
    (gemini / "antigravity-cli").mkdir(parents=True)
    (gemini / "google_accounts.json").write_text('{"active":"test@example.com"}', encoding="utf-8")
    (gemini / "config" / "config.json").write_text('{"theme":"slate"}', encoding="utf-8")
    (gemini / "config" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "codegraph": {
                        "command": "codegraph",
                        "args": ["serve", "--mcp"],
                        "env": {"CG_API_SECRET": "super-secret-global"},
                    },
                    "shared_name": {
                        "command": "global-bin",
                        "args": ["--from-global"],
                    },
                    "disabled_global": {
                        "command": "opt-in-bin",
                        "args": ["--serve"],
                        "disabled": True,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    return gemini


def _make_fake_git_workspace(tmp_path: Path) -> tuple[Path, Path]:
    repo_root = tmp_path / "repo"
    nested_cwd = repo_root / "packages" / "svc"
    nested_cwd.mkdir(parents=True)
    (repo_root / ".git").mkdir()
    (repo_root / ".agents").mkdir()
    (repo_root / ".agents" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "ppwiki": {
                        "command": "/usr/bin/ppwiki",
                        "args": ["--project", str(repo_root)],
                    },
                    "shared_name": {
                        "command": "agy-project-bin",
                        "args": ["--from-project-agy"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (repo_root / ".agent").mkdir()
    (repo_root / ".agent" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "legacy_ws": {"command": "legacy-bin", "args": []},
                }
            }
        ),
        encoding="utf-8",
    )
    (nested_cwd / ".mcp.json").write_text(
        """
        {
          // JSONC line comment with url inside string below
          "remote_api": {
            "serverUrl": "https://example.local/mcp",
            /* block comment */
            "headers": { "Authorization": "Bearer secret-project-token" }
          },
          "shared_name": {
            "command": "mcp-json-bin",
            "args": ["--from-mcp-json"]
          }
        }
        """,
        encoding="utf-8",
    )
    return repo_root, nested_cwd


# ---------------------------------------------------------------------------
# Models & Config Tests
# ---------------------------------------------------------------------------


def test_models_enums_wait_command_and_secret_merge() -> None:
    assert [o.value for o in Origin] == ["mcp", "human", "cli"]
    assert build_wait_command("agt_123", "trn_456") == "agy-agent wait agt_123 --turn trn_456"
    assert build_wait_command("agt_123") == "agy-agent wait agt_123"

    # Transport validation
    with pytest.raises(ValidationError):
        McpServerInput(name="bad_stdio", transport=McpTransport.STDIO, command="")
    with pytest.raises(ValidationError):
        McpServerInput(name="bad_http", transport=McpTransport.HTTP, url="ftp://bad")

    # Secret preservation on PATCH: None preserves, {} clears, dict replaces
    existing = [
        McpServerStored(
            name="api",
            transport=McpTransport.HTTP,
            url="https://api.local/mcp",
            headers={"Authorization": "Bearer keep-me"},
        ),
        McpServerStored(
            name="cli",
            transport=McpTransport.STDIO,
            command="uvx",
            env={"TOKEN": "clear-me"},
        ),
    ]
    incoming = [
        McpServerInput(
            name="api",
            transport=McpTransport.HTTP,
            url="https://api.local/mcp",
            headers=None,
        ),
        McpServerInput(
            name="cli",
            transport=McpTransport.STDIO,
            command="uvx",
            env={},
        ),
    ]
    merged = merge_custom_mcp_secrets(incoming, existing)
    by_name = {m.name: m for m in merged}
    assert by_name["api"].headers == {"Authorization": "Bearer keep-me"}
    assert by_name["cli"].env == {}

    # Public projection never contains secret values
    pub = by_name["api"].to_public()
    assert pub.header_keys == ["Authorization"]
    assert "keep-me" not in pub.model_dump_json()

    cfg = HubConfig(host="127.0.0.1", port=4319)
    assert cfg.hub_url == "http://127.0.0.1:4319"
    assert cfg.db_path.name == "hub.db"


# ---------------------------------------------------------------------------
# Catalog Tests
# ---------------------------------------------------------------------------


def test_builtin_tools_catalog_and_validation() -> None:
    assert DEFAULT_MODEL == "gemini-4-neon-xhigh"
    assert len(BUILTIN_TOOLS) == 14
    assert list(TOOL_PROFILES["pure_chat"].tools) == []
    assert list(TOOL_PROFILES["read_only"].tools) == ["read_file", "search_web"]
    assert set(TOOL_PROFILES["full_coder"].tools) <= BUILTIN_TOOL_IDS

    # Deduplication preserves order
    assert validate_builtin_tools(["read_file", "search_web", "read_file"]) == [
        "read_file",
        "search_web",
    ]
    # Legacy IDE-only tools not present in agy 1.5.14 must fail-closed
    for bogus in ("grep_search", "find_by_name", "list_dir"):
        with pytest.raises(AgyValidationError) as exc_info:
            validate_builtin_tools([bogus])
        assert exc_info.value.code == "INVALID_TOOL"
        assert sdk_error_to_hub_error(exc_info.value).status_code == 400
        assert "read_file" in exc_info.value.details["allowed_tools"]

    # SDK error adapter maps known codes deterministically and fails loud (500) on unknown codes
    assert SDK_ERROR_STATUS_MAP["AGENT_BUSY"] == 409
    assert SDK_ERROR_STATUS_MAP["USAGE_QUERY_TIMEOUT"] == 504
    assert sdk_error_to_hub_error(AgySdkError("UNKNOWN_FUTURE_CODE", "boom")).status_code == 500


def test_parse_agy_models_strips_ansi_cr_and_ttl_caches() -> None:
    raw = (
        "\r\x1b[36m⠋ Fetching available models...\x1b[0m"
        "\r⠙ Fetching available models..."
        "\r\x1b[1mgemini-4-neon-high\x1b[0m             Gemini 4 Neon (High)\n"
        "gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\n"
        "claude-opus-5-5-high           Claude Opus 5.5 (High)\n"
    )
    parsed = parse_agy_models_output(raw)
    assert [m.id for m in parsed] == [
        "gemini-4-neon-xhigh",
        "gemini-4-neon-high",
        "claude-opus-5-5-high",
    ]
    assert parsed[0].is_default is True
    assert parsed[1].is_default is False

    # TTL cache + failure fallback surfacing models_error
    now = [100.0]
    calls = [0]

    def fake_runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        calls[0] += 1
        if calls[0] == 1:
            return subprocess.CompletedProcess(list(cmd), 0, stdout=raw, stderr="")
        return subprocess.CompletedProcess(list(cmd), 1, stdout="", stderr="network down")

    cat = ModelCatalog("agy", cache_ttl_sec=300.0, clock=lambda: now[0], runner=fake_runner)
    models1, err1 = cat.get_models()
    assert err1 is None
    assert models1[0].id == DEFAULT_MODEL
    assert calls[0] == 1

    # Within TTL -> cache hit
    now[0] = 250.0
    models2, err2 = cat.get_models()
    assert err2 is None
    assert len(models2) == 3
    assert calls[0] == 1

    # Expired TTL -> refetch fails -> returns fallback + models_error
    now[0] = 450.0
    models3, err3 = cat.get_models()
    assert err3 is not None and "network down" in err3
    assert models3[0].id == DEFAULT_MODEL
    assert len(models3) >= 20
    assert calls[0] == 2


# ---------------------------------------------------------------------------
# 3-Source MCP Catalog Tests
# ---------------------------------------------------------------------------


def test_mcp_catalog_three_sources_precedence_and_redaction(tmp_path: Path) -> None:
    gemini = _make_fake_gemini(tmp_path)
    repo_root, nested_cwd = _make_fake_git_workspace(tmp_path)

    # Corrupt config placed ABOVE .git root must NEVER be traversed
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".agents" / "mcp_config.json").write_text(
        '{"mcpServers":{"outside_repo":{"command":"escape"}}}', encoding="utf-8"
    )

    found = find_project_agy_mcp_configs(nested_cwd)
    assert repo_root / ".agents" / "mcp_config.json" in found
    assert repo_root / ".agent" / "mcp_config.json" in found
    assert tmp_path / ".agents" / "mcp_config.json" not in found

    # JSONC comment stripping keeps https:// URLs intact
    stripped = strip_jsonc_comments('{"url": "https://a.b/c" /* ok */}\n// tail')
    assert json.loads(stripped) == {"url": "https://a.b/c"}

    resp = discover_mcp_catalog(gemini, nested_cwd)
    assert resp.warnings == ()
    dumped = sdk_catalog_result_to_hub(resp).model_dump_json()
    assert "super-secret-global" not in dumped
    assert "secret-project-token" not in dumped

    by_key = {(i.name, i.source): i for i in resp.items}
    assert by_key[("codegraph", SdkMcpCatalogSource.GLOBAL)].env_keys == ("CG_API_SECRET",)
    assert by_key[("ppwiki", SdkMcpCatalogSource.PROJECT_AGY)].command == "/usr/bin/ppwiki"
    assert by_key[("legacy_ws", SdkMcpCatalogSource.PROJECT_AGY)].command == "legacy-bin"
    assert (
        by_key[("remote_api", SdkMcpCatalogSource.PROJECT_MCP)].transport == SdkMcpTransport.HTTP
    )
    assert (
        by_key[("remote_api", SdkMcpCatalogSource.PROJECT_MCP)].url == "https://example.local/mcp"
    )
    assert by_key[("remote_api", SdkMcpCatalogSource.PROJECT_MCP)].header_keys == ("Authorization",)

    # Deterministic precedence: project_agy > project_mcp > global
    refs = resolve_mcp_server_names(["shared_name", "remote_api", "codegraph"], gemini, nested_cwd)
    assert [(r.name, r.source) for r in refs] == [
        ("shared_name", SdkMcpCatalogSource.PROJECT_AGY),
        ("remote_api", SdkMcpCatalogSource.PROJECT_MCP),
        ("codegraph", SdkMcpCatalogSource.GLOBAL),
    ]

    # Unknown name fails closed
    with pytest.raises(AgyValidationError) as exc_info:
        resolve_mcp_server_names(["does_not_exist"], gemini, nested_cwd)
    assert exc_info.value.code == "UNKNOWN_MCP_SERVER"
    assert sdk_error_to_hub_error(exc_info.value).status_code == 400

    # Corrupt .mcp.json emits warning without breaking healthy global/project_agy sources
    (nested_cwd / ".mcp.json").write_text("{broken json", encoding="utf-8")
    resp_warn = discover_mcp_catalog(gemini, nested_cwd)
    assert len(resp_warn.warnings) == 1
    assert any(i.name == "codegraph" for i in resp_warn.items)
    assert any(i.name == "ppwiki" for i in resp_warn.items)

    # Vanished catalog ref fails closed with MCP_CATALOG_MISSING
    with pytest.raises(AgyValidationError) as missing_exc:
        resolve_catalog_refs_for_profile(
            [SdkMcpCatalogRef(name="remote_api", source=SdkMcpCatalogSource.PROJECT_MCP)],
            gemini,
            nested_cwd,
        )
    assert missing_exc.value.code == "MCP_CATALOG_MISSING"
    assert sdk_error_to_hub_error(missing_exc.value).status_code == 400


# ---------------------------------------------------------------------------
# Zero-Leak ProfileStore Tests (including CASE D_disabled_override)
# ---------------------------------------------------------------------------


def test_profile_store_zero_mcp_and_shadow_disable_isolation(tmp_path: Path) -> None:
    gemini = _make_fake_gemini(tmp_path)
    repo_root, nested_cwd = _make_fake_git_workspace(tmp_path)
    profiles_dir = tmp_path / "profiles"
    store = ProfileStore(profiles_dir=profiles_dir, global_gemini_dir=gemini)

    global_cfg_before = (gemini / "config" / "mcp_config.json").read_text(encoding="utf-8")
    ws_cfg_before = (repo_root / ".agents" / "mcp_config.json").read_text(encoding="utf-8")

    # Case 1: 0 enabled MCP servers + tools=[] -> inheritMcp: false
    prof_zero = store.build_profile(
        agent_id="agt_zero",
        name="Pure Chat",
        cwd=nested_cwd,
        system_prompt="You are concise.",
        exclude_default_components=True,
        tools=[],
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[],
    )
    assert (prof_zero / "google_accounts.json").is_symlink()
    assert (prof_zero / "config").is_dir() and not (prof_zero / "config").is_symlink()
    assert (prof_zero / "config" / "config.json").is_symlink()
    assert (prof_zero / "config" / ".migrated").is_file()
    zero_md = (prof_zero / "config" / "agents" / "agt_zero.md").read_text(encoding="utf-8")
    assert "hidden: true" in zero_md
    assert "excludeDefaultComponents: true" in zero_md
    assert "inheritCustomizations: false" in zero_md
    assert "inheritMcp: false" in zero_md
    assert "tools: []" in zero_md
    assert json.loads((prof_zero / "config" / "mcp_config.json").read_text(encoding="utf-8")) == {
        "mcpServers": {}
    }

    # Case 2: >=1 MCP selected (codegraph) & inherit_mcp=False in repo with .agents/mcp_config.json
    # -> CASE D_disabled_override shadow-disables unselected ppwiki, shared_name, legacy_ws!
    prof_iso = store.build_profile(
        agent_id="agt_iso",
        name="Isolated MCP",
        cwd=nested_cwd,
        system_prompt="Use codegraph only.",
        exclude_default_components=True,
        tools=["read_file"],
        inherit_mcp=False,
        catalog_refs=[SdkMcpCatalogRef(name="codegraph", source=SdkMcpCatalogSource.GLOBAL)],
        mcp_servers=[],
    )
    iso_md = (prof_iso / "config" / "agents" / "agt_iso.md").read_text(encoding="utf-8")
    assert "inheritMcp: true" in iso_md
    assert "tools: [read_file]" in iso_md

    mcp_file = prof_iso / "config" / "mcp_config.json"
    assert stat.S_IMODE(mcp_file.stat().st_mode) == 0o600
    mcp_data = json.loads(mcp_file.read_text(encoding="utf-8"))["mcpServers"]
    assert mcp_data["codegraph"]["command"] == "codegraph"
    assert mcp_data["codegraph"]["env"] == {"CG_API_SECRET": "super-secret-global"}
    # Unselected workspace servers from both .agents/ and .agent/ MUST be shadow-disabled
    for unselected in ("ppwiki", "shared_name", "legacy_ws"):
        assert mcp_data[unselected] == {"command": "/bin/false", "disabled": True}

    # Case 3: Selected ppwiki runs normally while unselected workspace servers stay disabled
    prof_ws = store.build_profile(
        agent_id="agt_ws",
        name="With PPWiki",
        cwd=nested_cwd,
        system_prompt="Use ppwiki.",
        exclude_default_components=False,
        tools=["read_file"],
        inherit_mcp=False,
        catalog_refs=[SdkMcpCatalogRef(name="ppwiki", source=SdkMcpCatalogSource.PROJECT_AGY)],
        mcp_servers=[],
    )
    ws_mcp = json.loads((prof_ws / "config" / "mcp_config.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]
    assert ws_mcp["ppwiki"]["command"] == "/usr/bin/ppwiki"
    assert "disabled" not in ws_mcp["ppwiki"]
    assert ws_mcp["legacy_ws"] == {"command": "/bin/false", "disabled": True}

    # Case 4: inherit_mcp=True merges global + project_agy without shadow-disable entries
    prof_inh = store.build_profile(
        agent_id="agt_inh",
        name="Inherit All",
        cwd=nested_cwd,
        system_prompt="Use all inherited MCPs.",
        exclude_default_components=True,
        tools=["read_file"],
        inherit_mcp=True,
        catalog_refs=[],
        mcp_servers=[],
    )
    inh_mcp = json.loads((prof_inh / "config" / "mcp_config.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]
    assert inh_mcp["codegraph"]["command"] == "codegraph"
    assert inh_mcp["ppwiki"]["command"] == "/usr/bin/ppwiki"
    assert inh_mcp["shared_name"]["command"] == "agy-project-bin"
    assert "disabled_global" not in inh_mcp
    assert all("disabled" not in v for v in inh_mcp.values())

    # Case 5: Explicitly selecting a globally disabled catalog_ref MUST still mount it
    prof_optin = store.build_profile(
        agent_id="agt_optin",
        name="Explicit Opt-In Disabled Global",
        cwd=nested_cwd,
        system_prompt="Use disabled_global.",
        exclude_default_components=True,
        tools=["read_file"],
        inherit_mcp=False,
        catalog_refs=[
            SdkMcpCatalogRef(name="disabled_global", source=SdkMcpCatalogSource.GLOBAL)
        ],
        mcp_servers=[],
    )
    optin_md = (prof_optin / "config" / "agents" / "agt_optin.md").read_text(encoding="utf-8")
    assert "inheritMcp: true" in optin_md
    optin_mcp = json.loads((prof_optin / "config" / "mcp_config.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]
    assert optin_mcp["disabled_global"] == {"command": "opt-in-bin", "args": ["--serve"]}
    assert "disabled" not in optin_mcp["disabled_global"]

    # Zero pollution of global ~/.gemini/config/ and project .agents/mcp_config.json
    assert (gemini / "config" / "mcp_config.json").read_text(encoding="utf-8") == global_cfg_before
    assert (repo_root / ".agents" / "mcp_config.json").read_text(encoding="utf-8") == ws_cfg_before
    assert not (gemini / "config" / "agents").exists()

    # remove_profile deletes isolated profile WITHOUT touching symlinked ~/.gemini targets
    store.remove_profile("agt_iso")
    assert not prof_iso.exists()
    assert (gemini / "google_accounts.json").is_file()
    assert (gemini / "config" / "config.json").is_file()

    # Invalid cwd & unsafe agent_id fail closed
    with pytest.raises(AgyValidationError) as bad_cwd:
        store.build_profile(
            agent_id="agt_badcwd",
            name="Bad",
            cwd=tmp_path / "missing_dir",
            system_prompt="",
            exclude_default_components=True,
            tools=[],
            inherit_mcp=False,
            catalog_refs=[],
            mcp_servers=[],
        )
    assert bad_cwd.value.code == "INVALID_CWD"

    with pytest.raises(AgyValidationError) as bad_id:
        store.profile_dir("../escape")
    assert bad_id.value.code == "INVALID_AGENT_ID"


def test_models_tool_profile_standard_mcp_json_and_guide_single_source() -> None:
    assert SDK_ERROR_STATUS_MAP["RECURSIVE_MCP_FORBIDDEN"] == 400
    assert SDK_ERROR_STATUS_MAP["INVALID_MCP_CONFIG"] == 400

    # Standard {"mcpServers": {...}} JSON string & dict on Agent/Preset requests
    req_agent = CreateAgentRequest.model_validate(
        {
            "cwd": "/tmp/ws",
            "tool_profile": "full_coder",
            "mcp_servers": '{"mcpServers": {"ext": {"command": "uvx", "args": ["srv"]}}}',
        }
    )
    assert req_agent.tool_profile == "full_coder"
    assert req_agent.mcp_servers is not None and len(req_agent.mcp_servers) == 1
    assert req_agent.mcp_servers[0].name == "ext"
    assert req_agent.mcp_servers[0].env is None

    # PATCH secret preservation via standard JSON format: omitted env -> None (keep); {} -> clear
    patch_req = UpdateAgentRequest.model_validate(
        {
            "tool_profile": "pure_chat",
            "mcp_servers": {
                "mcpServers": {
                    "keep_srv": {"command": "bin-a"},
                    "clear_srv": {"command": "bin-b", "env": {}},
                }
            },
        }
    )
    assert patch_req.tool_profile == "pure_chat"
    assert patch_req.mcp_servers is not None
    merged = merge_custom_mcp_secrets(
        patch_req.mcp_servers,
        [
            McpServerStored(name="keep_srv", command="bin-a", env={"SECRET": "stay"}),
            McpServerStored(name="clear_srv", command="bin-b", env={"SECRET": "gone"}),
        ],
    )
    merged_map = {m.name: m for m in merged}
    assert merged_map["keep_srv"].env == {"SECRET": "stay"}
    assert merged_map["clear_srv"].env == {}

    # Preset request supports tool_profile & flat mcpServers map; None keeps PATCH untouched
    p_create = CreatePresetRequest.model_validate(
        {
            "name": "Coder Preset",
            "tool_profile": "read_only",
            "mcp_servers": {"api": {"url": "https://example.test/mcp"}},
        }
    )
    assert p_create.tool_profile == "read_only"
    assert p_create.mcp_servers[0].transport == McpTransport.HTTP
    p_patch = UpdatePresetRequest.model_validate({"mcp_servers": None})
    assert p_patch.mcp_servers is None

    # Invalid JSON/blank string propagates AgyValidationError("INVALID_MCP_CONFIG") -> HTTP 400
    with pytest.raises(AgyValidationError) as bad_mcp:
        CreateAgentRequest.model_validate({"cwd": "/tmp/ws", "mcp_servers": ""})
    assert bad_mcp.value.code == "INVALID_MCP_CONFIG"
    assert sdk_error_to_hub_error(bad_mcp.value).status_code == 400

    # Single-source guide.py: zero top-level agy_sdk import, dynamic metadata, safe HTML
    guide_src = (
        Path(__file__).resolve().parents[2] / "src" / "agy_hub" / "logic" / "guide.py"
    ).read_text(encoding="utf-8")
    assert "agy_sdk" not in guide_src.split('"""', 2)[-1] or "import agy_sdk" not in guide_src
    assert MCP_TOOL_COUNT == 4

    instr = build_mcp_instructions(hub_url="http://127.0.0.1:4319", default_model=DEFAULT_MODEL)
    assert "agent(op='list')" in instr and "agy-agent wait" in instr and "hub(op='guide')" in instr
    assert "agent_list()" not in instr and "help()" not in instr

    profiles_arg = {k: (v.label, v.tools) for k, v in TOOL_PROFILES.items()}
    tools_arg = [(t.id, t.desc) for t in BUILTIN_TOOLS]
    md = build_help_markdown(
        hub_url="http://127.0.0.1:4319/",
        default_model=DEFAULT_MODEL,
        tool_profiles=profiles_arg,
        builtin_tools=tools_arg,
    )
    assert HELP_TITLE in md
    assert DEFAULT_MODEL in md
    assert "RECURSIVE_MCP_FORBIDDEN" in md
    assert "full_coder" in md and "read_file" in md
    assert "agy-agent mcps" in md and "compact" in md
    assert "mcp_list_available" not in md and "agent_session_list" not in md

    html_doc = render_help_html(
        hub_url="http://127.0.0.1:4319/<script>",
        default_model=DEFAULT_MODEL,
        tool_profiles=profiles_arg,
        builtin_tools=tools_arg,
    )
    assert "/static/styles/theme.css" in html_doc
    assert "https://cdn" not in html_doc
    assert "<script>" not in html_doc and "&lt;script&gt;" in html_doc


def test_profile_store_disabled_shadows_zero_enabled_and_adapter_enabled_roundtrip(
    tmp_path: Path,
) -> None:
    """ProfileStore writes disabled shadows for stopped mounts & inheritMcp:false when 0 enabled."""
    gemini = _make_fake_gemini(tmp_path)
    _repo_root, nested_cwd = _make_fake_git_workspace(tmp_path)
    store = ProfileStore(profiles_dir=tmp_path / "profiles", global_gemini_dir=gemini)

    # Adapter propagates McpCatalogRef.enabled both ways
    hub_ref = McpCatalogRef(name="codegraph", source=McpCatalogSource.GLOBAL, enabled=False)
    sdk_ref = hub_catalog_ref_to_sdk(hub_ref)
    assert sdk_ref.enabled is False
    assert sdk_catalog_ref_to_hub(sdk_ref) == hub_ref

    # Stopping inherited ppwiki while keeping codegraph writes disabled shadow for ppwiki
    prof_partial = store.build_profile(
        agent_id="agt_partial_stop",
        name="Partial Stop",
        cwd=nested_cwd,
        system_prompt="",
        exclude_default_components=True,
        tools=["read_file"],
        inherit_mcp=True,
        catalog_refs=[],
        mcp_servers=[],
        disabled_inherited_mcps=["ppwiki"],
    )
    partial_md = (prof_partial / "config" / "agents" / "agt_partial_stop.md").read_text(
        encoding="utf-8"
    )
    assert "inheritMcp: true" in partial_md
    partial_mcp = json.loads(
        (prof_partial / "config" / "mcp_config.json").read_text(encoding="utf-8")
    )["mcpServers"]
    assert partial_mcp["codegraph"]["command"] == "codegraph"
    assert partial_mcp["ppwiki"] == {"command": "/bin/false", "disabled": True}

    # Stopping ALL mounted MCPs -> inheritMcp: false & {} (no shadows needed)
    prof_all_stopped = store.build_profile(
        agent_id="agt_all_stop",
        name="All Stopped",
        cwd=nested_cwd,
        system_prompt="",
        exclude_default_components=True,
        tools=[],
        inherit_mcp=False,
        catalog_refs=[
            SdkMcpCatalogRef(name="codegraph", source=SdkMcpCatalogSource.GLOBAL, enabled=False)
        ],
        mcp_servers=[],
    )
    all_stop_md = (prof_all_stopped / "config" / "agents" / "agt_all_stop.md").read_text(
        encoding="utf-8"
    )
    assert "inheritMcp: false" in all_stop_md
    assert json.loads(
        (prof_all_stopped / "config" / "mcp_config.json").read_text(encoding="utf-8")
    ) == {"mcpServers": {}}
