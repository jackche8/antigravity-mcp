"""Real-chain HTTP REST + SSE + route-mount tests (live FastAPI/uvicorn + SQLite + fake_acp)."""

from __future__ import annotations

import asyncio
import inspect
import json
import socket
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response, UploadFile
from fastapi.routing import APIRoute

from agy_hub.api.app import create_app
from agy_hub.config import HubConfig
from agy_hub.logic.hub_client import HubClient
from agy_hub.logic.models import HubEvent
from agy_sdk.catalog import DEFAULT_MODEL, ModelCatalog
from agy_sdk.profile_store import MAX_SYSTEM_PROMPT_BYTES
from agy_sdk.runtime import AgyRuntimeClient
from agy_sdk.usage import UsageClient

FAKE_ACP_SCRIPT = Path(__file__).resolve().parents[1] / "helpers" / "fake_acp.py"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _fake_catalog() -> ModelCatalog:
    def _runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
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


def _fake_runtime_client(
    version: str = "1.5.14", *, gemini_dir: Path | None = None
) -> AgyRuntimeClient:
    def _runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(list(cmd), 0, stdout=f"{version}\n", stderr="")
        return subprocess.CompletedProcess(list(cmd), 0, stdout="Already up to date.\n", stderr="")

    return AgyRuntimeClient(
        "agy",
        global_gemini_dir=gemini_dir,
        runner=_runner,
        which=lambda _bin: "/usr/local/bin/agy",
    )


def _fake_usage_client() -> UsageClient:
    sample = (
        "Quota:\n"
        "Gemini Models          Weekly Limit Remaining     66%   2026-11-29 07:08 EST\n"
        "Gemini Models          Five Hour Limit Remaining  78%   2026-11-23 09:21 EST\n"
        "Claude and GPT models  Weekly Limit Remaining     48%   2026-11-30 00:19 EST\n"
        "Claude and GPT models  Five Hour Limit Remaining  100%  2026-11-23 13:35 EST\n"
    )

    def _runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(cmd), 0, stdout=sample, stderr="")

    return UsageClient("agy", runner=_runner)


def _make_workspace(tmp_path: Path) -> tuple[Path, Path]:
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)
    (gemini / "config" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "codegraph": {
                        "command": "codegraph",
                        "args": ["serve", "--mcp"],
                        "env": {"GLOBAL_SECRET": "never-echo-global"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".git").mkdir()
    (proj / ".agents").mkdir()
    (proj / ".agents" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"ppwiki": {"command": "ppwiki", "args": []}}}),
        encoding="utf-8",
    )
    return gemini, proj


class _NotifyingServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready_event = asyncio.Event()

    def install_signal_handlers(self) -> None:
        # Never hijack pytest's SIGTERM/SIGINT handlers when running in-process.
        return

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready_event.set()


@asynccontextmanager
async def _live_server(
    tmp_path: Path,
    *,
    web_dir: Path | None = None,
    heartbeat_sec: float = 0.2,
    model_catalog: ModelCatalog | None = None,
    usage_client: UsageClient | None = None,
    runtime_client: AgyRuntimeClient | None = None,
    auto_update_on_startup: bool = False,
    acp_command_override: Sequence[str] | None = None,
    app_out: list[FastAPI] | None = None,
    asgi_wrapper: Callable[[FastAPI], Any] | None = None,
) -> AsyncIterator[tuple[str, Path, Path]]:
    gemini, proj = _make_workspace(tmp_path)
    port = _free_port()
    cfg = HubConfig(
        host="127.0.0.1",
        port=port,
        data_dir=tmp_path / "data",
        global_gemini_dir=gemini,
        agy_bin="agy",
        control_rpc_timeout_sec=5.0,
        cancel_grace_timeout_sec=1.0,
        auto_update_on_startup=auto_update_on_startup,
    )
    app = create_app(
        cfg,
        acp_command_override=(
            acp_command_override
            if acp_command_override is not None
            else [sys.executable, "-u", str(FAKE_ACP_SCRIPT)]
        ),
        model_catalog=model_catalog or _fake_catalog(),
        usage_client=usage_client or _fake_usage_client(),
        runtime_client=runtime_client or _fake_runtime_client(gemini_dir=gemini),
        web_dir=web_dir if web_dir is not None else tmp_path / "missing_web",
        heartbeat_sec=heartbeat_sec,
    )
    if app_out is not None:
        app_out.append(app)
    served_app: Any = asgi_wrapper(app) if asgi_wrapper is not None else app
    uv_cfg = uvicorn.Config(served_app, host="127.0.0.1", port=port, log_level="error")
    server = _NotifyingServer(uv_cfg)
    task = asyncio.create_task(server.serve())
    await asyncio.wait_for(server.ready_event.wait(), timeout=5.0)
    try:
        yield f"http://127.0.0.1:{port}", gemini, proj
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)


def _iter_mounted_api_routes(
    routes: Sequence[object], prefix: str = ""
) -> list[tuple[str, APIRoute]]:
    found: list[tuple[str, APIRoute]] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append((prefix + route.path, route))
        elif hasattr(route, "original_router"):
            inc_prefix = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            sub_routes = getattr(route.original_router, "routes", [])
            found.extend(_iter_mounted_api_routes(sub_routes, prefix + inc_prefix))
    return found


def test_route_mount_table_and_endpoint_signatures(tmp_path: Path) -> None:
    gemini, _proj = _make_workspace(tmp_path)
    cfg = HubConfig(data_dir=tmp_path / "data", global_gemini_dir=gemini)
    app = create_app(cfg, model_catalog=_fake_catalog())

    mounted: set[tuple[str, str]] = set()
    for full_path, route in _iter_mounted_api_routes(app.routes):
        for method in route.methods:
            mounted.add((method, full_path))
        # route-mount guard: eval_str=True ensures PEP 563 annotations resolve to real types
        sig = inspect.signature(route.endpoint, eval_str=True)
        if "request" in sig.parameters:
            assert sig.parameters["request"].annotation is Request, full_path
        if "response" in sig.parameters:
            assert sig.parameters["response"].annotation is Response, full_path
        if "file" in sig.parameters:
            assert sig.parameters["file"].annotation is UploadFile, full_path

    expected = {
        ("GET", "/api/health"),
        ("GET", "/api/meta"),
        ("GET", "/api/mcp-catalog"),
        ("GET", "/api/usage"),
        ("GET", "/api/models"),
        ("GET", "/api/help"),
        ("GET", "/api/settings"),
        ("PUT", "/api/settings"),
        ("GET", "/api/events"),
        ("GET", "/api/runtime"),
        ("POST", "/api/runtime/update"),
        ("POST", "/api/runtime/processes/recycle"),
        ("POST", "/api/runtime/processes/interrupt-resume"),
        ("GET", "/api/projects"),
        ("POST", "/api/projects"),
        ("PATCH", "/api/projects/{project_id}"),
        ("DELETE", "/api/projects/{project_id}"),
        ("GET", "/api/fs/list"),
        ("GET", "/api/agents"),
        ("POST", "/api/agents"),
        ("GET", "/api/agents/{agent_id}"),
        ("PATCH", "/api/agents/{agent_id}"),
        ("POST", "/api/agents/{agent_id}/clone"),
        ("POST", "/api/agents/{agent_id}/send"),
        ("POST", "/api/agents/{agent_id}/cancel"),
        ("POST", "/api/agents/{agent_id}/close"),
        ("POST", "/api/agents/{agent_id}/reopen"),
        ("DELETE", "/api/agents/{agent_id}"),
        ("GET", "/api/agents/{agent_id}/messages"),
        ("POST", "/api/agents/{agent_id}/uploads"),
        ("POST", "/api/agents/{agent_id}/turns/{turn_id}/retry"),
        ("GET", "/api/agents/{agent_id}/wait"),
        ("GET", "/api/agents/{agent_id}/sessions"),
        ("POST", "/api/agents/{agent_id}/sessions"),
        ("POST", "/api/agents/{agent_id}/sessions/{session_id}/activate"),
        ("DELETE", "/api/agents/{agent_id}/sessions/{session_id}"),
        ("POST", "/api/agents/{agent_id}/compact"),
        ("GET", "/api/agents/{agent_id}/mcps"),
        ("POST", "/api/agents/{agent_id}/mcps/start"),
        ("POST", "/api/agents/{agent_id}/mcps/stop"),
        ("POST", "/api/agents/{agent_id}/mcps/reconnect"),
        ("GET", "/api/mcps/runtime"),
        ("POST", "/api/mcps/reconnect"),
        ("GET", "/api/presets"),
        ("GET", "/api/presets/{preset_id}"),
        ("POST", "/api/presets"),
        ("PATCH", "/api/presets/{preset_id}"),
        ("DELETE", "/api/presets/{preset_id}"),
        ("GET", "/"),
        ("GET", "/help"),
        ("GET", "/static/{asset_path:path}"),
    }
    assert expected <= mounted


