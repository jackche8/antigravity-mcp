"""Shell CLI (`agy-agent`) for Daemon management, MCP bridge, wait, list, and send."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from agy_hub.api.app import create_app
from agy_hub.config import HubConfig
from agy_hub.logic.hub_client import HubClient
from agy_hub.logic.models import HubError, Origin, TurnStatus
from agy_hub.mcp_bridge.server import main as mcp_main

EXIT_COMPLETED = 0
EXIT_ERROR = 1
EXIT_CANCELLED = 2
EXIT_TIMEOUT = 124


def _print_error(exc: HubError, *, as_json: bool) -> int:
    if as_json:
        sys.stdout.write(exc.to_envelope().model_dump_json() + "\n")
    sys.stderr.write(f"[{exc.code}] {exc.message}\n")
    return EXIT_ERROR


async def _cmd_hub_status(hub_url: str, *, as_json: bool) -> int:
    try:
        async with HubClient(hub_url) as client:
            health = await client.health()
    except HubError as exc:
        return _print_error(exc, as_json=as_json)

    if as_json:
        sys.stdout.write(health.model_dump_json() + "\n")
    else:
        sys.stdout.write(
            f"status={health.status} pid={health.pid} "
            f"active_sessions={health.active_sessions} db={health.db_path}\n"
        )
    return EXIT_COMPLETED


async def _cmd_wait(
    hub_url: str,
    *,
    agent_id: str,
    turn_id: str | None,
    timeout_sec: float,
    as_json: bool,
) -> int:
    try:
        async with HubClient(hub_url) as client:
            res = await client.wait_for_turn(agent_id, turn_id=turn_id, timeout_sec=timeout_sec)
    except HubError as exc:
        return _print_error(exc, as_json=as_json)

    if res.timed_out:
        if as_json:
            sys.stdout.write(res.model_dump_json() + "\n")
        sys.stderr.write(
            f"Timed out after {timeout_sec}s while turn {res.turn_id} is still running. "
            f"Resume waiting with: {res.wait_command}\n"
        )
        return EXIT_TIMEOUT

    if res.status == TurnStatus.COMPLETED:
        if as_json:
            sys.stdout.write(res.model_dump_json() + "\n")
        else:
            sys.stdout.write(res.turn.assistant_markdown + "\n")
        return EXIT_COMPLETED

    if res.status == TurnStatus.CANCELLED:
        if as_json:
            sys.stdout.write(res.model_dump_json() + "\n")
        elif res.turn.assistant_markdown:
            sys.stdout.write(res.turn.assistant_markdown + "\n")
        sys.stderr.write(f"Turn {res.turn_id} was cancelled.\n")
        return EXIT_CANCELLED

    # TurnStatus.ERROR
    if as_json:
        sys.stdout.write(res.model_dump_json() + "\n")
    err = res.turn.error_detail
    err_msg = f"[{err.code}] {err.message}" if err else f"Turn {res.turn_id} failed with error."
    sys.stderr.write(err_msg + "\n")
    return EXIT_ERROR


async def _cmd_list(
    hub_url: str,
    *,
    cwd: str | None,
    origin: str | None,
    status: str | None,
    as_json: bool,
) -> int:
    try:
        async with HubClient(hub_url) as client:
            resp = await client.list_agents(cwd=cwd, status=status, created_by=origin)
    except HubError as exc:
        return _print_error(exc, as_json=as_json)

    if as_json:
        sys.stdout.write(resp.model_dump_json() + "\n")
    else:
        for a in resp.items:
            sys.stdout.write(
                f"{a.agent_id}\t{a.status.value}\t{a.created_by.value}\t{a.model}\t{a.cwd}\t{a.name}\n"
            )
    return EXIT_COMPLETED


async def _cmd_send(
    hub_url: str,
    *,
    agent_id: str,
    prompt: str,
    interrupt: bool,
    wait: bool,
    timeout_sec: float,
    as_json: bool,
) -> int:
    payload = {
        "prompt": prompt,
        "source": Origin.CLI.value,
        "interrupt": interrupt,
        "wait": wait,
        "timeout_sec": timeout_sec,
    }
    try:
        async with HubClient(hub_url) as client:
            res = await client.send_message(agent_id, payload)
    except HubError as exc:
        return _print_error(exc, as_json=as_json)

    if as_json:
        sys.stdout.write(res.model_dump_json() + "\n")
    elif wait and not res.timed_out and res.status == TurnStatus.COMPLETED:
        sys.stdout.write(res.turn.assistant_markdown + "\n")
    else:
        sys.stdout.write(
            json.dumps(
                {
                    "agent_id": res.agent_id,
                    "turn_id": res.turn_id,
                    "status": res.status.value,
                    "timed_out": res.timed_out,
                    "wait_command": res.wait_command,
                },
                ensure_ascii=False,
            )
            + "\n"
        )

    if res.timed_out:
        sys.stderr.write(f"Turn {res.turn_id} still running. Resume: {res.wait_command}\n")
        return EXIT_TIMEOUT
    if res.status == TurnStatus.CANCELLED:
        return EXIT_CANCELLED
    if res.status == TurnStatus.ERROR:
        return EXIT_ERROR
    return EXIT_COMPLETED


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-agent",
        description="CLI for Antigravity Persistent Agent Hub",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_daemon = sub.add_parser("daemon", help="Run the persistent Agent Hub HTTP/SSE daemon")
    p_daemon.add_argument("--host", default=None, help="Bind host (default 127.0.0.1)")
    p_daemon.add_argument("--port", type=int, default=None, help="Bind port (default 4319)")
    p_daemon.add_argument("--data-dir", type=Path, default=None, help="Persistent data directory")
    p_daemon.add_argument("--gemini-dir", type=Path, default=None, help="Global ~/.gemini path")
    p_daemon.add_argument("--agy-bin", default=None, help="Path to agy executable")

    p_hub = sub.add_parser("hub", help="Inspect local Hub daemon")
    hub_sub = p_hub.add_subparsers(dest="hub_cmd", required=True)
    p_status = hub_sub.add_parser("status", help="Check local Hub health")
    p_status.add_argument("--hub-url", default=None)
    p_status.add_argument("--json", action="store_true", dest="as_json")

    p_mcp = sub.add_parser("mcp", help="Run cross-project stdio MCP bridge")
    p_mcp.add_argument("--cwd", type=Path, default=None)
    p_mcp.add_argument("--hub-url", default=None)

    p_wait = sub.add_parser("wait", help="Block until an Agent turn reaches terminal state")
    p_wait.add_argument("agent_id")
    p_wait.add_argument("--turn", dest="turn_id", default=None)
    p_wait.add_argument("--timeout", type=float, default=300.0)
    p_wait.add_argument("--json", action="store_true", dest="as_json")
    p_wait.add_argument("--hub-url", default=None)

    p_list = sub.add_parser("list", help="List persistent Agents")
    p_list.add_argument("--cwd", default=None)
    p_list.add_argument("--origin", choices=["mcp", "human", "cli"], default=None)
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--json", action="store_true", dest="as_json")
    p_list.add_argument("--hub-url", default=None)

    p_send = sub.add_parser("send", help="Send a prompt to a persistent Agent")
    p_send.add_argument("agent_id")
    p_send.add_argument("prompt")
    p_send.add_argument("--no-interrupt", action="store_true")
    p_send.add_argument("--wait", action="store_true")
    p_send.add_argument("--timeout", type=float, default=120.0)
    p_send.add_argument("--json", action="store_true", dest="as_json")
    p_send.add_argument("--hub-url", default=None)

    return parser


def run_cli(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "daemon":
        cfg = HubConfig.from_env(
            host=args.host,
            port=args.port,
            data_dir=args.data_dir,
            global_gemini_dir=args.gemini_dir,
            agy_bin=args.agy_bin,
        )
        app = create_app(cfg)
        uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")
        return EXIT_COMPLETED

    if args.command == "mcp":
        mcp_argv: list[str] = []
        if args.cwd is not None:
            mcp_argv.extend(["--cwd", str(args.cwd)])
        if args.hub_url is not None:
            mcp_argv.extend(["--hub-url", args.hub_url])
        mcp_main(mcp_argv)
        return EXIT_COMPLETED

    cfg = HubConfig.from_env(hub_url=getattr(args, "hub_url", None))
    if args.command == "hub" and args.hub_cmd == "status":
        return asyncio.run(_cmd_hub_status(cfg.hub_url, as_json=args.as_json))
    if args.command == "wait":
        return asyncio.run(
            _cmd_wait(
                cfg.hub_url,
                agent_id=args.agent_id,
                turn_id=args.turn_id,
                timeout_sec=args.timeout,
                as_json=args.as_json,
            )
        )
    if args.command == "list":
        return asyncio.run(
            _cmd_list(
                cfg.hub_url,
                cwd=args.cwd,
                origin=args.origin,
                status=args.status,
                as_json=args.as_json,
            )
        )
    if args.command == "send":
        return asyncio.run(
            _cmd_send(
                cfg.hub_url,
                agent_id=args.agent_id,
                prompt=args.prompt,
                interrupt=not args.no_interrupt,
                wait=args.wait,
                timeout_sec=args.timeout,
                as_json=args.as_json,
            )
        )
    return EXIT_ERROR


def main(argv: Sequence[str] | None = None) -> None:
    raise SystemExit(run_cli(argv))


if __name__ == "__main__":
    main()
