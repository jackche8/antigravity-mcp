"""Real-chain Playwright v2 browser E2E against live localhost Daemon + fake_acp.py (zero mocks).

Starts Chromium and the localhost uvicorn Daemon once per module using an offline local Chromium
binary, and verifies every Phase 2 v2 MYAI studio-light visual, collapsible project tree, local FS
browser, drag-drop, inline rename, strict dual-state Send/Stop, footer model switcher, streaming
temp upload, multi-session history, quota/models drawer, MD/HTML/Thinking, and cleanup contract.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, Route, expect, sync_playwright

from agy_hub.api.app import create_app
from agy_hub.config import HubConfig
from agy_hub.logic.models import (
    Origin,
    ThinkingBlock,
    TokenUsage,
    ToolCallRecord,
    ToolCallStatus,
    Turn,
    TurnStatus,
    build_wait_command,
    new_id,
    utc_now_iso,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.catalog import ModelCatalog
from agy_sdk.runtime import AgyRuntimeClient
from agy_sdk.usage import UsageClient

REPO_ROOT = Path(__file__).resolve().parents[2]
FAKE_ACP_SCRIPT = REPO_ROOT / "tests" / "helpers" / "fake_acp.py"
REAL_WEB_DIR = REPO_ROOT / "src" / "agy_hub" / "web"

_SAMPLE_USAGE_OUTPUT = (
    "Quota:\n"
    "Gemini Models          Weekly Limit Remaining     66%   2026-11-29 07:08 EST\n"
    "Gemini Models          Five Hour Limit Remaining  78%   2026-11-23 09:21 EST\n"
    "Claude and GPT models  Weekly Limit Remaining     48%   2026-11-30 00:19 EST\n"
    "Claude and GPT models  Five Hour Limit Remaining  100%  2026-11-23 13:35 EST\n"
)


def discover_local_chromium_executable() -> str | None:
    """Discover an offline local Chromium executable in deterministic order (zero downloads)."""
    cache_root = Path.home() / ".cache" / "ms-playwright"
    if cache_root.is_dir():
        patterns = (
            "chromium-*/chrome-linux*/chrome",
            "chromium_headless_shell-*/chrome-linux*/headless_shell",
            "chromium_headless_shell-*/chrome-headless-shell-linux*/chrome-headless-shell",
        )
        for pattern in patterns:
            matches = sorted(cache_root.glob(pattern), reverse=True)
            for candidate in matches:
                if candidate.is_file():
                    return str(candidate)

    for system_path in (
        Path("/usr/bin/google-chrome"),
        Path("/usr/bin/chromium"),
        Path("/usr/bin/chromium-browser"),
    ):
        if system_path.is_file():
            return str(system_path)

    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _TestUvicornServer(uvicorn.Server):
    """In-process uvicorn Server that never hijacks pytest's SIGTERM/SIGINT handlers."""

    def __init__(self, config: uvicorn.Config, ready_event: threading.Event) -> None:
        super().__init__(config)
        self._ready_event = ready_event

    def install_signal_handlers(self) -> None:
        return

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self._ready_event.set()