async def test_phase1_static_guard_and_unified_error_envelope(tmp_path: Path) -> None:
    # 1. Missing web_dir -> GET / returns 503 UI_NOT_BUILT; 404 & 422 never leak detail
    async with _live_server(tmp_path / "run1") as (base_url, _gemini, _proj), httpx.AsyncClient(
        base_url=base_url
    ) as client:
        r_root = await client.get("/")
        assert r_root.status_code == 503
        body = r_root.json()
        assert "detail" not in body
        assert body["error"]["code"] == "UI_NOT_BUILT"

        r_404 = await client.get("/api/nonexistent-route")
        assert r_404.status_code == 404
        assert "detail" not in r_404.json()
        assert r_404.json()["error"]["code"] == "NOT_FOUND"

        r_422 = await client.post(
            "/api/agents",
            json={"cwd": "/tmp", "created_by": "INVALID_ORIGIN"},
        )
        assert r_422.status_code == 422
        assert "detail" not in r_422.json()
        assert r_422.json()["error"]["code"] == "VALIDATION_ERROR"

        # AgySdkError (AgyValidationError) mapped via @app.exception_handler(AgySdkError)
        oversize_prompt = "x" * (MAX_SYSTEM_PROMPT_BYTES + 1)
        r_sdk_400 = await client.post(
            "/api/agents",
            json={"cwd": str(_proj), "system_prompt": oversize_prompt},
        )
        assert r_sdk_400.status_code == 400
        assert "detail" not in r_sdk_400.json()
        err = r_sdk_400.json()["error"]
        assert err["code"] == "SYSTEM_PROMPT_TOO_LARGE"
        assert err["details"] == {
            "received_bytes": MAX_SYSTEM_PROMPT_BYTES + 1,
            "max_bytes": MAX_SYSTEM_PROMPT_BYTES,
        }
        r_preset_400 = await client.post(
            "/api/presets", json={"name": "Too Big", "system_prompt": oversize_prompt}
        )
        assert r_preset_400.status_code == 400
        assert r_preset_400.json()["error"]["code"] == "SYSTEM_PROMPT_TOO_LARGE"

        # Removed tool-profile fields are rejected, never silently ignored
        r_removed = await client.post(
            "/api/agents", json={"cwd": str(_proj), "tool_profile": "read_only"}
        )
        assert r_removed.status_code == 422
        assert r_removed.json()["error"]["code"] == "VALIDATION_ERROR"

    # 2. Existing web_dir -> / returns HTML, /static/*.js returns text/javascript
    web_dir = tmp_path / "web_assets"
    (web_dir / "ui").mkdir(parents=True)
    (web_dir / "index.html").write_text("<!doctype html><h1>Hub</h1>", encoding="utf-8")
    (web_dir / "ui" / "app.js").write_text("export const ok = true;\n", encoding="utf-8")
    async with _live_server(tmp_path / "run2", web_dir=web_dir) as (
        base_url,
        _gemini,
        _proj,
    ), httpx.AsyncClient(base_url=base_url) as client:
        r_idx = await client.get("/")
        assert r_idx.status_code == 200
        assert "text/html" in r_idx.headers["content-type"]

        r_js = await client.get("/static/ui/app.js")
        assert r_js.status_code == 200
        assert r_js.headers["content-type"].startswith("text/javascript")

        r_miss = await client.get("/static/ui/missing.js")
        assert r_miss.status_code == 404
        assert r_miss.json()["error"]["code"] == "NOT_FOUND"


async def test_full_rest_and_sse_replay_real_chain(tmp_path: Path) -> None:
    async with (
        _live_server(tmp_path) as (base_url, _gemini, proj),
        HubClient(base_url) as hub,
        httpx.AsyncClient(base_url=base_url) as raw,
    ):
            health = await hub.health()
            assert health.status == "ok"

            meta = await hub.get_meta()
            assert meta.default_model == DEFAULT_MODEL
            assert "builtin_tools" not in meta.model_dump()
            assert "tool_profiles" not in meta.model_dump()
            assert meta.origins == ["mcp", "human", "cli"]
            assert meta.agy_version == "1.5.14"

            catalog = await hub.list_mcp_catalog(cwd=str(proj))
            assert "never-echo-global" not in catalog.model_dump_json()
            assert {i.name for i in catalog.items} == {"codegraph", "ppwiki"}

            # Presets CRUD
            presets = await hub.list_presets()
            assert presets.total == 3
            p = await hub.create_preset(
                {
                    "name": "API Preset",
                    "mcp_server_names": ["codegraph"],
                    "cwd": str(proj),
                    "created_by": "mcp",
                    "mcp_servers": [
                        {
                            "name": "sec_http",
                            "transport": "http",
                            "url": "https://sec.local/mcp",
                            "headers": {"X-Api-Key": "secret-val"},
                        }
                    ],
                }
            )
            assert p.created_by.value == "mcp"
            assert "secret-val" not in p.model_dump_json()
            p_upd = await hub.update_preset(p.preset_id, {"description": "Updated"})
            assert p_upd.description == "Updated"

            # Create Agent via preset + verify origin filter & known_projects
            agent = await hub.create_agent(
                {
                    "name": "Live API Agent",
                    "cwd": str(proj),
                    "preset_id": p.preset_id,
                    "created_by": "mcp",
                }
            )
            assert "secret-val" not in agent.model_dump_json()
            listed = await hub.list_agents(created_by="mcp")
            assert listed.total == 1
            assert str(proj.resolve()) in listed.projects

            # PATCH cwd immutable -> 422 CWD_IMMUTABLE
            other_dir = tmp_path / "other"
            other_dir.mkdir()
            r_cwd = await raw.patch(
                f"/api/agents/{agent.agent_id}", json={"cwd": str(other_dir)}
            )
            assert r_cwd.status_code == 422
            assert r_cwd.json()["error"]["code"] == "CWD_IMMUTABLE"

            # Open live SSE stream BEFORE sending a turn, verify events arrive & record last seq
            received_events: list[tuple[int | None, str, dict[str, object]]] = []
            sse_connected = asyncio.Event()

            async def _read_sse() -> None:
                async with raw.stream(
                    "GET",
                    f"/api/events?agent_id={agent.agent_id}",
                    timeout=httpx.Timeout(10.0),
                ) as resp:
                    assert resp.status_code == 200
                    cur_id: int | None = None
                    cur_event: str | None = None
                    async for line in resp.aiter_lines():
                        if line.startswith(": connected"):
                            sse_connected.set()
                        elif line.startswith("id: "):
                            cur_id = int(line[4:].strip())
                        elif line.startswith("event: "):
                            cur_event = line[7:].strip()
                        elif line.startswith("data: ") and cur_event is not None:
                            received_events.append((cur_id, cur_event, json.loads(line[6:])))
                            if cur_event == "turn.completed":
                                return
                            cur_id = None
                            cur_event = None

            sse_task = asyncio.create_task(_read_sse())
            await asyncio.wait_for(sse_connected.wait(), timeout=5.0)

            # POST /send (wait=False) returns HTTP 202
            r_send = await raw.post(
                f"/api/agents/{agent.agent_id}/send",
                json={"prompt": "[TOOL] sse check", "source": "mcp", "wait": False},
            )
            assert r_send.status_code == 202
            turn_id = r_send.json()["turn_id"]

            await asyncio.wait_for(sse_task, timeout=5.0)
            ev_names = [name for _, name, _ in received_events]
            assert "turn.started" in ev_names
            assert "turn.tool_call" in ev_names
            assert "turn.completed" in ev_names

            # Reconnect SSE with Last-Event-ID = first durable seq -> replays remaining events
            first_seq = next(seq for seq, _, _ in received_events if seq is not None)
            replayed_names: list[str] = []

            async def _read_replay() -> None:
                async with raw.stream(
                    "GET",
                    f"/api/events?agent_id={agent.agent_id}",
                    headers={"Last-Event-ID": str(first_seq)},
                    timeout=httpx.Timeout(5.0),
                ) as resp:
                    cur_ev: str | None = None
                    async for line in resp.aiter_lines():
                        if line.startswith("event: "):
                            cur_ev = line[7:].strip()
                        elif line.startswith("data: ") and cur_ev is not None:
                            replayed_names.append(cur_ev)
                            if cur_ev == "turn.completed":
                                return
                            cur_ev = None

            await asyncio.wait_for(_read_replay(), timeout=2.0)
            assert "turn.completed" in replayed_names
            assert "turn.started" not in replayed_names

            # GET /wait on terminal turn returns 200 immediately; POST /retry returns 200
            wait_done = await hub.wait_for_turn(agent.agent_id, turn_id=turn_id, timeout_sec=5.0)
            assert wait_done.timed_out is False
            assert wait_done.status.value == "completed"

            r_retry = await raw.post(
                f"/api/agents/{agent.agent_id}/turns/{turn_id}/retry",
                json={"source": "human", "wait": True, "timeout_sec": 10.0},
            )
            assert r_retry.status_code == 200
            assert r_retry.json()["turn_id"] != turn_id

            # Close -> send returns 409 AGENT_CLOSED -> reopen -> clone -> delete
            await hub.close_agent(agent.agent_id)
            r_closed = await raw.post(
                f"/api/agents/{agent.agent_id}/send", json={"prompt": "blocked"}
            )
            assert r_closed.status_code == 409
            assert r_closed.json()["error"]["code"] == "AGENT_CLOSED"

            await hub.reopen_agent(agent.agent_id)
            cloned = await hub.clone_agent(agent.agent_id, {"cwd": str(other_dir)})
            assert cloned.agent_id != agent.agent_id
            assert (await hub.delete_agent(cloned.agent_id)).deleted is True
            assert (await hub.delete_agent(agent.agent_id)).deleted is True
            assert (await hub.delete_preset(p.preset_id)).deleted is True


