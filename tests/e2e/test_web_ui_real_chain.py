"""Real-chain Playwright v2 browser E2E against live localhost Daemon + fake_acp.py (zero mocks).

Starts Chromium and the localhost uvicorn Daemon once per module using an offline local Chromium
binary, and verifies every Phase 2 v2 MYAI studio-light visual, collapsible project tree, local FS
browser, drag-drop, inline rename, strict dual-state Send/Stop, footer model switcher, streaming
temp upload, multi-session history, quota/models drawer, MD/HTML/Thinking, and cleanup contract.
"""

from __future__ import annotations

import asyncio
import json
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
from playwright.sync_api import Browser, Page, expect, sync_playwright

from agy_hub.api.app import create_app
from agy_hub.config import HubConfig
from agy_sdk.catalog import ModelCatalog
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

    def __init__(self, tmp_path: Path) -> None:
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.root_tmp = tmp_path
        self.data_dir = tmp_path / "hub_data"
        self.gemini_dir = tmp_path / "global_gemini"
        self.browse_parent = tmp_path / "workspaces"
        self.proj_a = self.browse_parent / "project-alpha"
        self.proj_b = self.browse_parent / "project-beta"
        self.sample_upload = tmp_path / "说明附件.txt"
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
            if "--version" in cmd:
                return subprocess.CompletedProcess(list(cmd), 0, stdout="1.5.15\n", stderr="")
            return subprocess.CompletedProcess(
                list(cmd),
                0,
                stdout=(
                    "gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\n"
                    "claude-opus-5-5-high           Claude Opus 5.5 (High)\n"
                ),
                stderr="",
            )

        return ModelCatalog("agy", runner=_runner)

    def _build_usage_client(self) -> UsageClient:
        def _runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(list(cmd), 0, stdout=_SAMPLE_USAGE_OUTPUT, stderr="")

        return UsageClient("agy", runner=_runner)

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
        )
        app = create_app(
            cfg,
            acp_command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
            model_catalog=self._build_model_catalog(),
            usage_client=self._build_usage_client(),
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
        # 3. Composer footer model switcher & attachment upload -> path insertion
        # ------------------------------------------------------------------
        composer = page.locator("#composerInput")
        composer.fill("Inspect  now")

        model_select = page.locator("#composerModelSelect")
        model_select.select_option("claude-opus-5-5-high")
        expect(page.locator('[data-el="topbar-model"]')).to_have_text(
            "claude-opus-5-5-high", timeout=5000
        )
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

        # Thinking default expanded -> 1st click collapses -> 2nd click re-expands
        th_btn = turn1.locator("button[data-toggle-thinking]").first
        expect(th_btn).to_have_attribute("aria-expanded", "true")
        expect(turn1.locator(".trace-thinking-prose")).to_be_visible()
        th_btn.click()
        expect(th_btn).to_have_attribute("aria-expanded", "false")
        expect(turn1.locator(".trace-thinking-prose")).to_have_count(0)
        th_btn.click()
        expect(th_btn).to_have_attribute("aria-expanded", "true")
        expect(turn1.locator(".trace-thinking-prose")).to_be_visible()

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

        # Strict dual-state Send <-> Stop on [HOLD] turn
        composer.fill("[HOLD] pause for stop check")
        composer.press("Enter")
        expect(page.locator("#btnStop")).to_be_visible(timeout=5000)
        expect(page.locator("#btnSend")).to_have_count(0)
        expect(composer).to_be_disabled()
        expect(model_select).to_be_disabled()
        expect(page.locator("#btnAttachFile")).to_be_disabled()

        page.locator("#btnStop").click()
        expect(page.locator("#btnSend")).to_be_visible(timeout=5000)
        expect(page.locator("#btnStop")).to_have_count(0)
        expect(composer).to_be_enabled()
        expect(model_select).to_be_enabled()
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
        expect(model_select).to_have_value("gemini-4-neon-xhigh")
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
    import re

    return re.compile(re.escape(str(upload_dir)) + r"/\d+_[0-9a-f]{6}_" + re.escape(suffix_name))