class LiveDaemonHandle:
    """Runs real create_app() + uvicorn in a background thread; supports clean stop."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        version_file: Path | None = None,
        upgrade_to_version: str | None = None,
    ) -> None:
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.root_tmp = tmp_path
        self.data_dir = tmp_path / "hub_data"
        self.gemini_dir = tmp_path / "global_gemini"
        self.browse_parent = tmp_path / "workspaces"
        self.proj_a = self.browse_parent / "project-alpha"
        self.proj_b = self.browse_parent / "project-beta"
        self.sample_upload = tmp_path / "说明附件.txt"
        self.version_file = version_file
        self.upgrade_to_version = upgrade_to_version
        self.fail_next_update = False
        self._setup_workspace()

        self._server: _TestUvicornServer | None = None
        self._thread: threading.Thread | None = None

    def _setup_workspace(self) -> None:
        (self.gemini_dir / "config").mkdir(parents=True, exist_ok=True)
        (self.gemini_dir / "config" / "mcp_config.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "codegraph": {
                            "command": "codegraph",
                            "args": ["serve", "--mcp"],
                            "env": {"GLOBAL_TOKEN": "secret-must-not-leak"},
                        },
                        "agy-hub": {
                            "command": "uv",
                            "args": ["run", "agy-agent", "mcp"],
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        self.proj_a.mkdir(parents=True, exist_ok=True)
        (self.proj_a / ".git").mkdir(exist_ok=True)
        (self.proj_a / ".agents").mkdir(exist_ok=True)
        (self.proj_a / ".agents" / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"ppwiki": {"command": "ppwiki", "args": []}}}),
            encoding="utf-8",
        )
        (self.proj_a / ".gemini").mkdir(exist_ok=True)
        (self.proj_a / ".gemini" / "settings.json").write_text(
            json.dumps({"mcpServers": {"gem_local": {"command": "gem-bin", "args": []}}}),
            encoding="utf-8",
        )

        self.proj_b.mkdir(parents=True, exist_ok=True)
        (self.proj_b / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"local_b": {"url": "http://127.0.0.1:4199/mcp"}}}),
            encoding="utf-8",
        )
        self.sample_upload.write_text("attachment-e2e-payload-2026", encoding="utf-8")

    def _build_model_catalog(self) -> ModelCatalog:
        def _runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=(
                    "gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\n"
                    "gemini-4-neon-high             Gemini 4 Neon (High)\n"
                    "claude-opus-5-5-medium         Claude Opus 5.5 (Medium)\n"
                    "claude-opus-5-5-high           Claude Opus 5.5 (High)\n"
                ),
                stderr="",
            )

        return ModelCatalog("agy", runner=_runner)

    def _build_usage_client(self) -> UsageClient:
        def _runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(list(cmd), 0, stdout=_SAMPLE_USAGE_OUTPUT, stderr="")

        return UsageClient("agy", runner=_runner)

    def _read_disk_version(self) -> str:
        if self.version_file is not None and self.version_file.is_file():
            for line in self.version_file.read_text(encoding="utf-8").splitlines():
                cleaned = line.strip()
                if cleaned:
                    return cleaned
        return "1.5.15"

    def _build_runtime_client(self) -> AgyRuntimeClient:
        def _runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
            if "--version" in cmd:
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=f"{self._read_disk_version()}\n", stderr=""
                )
            if self.fail_next_update:
                self.fail_next_update = False
                return subprocess.CompletedProcess(
                    list(cmd),
                    1,
                    stdout="",
                    stderr="simulated update network timeout",
                )
            cur = self._read_disk_version()
            target = self.upgrade_to_version
            if self.version_file is not None and target and cur != target:
                self.version_file.write_text(f"{target}\n", encoding="utf-8")
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout=f"Updated {cur} -> {target}\n", stderr=""
                )
            return subprocess.CompletedProcess(
                list(cmd), 0, stdout="Already up to date.\n", stderr=""
            )

        return AgyRuntimeClient(
            "agy",
            global_gemini_dir=self.gemini_dir,
            runner=_runner,
            which=lambda _bin: "/usr/local/bin/agy",
        )

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        cfg = HubConfig(
            host="127.0.0.1",
            port=self.port,
            data_dir=self.data_dir,
            global_gemini_dir=self.gemini_dir,
            agy_bin="agy",
            control_rpc_timeout_sec=5.0,
            cancel_grace_timeout_sec=1.0,
            auto_update_on_startup=False,
        )
        acp_cmd = [sys.executable, "-u", str(FAKE_ACP_SCRIPT)]
        if self.version_file is not None:
            acp_cmd.extend(["--version-file", str(self.version_file)])
        app = create_app(
            cfg,
            acp_command_override=acp_cmd,
            model_catalog=self._build_model_catalog(),
            usage_client=self._build_usage_client(),
            runtime_client=self._build_runtime_client(),
            web_dir=REAL_WEB_DIR,
            heartbeat_sec=0.25,
        )
        ready = threading.Event()
        uv_cfg = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=self.port,
            log_level="error",
            timeout_graceful_shutdown=0.5,
        )
        server = _TestUvicornServer(uv_cfg, ready)
        self._server = server

        def _run() -> None:
            asyncio.run(server.serve())

        thread = threading.Thread(target=_run, name="agy-hub-e2e-daemon", daemon=True)
        self._thread = thread
        thread.start()
        assert ready.wait(timeout=10.0), "Live E2E Daemon failed to start within 10s"

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10.0)
            assert not self._thread.is_alive(), "Live E2E Daemon failed to stop cleanly"
        self._server = None
        self._thread = None


@pytest.fixture(scope="module")
def live_daemon(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveDaemonHandle]:
    handle = LiveDaemonHandle(tmp_path_factory.mktemp("agy_web_v2_e2e"))
    handle.start()
    try:
        yield handle
    finally:
        handle.stop()


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    executable = discover_local_chromium_executable()
    with sync_playwright() as pw:
        launch_kwargs: dict[str, Any] = {"headless": True}
        if executable is not None:
            launch_kwargs["executable_path"] = executable
        br = pw.chromium.launch(**launch_kwargs)
        try:
            yield br
        finally:
            br.close()


def _assert_no_horizontal_overflow(page: Page, label: str) -> None:
    metrics = page.evaluate(
        "() => ({ scrollWidth: document.documentElement.scrollWidth, "
        "clientWidth: document.documentElement.clientWidth })"
    )
    assert metrics["scrollWidth"] <= metrics["clientWidth"], (
        f"Horizontal overflow at {label}: "
        f"scrollWidth={metrics['scrollWidth']} > clientWidth={metrics['clientWidth']}"
    )


def _assert_no_success_toast(page: Page) -> None:
    assert page.locator("#toast").count() == 0, "Legacy #toast element must not exist"
    assert not page.locator("#errorToast").is_visible(), (
        "Unexpected visible #errorToast on normal flow"
    )
    assert page.locator("#errorToast.show").count() == 0, (
        "Unexpected #errorToast.show on normal flow"
    )


def test_v2_web_console_real_chain_end_to_end(
    live_daemon: LiveDaemonHandle,
    browser: Browser,
) -> None:
    """End-to-end real-chain browser verification of the complete Phase 2 v2 Web Console."""
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()

    console_errors: list[str] = []
    page_errors: list[str] = []
    failed_responses: list[str] = []
    external_requests: list[str] = []
    send_payloads: list[dict[str, Any]] = []

    def _on_request(req: Any) -> None:
        parsed = urlparse(req.url)
        if parsed.scheme in ("http", "https") and parsed.hostname not in ("127.0.0.1", "localhost"):
            external_requests.append(req.url)
        if req.method == "POST" and parsed.path.endswith("/send"):
            raw = req.post_data
            if raw:
                send_payloads.append(json.loads(raw))

    def _on_response(resp: Any) -> None:
        if resp.status >= 400:
            failed_responses.append(f"{resp.status} {resp.request.method} {resp.url}")

    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on("request", _on_request)
    page.on("response", _on_response)

    try:
        # ------------------------------------------------------------------
        # 1. Load console, verify MYAI studio-light tokens & deleted v1 controls
        # ------------------------------------------------------------------
        page.goto(live_daemon.base_url, wait_until="domcontentloaded")
        expect(page.locator("#projectDropzone")).to_be_visible(timeout=5000)
        expect(page.locator('[data-el="hub-pill"]')).not_to_contain_text("断连", timeout=5000)

        tokens = page.evaluate(
            """() => {
                const cs = getComputedStyle(document.documentElement);
                return {
                    bgBase: cs.getPropertyValue('--bg-base').trim().toLowerCase(),
                    accent: cs.getPropertyValue('--accent-primary').trim().toLowerCase(),
                };
            }"""
        )
        assert tokens["bgBase"] == "#f4f6f6", f"Expected --bg-base #f4f6f6, got {tokens}"
        assert tokens["accent"] == "#0b8284", f"Expected --accent-primary #0b8284, got {tokens}"

        for removed_sel in (
            '[data-el="chk-interrupt"]',
            '[data-el="chk-wait"]',
            '[data-el="project-select"]',
            ".preview-bar",
            "#toast",
        ):
            assert page.locator(removed_sel).count() == 0, (
                f"Removed v1 control present: {removed_sel}"
            )

        _assert_no_horizontal_overflow(page, "initial-desktop")

        # Verify rail Help link points to /help and renders MYAI studio-light HTML cleanly
        help_link = page.locator('[data-el="help-link"]')
        expect(help_link).to_be_visible(timeout=5000)
        assert help_link.get_attribute("href") == "/help"
        help_page = context.new_page()
        help_console_errors: list[str] = []
        help_page.on(
            "console",
            lambda m: help_console_errors.append(m.text) if m.type == "error" else None,
        )
        try:
            help_resp = help_page.goto(
                f"{live_daemon.base_url}/help", wait_until="domcontentloaded"
            )
            assert help_resp is not None and help_resp.status == 200
            expect(help_page.locator(".help-article")).to_contain_text("18", timeout=5000)
            help_bg = help_page.evaluate(
                "() => getComputedStyle(document.documentElement)"
                ".getPropertyValue('--bg-base').trim().toLowerCase()"
            )
            assert help_bg == "#f4f6f6"
            assert help_console_errors == []
        finally:
            help_page.close()

        # ------------------------------------------------------------------
        # 2. Add Project A via Local FS Browser & Project B via file:// dropzone
        # ------------------------------------------------------------------
        page.locator("#projectDropzone").click()
        fs_input = page.locator('[data-el="fs-path-input"]')
        expect(fs_input).to_be_visible(timeout=5000)
        fs_input.fill(str(live_daemon.browse_parent))
        page.locator('[data-action="fs-go"]').click()

        alpha_entry = page.locator(f'[data-fs-enter="{live_daemon.proj_a.resolve()}"]')
        expect(alpha_entry).to_be_visible(timeout=5000)
        expect(alpha_entry).to_contain_text(".git")
        expect(alpha_entry).to_contain_text("MCP")
        alpha_entry.click()
        expect(page.locator("#fsCurrentCwd")).to_have_value(
            str(live_daemon.proj_a.resolve()), timeout=5000
        )
        page.locator('[data-action="fs-confirm-project"]').click()

        proj_a_node = page.locator(".tree-project-node").filter(has_text="project-alpha")
        expect(proj_a_node).to_be_visible(timeout=5000)
        proj_a_id = proj_a_node.get_attribute("data-project-node")
        assert proj_a_id

        # Drop file:// URI onto #projectDropzone to add Project B
        page.evaluate(
            """(uri) => {
                const dz = document.getElementById('projectDropzone');
                const dt = new DataTransfer();
                dt.setData('text/uri-list', uri);
                const ev = new DragEvent('drop', {
                    bubbles: true, cancelable: true, dataTransfer: dt
                });
                dz.dispatchEvent(ev);
            }""",
            live_daemon.proj_b.resolve().as_uri(),
        )
        proj_b_node = page.locator(".tree-project-node").filter(has_text="project-beta")
        expect(proj_b_node).to_be_visible(timeout=5000)
        proj_b_id = proj_b_node.get_attribute("data-project-node")
        assert proj_b_id

        # Inline rename Project A (immutable cwd preserved)
        page.locator(f'[data-rename-project="{proj_a_id}"]').click(force=True)
        rename_input = page.locator('[data-el="inline-rename-input"]')
        expect(rename_input).to_be_visible(timeout=5000)
        rename_input.fill("Alpha Workspace")
        rename_input.press("Enter")
        expect(page.locator(f'[data-project-node="{proj_a_id}"]')).to_contain_text(
            "Alpha Workspace", timeout=5000
        )

        # Delete empty Project B
        page.locator(f'[data-delete-project="{proj_b_id}"]').click(force=True)
        expect(page.locator(f'[data-project-node="{proj_b_id}"]')).to_have_count(0, timeout=5000)

        # Create Agent inside renamed Project A (+ Agent pre-binds disabled #fCwd)
        add_btn = page.locator(
            f'[data-project-node="{proj_a_id}"] [data-add-agent-project="{proj_a_id}"]'
        ).first
        add_btn.click(force=True)
        cwd_field = page.locator("#fCwd")
        expect(cwd_field).to_be_visible(timeout=5000)
        expect(cwd_field).to_be_disabled()
        expect(cwd_field).to_have_value(str(live_daemon.proj_a.resolve()))

        # Verify blocked self-hub MCP is disabled in catalog & .gemini/settings.json item appears
        blocked_item = page.locator('label.catalog-item.is-blocked[data-mcp-blocked="true"]')
        expect(blocked_item).to_be_visible(timeout=5000)
        expect(blocked_item.locator('input[type="checkbox"]')).to_be_disabled()
        expect(page.locator(".catalog-list")).to_contain_text("gem_local", timeout=5000)

        # Paste standard {"mcpServers": {...}} JSON into drawer JSON importer -> editable row!
        page.locator('[data-action="toggle-mcp-json-import"]').click()
        json_input = page.locator('[data-el="mcp-json-input"]')
        expect(json_input).to_be_visible(timeout=5000)
        json_input.fill(
            '{"mcpServers": {"pasted_api": {"url": "http://127.0.0.1:4199/mcp"}}}'
        )
        page.locator('[data-action="apply-mcp-json-import"]').click()
        expect(page.locator('[data-mcp-field="0::name"]')).to_have_value(
            "pasted_api", timeout=5000
        )
        expect(page.locator('[data-mcp-field="0::url"]')).to_have_value(
            "http://127.0.0.1:4199/mcp"
        )

        page.locator("#fName").fill("V2 Primary Agent")
        page.locator('[data-action="submit-form"]').click()

        expect(page.locator("#composerInput")).to_be_visible(timeout=5000)
        expect(page.locator(".tree-agent-row.active")).to_have_count(1)
        agent_id = page.locator("#workspace").get_attribute("data-active-agent-id")
        assert agent_id

        # Collapse Project A row -> active workspace agent MUST NOT change; reload persists collapse
        page.locator(f'.tree-project-toggle[data-toggle-project="{proj_a_id}"]').click()
        expect(page.locator(f'[data-project-row="{proj_a_id}"]')).to_have_attribute(
            "aria-expanded", "false"
        )
        assert page.locator("#workspace").get_attribute("data-active-agent-id") == agent_id

        page.reload(wait_until="domcontentloaded")
        expect(page.locator(f'[data-project-row="{proj_a_id}"]')).to_have_attribute(
            "aria-expanded", "false", timeout=5000
        )
        assert page.locator("#workspace").get_attribute("data-active-agent-id") == agent_id

        # Expand Project A back
        page.locator(f'.tree-project-toggle[data-toggle-project="{proj_a_id}"]').click()
        expect(page.locator(f'[data-project-row="{proj_a_id}"]')).to_have_attribute(
            "aria-expanded", "true"
        )
        _assert_no_success_toast(page)

        # ------------------------------------------------------------------
        # 3. Template A quick model picker popover & attachment upload -> path insertion
        # ------------------------------------------------------------------
        composer = page.locator("#composerInput")
        composer.fill("Inspect  now")

        assert page.locator("#composerModelSelect").count() == 0
        model_picker = page.locator("#btnModelPicker")
        expect(model_picker).to_be_visible(timeout=5000)
        model_picker.click()
        expect(page.locator('[data-el="model-popover"]')).to_be_visible(timeout=5000)
        page.locator('[data-pick-model="claude-opus-5-5-high"]').click()
        expect(page.locator('[data-el="topbar-model"]')).to_have_text(
            "claude-opus-5-5-high", timeout=5000
        )
        expect(model_picker).to_contain_text("claude-opus-5-5-high")
        expect(page.locator('[data-el="model-popover"]')).to_have_count(0)
        expect(composer).to_have_value("Inspect  now")

        # Confirm Inspector synced model, pasted custom MCP, and initial last_called_by
        page.locator("#btnOpenInspector").click()
        expect(page.locator('[data-inspector-model="true"]')).to_contain_text(
            "claude-opus-5-5-high", timeout=5000
        )
        expect(page.locator(".drawer-body")).to_contain_text("pasted_api")
        expect(page.locator('[data-el="inspector-last-called-by"]')).to_contain_text("尚未调用")
        page.locator('[data-action="close-drawer"]').first.click()
        _assert_no_success_toast(page)

        # Position cursor at index 8 (between "Inspect " and " now") and upload real file
        composer.evaluate("el => { el.focus(); el.setSelectionRange(8, 8); }")
        page.locator("#composerFileInput").set_input_files(str(live_daemon.sample_upload))

        expected_upload_dir = (live_daemon.data_dir / "tmp" / "uploads" / agent_id).resolve()
        expect(composer).to_have_value(
            re_compile_path(expected_upload_dir, "说明附件.txt"),
            timeout=5000,
        )
        draft_after_upload = composer.input_value()
        assert draft_after_upload.startswith("Inspect ")
        assert draft_after_upload.endswith(" now")
        uploaded_files = list(expected_upload_dir.iterdir())
        assert len(uploaded_files) == 1
        assert uploaded_files[0].read_text(encoding="utf-8") == "attachment-e2e-payload-2026"
        assert str(uploaded_files[0].resolve()) in draft_after_upload
        _assert_no_success_toast(page)

        # ------------------------------------------------------------------
        # 4. Shift+Enter, IME guard, Enter send (interrupt:false, wait:false),
        #    default-expanded Thinking + GFM table + sandboxed HTML, strict Stop
        # ------------------------------------------------------------------
        composer.fill("[TOOL] 第一行")
        composer.press("Shift+Enter")
        expect(composer).to_have_value("[TOOL] 第一行\n")
        assert page.locator(".turn-block").count() == 0
        composer.type("第二行")

        # IME composing Enter MUST NOT send
        composer.evaluate(
            """(el) => {
                el.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
                el.dispatchEvent(new KeyboardEvent('keydown', {
                    key: 'Enter', bubbles: true, cancelable: true, isComposing: true
                }));
                el.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
            }"""
        )
        assert page.locator(".turn-block").count() == 0

        # Real Enter sends with strict { interrupt: false, wait: false }
        composer.press("Enter")
        turn1 = page.locator(".turn-block").first
        expect(turn1.locator(".md-table-wrap table")).to_be_visible(timeout=8000)
        assert len(send_payloads) >= 1
        assert send_payloads[-1]["interrupt"] is False
        assert send_payloads[-1]["wait"] is False

        # Historical Thinking & Tool default collapsed -> 1st click expands -> 2nd click collapses
        th_btn = turn1.locator("button[data-toggle-thinking]").first
        tc_btn = turn1.locator("button[data-toggle-tool]").first
        expect(th_btn).to_have_attribute("aria-expanded", "false")
        expect(tc_btn).to_have_attribute("aria-expanded", "false")
        expect(turn1.locator(".trace-thinking-prose")).to_have_count(0)
        th_btn.click()
        expect(th_btn).to_have_attribute("aria-expanded", "true")
        expect(turn1.locator(".trace-thinking-prose")).to_be_visible()
        th_btn.click()
        expect(th_btn).to_have_attribute("aria-expanded", "false")
        expect(turn1.locator(".trace-thinking-prose")).to_have_count(0)

        # GFM table + sandboxed HTML iframe + zero XSS execution
        expect(turn1.locator(".md-table-wrap table del")).to_have_text("old")
        expect(turn1.locator(".md-table-wrap table strong")).to_have_text("ok")
        iframe = turn1.locator("iframe.md-html-frame")
        expect(iframe).to_be_visible()
        assert iframe.get_attribute("sandbox") == ""
        srcdoc = iframe.get_attribute("srcdoc") or ""
        assert "HTML Preview OK" in srcdoc and "<script" not in srcdoc.lower()
        expect(turn1.locator("details.md-html-source")).to_be_visible()
        assert page.evaluate("() => window.__xss === undefined") is True

        # Breadcrumb auto-titled from turn 1 prompt
        expect(page.locator("#btnOpenHistory")).to_contain_text("[TOOL] 第一行", timeout=5000)
        _assert_no_success_toast(page)

        # Strict dual-state Send <-> Stop on [HOLD] turn (Decision #9: picker/slash read-only)
        composer.fill("[HOLD] pause for stop check")
        composer.press("Enter")
        expect(page.locator("#btnStop")).to_be_visible(timeout=5000)
        expect(page.locator("#btnSend")).to_have_count(0)
        expect(composer).to_be_disabled()
        expect(model_picker).to_have_class(re.compile(r"\bis-locked\b"))
        expect(page.locator("#btnAttachFile")).to_be_disabled()

        page.locator("#btnStop").click()
        expect(page.locator("#btnSend")).to_be_visible(timeout=5000)
        expect(page.locator("#btnStop")).to_have_count(0)
        expect(composer).to_be_enabled()
        expect(model_picker).not_to_have_class(re.compile(r"\bis-locked\b"))
        expect(page.locator("#btnAttachFile")).to_be_enabled()
        _assert_no_success_toast(page)

        # ------------------------------------------------------------------
        # 5. Multi-session History Drawer & Quota/Models Drawer
        # ------------------------------------------------------------------
        page.locator("#btnNewSession").click()
        expect(page.locator(".turn-block")).to_have_count(0, timeout=5000)
        expect(page.locator("#btnOpenHistory")).to_contain_text("新对话", timeout=5000)
        ses2_id = page.locator("#workspace").get_attribute("data-active-session-id")
        assert ses2_id

        composer.fill("session two unique keyword")
        composer.press("Enter")
        expect(page.locator(".turn-block")).to_have_count(1, timeout=8000)
        expect(page.locator(".turn-block .assistant-prose")).to_contain_text(
            "session two unique keyword", timeout=8000
        )

        # Open History drawer, search Session 1 keyword, switch back to Session 1
        page.locator("#btnOpenHistory").click()
        hist_search = page.locator('[data-el="history-search"]')
        expect(hist_search).to_be_visible(timeout=5000)
        hist_search.fill("第一行")
        ses1_btn = page.locator("button[data-switch-session]").filter(has_text="第一行").first
        expect(ses1_btn).to_be_visible(timeout=5000)
        ses1_btn.click()

        expect(page.locator(".turn-block")).to_have_count(2, timeout=5000)
        assert page.locator("#workspace").get_attribute("data-active-session-id") != ses2_id

        # Re-open History drawer & delete inactive Session 2
        page.locator("#btnOpenHistory").click()
        expect(page.locator(f'[data-ask-delete-session="{ses2_id}"]')).to_be_visible(timeout=5000)
        page.locator(f'[data-ask-delete-session="{ses2_id}"]').click()
        page.locator(f'[data-confirm-delete-session="{ses2_id}"]').click()
        expect(page.locator(f'[data-switch-session="{ses2_id}"]')).to_have_count(0, timeout=5000)
        page.locator('[data-action="close-drawer"]').first.click()

        # Quota & Models drawer: bars, refresh, and "切当前 Agent"
        page.locator("#btnOpenQuota").click()
        expect(page.locator(".quota-card")).to_have_count(2, timeout=5000)
        expect(page.locator(".drawer-body")).to_contain_text("78%")
        expect(page.locator(".drawer-body")).to_contain_text("66%")
        page.locator('[data-action="refresh-quota"]').click()
        page.locator('[data-action="refresh-models"]').click()
        switch_btn = page.locator('[data-switch-agent-model="gemini-4-neon-xhigh"]')
        expect(switch_btn).to_be_enabled(timeout=5000)
        switch_btn.click()
        expect(page.locator('[data-el="topbar-model"]')).to_have_text(
            "gemini-4-neon-xhigh", timeout=5000
        )
        expect(model_picker).to_contain_text("gemini-4-neon-xhigh")
        page.locator('[data-action="close-drawer"]').first.click()
        _assert_no_success_toast(page)

        # ------------------------------------------------------------------
        # 6. Responsive 1280x800 & 375x812 zero-overflow + delete cleans uploads
        # ------------------------------------------------------------------
        _assert_no_horizontal_overflow(page, "desktop-1280x800")
        page.set_viewport_size({"width": 375, "height": 812})
        _assert_no_horizontal_overflow(page, "mobile-375x812")
        page.set_viewport_size({"width": 1280, "height": 800})

        # Two-step delete Agent in Inspector -> verify last_called_by='人工' & uploads removed!
        page.locator("#btnOpenInspector").click()
        expect(page.locator('[data-el="inspector-last-called-by"]')).to_contain_text(
            "人工", timeout=5000
        )
        page.locator(f'[data-ask-delete-agent="{agent_id}"]').click()
        page.locator(f'[data-confirm-delete-agent="{agent_id}"]').click()
        expect(page.locator(f'[data-select-agent="{agent_id}"]')).to_have_count(0, timeout=5000)
        assert not expected_upload_dir.exists(), (
            f"Upload directory not cleaned after agent deletion: {expected_upload_dir}"
        )

        _assert_no_success_toast(page)
        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Uncaught page errors: {page_errors}"
        assert failed_responses == [], f"Unexpected HTTP >= 400: {failed_responses}"
        assert external_requests == [], f"Unexpected external CDN requests: {external_requests}"
    finally:
        context.close()


def re_compile_path(upload_dir: Path, suffix_name: str) -> Any:
    return re.compile(re.escape(str(upload_dir)) + r"/\d+_[0-9a-f]{6}_" + re.escape(suffix_name))


def _seed_heavy_trace_turns(
    db_path: Path,
    *,
    agent_id: str,
    session_id: str,
    count: int = 15,
) -> list[str]:
    """Seed `count` heavy-trace historical turns + realistic token usage directly into SQLite."""
    store = SQLiteStore(db_path)
    turn_ids: list[str] = []
    thought_pad = "A" * 8192
    output_pad = "Z" * 12288
    for idx in range(1, count + 1):
        tid = new_id("trn")
        turn_ids.append(tid)
        is_err_tool = idx == count - 1
        store.create_turn(
            Turn(
                turn_id=tid,
                agent_id=agent_id,
                session_id=session_id,
                source=Origin.HUMAN,
                status=TurnStatus.COMPLETED,
                created_at=utc_now_iso(),
                finished_at=utc_now_iso(),
                duration_ms=150,
                wait_command=build_wait_command(agent_id, tid),
                user_prompt=f"Heavy prompt #{idx}",
                thinking=[
                    ThinkingBlock(
                        id="th_1",
                        summary=f"思考摘要 #{idx}",
                        content=f"Heavy thought #{idx}\n\n{thought_pad}",
                        duration_ms=45,
                    )
                ],
                tool_calls=[
                    ToolCallRecord(
                        id="tc_1",
                        tool_name="run_command" if is_err_tool else "read_file",
                        status=ToolCallStatus.ERROR if is_err_tool else ToolCallStatus.OK,
                        duration_ms=30,
                        args=json.dumps({"path": f"src/mod_{idx}.py"}),
                        output=f"Heavy tool output #{idx}\n{output_pad}",
                    )
                ],
                assistant_markdown=f"Assistant reply #{idx}",
            )
        )
    store.update_agent_runtime(
        agent_id,
        token_usage=TokenUsage(input=48000, output=12000, thinking=4000, limit=200000),
    )
    return turn_ids


def _read_dom_identity(page: Page, turn_id: str) -> Any:
    return page.evaluate(
        '(tid) => document.querySelector(`.turn-block[data-turn-id="${tid}"]`)?.__domIdentity',
        turn_id,
    )


def test_v3_lightweight_stream_model_picker_slash_and_compact_real_chain(
    live_daemon: LiveDaemonHandle,
    browser: Browser,
) -> None:
    """Real-chain E2E for lightweight stream, DOM identity, model picker, slash & /compact."""
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()

    console_errors: list[str] = []
    page_errors: list[str] = []
    unexpected_http_errors: list[str] = []
    external_requests: list[str] = []
    allow_error_status: set[int] = set()
    trace_detail_reqs: list[str] = []
    summary_detail_bytes: list[int] = []

    def _on_request(req: Any) -> None:
        parsed = urlparse(req.url)
        if parsed.scheme in ("http", "https") and parsed.hostname not in ("127.0.0.1", "localhost"):
            external_requests.append(req.url)
        if req.method == "GET" and parsed.path.endswith("/messages") and "turn_id=" in parsed.query:
            trace_detail_reqs.append(req.url)

    def _on_response(resp: Any) -> None:
        parsed = urlparse(resp.url)
        if (
            resp.request.method == "GET"
            and parsed.path.startswith("/api/agents/agt_")
            and parsed.path.count("/") == 3
            and "trace_mode=summary" in parsed.query
            and resp.status == 200
        ):
            summary_detail_bytes.append(len(resp.body()))
        if resp.status >= 400 and resp.status not in allow_error_status:
            unexpected_http_errors.append(f"{resp.status} {resp.request.method} {resp.url}")

    def _on_console(msg: Any) -> None:
        if msg.type != "error":
            return
        if allow_error_status and "Failed to load resource" in msg.text:
            return
        console_errors.append(msg.text)

    page.on("console", _on_console)
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on("request", _on_request)
    page.on("response", _on_response)

    agent_id = ""
    try:
        # Setup: create a fresh agent via real HTTP API & seed 15 heavy-trace turns in SQLite
        create_resp = page.request.post(
            f"{live_daemon.base_url}/api/agents",
            data=json.dumps({"name": "V3 Stream Agent", "cwd": str(live_daemon.proj_a)}),
            headers={"Content-Type": "application/json"},
        )
        assert create_resp.status == 201, create_resp.text()
        created_agent = create_resp.json()
        agent_id = created_agent["agent_id"]
        session_id = created_agent["active_session_id"]
        seeded_ids = _seed_heavy_trace_turns(
            live_daemon.data_dir / "hub.db",
            agent_id=agent_id,
            session_id=session_id,
            count=15,
        )

        # Measure full 15-turn payload baseline for >= 90% size reduction check
        full_resp = page.request.get(
            f"{live_daemon.base_url}/api/agents/{agent_id}?turn_limit=50&trace_mode=full"
        )
        assert full_resp.status == 200
        full_bytes = len(full_resp.body())

        # ------------------------------------------------------------------
        # 1. AC #1: Lightweight 10-turn load (>=90% drop), collapsed traces (incl. error),
        #    lazy single-turn fetch + failure inline retry + 0-req cache + load-older anchor
        # ------------------------------------------------------------------
        page.goto(live_daemon.base_url, wait_until="domcontentloaded")
        expect(page.locator(f'[data-select-agent="{agent_id}"]')).to_be_visible(timeout=5000)
        page.locator(f'[data-select-agent="{agent_id}"]').click()
        expect(page.locator("#workspace")).to_have_attribute(
            "data-active-agent-id", agent_id, timeout=5000
        )
        expect(page.locator(".turn-block")).to_have_count(10, timeout=5000)
        assert summary_detail_bytes, "Expected GET /api/agents/{id}?trace_mode=summary response"
        reduction = 1.0 - (summary_detail_bytes[-1] / full_bytes)
        assert reduction >= 0.90, f"Expected >=90% payload drop, got {reduction:.2%}"

        expect(page.locator('[data-action="load-older"]')).to_contain_text("剩余 5 轮")
        # All 10 historical thinking & tool calls (incl. error tool on turn #14) default collapsed
        assert page.locator('button[data-toggle-thinking][aria-expanded="true"]').count() == 0
        assert page.locator('button[data-toggle-tool][aria-expanded="true"]').count() == 0
        err_turn = page.locator(f'.turn-block[data-turn-id="{seeded_ids[13]}"]')
        expect(err_turn.locator(".trace-item.error button[data-toggle-tool]")).to_have_attribute(
            "aria-expanded", "false"
        )

        # Simulated trace fetch failure -> inline error + working retry -> single-turn cache
        target_tid = seeded_ids[14]
        target_turn = page.locator(f'.turn-block[data-turn-id="{target_tid}"]')
        fail_once = [True]

        def _fail_first_trace(route: Route) -> None:
            if fail_once[0]:
                fail_once[0] = False
                route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "error": {
                                "code": "TRACE_FETCH_ERR",
                                "message": "Simulated trace error",
                                "details": {},
                            }
                        }
                    ),
                )
                return
            route.continue_()

        trace_url_glob = f"**/api/agents/{agent_id}/messages*turn_id={target_tid}*"
        allow_error_status.add(500)
        page.route(trace_url_glob, _fail_first_trace)
        try:
            target_turn.locator("button[data-toggle-tool]").click()
            expect(target_turn.locator(".trace-body-error")).to_contain_text(
                "TRACE_FETCH_ERR", timeout=5000
            )
            retry_btn = target_turn.locator(f'button[data-retry-trace="{target_tid}"]')
            expect(retry_btn).to_be_visible()
        finally:
            page.unroute(trace_url_glob, _fail_first_trace)
            allow_error_status.discard(500)

        reqs_before_retry = len(trace_detail_reqs)
        target_turn.locator(f'button[data-retry-trace="{target_tid}"]').click()
        expect(target_turn.locator(".trace-body")).to_contain_text(
            "Heavy tool output #15", timeout=5000
        )
        assert len(trace_detail_reqs) == reqs_before_retry + 1

        # Whole-turn cache: collapse + re-expand tool & open thinking on same turn -> 0 extra reqs
        cached_req_count = len(trace_detail_reqs)
        target_turn.locator("button[data-toggle-tool]").click()
        expect(target_turn.locator("button[data-toggle-tool]")).to_have_attribute(
            "aria-expanded", "false"
        )
        target_turn.locator("button[data-toggle-tool]").click()
        expect(target_turn.locator(".trace-body")).to_contain_text("Heavy tool output #15")
        target_turn.locator("button[data-toggle-thinking]").click()
        expect(target_turn.locator(".trace-thinking-prose")).to_contain_text("Heavy thought #15")
        delta_reqs = len(trace_detail_reqs) - cached_req_count
        assert delta_reqs == 0, f"Expected 0 extra trace requests from cache, got {delta_reqs}"
        # Collapse back so turn #15 stays tidy
        target_turn.locator("button[data-toggle-tool]").click()
        target_turn.locator("button[data-toggle-thinking]").click()

        # Load older 5 turns -> prepends turns #1..#5 and preserves viewport scroll anchor
        anchor_tid = seeded_ids[5]
        stream_el = page.locator('#workspace [data-region="stream"]')
        stream_el.evaluate("el => { el.scrollTop = 0; }")
        anchor_top_before = page.locator(f'.turn-block[data-turn-id="{anchor_tid}"]').evaluate(
            "el => el.getBoundingClientRect().top"
        )
        page.locator('[data-action="load-older"]').click()
        expect(page.locator(".turn-block")).to_have_count(15, timeout=5000)
        expect(page.locator(".load-older-exhausted")).to_contain_text("已加载全部 15 轮对话")
        scroll_top_after = stream_el.evaluate("el => el.scrollTop")
        assert scroll_top_after > 200, (
            f"Expected scrollTop compensation > 200, got {scroll_top_after}"
        )
        anchor_top_after = page.locator(f'.turn-block[data-turn-id="{anchor_tid}"]').evaluate(
            "el => el.getBoundingClientRect().top"
        )
        assert abs(anchor_top_after - anchor_top_before) <= 2.5, (
            f"Scroll anchor jumped on prepend: before={anchor_top_before}, after={anchor_top_after}"
        )

        # ------------------------------------------------------------------
        # 2. AC #2: Incremental DOM preservation across SSE stream & 1s elapsed tick
        # ------------------------------------------------------------------
        page.evaluate(
            "(tid) => { "
            "const el = document.querySelector(`.turn-block[data-turn-id=\"${tid}\"]`); "
            "if (!el) throw new Error('missing turn'); "
            "el.__domIdentity = 'kept'; "
            "}",
            target_tid,
        )

        composer = page.locator("#composerInput")
        composer.fill("[HOLD] incremental tick dom check")
        composer.press("Enter")
        expect(page.locator("#btnStop")).to_be_visible(timeout=5000)
        expect(page.locator(".turn-block")).to_have_count(16, timeout=5000)

        # Wait for the real 1-second elapsed timer tick to patch ONLY the running turn's duration
        running_dur = page.locator(".turn-block").last.locator('[data-el="turn-duration"]')
        expect(running_dur).to_have_text(re.compile(r"· [1-9]\.\ds \(进行中\)"), timeout=5000)
        assert _read_dom_identity(page, target_tid) == "kept"

        # Verify Decision #9 running-state locks right while [HOLD] is active!
        page.locator("#btnSlashMenu").click()
        expect(page.locator('[data-el="slash-popover"]')).to_be_visible(timeout=5000)
        for mut_cmd in ("/new", "/compact", "/model"):
            expect(page.locator(f'button[data-run-slash="{mut_cmd}"]')).to_be_disabled()
        for ro_cmd in ("/history", "/usage", "/help"):
            expect(page.locator(f'button[data-run-slash="{ro_cmd}"]')).to_be_enabled()
        page.locator('button[data-run-slash="/usage"]').click()
        expect(page.locator(".quota-card")).to_have_count(2, timeout=5000)
        page.locator('[data-action="close-drawer"]').first.click()

        page.locator("#btnModelPicker").click()
        expect(page.locator('[data-el="model-popover"] .popover-notice-bar')).to_contain_text(
            "运行中", timeout=5000
        )
        expect(page.locator('[data-pick-model="claude-opus-5-5-medium"]')).to_be_disabled()
        page.keyboard.press("Escape")
        expect(page.locator('[data-el="model-popover"]')).to_have_count(0)

        page.locator("#btnStop").click()
        expect(page.locator("#btnSend")).to_be_visible(timeout=5000)

        # Stream a normal completed turn and verify historical DOM node identity is still preserved
        composer.fill("normal completed stream turn")
        composer.press("Enter")
        expect(page.locator(".turn-block")).to_have_count(17, timeout=5000)
        expect(page.locator(".turn-block").last.locator(".assistant-prose")).to_contain_text(
            "normal completed stream turn", timeout=8000
        )
        assert _read_dom_identity(page, target_tid) == "kept"

        # ------------------------------------------------------------------
        # 3. AC #3: Quick model switcher popover, search, recent persistence,
        #    family + effort chips, /model linkage & DOM preservation on switch
        # ------------------------------------------------------------------
        page.locator("#btnModelPicker").click()
        model_search = page.locator("#modelSearchInput")
        expect(model_search).to_be_visible(timeout=5000)
        expect(page.locator(".model-family-row")).to_have_count(2)
        opus_row = page.locator(".model-family-row").filter(has_text="Claude Opus 5.5")
        expect(opus_row.locator(".effort-chip")).to_have_count(2)

        model_search.fill("opus")
        expect(page.locator(".model-family-row")).to_have_count(1)
        assert page.evaluate("() => document.activeElement?.id") == "modelSearchInput"

        opus_row.locator('[data-pick-model="claude-opus-5-5-medium"]').click()
        expect(page.locator('[data-el="topbar-model"]')).to_have_text(
            "claude-opus-5-5-medium", timeout=5000
        )
        expect(page.locator('[data-el="model-popover"]')).to_have_count(0)

        # Model switch MUST preserve historical .turn-block DOM identity!
        assert _read_dom_identity(page, target_tid) == "kept", (
            "Switching model rebuilt historical .turn-block DOM nodes!"
        )

        # Recent models pinned & persisted in localStorage
        page.locator("#btnModelPicker").click()
        expect(
            page.locator('.recent-model-pill[data-pick-model="claude-opus-5-5-medium"]')
        ).to_be_visible(timeout=5000)
        page.keyboard.press("Escape")

        # /model <keyword> opens pre-filtered popover; /model <exact-id> switches directly
        composer.fill("/model gemini")
        composer.press("Enter")
        expect(page.locator("#modelSearchInput")).to_have_value("gemini", timeout=5000)
        expect(page.locator(".model-family-row")).to_have_count(1)
        expect(page.locator(".model-family-row")).to_contain_text("Gemini 4 Neon")
        page.keyboard.press("Escape")

        composer.fill("/model claude-opus-5-5-high")
        composer.press("Enter")
        expect(page.locator('[data-el="topbar-model"]')).to_have_text(
            "claude-opus-5-5-high", timeout=5000
        )
        expect(page.locator('[data-el="model-popover"]')).to_have_count(0)

        # ------------------------------------------------------------------
        # 4. AC #4: `/` 6-command keyboard nav, /help card, /home/... path guard, unknown /foo
        # ------------------------------------------------------------------
        composer.fill("/")
        expect(page.locator('[data-el="slash-popover"]')).to_be_visible(timeout=5000)
        expect(page.locator('[data-el="slash-popover"] .slash-item')).to_have_count(6)
        composer.press("ArrowDown")
        composer.press("ArrowDown")
        expect(page.locator('button[data-run-slash="/model"]')).to_have_attribute(
            "aria-selected", "true"
        )
        composer.press("ArrowUp")
        expect(page.locator('button[data-run-slash="/compact"]')).to_have_attribute(
            "aria-selected", "true"
        )
        composer.press("Tab")
        expect(composer).to_have_value("/compact ")
        expect(page.locator('[data-el="slash-popover"]')).to_have_count(0)

        composer.fill("/")
        expect(page.locator('[data-el="slash-popover"]')).to_be_visible(timeout=5000)
        composer.press("Escape")
        expect(page.locator('[data-el="slash-popover"]')).to_have_count(0)

        # /help dismissible inline card does not alter turn count
        turns_before_help = page.locator(".turn-block").count()
        composer.fill("/help")
        composer.press("Enter")
        expect(page.locator('[data-el="help-popover"]')).to_be_visible(timeout=5000)
        expect(page.locator('[data-el="help-popover"] .help-row')).to_have_count(6)
        assert page.locator(".turn-block").count() == turns_before_help
        page.locator('[data-el="help-popover"] [data-action="close-popover"]').click()
        expect(page.locator('[data-el="help-popover"]')).to_have_count(0)

        # Unknown /foo -> inline composer error (zero network error)
        composer.fill("/foo")
        composer.press("Enter")
        expect(page.locator('[data-region="composer-error"]')).to_contain_text(
            "UNKNOWN_SLASH_COMMAND", timeout=5000
        )
        page.locator('[data-action="dismiss-composer-error"]').click()
        expect(page.locator('[data-region="composer-error"] .inline-error-box')).to_have_count(0)

        # Absolute path /home/... MUST NOT open slash popover or trigger slash dispatch
        composer.fill("/home/user/notes.txt")
        assert page.locator('[data-el="slash-popover"]').count() == 0
        composer.press("Enter")
        expect(page.locator(".turn-block")).to_have_count(turns_before_help + 1, timeout=5000)
        expect(page.locator(".turn-block").last.locator(".user-bubble")).to_have_text(
            "/home/user/notes.txt"
        )
        expect(page.locator(".turn-block").last.locator(".assistant-prose")).to_contain_text(
            "/home/user/notes.txt", timeout=8000
        )

        # ------------------------------------------------------------------
        # 5. AC #5: In-place /compact (Stop cancel zero corruption -> real compact + token drop ->
        #    duplicate 409 -> reload persistence -> clean next turn -> /new empty 409)
        # ------------------------------------------------------------------
        # Earlier fake_acp turns legitimately replaced seeded 64.0k with live 300 tokens
        # after v4 removed the high-water-mark max() lock; re-seed 64.0k to assert /compact drop.
        SQLiteStore(live_daemon.data_dir / "hub.db").update_agent_runtime(
            agent_id,
            token_usage=TokenUsage(input=48000, output=12000, thinking=4000, limit=200000),
        )
        page.reload(wait_until="domcontentloaded")
        expect(page.locator("#workspace")).to_have_attribute(
            "data-active-agent-id", agent_id, timeout=5000
        )
        composer = page.locator("#composerInput")
        expect(page.locator(".token-meter")).to_contain_text("64.0k", timeout=5000)
        meter_before = page.locator(".token-meter").inner_text()
        assert "64.0k" in meter_before, f"Expected seeded 64.0k meter, got {meter_before}"

        # (a) Mid-flight /compact [HOLD] + Stop cancels safely with zero checkpoint created
        composer.fill("/compact [HOLD]")
        composer.press("Enter")
        expect(page.locator('[data-el="compacting-banner"]')).to_be_visible(timeout=5000)
        expect(page.locator("#btnStop")).to_be_visible(timeout=5000)
        page.locator("#btnStop").click()
        expect(page.locator("#btnSend")).to_be_visible(timeout=5000)
        expect(page.locator('[data-el="compacting-banner"]')).to_have_count(0)
        expect(page.locator(".compact-block[data-compact-id]")).to_have_count(0)

        # (b) Real /compact with focus inserts divider + collapsible card & drops token meter
        composer.fill("/compact 保留E2E契约")
        composer.press("Enter")
        compact_block = page.locator(".compact-block[data-compact-id]").first
        expect(compact_block).to_be_visible(timeout=8000)
        expect(compact_block.locator(".compact-divider-label")).to_contain_text("上下文已压缩")
        expect(compact_block.locator(".compact-focus-chip")).to_contain_text("保留E2E契约")
        expect(compact_block.locator(".compact-token-pill")).to_contain_text("64.0k →")
        # Newly created checkpoint auto-expands -> toggle collapses & re-expands cleanly
        expect(compact_block.locator(".compact-card-body")).to_be_visible()
        compact_block.locator("button[data-toggle-compact]").click()
        expect(compact_block.locator(".compact-card-body")).to_have_count(0)
        compact_block.locator("button[data-toggle-compact]").click()
        expect(compact_block.locator(".compact-card-body")).to_be_visible()

        meter_after = page.locator(".token-meter").inner_text()
        assert "64.0k" not in meter_after, f"Expected token meter drop after compact: {meter_after}"

        # (c) Immediate duplicate /compact -> 409 ALREADY_COMPACTED inline error
        allow_error_status.add(409)
        try:
            composer.fill("/compact")
            composer.press("Enter")
            expect(page.locator('[data-region="composer-error"]')).to_contain_text(
                "ALREADY_COMPACTED", timeout=5000
            )
            page.locator('[data-action="dismiss-composer-error"]').click()
        finally:
            allow_error_status.discard(409)

        # (d) Reload persists checkpoint card + recent models in localStorage
        page.reload(wait_until="domcontentloaded")
        expect(page.locator(".compact-block[data-compact-id]")).to_have_count(1, timeout=5000)
        reloaded_cp = page.locator(".compact-block[data-compact-id]").first
        expect(reloaded_cp.locator("button[data-toggle-compact]")).to_have_attribute(
            "aria-expanded", "false"
        )
        reloaded_cp.locator("button[data-toggle-compact]").click()
        expect(reloaded_cp.locator(".compact-summary-prose")).to_contain_text("保留E2E契约")

        page.locator("#btnModelPicker").click()
        expect(
            page.locator('.recent-model-pill[data-pick-model="claude-opus-5-5-medium"]')
        ).to_be_visible(timeout=5000)
        page.keyboard.press("Escape")

        # (e) Next turn after compact has clean user bubble while ACP receives seeded summary
        composer = page.locator("#composerInput")
        composer.fill("压缩后首轮验证")
        composer.press("Enter")
        expect(page.locator(".turn-block").last.locator(".user-bubble")).to_have_text(
            "压缩后首轮验证", timeout=5000
        )
        expect(page.locator(".turn-block").last.locator(".assistant-prose")).to_contain_text(
            "<compacted_context_summary>", timeout=8000
        )

        # (f) /new creates empty session -> /compact fails inline with 409 COMPACT_EMPTY_SESSION
        composer.fill("/new 空会话压缩检查")
        composer.press("Enter")
        expect(page.locator("#btnOpenHistory")).to_contain_text("空会话压缩检查", timeout=5000)
        expect(page.locator(".turn-block")).to_have_count(0, timeout=5000)
        allow_error_status.add(409)
        try:
            composer.fill("/compact")
            composer.press("Enter")
            expect(page.locator('[data-region="composer-error"]')).to_contain_text(
                "COMPACT_EMPTY_SESSION", timeout=5000
            )
            page.locator('[data-action="dismiss-composer-error"]').click()
        finally:
            allow_error_status.discard(409)

        # ------------------------------------------------------------------
        # 6. AC #6: Desktop 1280x800 & Mobile 375x812 zero overflow & zero errors
        # ------------------------------------------------------------------
        _assert_no_horizontal_overflow(page, "v3-desktop-1280x800")
        page.set_viewport_size({"width": 375, "height": 812})
        _assert_no_horizontal_overflow(page, "v3-mobile-375x812")
        page.locator("#btnModelPicker").click()
        expect(page.locator('[data-el="model-popover"]')).to_be_visible(timeout=5000)
        _assert_no_horizontal_overflow(page, "v3-mobile-375x812-model-popover")
        page.keyboard.press("Escape")

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Uncaught page errors: {page_errors}"
        assert unexpected_http_errors == [], f"Unexpected HTTP >= 400: {unexpected_http_errors}"
        assert external_requests == [], f"Unexpected external requests: {external_requests}"
    finally:
        if agent_id:
            page.request.delete(f"{live_daemon.base_url}/api/agents/{agent_id}")
        context.close()


def test_v4_runtime_version_management_and_usage_drop_real_chain(
    tmp_path: Path,
    browser: Browser,
) -> None:
    """Real-chain Playwright E2E for v4 post-compaction usage drop, CLI updates & ACP switching."""
    ver_file = tmp_path / "agy_version.txt"
    ver_file.write_text("1.5.16\n", encoding="utf-8")
    v4_daemon = LiveDaemonHandle(
        tmp_path / "daemon",
        version_file=ver_file,
        upgrade_to_version="1.5.17",
    )
    v4_daemon.start()

    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()

    console_errors: list[str] = []
    page_errors: list[str] = []
    unexpected_http_errors: list[str] = []
    external_requests: list[str] = []
    allow_error_status: set[int] = set()

    def _on_request(req: Any) -> None:
        parsed = urlparse(req.url)
        if parsed.scheme in ("http", "https") and parsed.hostname not in ("127.0.0.1", "localhost"):
            external_requests.append(req.url)

    def _on_response(resp: Any) -> None:
        if resp.status >= 400 and resp.status not in allow_error_status:
            unexpected_http_errors.append(f"{resp.status} {resp.request.method} {resp.url}")

    def _on_console(msg: Any) -> None:
        if msg.type != "error":
            return
        if allow_error_status and "Failed to load resource" in msg.text:
            return
        console_errors.append(msg.text)

    page.on("console", _on_console)
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.on("request", _on_request)
    page.on("response", _on_response)

    screenshot_dir_raw = os.environ.get("AGY_V4_SCREENSHOT_DIR", "").strip()
    screenshot_dir = Path(screenshot_dir_raw) if screenshot_dir_raw else None
    if screenshot_dir is not None:
        screenshot_dir.mkdir(parents=True, exist_ok=True)

    idle_agent_id = ""
    running_agent_id = ""
    try:
        # Create two real persistent agents while disk CLI is v1.5.16
        r1 = page.request.post(
            f"{v4_daemon.base_url}/api/agents",
            data=json.dumps({"name": "架构助手", "cwd": str(v4_daemon.proj_a)}),
            headers={"Content-Type": "application/json"},
        )
        assert r1.status == 201, r1.text()
        idle_agent_id = r1.json()["agent_id"]

        r2 = page.request.post(
            f"{v4_daemon.base_url}/api/agents",
            data=json.dumps({"name": "前端与门禁联调测试执行器", "cwd": str(v4_daemon.proj_a)}),
            headers={"Content-Type": "application/json"},
        )
        assert r2.status == 201, r2.text()
        running_agent_id = r2.json()["agent_id"]

        # ------------------------------------------------------------------
        # 1. Post-compaction live token meter drop ([USAGE_DROP] -> 53.7k / 1.0M)
        #    + zero auto-compact threshold config UI (Decision #20)
        # ------------------------------------------------------------------
        page.goto(v4_daemon.base_url, wait_until="domcontentloaded")
        expect(page.locator(f'[data-select-agent="{idle_agent_id}"]')).to_be_visible(timeout=5000)
        expect(page.locator('[data-el="rail-cli-ver"]')).to_have_text("agy v1.5.16", timeout=5000)
        expect(page.locator('[data-el="rail-cli-badge"]')).to_contain_text("就绪", timeout=5000)
        initial_footer_h = page.locator("#btnOpenQuota").evaluate(
            "el => Math.round(el.getBoundingClientRect().height * 10) / 10"
        )

        page.locator(f'[data-select-agent="{idle_agent_id}"]').click()
        expect(page.locator("#workspace")).to_have_attribute(
            "data-active-agent-id", idle_agent_id, timeout=5000
        )

        composer = page.locator("#composerInput")
        composer.fill("[USAGE_DROP] 验证自动压缩用量回落")
        composer.press("Enter")
        expect(page.locator(".turn-block").last.locator(".assistant-prose")).to_contain_text(
            "[USAGE_DROP]", timeout=8000
        )
        # Must reflect post-compaction 53.7k / 1.0M, NEVER stuck at high-water 530.0k!
        expect(page.locator(".token-meter")).to_contain_text("53.7k / 1.0M", timeout=5000)
        assert "530" not in page.locator(".token-meter").inner_text()
        assert page.locator("text=自动压缩阈值").count() == 0

        # Reload verifies reduced 53.7k / 1.0M persisted cleanly in SQLite
        page.reload(wait_until="domcontentloaded")
        page.locator(f'[data-select-agent="{idle_agent_id}"]').click()
        expect(page.locator(".token-meter")).to_contain_text("53.7k / 1.0M", timeout=5000)

        # Tag turn DOM node to later prove SSE runtime.updated never rebuilds workspace stream
        first_turn_id = page.locator(".turn-block").first.get_attribute("data-turn-id")
        assert first_turn_id
        page.evaluate(
            "(tid) => {"
            ' const el = document.querySelector(`.turn-block[data-turn-id="${tid}"]`);'
            ' if (el) el.__domIdentity = "v4-stream-alive";'
            " }",
            first_turn_id,
        )

        # Start a live running [HOLD] turn on Running Agent (now both processes live on v1.5.16)
        send_hold = page.request.post(
            f"{v4_daemon.base_url}/api/agents/{running_agent_id}/send",
            data=json.dumps(
                {"prompt": "[HOLD] long running task", "source": "human", "wait": False}
            ),
            headers={"Content-Type": "application/json"},
        )
        assert send_hold.status == 202, send_hold.text()
        expect(
            page.locator(f'[data-select-agent="{running_agent_id}"].is-running')
        ).to_be_visible(timeout=5000)

        # ------------------------------------------------------------------
        # 2. Failed manual `agy update` (502 AGY_UPDATE_FAILED) surfaces inline + rail badge
        # ------------------------------------------------------------------
        page.locator("#btnOpenQuota").click()
        expect(page.locator('[data-el="drawer-title"]')).to_have_text(
            "运行环境与额度", timeout=5000
        )
        expect(page.locator('[data-el="runtime-disk-version"]')).to_have_text(
            "v1.5.16", timeout=5000
        )

        v4_daemon.fail_next_update = True
        allow_error_status.add(502)
        try:
            page.locator('[data-action="runtime-update"]').click()
            expect(page.locator('[data-el="runtime-update-error"]')).to_contain_text(
                "AGY_UPDATE_FAILED", timeout=8000
            )
            expect(page.locator('[data-el="rail-cli-badge"]')).to_contain_text(
                "更新失败", timeout=5000
            )
            err_footer_h = page.locator("#btnOpenQuota").evaluate(
                "el => Math.round(el.getBoundingClientRect().height * 10) / 10"
            )
            assert err_footer_h == initial_footer_h, (
                f"Rail footer height jitter on error: {initial_footer_h} -> {err_footer_h}"
            )
        finally:
            allow_error_status.discard(502)

        # ------------------------------------------------------------------
        # 3. Retry manual `agy update` (1.5.16 -> 1.5.17) via inline error Retry button:
        #    auto-recycles idle outdated process & flags running outdated process (`1 旧版`)
        # ------------------------------------------------------------------
        page.locator('[data-el="runtime-update-error"] [data-action="runtime-update"]').click()
        expect(page.locator('[data-el="runtime-disk-version"]')).to_have_text(
            "v1.5.17", timeout=8000
        )
        expect(page.locator('[data-el="runtime-status-badge"]')).to_contain_text(
            "已更新 1.5.16 → 1.5.17", timeout=5000
        )
        expect(page.locator('[data-el="rail-cli-ver"]')).to_have_text("agy v1.5.17", timeout=5000)
        expect(page.locator('[data-el="rail-cli-badge"]')).to_contain_text("1 旧版", timeout=5000)
        expect(page.locator('[data-el="runtime-action-notice"]')).to_contain_text(
            "自动回收 1 个空闲旧进程", timeout=5000
        )
        expect(
            page.locator(f'[data-runtime-resume-agent="{running_agent_id}"]')
        ).to_be_visible(timeout=5000)
        expect(
            page.locator(f'[data-runtime-process-row="{idle_agent_id}"]')
        ).to_have_count(0, timeout=5000)

        # ------------------------------------------------------------------
        # 4. Both idle & running outdated processes (`2 旧版`):
        #    respawn Idle Agent on v1.5.17, bump disk to v1.5.18, test manual batch idle
        #    recycle + per-process interrupt-and-resume + responsive 1280x800 & 375x812
        # ------------------------------------------------------------------
        send_idle_17 = page.request.post(
            f"{v4_daemon.base_url}/api/agents/{idle_agent_id}/send",
            data=json.dumps({"prompt": "respawn on 1.5.17", "source": "human", "wait": True}),
            headers={"Content-Type": "application/json"},
        )
        assert send_idle_17.status == 200, send_idle_17.text()

        # Simulate external CLI upgrade to v1.5.18 on disk and refresh via drawer reopen
        ver_file.write_text("1.5.18\n", encoding="utf-8")
        v4_daemon.upgrade_to_version = "1.5.18"
        page.locator('[data-action="close-drawer"]').first.click()
        page.locator("#btnOpenQuota").click()

        expect(page.locator('[data-el="runtime-disk-version"]')).to_have_text(
            "v1.5.18", timeout=5000
        )
        expect(page.locator('[data-el="rail-cli-badge"]')).to_contain_text("2 旧版", timeout=5000)
        expect(page.locator('[data-action="runtime-recycle-idle"]')).to_contain_text(
            "回收全部空闲旧进程 (1)", timeout=5000
        )
        expect(page.locator('[data-action="runtime-resume-running"]')).to_contain_text(
            "打断并切新版续跑 (1)", timeout=5000
        )
        stale_footer_h = page.locator("#btnOpenQuota").evaluate(
            "el => Math.round(el.getBoundingClientRect().height * 10) / 10"
        )
        assert stale_footer_h == initial_footer_h, (
            f"Rail footer height jitter on stale: {initial_footer_h} -> {stale_footer_h}"
        )

        _assert_no_horizontal_overflow(page, "v4-desktop-1280x800-outdated")
        if screenshot_dir is not None:
            page.evaluate(
                '() => { const b = document.querySelector(\'[data-el="drawer-body"]\');'
                " if (b) b.scrollTop = 0; }"
            )
            page.screenshot(
                path=str(screenshot_dir / "v4-live-outdated-desktop.png"),
                animations="disabled",
            )

        page.set_viewport_size({"width": 375, "height": 812})
        _assert_no_horizontal_overflow(page, "v4-mobile-375x812-outdated")
        if screenshot_dir is not None:
            page.evaluate(
                '() => { const b = document.querySelector(\'[data-el="drawer-body"]\');'
                " if (b) b.scrollTop = 0; }"
            )
            page.screenshot(
                path=str(screenshot_dir / "v4-live-mobile-375.png"),
                animations="disabled",
            )
        page.set_viewport_size({"width": 1280, "height": 800})

        # Manual batch idle recycle -> removes Idle Agent from live pool (2 旧版 -> 1 旧版)
        page.locator('[data-action="runtime-recycle-idle"]').click()
        expect(page.locator('[data-el="rail-cli-badge"]')).to_contain_text("1 旧版", timeout=8000)
        expect(
            page.locator(f'[data-runtime-process-row="{idle_agent_id}"]')
        ).to_have_count(0, timeout=5000)

        # Per-process interrupt-and-resume on Running Agent -> switches to v1.5.18 & settles
        page.locator(f'[data-runtime-resume-agent="{running_agent_id}"]').click()
        expect(
            page.locator(f'[data-runtime-process-row="{running_agent_id}"]')
        ).to_contain_text("v1.5.18 · 最新", timeout=10000)
        expect(page.locator('[data-el="rail-cli-badge"]')).not_to_contain_text("旧版", timeout=5000)

        # ------------------------------------------------------------------
        # 5. Out-of-band SSE `runtime.updated` push updates left rail & drawer live
        #    WITHOUT any browser click/reload AND preserves workspace DOM identity
        # ------------------------------------------------------------------
        ext_update = page.request.post(f"{v4_daemon.base_url}/api/runtime/update")
        assert ext_update.status == 200, ext_update.text()
        expect(page.locator('[data-el="runtime-status-badge"]')).to_contain_text(
            "已是最新 1.5.18", timeout=5000
        )
        expect(page.locator('[data-el="rail-cli-badge"]')).to_contain_text("已最新", timeout=5000)
        latest_footer_h = page.locator("#btnOpenQuota").evaluate(
            "el => Math.round(el.getBoundingClientRect().height * 10) / 10"
        )
        assert latest_footer_h == initial_footer_h, (
            f"Rail footer height jitter on latest: {initial_footer_h} -> {latest_footer_h}"
        )

        # Verify workspace turn DOM node survived SSE runtime.updated untouched!
        assert _read_dom_identity(page, first_turn_id) == "v4-stream-alive", (
            "SSE runtime.updated unexpectedly rebuilt workspace stream DOM!"
        )

        if screenshot_dir is not None:
            page.evaluate(
                '() => { const b = document.querySelector(\'[data-el="drawer-body"]\');'
                " if (b) b.scrollTop = 0; }"
            )
            page.screenshot(
                path=str(screenshot_dir / "v4-live-updated-desktop.png"),
                animations="disabled",
            )

        assert console_errors == [], f"Console errors: {console_errors}"
        assert page_errors == [], f"Uncaught page errors: {page_errors}"
        assert unexpected_http_errors == [], f"Unexpected HTTP >= 400: {unexpected_http_errors}"
        assert external_requests == [], f"Unexpected external requests: {external_requests}"
    finally:
        for aid in (idle_agent_id, running_agent_id):
            if aid:
                page.request.delete(f"{v4_daemon.base_url}/api/agents/{aid}")
        context.close()
        v4_daemon.stop()