async def test_sse_eager_subscription_clean_disconnect_and_nonblocking_meta(
    tmp_path: Path,
) -> None:
    # Slow ModelCatalog blocking in a worker thread until released (zero sleeps)
    models_entered = threading.Event()
    release_models = threading.Event()
    runner_released_by_test: list[bool] = []

    def _blocking_runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        models_entered.set()
        runner_released_by_test.append(release_models.wait(timeout=1.5))
        return subprocess.CompletedProcess(
            list(cmd),
            0,
            stdout="gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\n",
            stderr="",
        )

    class _SseConnectedSpy:
        """Pure ASGI spy observing subscriber_count at the exact `: connected` flush."""

        def __init__(self, inner: FastAPI) -> None:
            self.inner = inner
            self.count_at_connected: int | None = None
            self.server_errors: list[BaseException] = []

        async def __call__(
            self, scope: dict[str, Any], receive: Any, send: Any
        ) -> None:
            if scope["type"] != "http" or scope.get("path") != "/api/events":
                await self.inner(scope, receive, send)
                return

            bus = self.inner.state.hub.event_bus
            published = False

            async def _spy_send(message: dict[str, Any]) -> None:
                nonlocal published
                if (
                    not published
                    and message["type"] == "http.response.body"
                    and b": connected" in message.get("body", b"")
                ):
                    published = True
                    # Generator is paused AT `yield ": connected\n\n"` right now!
                    self.count_at_connected = bus.subscriber_count
                    bus.publish_durable(HubEvent(type="preset.created", payload={"ping": 1}))
                await send(message)

            try:
                await self.inner(scope, receive, _spy_send)
            except BaseException as exc:
                if not isinstance(exc, asyncio.CancelledError):
                    self.server_errors.append(exc)
                raise

    apps: list[FastAPI] = []
    spies: list[_SseConnectedSpy] = []

    def _wrap(inner: FastAPI) -> _SseConnectedSpy:
        spy = _SseConnectedSpy(inner)
        spies.append(spy)
        return spy

    async with (
        _live_server(
            tmp_path,
            heartbeat_sec=0.05,
            model_catalog=ModelCatalog("agy", runner=_blocking_runner),
            app_out=apps,
            asgi_wrapper=_wrap,
        ) as (base_url, _gemini, _proj),
        httpx.AsyncClient(base_url=base_url) as client,
    ):
        app = apps[0]
        spy = spies[0]
        bus = app.state.hub.event_bus

        # 1. Blocking #3: GET /api/meta offloads slow agy models via asyncio.to_thread;
        #    GET /api/health MUST respond while /api/meta is still blocked in worker thread!
        meta_task = asyncio.create_task(client.get("/api/meta", timeout=10.0))
        entered = await asyncio.to_thread(models_entered.wait, 5.0)
        assert entered is True
        r_health = await asyncio.wait_for(client.get("/api/health"), timeout=1.0)
        assert r_health.status_code == 200
        assert not meta_task.done(), "GET /api/meta blocked the event loop instead of worker thread"
        release_models.set()
        r_meta = await asyncio.wait_for(meta_task, timeout=5.0)
        assert r_meta.status_code == 200
        assert r_meta.json()["default_model"] == DEFAULT_MODEL
        assert runner_released_by_test == [True]

        # 2. Blocking #2: subscriber is registered BEFORE `: connected` is flushed, so an event
        #    published during the `: connected` send is never missed, and disconnecting while idle
        #    (after `: heartbeat`, with next_task awaiting queue.get()) unsubscribes cleanly!
        unsub_done = asyncio.Event()
        orig_unsub = bus._unsubscribe

        def _track_unsub(sub: object) -> None:
            orig_unsub(sub)
            if bus.subscriber_count == 0:
                unsub_done.set()

        bus._unsubscribe = _track_unsub

        async def _verify_sse_once() -> bool:
            async with client.stream("GET", "/api/events", timeout=httpx.Timeout(5.0)) as resp:
                assert resp.status_code == 200
                cur_event: str | None = None
                got_event = False
                async for line in resp.aiter_lines():
                    if line.startswith("event: "):
                        cur_event = line[7:].strip()
                    elif line.startswith("data: ") and cur_event == "preset.created":
                        data = json.loads(line[6:])
                        assert data["payload"] == {"ping": 1}
                        got_event = True
                    elif line.startswith(": heartbeat"):
                        # Heartbeat confirms next_task is actively pending inside queue.get()
                        return got_event
            return False

        got_event = await asyncio.wait_for(_verify_sse_once(), timeout=5.0)
        assert spy.count_at_connected == 1, (
            f"Subscriber was NOT eagerly registered before `: connected` "
            f"(count={spy.count_at_connected})"
        )
        assert got_event is True, "Event published during `: connected` flush was missed"
        # Disconnect must cleanly unsubscribe (subscriber_count == 0, zero RuntimeError)
        await asyncio.wait_for(unsub_done.wait(), timeout=5.0)
        assert bus.subscriber_count == 0
        assert spy.server_errors == []


