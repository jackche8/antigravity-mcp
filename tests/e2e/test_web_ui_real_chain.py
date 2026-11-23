"""Real-chain Playwright browser E2E against live localhost Daemon + fake_acp.py (zero mocks).

Starts Chromium and the localhost uvicorn Daemon once per module, discovers an existing offline
Chromium binary from ~/.cache/ms-playwright/ or system Chrome, and exercises every Phase 2
Template A visual, state, SSE streaming, catalog, filtering, and human-intervention contract.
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

import httpx
import pytest
import uvicorn
from playwright.sync_api import Browser, Page, expect, sync_playwright

from agy_hub.api.app import create_app
from agy_hub.config import HubConfig
from agy_hub.logic.catalog import ModelCatalog

REPO_ROOT = Path(__file__).resolve().parents[2]
FAKE_ACP_SCRIPT = REPO_ROOT / "tests" / "helpers" / "fake_acp.py"
REAL_WEB_DIR = REPO_ROOT / "src" / "agy_hub" / "web"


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
    """Runs real create_app() + uvicorn in a background thread; supports real stop & restart."""

    def __init__(self, tmp_path: Path) -> None:
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.data_dir = tmp_path / "hub_data"
        self.gemini_dir = tmp_path / "global_gemini"
        self.proj_a = tmp_path / "project-alpha"
        self.proj_long = (
            tmp_path
            / ("very-long-workspace-root-" + "x" * 52)
            / "nested-subproject-for-truncation-check"
        )
        self._setup_workspace()

        # Optional gate to hold GET /api/meta deterministically for real loading-skeleton E2E.
        self.meta_entered = threading.Event()
        self.meta_release = threading.Event()
        self.meta_release.set()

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
                        }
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
        (self.proj_a / ".mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "local_proj_mcp": {
                            "url": "http://127.0.0.1:4199/mcp",
                            "headers": {"X-Local-Key": "secret-local-header"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        self.proj_long.mkdir(parents=True, exist_ok=True)
        (self.proj_long / ".git").mkdir(exist_ok=True)

    def _build_model_catalog(self) -> ModelCatalog:
        meta_entered = self.meta_entered
        meta_release = self.meta_release

        def _runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
            if "--version" in cmd:
                return subprocess.CompletedProcess(list(cmd), 0, stdout="1.5.14\n", stderr="")
            meta_entered.set()
            meta_release.wait(timeout=10.0)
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
    handle = LiveDaemonHandle(tmp_path_factory.mktemp("agy_web_e2e"))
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


def test_web_ui_template_a_real_chain_end_to_end(
    live_daemon: LiveDaemonHandle,
    browser: Browser,
) -> None:
    """Single browser session covering AC6 + Req #2 end-to-end against real Daemon + fake_acp."""
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()

    console_errors: list[str] = []
    page_errors: list[str] = []
    http_errors: list[str] = []
    failed_requests: list[str] = []
    external_requests: list[str] = []
    allow_disconnect_errors = False

    def _on_console(msg: Any) -> None:
        if msg.type == "error" and not allow_disconnect_errors:
            console_errors.append(str(msg.text))

    def _on_pageerror(err: Any) -> None:
        page_errors.append(str(err))

    def _on_request(req: Any) -> None:
        parsed = urlparse(req.url)
        if parsed.scheme in ("http", "https") and parsed.hostname not in ("127.0.0.1", "localhost"):
            external_requests.append(req.url)

    def _on_requestfailed(req: Any) -> None:
        if not allow_disconnect_errors:
            failed_requests.append(f"{req.method} {req.url}: {req.failure}")

    def _on_response(resp: Any) -> None:
        if resp.status >= 400 and not allow_disconnect_errors:
            http_errors.append(f"{resp.status} {resp.url}")

    page.on("console", _on_console)
    page.on("pageerror", _on_pageerror)
    page.on("request", _on_request)
    page.on("requestfailed", _on_requestfailed)
    page.on("response", _on_response)

    try:
        with httpx.Client(base_url=live_daemon.base_url, timeout=10.0) as api:
            # =====================================================================
            # 1. Real Loading Skeleton State -> Empty State -> CSS Tokens -> 0-Presets
            # =====================================================================
            live_daemon.meta_entered.clear()
            live_daemon.meta_release.clear()

            page.goto(live_daemon.base_url, wait_until="domcontentloaded")
            assert live_daemon.meta_entered.wait(timeout=5.0)
            expect(page.locator('#workspace[data-view-mode="loading"]')).to_be_visible()
            expect(page.locator(".skel-rail-item").first).to_be_visible()
            expect(page.locator(".skel-composer")).to_be_visible()

            live_daemon.meta_release.set()

            expect(page.locator('#workspace[data-view-mode="empty"]')).to_be_visible()
            expect(page.locator("#workspace")).to_contain_text("还没有正在运行的常驻 Agent")
            expect(page.locator('[data-el="hub-status-text"]')).to_have_text("已连接")

            # Verify Template A Cool-Slate CSS tokens & applied canvas background
            tokens = page.evaluate(
                """() => {
                    const root = getComputedStyle(document.documentElement);
                    return {
                        bgCanvas: root.getPropertyValue('--bg-canvas').trim().toUpperCase(),
                        accent: root.getPropertyValue('--accent').trim().toUpperCase(),
                        bodyBg: getComputedStyle(document.body).backgroundColor,
                    };
                }"""
            )
            assert tokens["bgCanvas"] == "#F4F6F9"
            assert tokens["accent"] == "#1D5B9E"
            assert tokens["bodyBg"] == "rgb(244, 246, 249)"
            _assert_no_horizontal_overflow(page, "desktop-empty-1280")

            # Delete seeded presets via real API -> verify 0-presets empty state
            seeded_presets = api.get("/api/presets").json()["items"]
            for preset in seeded_presets:
                del_resp = api.delete(f"/api/presets/{preset['preset_id']}")
                assert del_resp.status_code == 200

            page.locator('[data-action="open-presets"]').click()
            expect(page.locator("#drawerBackdrop.open")).to_be_visible()
            expect(page.locator("#drawerBackdrop")).to_contain_text("还没有可复用的角色预设")
            expect(page.locator("#drawerBackdrop")).to_contain_text("共 0 个角色预设")
            page.locator('.drawer-header [data-action="close-drawer"]').click()
            expect(page.locator("#drawerBackdrop.open")).to_have_count(0)

            # =====================================================================
            # 2. Real Hub Disconnect Error State & Recovery (real stop -> restart)
            # =====================================================================
            allow_disconnect_errors = True
            live_daemon.stop()

            expect(page.locator('[data-el="hub-status-text"]')).to_have_text("连接断开")
            expect(page.locator(".hub-dot.error")).to_be_visible()
            expect(page.locator('#workspace[data-view-mode="error"]')).to_be_visible()
            expect(page.locator("#workspace")).to_contain_text("本地 Hub 事件流连接异常")
            expect(page.locator('#workspace [data-action="reconnect"]')).to_be_visible()

            live_daemon.start()
            page.locator('#workspace [data-action="reconnect"]').click()

            expect(page.locator('[data-el="hub-status-text"]')).to_have_text("已连接")
            expect(page.locator('#workspace[data-view-mode="empty"]')).to_be_visible()
            allow_disconnect_errors = False

            # =====================================================================
            # 3. MCP-Created Agent (`MCP调用`) + limit==0 (0%, no NaN) + Live SSE Stream
            # =====================================================================
            r_mcp = api.post(
                "/api/agents",
                json={
                    "name": "MCP 协同助手",
                    "cwd": str(live_daemon.proj_a),
                    "created_by": "mcp",
                    "tools": ["read_file"],
                },
            )
            assert r_mcp.status_code == 201
            mcp_agent_id = r_mcp.json()["agent_id"]

            mcp_rail_item = page.locator(f'[data-select-agent="{mcp_agent_id}"]')
            expect(mcp_rail_item).to_be_visible()
            expect(mcp_rail_item.locator(".origin-badge.mcp")).to_have_text("MCP调用")
            expect(page.locator('#workspace[data-view-mode="agent"]')).to_be_visible()
            expect(
                page.locator('[data-region="header"] .origin-badge.mcp')
            ).to_have_text("MCP调用")

            # Verify token_usage.limit == 0 before first turn -> 0% bar width & zero NaN
            meter_info = page.evaluate(
                """() => {
                    const wrap = document.querySelector('.token-meter-wrap');
                    const fill = document.querySelector('.token-meter-wrap .meter-fill');
                    return {
                        text: wrap ? wrap.textContent : '',
                        widthStyle: fill ? fill.style.width : '',
                    };
                }"""
            )
            assert "NaN" not in meter_info["text"]
            assert "0 tokens" in meter_info["text"]
            assert meter_info["widthStyle"] == "0%"

            # Dispatch [TOOL] turn via external API -> live SSE renders thought, tool, prose, usage
            r_send = api.post(
                f"/api/agents/{mcp_agent_id}/send",
                json={"prompt": "[TOOL] analyze workspace", "source": "mcp", "wait": False},
            )
            assert r_send.status_code == 202

            turn_block = page.locator(".turn-block").first
            expect(turn_block).to_be_visible()
            expect(turn_block.locator(".origin-badge.mcp")).to_have_text("MCP调用")
            expect(turn_block.locator(".assistant-prose")).to_contain_text(
                "[gemini-4-neon-xhigh|turn=1] echo: [TOOL] analyze workspace"
            )

            # Thinking is expanded by default; 1st click collapses, 2nd click re-expands
            thinking_btn = turn_block.locator("[data-toggle-thinking]").first
            thinking_body = turn_block.locator(".trace-thinking-prose").first
            expect(thinking_btn).to_contain_text("思考过程")
            expect(thinking_btn).to_have_attribute("aria-expanded", "true")
            expect(thinking_body).to_be_visible()
            expect(thinking_body).to_contain_text("Thinking about: [TOOL] analyze workspace")

            thinking_btn.click()
            expect(thinking_btn).to_have_attribute("aria-expanded", "false")
            expect(turn_block.locator(".trace-thinking-prose")).to_have_count(0)

            thinking_btn.click()
            expect(thinking_btn).to_have_attribute("aria-expanded", "true")
            expect(thinking_body).to_contain_text("Thinking about: [TOOL] analyze workspace")

            # GFM table renders inside .md-table-wrap as table.md-table with header & body cells
            md_table = turn_block.locator(".assistant-prose .md-table-wrap table.md-table")
            expect(md_table).to_be_visible()
            expect(md_table.locator("thead th")).to_have_count(3)
            expect(md_table.locator("thead th").nth(0)).to_have_text("Module")
            expect(md_table.locator("thead th").nth(1)).to_have_text("Status")
            expect(md_table.locator("thead th").nth(2)).to_have_text("Notes")
            expect(md_table.locator("tbody tr")).to_have_count(2)
            expect(md_table.locator("tbody tr").nth(0).locator("td").nth(1)).to_contain_text("ok")
            expect(md_table.locator("tbody tr").nth(1).locator("td").nth(0)).to_have_text("sandbox")

            # Fenced ```html renders in sandboxed iframe[sandbox=""] (scripts stripped) + details
            html_card = turn_block.locator(".assistant-prose .md-html-card")
            expect(html_card).to_be_visible()
            html_frame = html_card.locator('iframe.md-html-frame[sandbox=""]')
            expect(html_frame).to_be_visible()
            srcdoc = html_frame.get_attribute("srcdoc") or ""
            assert "HTML Preview OK" in srcdoc
            assert "<script" not in srcdoc.lower()

            html_details = html_card.locator("details.md-html-source")
            expect(html_details).to_be_visible()
            assert html_details.get_attribute("open") is None
            html_details.locator("summary").click()
            assert html_details.get_attribute("open") is not None
            expect(html_details.locator("code")).to_contain_text("HTML Preview OK")

            # Parent-page XSS safety: zero script execution and zero <script> inside prose
            assert page.evaluate("() => window.__xss === undefined") is True
            expect(turn_block.locator(".assistant-prose script")).to_have_count(0)

            tool_btn = turn_block.locator("[data-toggle-tool]").first
            expect(tool_btn).to_contain_text("read_file")
            tool_btn.click()
            expect(turn_block).to_contain_text("README.md")
            expect(turn_block).to_contain_text("README content ok")

            # Token usage bar updated live from usage_update (non-zero, zero NaN)
            expect(page.locator(".token-meter-wrap")).to_contain_text("100 / 200,000")
            assert "NaN" not in (page.locator(".token-meter-wrap").text_content() or "")

            # =====================================================================
            # 4. Human Creates Preset & Agent via Drawer (/api/meta 14 tools + 3-source MCP)
            # =====================================================================
            page.locator('[data-action="open-presets"]').click()
            page.locator('[data-action="new-preset"]').click()
            expect(page.locator('[data-el="drawer-title"]')).to_have_text("新建角色预设")
            expect(page.locator("[data-tool-id]")).to_have_count(14)

            page.locator("#fName").fill("人工安全预设")
            page.locator("#fDesc").fill("从 3 源目录勾选 MCP 的人工预设")
            page.locator("#fCwd").fill(str(live_daemon.proj_a))
            page.locator('[data-action="refresh-catalog"]').click()

            # Verify all 3 catalog sources loaded and secrets are never leaked
            catalog_list = page.locator(".catalog-list")
            expect(catalog_list).to_contain_text("codegraph")
            expect(catalog_list).to_contain_text("全局")
            expect(catalog_list).to_contain_text("ppwiki")
            expect(catalog_list).to_contain_text("项目(AGY)")
            expect(catalog_list).to_contain_text("local_proj_mcp")
            expect(catalog_list).to_contain_text("项目(.mcp)")
            expect(catalog_list).to_contain_text("ENV:GLOBAL_TOKEN")
            assert "secret-must-not-leak" not in page.content()
            assert "secret-local-header" not in page.content()

            page.locator('input[data-catalog-ref="global::codegraph"]').check()
            page.locator('input[data-catalog-ref="project_agy::ppwiki"]').check()
            page.locator('[data-action="submit-form"]').click()

            # Presets drawer now displays the human-created preset with `人工` badge
            expect(page.locator('[data-el="drawer-title"]')).to_have_text("角色预设管理")
            preset_card = page.locator(".preset-item").first
            expect(preset_card).to_contain_text("人工安全预设")
            expect(preset_card.locator(".origin-badge.human")).to_have_text("人工")

            # Create Agent from that Preset via drawer
            preset_card.locator("[data-use-preset]").click()
            expect(page.locator('[data-el="drawer-title"]')).to_have_text("新建常驻 Agent")
            expect(page.locator("[data-tool-id]")).to_have_count(14)
            expect(page.locator('input[data-catalog-ref="global::codegraph"]')).to_be_checked()
            expect(page.locator('input[data-catalog-ref="project_agy::ppwiki"]')).to_be_checked()

            page.locator("#fName").fill("人工审查员")
            page.locator("#fCwd").fill(str(live_daemon.proj_a))
            page.locator('[data-action="submit-form"]').click()

            expect(page.locator("#drawerBackdrop.open")).to_have_count(0)
            expect(page.locator(".agent-heading")).to_have_text("人工审查员")
            expect(
                page.locator('[data-region="header"] .origin-badge.human')
            ).to_have_text("人工")

            # Verify Inspector shows attached catalog MCP refs
            page.locator("[data-open-inspector]").click()
            expect(page.locator("#drawerBackdrop")).to_contain_text("codegraph")
            expect(page.locator("#drawerBackdrop")).to_contain_text("ppwiki")
            page.locator('.drawer-header [data-action="close-drawer"]').click()

            # =====================================================================
            # 5. Long-Path Truncation, Desktop/Mobile Overflow, Origin & Project Filters
            # =====================================================================
            long_name = "LongWorkspaceAgent-" + "A" * 64
            r_long = api.post(
                "/api/agents",
                json={
                    "name": long_name,
                    "cwd": str(live_daemon.proj_long),
                    "created_by": "human",
                    "tools": [],
                },
            )
            assert r_long.status_code == 201
            long_agent_id = r_long.json()["agent_id"]

            expect(page.locator(".agent-item")).to_have_count(3)
            page.locator(f'[data-select-agent="{long_agent_id}"]').click()
            expect(page.locator(".agent-heading")).to_have_text(long_name)

            # Desktop (1280x800) + Mobile (375x812) zero horizontal overflow
            _assert_no_horizontal_overflow(page, "desktop-long-path-1280")

            page.set_viewport_size({"width": 375, "height": 812})
            _assert_no_horizontal_overflow(page, "mobile-375")
            page.locator('[data-action="toggle-rail"]').click()
            expect(page.locator("#rail.mobile-open")).to_be_visible()
            _assert_no_horizontal_overflow(page, "mobile-rail-open-375")
            page.keyboard.press("Escape")
            expect(page.locator("#rail.mobile-open")).to_have_count(0)
            page.set_viewport_size({"width": 1280, "height": 800})

            # Origin filters: MCP调用 / 人工 / 全部
            page.locator('[data-origin-filter="mcp"]').click()
            expect(page.locator(".agent-item")).to_have_count(1)
            expect(page.locator(".agent-item").first).to_contain_text("MCP 协同助手")

            page.locator('[data-origin-filter="human"]').click()
            expect(page.locator(".agent-item")).to_have_count(2)

            page.locator('[data-origin-filter="all"]').click()
            expect(page.locator(".agent-item")).to_have_count(3)

            # Project (cwd) filter
            page.locator('[data-el="project-select"]').select_option(
                str(live_daemon.proj_long.resolve())
            )
            expect(page.locator(".agent-item")).to_have_count(1)
            expect(page.locator(".agent-item").first).to_contain_text(long_name)

            page.locator('[data-el="project-select"]').select_option("ALL")
            expect(page.locator(".agent-item")).to_have_count(3)

            # =====================================================================
            # 6. Human Live Interventions: Interrupt & Send, Cancel, Retry ([CRASH])
            # =====================================================================
            page.locator(f'[data-select-agent="{mcp_agent_id}"]').click()
            expect(page.locator(".agent-heading")).to_have_text("MCP 协同助手")

            # 6a. Interrupt & Send (default interrupt=true cancels running [HOLD] turn)
            r_hold1 = api.post(
                f"/api/agents/{mcp_agent_id}/send",
                json={"prompt": "[HOLD] slow mcp work", "source": "mcp", "wait": False},
            )
            assert r_hold1.status_code == 202
            expect(
                page.locator('[data-region="header"] .status-badge.running')
            ).to_have_text("运行中")
            # Live in-flight ephemeral thought_delta + running tool_call visible BEFORE turn ends
            holding_turn = page.locator(".turn-block").last
            expect(holding_turn).to_contain_text("Holding turn until cancelled")
            expect(holding_turn).to_contain_text("run_command")
            expect(page.locator('[data-el="chk-interrupt"]')).to_be_checked()
            expect(page.locator('[data-action="send-message"]')).to_contain_text("打断并发送")

            page.locator('[data-el="composer-input"]').fill("human takeover prompt")
            page.locator('[data-action="send-message"]').click()

            expect(page.locator(".interrupted-note").first).to_be_visible()
            last_turn = page.locator(".turn-block").last
            expect(last_turn.locator(".origin-badge.human")).to_have_text("人工")
            expect(last_turn.locator(".assistant-prose")).to_contain_text(
                "echo: human takeover prompt"
            )
            expect(
                page.locator('[data-region="header"] .status-badge.idle')
            ).to_have_text("空闲")

            # 6b. Cancel button (`立即打断`) cancels active [HOLD] turn -> `已打断`
            r_hold2 = api.post(
                f"/api/agents/{mcp_agent_id}/send",
                json={"prompt": "[HOLD] cancel via ui", "source": "mcp", "wait": False},
            )
            assert r_hold2.status_code == 202
            cancel_btn = page.locator(
                f'[data-region="header"] [data-cancel-agent="{mcp_agent_id}"]'
            )
            expect(cancel_btn).to_be_visible()
            cancel_btn.click()

            expect(
                page.locator('[data-region="header"] .status-badge.interrupted')
            ).to_have_text("已打断")

            # 6c. Retry on errored turn ([CRASH] -> inline error box -> `重试本轮`)
            r_crash = api.post(
                f"/api/agents/{mcp_agent_id}/send",
                json={"prompt": "[CRASH] fatal test", "source": "mcp", "wait": False},
            )
            assert r_crash.status_code == 202
            expect(page.locator(".inline-error-box").last).to_contain_text("ACP_PROCESS_EXITED")
            retry_btn = page.locator("[data-retry-turn]").last
            expect(retry_btn).to_be_visible()
            turns_before_retry = page.locator(".turn-block").count()

            retry_btn.click()
            expect(page.locator(".turn-block")).to_have_count(turns_before_retry + 1)
            retried_turn = page.locator(".turn-block").last
            expect(retried_turn.locator(".origin-badge.human")).to_have_text("人工")
            expect(retried_turn.locator(".inline-error-box")).to_contain_text("ACP_PROCESS_EXITED")

            # =====================================================================
            # 7. Edit (`cwd` readonly/disabled), Clone, Close/Reopen, Two-step Delete
            # =====================================================================
            human_agent_item = page.locator(".agent-item", has_text="人工审查员")
            human_agent_item.click()
            expect(page.locator(".agent-heading")).to_have_text("人工审查员")

            # Edit drawer: cwd MUST be readonly & disabled
            page.locator("[data-open-inspector]").click()
            page.locator("[data-edit-agent]").click()
            expect(page.locator('[data-el="drawer-title"]')).to_have_text("编辑 Agent 配置")
            cwd_input = page.locator("#fCwd")
            expect(cwd_input).to_be_disabled()
            assert cwd_input.get_attribute("readonly") is not None

            page.locator("#fName").fill("人工审查员-已编辑")
            page.locator('[data-action="submit-form"]').click()
            expect(page.locator("#drawerBackdrop.open")).to_have_count(0)
            expect(page.locator(".agent-heading")).to_have_text("人工审查员-已编辑")

            # Clone
            page.locator("[data-open-inspector]").click()
            page.locator("[data-clone-agent]").click()
            expect(page.locator("#drawerBackdrop.open")).to_have_count(0)
            expect(page.locator(".agent-item")).to_have_count(4)

            # Close -> `.closed-banner` + disabled composer -> Reopen
            page.locator("[data-open-inspector]").click()
            page.locator("#drawerBackdrop [data-close-agent]").click()
            page.keyboard.press("Escape")
            expect(page.locator(".closed-banner")).to_be_visible()
            expect(page.locator(".closed-banner")).to_contain_text("409 AGENT_CLOSED")
            expect(
                page.locator('[data-region="header"] .status-badge.closed')
            ).to_have_text("已关闭")
            expect(page.locator('[data-el="composer-input"]')).to_be_disabled()

            page.locator(".closed-banner [data-reopen-agent]").click()
            expect(page.locator(".closed-banner")).to_have_count(0)
            expect(
                page.locator('[data-region="header"] .status-badge.idle')
            ).to_have_text("空闲")
            expect(page.locator('[data-el="composer-input"]')).to_be_enabled()

            # Two-step Delete -> live removal from rail
            page.locator("[data-open-inspector]").click()
            page.locator("[data-ask-delete-agent]").click()
            expect(page.locator(".confirm-strip")).to_be_visible()
            expect(page.locator(".confirm-strip")).to_contain_text("确认永久删除该 Agent")
            page.locator("[data-confirm-delete-agent]").click()
            expect(page.locator("#drawerBackdrop.open")).to_have_count(0)
            expect(page.locator(".agent-item")).to_have_count(3)

        assert external_requests == [], f"External CDN requests detected: {external_requests}"
        assert page_errors == [], f"Uncaught page errors: {page_errors}"
        assert console_errors == [], f"Console errors: {console_errors}"
        assert http_errors == [], f"Unexpected HTTP >=400 errors: {http_errors}"
        assert failed_requests == [], f"Failed requests: {failed_requests}"
    finally:
        page.close()
        context.close()
