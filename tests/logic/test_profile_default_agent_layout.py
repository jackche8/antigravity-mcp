"""Default-agent profile layout: GEMINI.md rule layer, global rule isolation, old-layout cleanup."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agy_hub.logic.sdk_adapter import sdk_error_to_hub_error
from agy_sdk.acp_client import AcpClient
from agy_sdk.errors import AgyValidationError
from agy_sdk.profile_store import MAX_SYSTEM_PROMPT_BYTES, ProfileStore, validate_system_prompt

SUPERVISOR_PROMPT = "You are the supervisor."
GLOBAL_AGENTS_RULES = "Global AGENTS rules."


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
    client = AcpClient(agy_bin="agy", profile_dir=tmp_path / "prof", agent_id="agt_x")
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


def test_profile_writes_prompt_rule_and_never_links_global_rules(tmp_path: Path) -> None:
    gemini = _make_global_gemini(tmp_path)
    cwd = _make_workspace_with_self_hub(tmp_path)
    store = ProfileStore(tmp_path / "profiles", gemini)

    prof = _build(store, cwd, "  Review code only.\n")
    rules = prof / "GEMINI.md"
    assert rules.is_file() and not rules.is_symlink()
    assert rules.read_text(encoding="utf-8") == "Review code only."
    assert not (prof / "AGENTS.md").exists() and not (prof / "AGENTS.md").is_symlink()
    assert (prof / "google_accounts.json").is_symlink()
    assert not (prof / "config" / "agents").exists()
    # The default agent loads workspace .agents MCPs, so self-hub must be shadow-disabled even
    # though the Agent mounts zero servers.
    mcp = json.loads((prof / "config" / "mcp_config.json").read_text(encoding="utf-8"))
    assert mcp == {"mcpServers": {"agy-hub": {"command": "/bin/false", "disabled": True}}}

    # Empty prompt -> no rule file at all (pure native default agent)
    prof = _build(store, cwd, "   \n")
    assert not rules.exists() and not rules.is_symlink()

    assert (gemini / "GEMINI.md").read_text(encoding="utf-8") == SUPERVISOR_PROMPT
    assert (gemini / "AGENTS.md").read_text(encoding="utf-8") == GLOBAL_AGENTS_RULES


def test_rebuild_converts_old_custom_agent_layout(tmp_path: Path) -> None:
    gemini = _make_global_gemini(tmp_path)
    cwd = _make_workspace_with_self_hub(tmp_path)
    store = ProfileStore(tmp_path / "profiles", gemini)

    # Layout written before Agents ran as agy's default agent
    prof = store.profile_dir("agt_rules")
    (prof / "config" / "agents").mkdir(parents=True)
    (prof / "config" / "agents" / "agt_rules.md").write_text("---\nname: x\n---\n", "utf-8")
    (prof / "GEMINI.md").symlink_to(gemini / "GEMINI.md")
    (prof / "AGENTS.md").symlink_to(gemini / "AGENTS.md")

    _build(store, cwd, "")
    assert not (prof / "GEMINI.md").exists() and not (prof / "GEMINI.md").is_symlink()
    assert not (prof / "AGENTS.md").exists() and not (prof / "AGENTS.md").is_symlink()
    assert not (prof / "config" / "agents").exists()

    (prof / "GEMINI.md").symlink_to(gemini / "GEMINI.md")
    _build(store, cwd, "Own prompt.")
    assert not (prof / "GEMINI.md").is_symlink()
    assert (prof / "GEMINI.md").read_text(encoding="utf-8") == "Own prompt."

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