async def test_v2_projects_fs_sessions_uploads_usage_models_real_chain(tmp_path: Path) -> None:
    """Real-chain HTTP + SSE verification for all v2 backend endpoints & loopback guard."""
    extra_dir = tmp_path / "extra_proj"
    extra_dir.mkdir()
    (extra_dir / ".mcp.json").write_text('{"mcpServers":{}}', encoding="utf-8")

    apps: list[FastAPI] = []
    async with (
        _live_server(tmp_path / "v2_live", app_out=apps) as (base_url, _gemini, proj),
        httpx.AsyncClient(base_url=base_url) as client,
    ):
        # 1. Projects REST (201 new -> 200 idempotent non-overwrite -> PATCH -> 409 non-empty)
        r_p1 = await client.post("/api/projects", json={"cwd": str(proj), "name": "Workspace A"})
        assert r_p1.status_code == 201
        p1_body = r_p1.json()
        assert p1_body["created"] is True and p1_body["project"]["name"] == "Workspace A"
        pid = p1_body["project"]["project_id"]

        r_ren = await client.patch(f"/api/projects/{pid}", json={"name": "Workspace Renamed"})
        assert r_ren.status_code == 200 and r_ren.json()["name"] == "Workspace Renamed"

        r_imm = await client.patch(f"/api/projects/{pid}", json={"cwd": str(extra_dir)})
        assert r_imm.status_code == 422 and r_imm.json()["error"]["code"] == "CWD_IMMUTABLE"

        r_p1_dup = await client.post(
            "/api/projects", json={"cwd": str(proj), "name": "Must Not Overwrite"}
        )
        assert r_p1_dup.status_code == 200
        assert r_p1_dup.json()["created"] is False
        assert r_p1_dup.json()["project"]["name"] == "Workspace Renamed"

        # 2. FS browser loopback success (incl. .mcp.json probe) + non-loopback 403 guard
        r_fs = await client.get("/api/fs/list", params={"path": str(tmp_path)})
        assert r_fs.status_code == 200
        fs_entries = {e["name"]: e for e in r_fs.json()["entries"]}
        assert fs_entries["extra_proj"]["has_mcp_config"] is True

        # Verify non-loopback & missing client are rejected with 403 FORBIDDEN_NON_LOOPBACK
        app_obj = apps[0]
        for spoof_client in (("192.0.2.55", 50000), None):
            async def _spoof_asgi(
                scope: dict[str, Any],
                receive: Any,
                send: Any,
                _c: tuple[str, int] | None = spoof_client,
            ) -> None:
                patched = dict(scope)
                patched["client"] = _c
                await app_obj(patched, receive, send)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=_spoof_asgi),
                base_url="http://127.0.0.1",
            ) as remote_client:
                r_forb = await remote_client.get("/api/fs/list", params={"path": str(tmp_path)})
                assert r_forb.status_code == 403
                assert r_forb.json()["error"]["code"] == "FORBIDDEN_NON_LOOPBACK"

        # 3. Create agent by project_id only -> sessions, auto-title, retry mismatch, uploads
        r_agt = await client.post("/api/agents", json={"project_id": pid, "name": "V2 Agent"})
        assert r_agt.status_code == 201
        aid = r_agt.json()["agent_id"]
        ses1_id = r_agt.json()["active_session_id"]
        assert r_agt.json()["session_count"] == 1

        r_del_ne = await client.delete(f"/api/projects/{pid}")
        assert r_del_ne.status_code == 409
        assert r_del_ne.json()["error"]["code"] == "PROJECT_NOT_EMPTY"

        # Send turn 1 (auto-titles session + emits session.updated)
        r_send = await client.post(
            f"/api/agents/{aid}/send",
            json={"prompt": "首轮自动标题测试", "wait": True, "interrupt": False},
        )
        assert r_send.status_code == 200
        t1_id = r_send.json()["turn_id"]

        # Create session 2 -> activate -> cross-session retry 409 -> delete inactive session
        r_ses2 = await client.post(f"/api/agents/{aid}/sessions", json={"title": "Session Two"})
        assert r_ses2.status_code == 201
        ses2_id = r_ses2.json()["session_id"]

        r_retry_bad = await client.post(
            f"/api/agents/{aid}/turns/{t1_id}/retry", json={"wait": False}
        )
        assert r_retry_bad.status_code == 409
        assert r_retry_bad.json()["error"]["code"] == "SESSION_MISMATCH"

        r_ses_list = await client.get(f"/api/agents/{aid}/sessions")
        assert r_ses_list.status_code == 200 and r_ses_list.json()["total"] == 2

        r_act = await client.post(f"/api/agents/{aid}/sessions/{ses1_id}/activate")
        assert r_act.status_code == 200 and r_act.json()["active_session_id"] == ses1_id

        r_del_ses = await client.delete(f"/api/agents/{aid}/sessions/{ses2_id}")
        assert r_del_ses.status_code == 200 and r_del_ses.json()["deleted"] is True

        # 4. Streaming multipart upload (201) + 0-byte 400 + delete cleanup
        r_up = await client.post(
            f"/api/agents/{aid}/uploads",
            files={"file": ("说明文档.txt", b"v2-upload-content", "text/plain")},
        )
        assert r_up.status_code == 201
        up_path = Path(r_up.json()["path"])
        assert up_path.is_file() and up_path.read_bytes() == b"v2-upload-content"

        r_up_empty = await client.post(
            f"/api/agents/{aid}/uploads",
            files={"file": ("empty.txt", b"", "text/plain")},
        )
        assert r_up_empty.status_code == 400
        assert r_up_empty.json()["error"]["code"] == "EMPTY_ATTACHMENT"

        # 5. Usage & Models endpoints (cached + refresh)
        r_u1 = await client.get("/api/usage")
        assert r_u1.status_code == 200 and r_u1.json()["cached"] is False
        assert len(r_u1.json()["buckets"]) == 2
        r_u2 = await client.get("/api/usage")
        assert r_u2.status_code == 200 and r_u2.json()["cached"] is True
        r_u3 = await client.get("/api/usage", params={"refresh": "true"})
        assert r_u3.status_code == 200 and r_u3.json()["cached"] is False

        r_m1 = await client.get("/api/models")
        assert r_m1.status_code == 200 and r_m1.json()["default_model"] == DEFAULT_MODEL
        r_m2 = await client.get("/api/models")
        assert r_m2.status_code == 200 and r_m2.json()["cached"] is True

        # 6. Verify session.* durable events BEFORE delete_agent cascades agent-scoped rows
        pre_delete_events = {e.type for e in apps[0].state.hub.store.list_events_after(0)}
        assert {
            "project.created",
            "project.updated",
            "session.created",
            "session.updated",
            "session.activated",
            "session.deleted",
        } <= pre_delete_events

        # Delete agent -> uploads dir cleaned -> delete project -> project.deleted durable
        assert (await client.delete(f"/api/agents/{aid}")).status_code == 200
        assert not up_path.exists()
        assert (await client.delete(f"/api/projects/{pid}")).status_code == 200

        post_delete_events = {e.type for e in apps[0].state.hub.store.list_events_after(0)}
        assert "project.deleted" in post_delete_events

    # 7. Fail-loud /api/usage -> 504 USAGE_QUERY_TIMEOUT & 502 USAGE_QUERY_FAILED
    def _timeout_runner(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(list(cmd), timeout)

    async with _live_server(
        tmp_path / "v2_usage_to", usage_client=UsageClient("agy", runner=_timeout_runner)
    ) as (base_url_to, _, _), httpx.AsyncClient(base_url=base_url_to) as c_to:
        r_to = await c_to.get("/api/usage")
        assert r_to.status_code == 504 and r_to.json()["error"]["code"] == "USAGE_QUERY_TIMEOUT"

    def _fail_runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(cmd), 1, stdout="", stderr="auth expired")

    async with _live_server(
        tmp_path / "v2_usage_fail", usage_client=UsageClient("agy", runner=_fail_runner)
    ) as (base_url_f, _, _), httpx.AsyncClient(base_url=base_url_f) as c_f:
        r_fail = await c_f.get("/api/usage")
        assert r_fail.status_code == 502 and r_fail.json()["error"]["code"] == "USAGE_QUERY_FAILED"


