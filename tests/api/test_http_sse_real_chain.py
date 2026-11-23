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
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.routing import APIRoute

from agy_hub.api.app import create_app
from agy_hub.config import HubConfig
from agy_hub.logic.hub_client import HubClient
from agy_hub.logic.models import HubEvent
from agy_sdk.catalog import DEFAULT_MODEL, ModelCatalog

FAKE_ACP_SCRIPT = Path(__file__).resolve().parents[1] / "helpers" / "fake_acp.py"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _fake_catalog() -> ModelCatalog:
    def _runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(list(cmd), 0, stdout="1.5.14\n", stderr="")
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
    )
    app = create_app(
        cfg,
        acp_command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        model_catalog=model_catalog or _fake_catalog(),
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

    expected = {
        ("GET", "/api/health"),
        ("GET", "/api/meta"),
        ("GET", "/api/mcp-catalog"),
        ("GET", "/api/events"),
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
        ("POST", "/api/agents/{agent_id}/turns/{turn_id}/retry"),
        ("GET", "/api/agents/{agent_id}/wait"),
        ("GET", "/api/presets"),
        ("GET", "/api/presets/{preset_id}"),
        ("POST", "/api/presets"),
        ("PATCH", "/api/presets/{preset_id}"),
        ("DELETE", "/api/presets/{preset_id}"),
        ("GET", "/"),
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
        r_sdk_400 = await client.post(
            "/api/agents",
            json={"cwd": str(_proj), "tools": ["nonexistent_tool"]},
        )
        assert r_sdk_400.status_code == 400
        assert "detail" not in r_sdk_400.json()
        assert r_sdk_400.json()["error"]["code"] == "INVALID_TOOL"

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
            assert len(meta.builtin_tools) == 14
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
                    "tools": ["read_file"],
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
        if "--version" in cmd:
            return subprocess.CompletedProcess(list(cmd), 0, stdout="1.5.14\n", stderr="")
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
