"""Profile layout for append/replace prompt modes: GEMINI.md + custom agent file & launch rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agy_hub.logic.sdk_adapter import sdk_error_to_hub_error
from agy_sdk.acp_client import AcpClient
from agy_sdk.errors import AgyValidationError
from agy_sdk.profile_store import (
    MAX_SYSTEM_PROMPT_BYTES,
    ProfileStore,
    launch_custom_agent,
    validate_system_prompt,
)
from agy_sdk.types import McpServerConfig, McpTransport, SystemPromptMode

SUPERVISOR_PROMPT = "You are the supervisor."
GLOBAL_AGENTS_RULES = "Global AGENTS rules."
EXPECTED_CUSTOM_AGENT_TOOLS = (
    "read_file, run_command, manage_task, update_steps, send_message, schedule, "
    "invoke_subagent, define_subagent, manage_subagents, write_file, edit_file, "
    "search_web, run_workflow, ask_question"
)


def _make_global_gemini(tmp_path: Path) -> Path:
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)
    (gemini / "antigravity-cli").mkdir()
    (gemini / "google_accounts.json").write_text("{}", encoding="utf-8")
    (gemini / "GEMINI.md").write_text(SUPERVISOR_PROMPT, encoding="utf-8")
    (gemini / "AGENTS.md").write_text(GLOBAL_AGENTS_RULES, encoding="utf-8")
    return gemini


def _make_workspace_with_self_hub(tmp_path: Path) -> Path:
    cwd = tmp_path / "ws"
    (cwd / ".agents").mkdir(parents=True)
    (cwd / ".git").mkdir()
    (cwd / ".agents" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agy-hub": {"command": "agy-agent", "args": ["mcp"]}}}),
        encoding="utf-8",
    )
    return cwd


def _build(store: ProfileStore, cwd: Path, prompt: str) -> Path:
    return store.build_profile(
        agent_id="agt_rules",
        cwd=cwd,
        system_prompt=prompt,
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[],
    )


def test_acp_argv_launches_default_agent_without_agent_flag(tmp_path: Path) -> None:
    client = AcpClient(
        agy_bin="agy", profile_dir=tmp_path / "prof", agent_id="agt_x", custom_agent=None
    )
    argv = client.build_argv()
    assert "--agent" not in argv
    assert "agt_x" not in argv
    assert argv == [
        "agy",
        "acp",
        "--stdio",
        "--gemini-dir",
        str(tmp_path / "prof"),
        "--dangerously-skip-permissions",
    ]


def test_profile_writes_both_prompt_files_and_never_links_global_rules(tmp_path: Path) -> None:
    gemini = _make_global_gemini(tmp_path)
    cwd = _make_workspace_with_self_hub(tmp_path)
    store = ProfileStore(tmp_path / "profiles", gemini)

    prof = _build(store, cwd, "  Review code only.\n")
    rules = prof / "GEMINI.md"
    custom_md = prof / "config" / "agents" / "agt_rules.md"
    assert rules.is_file() and not rules.is_symlink()
    assert rules.read_text(encoding="utf-8") == "Review code only."
    assert not (prof / "AGENTS.md").exists() and not (prof / "AGENTS.md").is_symlink()
    assert (prof / "google_accounts.json").is_symlink()
    assert custom_md.is_file() and not custom_md.is_symlink()
    assert custom_md.read_text(encoding="utf-8") == (
        "---\n"
        "name: agt_rules\n"
        'description: "agt_rules"\n'
        "hidden: true\n"
        "mainAgent: true\n"
        "subagent: false\n"
        "excludeDefaultComponents: true\n"
        "inheritCustomizations: false\n"
        "inheritMcp: false\n"
        f"tools: [{EXPECTED_CUSTOM_AGENT_TOOLS}]\n"
        "---\n"
        "Review code only.\n"
    )
    # The default agent loads workspace .agents MCPs, so self-hub must be shadow-disabled even
    # though the Agent mounts zero servers.
    mcp = json.loads((prof / "config" / "mcp_config.json").read_text(encoding="utf-8"))
    assert mcp == {"mcpServers": {"agy-hub": {"command": "/bin/false", "disabled": True}}}

    # Mounting an effective MCP flips frontmatter inheritMcp to true while keeping shadow-disable
    prof_mcp = store.build_profile(
        agent_id="agt_rules",
        cwd=cwd,
        system_prompt="Review with tool.",
        inherit_mcp=False,
        catalog_refs=[],
        mcp_servers=[
            McpServerConfig(name="helper", transport=McpTransport.STDIO, command="helper-bin")
        ],
    )
    custom_with_mcp = (prof_mcp / "config" / "agents" / "agt_rules.md").read_text(encoding="utf-8")
    assert "inheritMcp: true\n" in custom_with_mcp
    assert "excludeDefaultComponents: true\n" in custom_with_mcp
    assert f"tools: [{EXPECTED_CUSTOM_AGENT_TOOLS}]\n" in custom_with_mcp
    assert custom_with_mcp.endswith("---\nReview with tool.\n")

    # Empty prompt -> neither GEMINI.md nor config/agents exists
    prof = _build(store, cwd, "   \n")
    assert not rules.exists() and not rules.is_symlink()
    assert not (prof / "config" / "agents").exists()

    assert (gemini / "GEMINI.md").read_text(encoding="utf-8") == SUPERVISOR_PROMPT
    assert (gemini / "AGENTS.md").read_text(encoding="utf-8") == GLOBAL_AGENTS_RULES


def test_launch_custom_agent_four_combinations() -> None:
    assert launch_custom_agent("agt_1", "Be concise.", SystemPromptMode.APPEND) is None
    assert launch_custom_agent("agt_1", "   \n", SystemPromptMode.APPEND) is None
    assert launch_custom_agent("agt_1", "Be concise.", SystemPromptMode.REPLACE) == "agt_1"
    assert launch_custom_agent("agt_1", "   \n", SystemPromptMode.REPLACE) is None


def test_rebuild_overwrites_old_custom_agent_layout(tmp_path: Path) -> None:
    gemini = _make_global_gemini(tmp_path)
    cwd = _make_workspace_with_self_hub(tmp_path)
    store = ProfileStore(tmp_path / "profiles", gemini)

    # Layout written before unified dual-file profile builder
    prof = store.profile_dir("agt_rules")
    (prof / "config" / "agents").mkdir(parents=True)
    (prof / "config" / "agents" / "agt_rules.md").write_text("---\nname: x\n---\n", "utf-8")
    (prof / "config" / "agents" / "stale_other.md").write_text("---\nname: stale\n---\n", "utf-8")
    (prof / "GEMINI.md").symlink_to(gemini / "GEMINI.md")
    (prof / "AGENTS.md").symlink_to(gemini / "AGENTS.md")

    _build(store, cwd, "")
    assert not (prof / "GEMINI.md").exists() and not (prof / "GEMINI.md").is_symlink()
    assert not (prof / "AGENTS.md").exists() and not (prof / "AGENTS.md").is_symlink()
    assert not (prof / "config" / "agents").exists()

    (prof / "GEMINI.md").symlink_to(gemini / "GEMINI.md")
    (prof / "config" / "agents").mkdir(parents=True)
    (prof / "config" / "agents" / "agt_rules.md").write_text("---\nname: x\n---\n", "utf-8")
    (prof / "config" / "agents" / "stale_other.md").write_text("---\nname: stale\n---\n", "utf-8")
    _build(store, cwd, "Own prompt.")
    assert not (prof / "GEMINI.md").is_symlink()
    assert (prof / "GEMINI.md").read_text(encoding="utf-8") == "Own prompt."
    assert sorted(p.name for p in (prof / "config" / "agents").iterdir()) == ["agt_rules.md"]
    custom_text = (prof / "config" / "agents" / "agt_rules.md").read_text(encoding="utf-8")
    assert "name: agt_rules\n" in custom_text
    assert "excludeDefaultComponents: true\n" in custom_text
    assert f"tools: [{EXPECTED_CUSTOM_AGENT_TOOLS}]\n" in custom_text
    assert custom_text.endswith("---\nOwn prompt.\n")

    # Global rule files are never followed or modified
    assert (gemini / "GEMINI.md").read_text(encoding="utf-8") == SUPERVISOR_PROMPT
    assert (gemini / "AGENTS.md").read_text(encoding="utf-8") == GLOBAL_AGENTS_RULES


def test_oversize_system_prompt_rejected_before_any_profile_write(tmp_path: Path) -> None:
    gemini = _make_global_gemini(tmp_path)
    cwd = _make_workspace_with_self_hub(tmp_path)
    store = ProfileStore(tmp_path / "profiles", gemini)

    # Exactly at the limit (multi-byte chars count as UTF-8 bytes) is accepted
    at_limit = "界" * (MAX_SYSTEM_PROMPT_BYTES // 3)
    assert len(at_limit.encode("utf-8")) == MAX_SYSTEM_PROMPT_BYTES
    assert validate_system_prompt(f"\n{at_limit}\n") == at_limit

    oversize = "a" * (MAX_SYSTEM_PROMPT_BYTES + 1)
    with pytest.raises(AgyValidationError) as exc_info:
        _build(store, cwd, oversize)
    err = exc_info.value
    assert err.code == "SYSTEM_PROMPT_TOO_LARGE"
    assert err.details == {
        "received_bytes": MAX_SYSTEM_PROMPT_BYTES + 1,
        "max_bytes": MAX_SYSTEM_PROMPT_BYTES,
    }
    assert sdk_error_to_hub_error(err).status_code == 400
    assert not store.profile_dir("agt_rules").exists()