async def test_help_routes_standard_mcp_json_anti_recursion_and_last_called_by(
    tmp_path: Path,
) -> None:
    """Real HTTP verification for /help, /api/help, JSON MCP, and anti-recursion."""
    async with (
        _live_server(tmp_path / "help_and_mcp") as (base_url, proj, _apps),
        httpx.AsyncClient(base_url=base_url) as client,
    ):
        # 1. Single-source /api/help + /help HTML vs ?format=md vs Accept: text/markdown
        r_api = await client.get("/api/help")
        assert r_api.status_code == 200
        api_help = r_api.json()
        assert api_help["tool_count"] == 4
        assert "RECURSIVE_MCP_FORBIDDEN" in api_help["markdown"]
        assert 'agent(op="list")' in api_help["markdown"]

        r_html = await client.get("/help")
        assert r_html.status_code == 200
        assert "text/html" in r_html.headers["content-type"]
        assert "/static/styles/theme.css" in r_html.text
        assert "Antigravity Agent Hub" in r_html.text

        r_md_q = await client.get("/help", params={"format": "md"})
        assert r_md_q.status_code == 200
        assert "text/markdown" in r_md_q.headers["content-type"]
        assert r_md_q.text == api_help["markdown"]

        r_md_hdr = await client.get("/help", headers={"Accept": "text/markdown"})
        assert r_md_hdr.status_code == 200
        assert "text/markdown" in r_md_hdr.headers["content-type"]
        assert r_md_hdr.text == api_help["markdown"]

        # 2. POST /api/agents with standard {"mcpServers":{...}} JSON string
        r_ag = await client.post(
            "/api/agents",
            json={
                "name": "HTTP Profile & JSON MCP",
                "cwd": str(proj),
                "mcp_servers": (
                    '{"mcpServers": {"my_http": {"serverUrl": "http://127.0.0.1:4102/mcp"}}}'
                ),
            },
        )
        assert r_ag.status_code == 201, r_ag.text
        ag = r_ag.json()
        aid = ag["agent_id"]
        assert "tools" not in ag and "exclude_default_components" not in ag
        assert ag["mcp_servers"][0]["name"] == "my_http"
        assert ag["mcp_servers"][0]["transport"] == "http"
        assert ag["last_called_by"] is None

        # Send a CLI turn -> last_called_by updates to 'cli'; trailing-slash cwd filter matches!
        r_send = await client.post(
            f"/api/agents/{aid}/send",
            json={"prompt": "ping last caller", "source": "cli", "wait": True},
        )
        assert r_send.status_code == 200
        r_list = await client.get("/api/agents", params={"cwd": f"{proj}/"})
        assert r_list.status_code == 200
        assert r_list.json()["total"] == 1
        assert r_list.json()["items"][0]["last_called_by"] == "cli"

        # 3. Malformed / blank mcp_servers -> HTTP 400 INVALID_MCP_CONFIG (unified envelope)
        r_bad_json = await client.post(
            "/api/agents", json={"cwd": str(proj), "mcp_servers": ""}
        )
        assert r_bad_json.status_code == 400
        assert r_bad_json.json()["error"]["code"] == "INVALID_MCP_CONFIG"

        # 4. Self-referencing agy-hub / agy-mcp -> HTTP 400 RECURSIVE_MCP_FORBIDDEN
        r_rec_ag = await client.post(
            "/api/agents",
            json={
                "cwd": str(proj),
                "mcp_servers": {
                    "mcpServers": {"loop": {"command": "uv", "args": ["run", "agy-agent", "mcp"]}}
                },
            },
        )
        assert r_rec_ag.status_code == 400
        assert r_rec_ag.json()["error"]["code"] == "RECURSIVE_MCP_FORBIDDEN"

        r_rec_preset = await client.post(
            "/api/presets",
            json={
                "name": "Bad Loop Preset",
                "mcp_servers": {"agy-hub": {"command": "agy-mcp"}},
            },
        )
        assert r_rec_preset.status_code == 400
        assert r_rec_preset.json()["error"]["code"] == "RECURSIVE_MCP_FORBIDDEN"


async def test_v3_lightweight_pagination_fast_model_switch_and_compact_real_chain(
    tmp_path: Path,
) -> None:
    """Real HTTP + live SSE verification for lightweight load, cursor paging, PATCH & /compact."""
    async with (
        _live_server(tmp_path / "v3_live") as (base_url, _gemini, proj),
        httpx.AsyncClient(base_url=base_url) as client,
    ):
        r_create = await client.post(
            "/api/agents", json={"name": "V3 Real Chain", "cwd": str(proj)}
        )
        assert r_create.status_code == 201
        aid = r_create.json()["agent_id"]
        ses1_id = r_create.json()["active_session_id"]

        # Send 12 real turns (turns 1 & 12 include [TOOL] trace)
        turn_ids: list[str] = []
        for idx in range(1, 13):
            prefix = "[TOOL] " if idx in (1, 12) else ""
            r_turn = await client.post(
                f"/api/agents/{aid}/send",
                json={"prompt": f"{prefix}turn #{idx}", "wait": True},
            )
            assert r_turn.status_code == 200
            turn_ids.append(r_turn.json()["turn_id"])

        # 1. Default GET /api/agents/{id} -> latest 10 turns in SUMMARY mode
        r_det = await client.get(f"/api/agents/{aid}")
        assert r_det.status_code == 200
        det = r_det.json()
        assert len(det["turns"]) == 10
        assert det["total_turns"] == 12
        assert det["has_more_turns"] is True
        assert det["remaining_turns"] == 2
        assert det["oldest_turn_id"] == turn_ids[2]
        last_turn = det["turns"][-1]
        assert last_turn["tool_calls"][0]["detail_loaded"] is False
        assert last_turn["tool_calls"][0]["output"] == ""
        assert last_turn["tool_calls"][0]["size_bytes"] > 0

        # 2. Cursor pagination fetches oldest 2 turns; single-turn FULL fetches complete tool output
        r_older = await client.get(
            f"/api/agents/{aid}/messages",
            params={"before_turn_id": det["oldest_turn_id"], "limit": 10, "trace_mode": "summary"},
        )
        assert r_older.status_code == 200
        older = r_older.json()
        assert [t["turn_id"] for t in older["turns"]] == turn_ids[:2]
        assert older["has_more"] is False and older["remaining_turns"] == 0
        assert older["turns"][0]["tool_calls"][0]["detail_loaded"] is False

        r_full = await client.get(
            f"/api/agents/{aid}/messages",
            params={"turn_id": turn_ids[0], "trace_mode": "full"},
        )
        assert r_full.status_code == 200
        full_tc = r_full.json()["turns"][0]["tool_calls"][0]
        assert full_tc["detail_loaded"] is True
        assert full_tc["output"] == "README content ok"

        r_bad_page = await client.get(
            f"/api/agents/{aid}/messages",
            params={"turn_id": turn_ids[0], "before_turn_id": turn_ids[5]},
        )
        assert r_bad_page.status_code == 400
        assert r_bad_page.json()["error"]["code"] == "INVALID_PAGINATION"

        # 3. Model-only PATCH returns 0 turns & hot-switches live ACP
        r_patch = await client.patch(
            f"/api/agents/{aid}", json={"model": "claude-opus-5-5-high"}
        )
        assert r_patch.status_code == 200
        patch_body = r_patch.json()
        assert patch_body["model"] == "claude-opus-5-5-high"
        assert patch_body["turns"] == []
        assert patch_body["total_turns"] == 12

        # 4. Async POST /compact (202) + live SSE session.compact_started/compacted + replay
        compact_evs: list[tuple[int | None, str, dict[str, Any]]] = []
        sse_ready = asyncio.Event()

        async def _watch_compact_sse() -> None:
            async with client.stream(
                "GET", f"/api/events?agent_id={aid}", timeout=httpx.Timeout(10.0)
            ) as resp:
                assert resp.status_code == 200
                cur_id: int | None = None
                cur_ev: str | None = None
                async for line in resp.aiter_lines():
                    if line.startswith(": connected"):
                        sse_ready.set()
                    elif line.startswith("id: "):
                        cur_id = int(line[4:].strip())
                    elif line.startswith("event: "):
                        cur_ev = line[7:].strip()
                    elif line.startswith("data: ") and cur_ev is not None:
                        compact_evs.append((cur_id, cur_ev, json.loads(line[6:])))
                        if cur_ev == "session.compacted":
                            return
                        cur_id = None
                        cur_ev = None

        sse_task = asyncio.create_task(_watch_compact_sse())
        try:
            await asyncio.wait_for(sse_ready.wait(), timeout=5.0)

            r_cmp = await client.post(
                f"/api/agents/{aid}/compact",
                json={"focus": "保留HTTP真链路状态", "wait": False},
            )
            assert r_cmp.status_code == 202
            assert r_cmp.json()["status"] == "running"

            await asyncio.wait_for(sse_task, timeout=10.0)
        finally:
            if not sse_task.done():
                sse_task.cancel()
                with suppress(asyncio.CancelledError, httpx.HTTPError):
                    await sse_task
        ev_types = [ev_name for _, ev_name, _ in compact_evs]
        assert "session.compact_started" in ev_types
        assert "session.compacted" in ev_types
        started_seq = next(
            seq for seq, name, _ in compact_evs if name == "session.compact_started" and seq
        )
        compacted_data = next(
            data["payload"] for _, name, data in compact_evs if name == "session.compacted"
        )
        assert compacted_data["compact_count"] == 1
        assert compacted_data["checkpoint"]["covered_turns"] == 12

        # Last-Event-ID replay from session.compact_started replays session.compacted
        replayed: list[str] = []

        async def _read_compact_replay() -> None:
            async with client.stream(
                "GET",
                f"/api/events?agent_id={aid}",
                headers={"Last-Event-ID": str(started_seq)},
                timeout=httpx.Timeout(5.0),
            ) as resp:
                cur_ev: str | None = None
                async for line in resp.aiter_lines():
                    if line.startswith("event: "):
                        cur_ev = line[7:].strip()
                    elif line.startswith("data: ") and cur_ev is not None:
                        replayed.append(cur_ev)
                        if cur_ev == "session.compacted":
                            return
                        cur_ev = None

        await asyncio.wait_for(_read_compact_replay(), timeout=3.0)
        assert "session.compacted" in replayed
        assert "session.compact_started" not in replayed

        # 5. Next turn after compact carries seeded context & switched model with clean user_prompt
        r_next = await client.post(
            f"/api/agents/{aid}/send",
            json={"prompt": "压缩后的下一轮", "wait": True},
        )
        assert r_next.status_code == 200
        next_turn = r_next.json()["turn"]
        assert next_turn["user_prompt"] == "压缩后的下一轮"
        assert "[claude-opus-5-5-high|" in next_turn["assistant_markdown"]
        assert "<compacted_context_summary>" in next_turn["assistant_markdown"]

        # 6. Activate session returns default 10-turn SUMMARY + checkpoint in window
        r_s2 = await client.post(f"/api/agents/{aid}/sessions", json={"title": "Temp Session"})
        assert r_s2.status_code == 201
        r_act = await client.post(f"/api/agents/{aid}/sessions/{ses1_id}/activate")
        assert r_act.status_code == 200
        act_body = r_act.json()
        assert len(act_body["turns"]) == 10
        assert act_body["total_turns"] == 13
        assert act_body["has_more_turns"] is True
        assert act_body["remaining_turns"] == 3
        assert len(act_body["compacts"]) == 1
        assert act_body["turns"][-2]["tool_calls"][0]["detail_loaded"] is False


async def test_runtime_api_and_sse_real_chain(tmp_path: Path) -> None:
    """Real HTTP + SSE verification for startup update, live disk version, usage drop & switch."""
    ver_file = tmp_path / "agy_version.txt"
    ver_file.write_text("1.5.16", encoding="utf-8")

    startup_entered = threading.Event()
    release_startup = threading.Event()
    mode = {"action": "startup_hold"}

    def _rt_runner(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(
                list(cmd), 0, stdout=f"{ver_file.read_text(encoding='utf-8').strip()}\n", stderr=""
            )
        if "update" in cmd:
            action = mode["action"]
            if action == "startup_hold":
                startup_entered.set()
                assert release_startup.wait(timeout=5.0)
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout="Already up to date.\n", stderr=""
                )
            if action == "fail":
                return subprocess.CompletedProcess(list(cmd), 1, stdout="", stderr="update denied")
            if action == "timeout":
                raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=timeout)
            if action == "upgrade":
                ver_file.write_text("1.5.17", encoding="utf-8")
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout="Updated to 1.5.17\n", stderr=""
                )
        raise AssertionError(f"Unexpected runtime command: {cmd}")

    rt_client = AgyRuntimeClient(
        "agy",
        runner=_rt_runner,
        which=lambda _bin: "/usr/local/bin/agy",
    )

    async with (
        _live_server(
            tmp_path / "rt_live",
            runtime_client=rt_client,
            auto_update_on_startup=True,
            acp_command_override=[
                sys.executable,
                "-u",
                str(FAKE_ACP_SCRIPT),
                "--version-file",
                str(ver_file),
            ],
        ) as (base_url, _gemini, proj),
        httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(10.0)) as client,
    ):
        # 1. Startup background update MUST NOT block /api/health, and concurrent manual -> 409
        assert await asyncio.to_thread(startup_entered.wait, 5.0)
        r_health = await client.get("/api/health")
        assert r_health.status_code == 200

        r_rt_busy = await client.get("/api/runtime")
        assert r_rt_busy.status_code == 200
        assert r_rt_busy.json()["update_status"] == "updating"
        assert r_rt_busy.json()["last_check_trigger"] == "startup"

        r_dup = await client.post("/api/runtime/update")
        assert r_dup.status_code == 409
        assert "detail" not in r_dup.json()
        assert r_dup.json()["error"]["code"] == "UPDATE_IN_PROGRESS"

        # Wait deterministically via SSE for startup check to reach up_to_date
        startup_sse_ready = asyncio.Event()
        startup_done_ev = asyncio.Event()

        async def _watch_startup_done() -> None:
            async with client.stream("GET", "/api/events", timeout=httpx.Timeout(10.0)) as resp:
                cur_ev: str | None = None
                async for line in resp.aiter_lines():
                    if line.startswith(": connected"):
                        startup_sse_ready.set()
                    elif line.startswith("event: "):
                        cur_ev = line[7:].strip()
                    elif line.startswith("data: ") and cur_ev == "runtime.updated":
                        payload = json.loads(line[6:])["payload"]["runtime"]
                        if payload["update_status"] == "up_to_date":
                            startup_done_ev.set()
                            return
                        cur_ev = None

        startup_watcher = asyncio.create_task(_watch_startup_done())
        try:
            await asyncio.wait_for(startup_sse_ready.wait(), timeout=5.0)
            release_startup.set()
            await asyncio.wait_for(startup_done_ev.wait(), timeout=5.0)
        finally:
            if not startup_watcher.done():
                startup_watcher.cancel()
                with suppress(asyncio.CancelledError, httpx.HTTPError):
                    await startup_watcher

        # 2. Spawn 1 idle agent (testing real-chain [USAGE_DROP] & [USAGE_ZERO]) + 1 running agent
        r_ag_a = await client.post("/api/agents", json={"name": "IdleDrop", "cwd": str(proj)})
        r_ag_b = await client.post("/api/agents", json={"name": "RunningHold", "cwd": str(proj)})
        assert r_ag_a.status_code == 201 and r_ag_b.status_code == 201
        aid_a = r_ag_a.json()["agent_id"]
        aid_b = r_ag_b.json()["agent_id"]

        r_drop = await client.post(
            f"/api/agents/{aid_a}/send",
            json={"prompt": "[USAGE_DROP] api check", "wait": True},
        )
        assert r_drop.status_code == 200
        det_drop = (await client.get(f"/api/agents/{aid_a}")).json()
        assert det_drop["token_usage"]["input"] == 53700
        assert det_drop["token_usage"]["limit"] == 1048576

        r_zero = await client.post(
            f"/api/agents/{aid_a}/send",
            json={"prompt": "[USAGE_ZERO] keep usage", "wait": True},
        )
        assert r_zero.status_code == 200
        det_zero = (await client.get(f"/api/agents/{aid_a}")).json()
        assert det_zero["token_usage"]["input"] == 53700

        # Start [HOLD] turn on Agent B and wait deterministically on turn.tool_call SSE
        hold_sse_ready = asyncio.Event()
        hold_active = asyncio.Event()

        async def _watch_hold_b() -> None:
            async with client.stream(
                "GET", f"/api/events?agent_id={aid_b}", timeout=httpx.Timeout(10.0)
            ) as resp:
                cur_ev: str | None = None
                async for line in resp.aiter_lines():
                    if line.startswith(": connected"):
                        hold_sse_ready.set()
                    elif line.startswith("event: "):
                        cur_ev = line[7:].strip()
                    elif line.startswith("data: ") and cur_ev == "turn.tool_call":
                        hold_active.set()
                        return

        hold_watcher = asyncio.create_task(_watch_hold_b())
        try:
            await asyncio.wait_for(hold_sse_ready.wait(), timeout=5.0)
            r_hold = await client.post(
                f"/api/agents/{aid_b}/send",
                json={"prompt": "[HOLD] keep old acp running", "wait": False},
            )
            assert r_hold.status_code == 202
            await asyncio.wait_for(hold_active.wait(), timeout=5.0)
        finally:
            if not hold_watcher.done():
                hold_watcher.cancel()
                with suppress(asyncio.CancelledError, httpx.HTTPError):
                    await hold_watcher

        r_meta_before = await client.get("/api/meta")
        assert r_meta_before.status_code == 200
        assert r_meta_before.json()["agy_version"] == "1.5.16"
        rt_before = (await client.get("/api/runtime")).json()
        old_pid_b = next(p["pid"] for p in rt_before["processes"] if p["agent_id"] == aid_b)

        # 3. Fail-loud manual update errors: 502 AGY_UPDATE_FAILED & 504 AGY_UPDATE_TIMEOUT
        mode["action"] = "fail"
        r_fail = await client.post("/api/runtime/update")
        assert r_fail.status_code == 502
        assert "detail" not in r_fail.json()
        assert r_fail.json()["error"]["code"] == "AGY_UPDATE_FAILED"

        mode["action"] = "timeout"
        r_to = await client.post("/api/runtime/update")
        assert r_to.status_code == 504
        assert r_to.json()["error"]["code"] == "AGY_UPDATE_TIMEOUT"
        rt_err = (await client.get("/api/runtime")).json()
        assert rt_err["update_status"] == "error"
        assert rt_err["update_error"]["code"] == "AGY_UPDATE_TIMEOUT"

        # 4. Successful manual update 1.5.16 -> 1.5.17 auto-recycles idle, keeps running, emits SSE
        mode["action"] = "upgrade"
        upd_sse_ready = asyncio.Event()
        seen_updated_sse: list[dict[str, Any]] = []

        async def _watch_upd_sse() -> None:
            async with client.stream("GET", "/api/events", timeout=httpx.Timeout(10.0)) as resp:
                cur_ev: str | None = None
                async for line in resp.aiter_lines():
                    if line.startswith(": connected"):
                        upd_sse_ready.set()
                    elif line.startswith("event: "):
                        cur_ev = line[7:].strip()
                    elif line.startswith("data: ") and cur_ev == "runtime.updated":
                        rt_obj = json.loads(line[6:])["payload"]["runtime"]
                        seen_updated_sse.append(rt_obj)
                        if rt_obj["update_status"] == "updated":
                            return
                        cur_ev = None

        upd_watcher = asyncio.create_task(_watch_upd_sse())
        try:
            await asyncio.wait_for(upd_sse_ready.wait(), timeout=5.0)
            r_upd = await client.post("/api/runtime/update")
            assert r_upd.status_code == 200, r_upd.text
            upd_body = r_upd.json()
            assert upd_body["changed"] is True
            assert upd_body["previous_version"] == "1.5.16"
            assert upd_body["current_version"] == "1.5.17"
            assert upd_body["recycled_count"] == 1
            assert upd_body["runtime"]["outdated_running_count"] == 1
            assert upd_body["runtime"]["outdated_idle_count"] == 0
            await asyncio.wait_for(upd_watcher, timeout=5.0)
        finally:
            if not upd_watcher.done():
                upd_watcher.cancel()
                with suppress(asyncio.CancelledError, httpx.HTTPError):
                    await upd_watcher

        assert any(s["disk_version"] == "1.5.17" for s in seen_updated_sse)
        # /api/meta reflects 1.5.17 live without permanent stale version caching
        assert (await client.get("/api/meta")).json()["agy_version"] == "1.5.17"

        # 5. Request validation (422) & single running recycle (409 AGENT_BUSY)
        r_bad_empty = await client.post("/api/runtime/processes/recycle", json={"agent_ids": []})
        assert r_bad_empty.status_code == 422
        assert r_bad_empty.json()["error"]["code"] == "VALIDATION_ERROR"

        r_busy_rec = await client.post(
            "/api/runtime/processes/recycle", json={"agent_ids": [aid_b]}
        )
        assert r_busy_rec.status_code == 409
        assert r_busy_rec.json()["error"]["code"] == "AGENT_BUSY"

        # 6. Interrupt-resume switches running outdated Agent B to 1.5.17 & completes resume turn
        r_int = await client.post("/api/runtime/processes/interrupt-resume", json={})
        assert r_int.status_code == 200, r_int.text
        int_body = r_int.json()
        assert int_body["resumed_count"] == 1
        assert int_body["results"][0]["agent_id"] == aid_b
        resumed_tid = int_body["results"][0]["resumed_turn_id"]
        assert resumed_tid

        r_wait = await client.get(
            f"/api/agents/{aid_b}/wait", params={"turn_id": resumed_tid, "timeout_sec": 5.0}
        )
        assert r_wait.status_code == 200
        assert r_wait.json()["status"] == "completed"

        rt_final = (await client.get("/api/runtime")).json()
        assert rt_final["outdated_count"] == 0
        proc_b = next(p for p in rt_final["processes"] if p["agent_id"] == aid_b)
        assert proc_b["acp_version"] == "1.5.17"
        assert proc_b["pid"] != old_pid_b
        assert proc_b["is_outdated"] is False


async def test_mcp_lifecycle_and_batch_reconnect_http_sse_real_chain(tmp_path: Path) -> None:
    """Real HTTP + SSE verification for all 6 MCP endpoints, status matrix, prewarm & batch."""
    async with (
        _live_server(tmp_path / "mcp_http_sse") as (base_url, _gemini, proj),
        HubClient(base_url) as hub,
        httpx.AsyncClient(base_url=base_url) as client,
    ):
        # Create 2 agents in proj mounting catalog `ppwiki`
        ag1 = await hub.create_agent(
            {
                "name": "MCP-Idle",
                "cwd": str(proj),
                "catalog_refs": [{"name": "ppwiki", "source": "project_agy"}],
            }
        )
        ag2 = await hub.create_agent(
            {
                "name": "MCP-Runner",
                "cwd": str(proj),
                "catalog_refs": [{"name": "ppwiki", "source": "project_agy"}],
            }
        )
        aid1, aid2 = ag1.agent_id, ag2.agent_id

        # Seed conversation history on ag1
        t1 = await hub.send_message(aid1, {"prompt": "[LIST_MCPS] seed", "wait": True})
        assert t1.status.value == "completed"
        conv1 = (await hub.get_agent(aid1)).conversation_id
        assert conv1 is not None
        mcps1 = await hub.get_agent_mcps(aid1)
        assert mcps1.acp_pid is not None
        pid1_initial = mcps1.acp_pid
        assert mcps1.mcps[0].name == "ppwiki"
        assert mcps1.mcps[0].connection_state.value == "enabled"

        # Watch SSE for agent.updated, mcp.updated (reconnecting + final), mcp.runtime_updated
        sse_ready = asyncio.Event()
        hold_tool_ready = asyncio.Event()
        error_sse_seen = asyncio.Event()
        seen_events: list[tuple[str, dict[str, Any]]] = []

        async def _watch_mcp_sse() -> None:
            async with client.stream("GET", "/api/events", timeout=httpx.Timeout(10.0)) as resp:
                cur_ev: str | None = None
                async for line in resp.aiter_lines():
                    if line.startswith(": connected"):
                        sse_ready.set()
                    elif line.startswith("event: "):
                        cur_ev = line[7:].strip()
                    elif line.startswith("data: ") and cur_ev is not None:
                        ev_data = json.loads(line[6:])
                        if cur_ev in ("agent.updated", "mcp.updated", "mcp.runtime_updated"):
                            seen_events.append((cur_ev, ev_data))
                            if cur_ev == "mcp.updated":
                                mcps_list = (
                                    ev_data.get("payload", {})
                                    .get("agent_mcps", {})
                                    .get("mcps", [])
                                )
                                if any(m.get("connection_state") == "error" for m in mcps_list):
                                    error_sse_seen.set()
                        elif cur_ev == "turn.tool_call" and ev_data.get("agent_id") == aid2:
                            hold_tool_ready.set()
                        cur_ev = None

        watcher = asyncio.create_task(_watch_mcp_sse())
        try:
            await asyncio.wait_for(sse_ready.wait(), timeout=5.0)

            # 1. Stop ppwiki via REST -> 200, config preserved, new PID prewarmed, conv_id kept
            stopped = await hub.stop_agent_mcp(aid1, name="ppwiki", source="human")
            assert stopped.action.value == "stop"
            assert stopped.acp_pid is not None and stopped.acp_pid != pid1_initial
            assert stopped.conversation_id == conv1
            assert stopped.agent_mcps.mcps[0].enabled is False
            assert stopped.agent_mcps.mcps[0].connection_state.value == "stopped"

            # Reconnecting stopped MCP returns 409 MCP_STOPPED
            r_stopped = await client.post(
                f"/api/agents/{aid1}/mcps/reconnect", json={"name": "ppwiki"}
            )
            assert r_stopped.status_code == 409
            assert r_stopped.json()["error"]["code"] == "MCP_STOPPED"

            # Validation error 422 on unknown body key
            r_422 = await client.post(
                f"/api/agents/{aid1}/mcps/start", json={"name": "ppwiki", "bogus": 1}
            )
            assert r_422.status_code == 422
            assert r_422.json()["error"]["code"] == "VALIDATION_ERROR"

            # Update disk config -> start ppwiki -> reloads updated args on new PID
            (proj / ".agents" / "mcp_config.json").write_text(
                json.dumps(
                    {"mcpServers": {"ppwiki": {"command": "ppwiki", "args": ["--reloaded"]}}}
                ),
                encoding="utf-8",
            )
            started = await hub.start_agent_mcp(aid1, name="ppwiki", source="human")
            assert started.acp_pid is not None and started.acp_pid != stopped.acp_pid
            assert started.conversation_id == conv1
            assert started.agent_mcps.mcps[0].connection_state.value == "enabled"

            t2 = await hub.send_message(aid1, {"prompt": "[LIST_MCPS] verify", "wait": True})
            assert "--reloaded" in t2.turn.assistant_markdown
            assert f"pid={started.acp_pid}" in t2.turn.assistant_markdown

            # 2. Start [HOLD] turn on ag2 -> wait deterministically on turn.tool_call SSE event
            await hub.send_message(aid2, {"prompt": "[HOLD] busy", "wait": False})
            await asyncio.wait_for(hold_tool_ready.wait(), timeout=5.0)

            rt = await hub.get_mcps_runtime(cwd=str(proj), name="ppwiki")
            assert rt.total == 1
            assert rt.items[0].idle_count == 1
            assert rt.items[0].running_count == 1

            # Single running reconnect without interrupt -> 409 AGENT_BUSY
            r_busy = await client.post(
                f"/api/agents/{aid2}/mcps/reconnect", json={"name": "ppwiki", "interrupt": False}
            )
            assert r_busy.status_code == 409
            assert r_busy.json()["error"]["code"] == "AGENT_BUSY"

            # Batch reconnect safe (interrupt=False): reconnects ag1, skips ag2
            batch_safe = await hub.batch_reconnect_mcp(
                name="ppwiki", interrupt=False, cwd=str(proj), source="human"
            )
            assert batch_safe.reconnected_ids == [aid1]
            assert batch_safe.skipped_running_ids == [aid2]

            # Batch reconnect interrupt=True, only_running=True: interrupts & resumes ag2
            batch_int = await hub.batch_reconnect_mcp(
                name="ppwiki", interrupt=True, only_running=True, cwd=str(proj), source="human"
            )
            assert batch_int.resumed_ids == [aid2]
            assert batch_int.reconnected_ids == []
            res_turn_id = batch_int.results[0].resumed_turn_id
            assert res_turn_id is not None
            waited = await hub.wait_for_turn(aid2, turn_id=res_turn_id, timeout_sec=5.0)
            assert waited.status.value == "completed"

            # 3. Verify 502 MCP_RECONNECT_FAILED over real HTTP when disk config breaks
            (proj / ".agents" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"ppwiki": {"command": "__FAIL_MCP__", "args": []}}}),
                encoding="utf-8",
            )
            r_502 = await client.post(
                f"/api/agents/{aid1}/mcps/reconnect", json={"name": "ppwiki"}
            )
            assert r_502.status_code == 502
            assert r_502.json()["error"]["code"] == "MCP_RECONNECT_FAILED"
            await asyncio.wait_for(error_sse_seen.wait(), timeout=5.0)
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError, httpx.HTTPError):
                await watcher

        ev_types = {et for et, _ in seen_events}
        assert {"agent.updated", "mcp.updated", "mcp.runtime_updated"} <= ev_types
        mcp_states = {
            m["connection_state"]
            for et, ev in seen_events
            if et == "mcp.updated"
            for m in ev["payload"]["agent_mcps"]["mcps"]
        }
        assert {"reconnecting", "stopped", "enabled", "error"} <= mcp_states


async def test_settings_real_chain_get_put_sse_and_validation(tmp_path: Path) -> None:
    """Real HTTP + SSE verification for GET/PUT /api/settings, persistence, and 422 validation."""
    async with (
        _live_server(tmp_path / "settings_chain") as (base_url, _gemini, _proj),
        httpx.AsyncClient(base_url=base_url) as client,
    ):
        r_default = await client.get("/api/settings")
        assert r_default.status_code == 200
        assert r_default.json() == {"system_prompt_mode": "append"}

        sse_ready = asyncio.Event()
        settings_updated = asyncio.Event()
        seen_payloads: list[dict[str, Any]] = []

        async def _watch_settings_sse() -> None:
            async with client.stream("GET", "/api/events", timeout=httpx.Timeout(10.0)) as resp:
                cur_ev: str | None = None
                async for line in resp.aiter_lines():
                    if line.startswith(": connected"):
                        sse_ready.set()
                    elif line.startswith("event: "):
                        cur_ev = line[7:].strip()
                    elif line.startswith("data: ") and cur_ev is not None:
                        if cur_ev == "settings.updated":
                            seen_payloads.append(json.loads(line[6:]))
                            settings_updated.set()
                        cur_ev = None

        watcher = asyncio.create_task(_watch_settings_sse())
        try:
            await asyncio.wait_for(sse_ready.wait(), timeout=5.0)

            r_put = await client.put("/api/settings", json={"system_prompt_mode": "replace"})
            assert r_put.status_code == 200
            assert r_put.json() == {"system_prompt_mode": "replace"}

            await asyncio.wait_for(settings_updated.wait(), timeout=5.0)
            assert seen_payloads[0]["type"] == "settings.updated"
            assert seen_payloads[0]["agent_id"] is None
            assert seen_payloads[0]["payload"] == {
                "settings": {"system_prompt_mode": "replace"}
            }

            r_get = await client.get("/api/settings")
            assert r_get.status_code == 200
            assert r_get.json() == {"system_prompt_mode": "replace"}

            # Invalid enum value and extra field fail loud with unified 422 VALIDATION_ERROR
            r_bad_val = await client.put("/api/settings", json={"system_prompt_mode": "invalid"})
            assert r_bad_val.status_code == 422
            assert r_bad_val.json()["error"]["code"] == "VALIDATION_ERROR"

            r_extra = await client.put(
                "/api/settings", json={"system_prompt_mode": "append", "extra": True}
            )
            assert r_extra.status_code == 422
            assert r_extra.json()["error"]["code"] == "VALIDATION_ERROR"

            # Round-trip back to append
            r_back = await client.put("/api/settings", json={"system_prompt_mode": "append"})
            assert r_back.status_code == 200
            assert r_back.json() == {"system_prompt_mode": "append"}
            assert (await client.get("/api/settings")).json() == {"system_prompt_mode": "append"}
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError, httpx.HTTPError):
                await watcher
