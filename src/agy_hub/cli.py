"""Shell CLI (`agy-agent`) for Daemon, MCP bridge, agents, projects, sessions, models & usage."""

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
from agy_hub.logic.models import CompactStatus, HubError, Origin, TurnStatus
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


async def _cmd_usage(hub_url: str, *, refresh: bool, as_json: bool) -> int:
    try:
        async with HubClient(hub_url) as client:
            resp = await client.get_usage(refresh=refresh)
    except HubError as exc:
        return _print_error(exc, as_json=as_json)

    if as_json:
        sys.stdout.write(resp.model_dump_json() + "\n")
    else:
        for b in resp.buckets:
            w5 = f"{b.window_5h.remaining_pct}%" if b.window_5h is not None else "-"
            ww = f"{b.window_weekly.remaining_pct}%" if b.window_weekly is not None else "-"
            sys.stdout.write(f"{b.group}\t5h={w5}\tweekly={ww}\n")
    return EXIT_COMPLETED


async def _cmd_models(hub_url: str, *, refresh: bool, as_json: bool) -> int:
    try:
        async with HubClient(hub_url) as client:
            resp = await client.get_models(refresh=refresh)
    except HubError as exc:
        return _print_error(exc, as_json=as_json)

    if as_json:
        sys.stdout.write(resp.model_dump_json() + "\n")
    else:
        for m in resp.models:
            mark = "*" if m.id == resp.default_model else "-"
            sys.stdout.write(f"{mark}\t{m.id}\t{m.label}\n")
    return EXIT_COMPLETED


async def _cmd_projects(
    hub_url: str,
    *,
    action: str,
    cwd: str | None = None,
    name: str | None = None,
    project_id: str | None = None,
    as_json: bool,
) -> int:
    try:
        async with HubClient(hub_url) as client:
            if action == "list":
                listed = await client.list_projects()
                if as_json:
                    sys.stdout.write(listed.model_dump_json() + "\n")
                else:
                    for p in listed.items:
                        sys.stdout.write(
                            f"{p.project_id}\t{p.name}\t{p.agent_count}\t{p.running_count}\t{p.cwd}\n"
                        )
                return EXIT_COMPLETED
            if action == "add":
                assert cwd is not None
                ensured = await client.ensure_project(cwd, name=name)
                if as_json:
                    sys.stdout.write(ensured.model_dump_json() + "\n")
                else:
                    state = "created" if ensured.created else "existing"
                    proj = ensured.project
                    sys.stdout.write(f"{proj.project_id}\t{state}\t{proj.name}\t{proj.cwd}\n")
                return EXIT_COMPLETED
            if action == "rename":
                assert project_id is not None and name is not None
                updated = await client.update_project(project_id, {"name": name})
                if as_json:
                    sys.stdout.write(updated.model_dump_json() + "\n")
                else:
                    sys.stdout.write(f"{updated.project_id}\t{updated.name}\t{updated.cwd}\n")
                return EXIT_COMPLETED
            if action == "delete":
                assert project_id is not None
                deleted = await client.delete_project(project_id)
                if as_json:
                    sys.stdout.write(deleted.model_dump_json() + "\n")
                else:
                    sys.stdout.write(f"deleted\t{deleted.project_id}\n")
                return EXIT_COMPLETED
    except HubError as exc:
        return _print_error(exc, as_json=as_json)
    return EXIT_ERROR


async def _cmd_sessions(
    hub_url: str,
    *,
    action: str,
    agent_id: str,
    q: str | None = None,
    title: str | None = None,
    session_id: str | None = None,
    focus: str | None = None,
    wait: bool = False,
    timeout_sec: float = 120.0,
    as_json: bool,
) -> int:
    try:
        async with HubClient(hub_url) as client:
            if action == "list":
                listed = await client.list_sessions(agent_id, q=q)
                if as_json:
                    sys.stdout.write(listed.model_dump_json() + "\n")
                else:
                    for s in listed.items:
                        mark = "*" if s.is_active else "-"
                        sys.stdout.write(f"{mark}\t{s.session_id}\t{s.turn_count}\t{s.title}\n")
                return EXIT_COMPLETED
            if action == "new":
                created = await client.create_session(agent_id, title=title)
                if as_json:
                    sys.stdout.write(created.model_dump_json() + "\n")
                else:
                    sys.stdout.write(f"{created.session_id}\t{created.title}\n")
                return EXIT_COMPLETED
            if action == "switch":
                assert session_id is not None
                detail = await client.activate_session(agent_id, session_id)
                if as_json:
                    sys.stdout.write(detail.model_dump_json() + "\n")
                else:
                    active_sid = detail.active_session_id or ""
                    sys.stdout.write(f"{detail.agent_id}\t{active_sid}\t{len(detail.turns)}\n")
                return EXIT_COMPLETED
            if action == "compact":
                compacted = await client.compact_session(
                    agent_id,
                    focus=focus,
                    wait=wait,
                    timeout_sec=timeout_sec,
                )
                if as_json:
                    sys.stdout.write(compacted.model_dump_json() + "\n")
                else:
                    sys.stdout.write(
                        f"{compacted.compact_id}\t{compacted.status.value}\t"
                        f"{compacted.session_id}\ttimed_out={compacted.timed_out}\n"
                    )
                if compacted.timed_out:
                    sys.stderr.write(
                        f"Session compaction '{compacted.compact_id}' timed out after "
                        f"{timeout_sec}s.\n"
                    )
                    return EXIT_TIMEOUT
                if compacted.status == CompactStatus.CANCELLED:
                    sys.stderr.write(f"Session compaction '{compacted.compact_id}' cancelled.\n")
                    return EXIT_CANCELLED
                return EXIT_COMPLETED
            if action == "delete":
                assert session_id is not None
                deleted = await client.delete_session(agent_id, session_id)
                if as_json:
                    sys.stdout.write(deleted.model_dump_json() + "\n")
                else:
                    sys.stdout.write(f"deleted\t{deleted.session_id}\n")
                return EXIT_COMPLETED
    except HubError as exc:
        return _print_error(exc, as_json=as_json)
    return EXIT_ERROR


async def _cmd_mcps(
    hub_url: str,
    *,
    action: str,
    agent_id: str | None = None,
    name: str | None = None,
    project_id: str | None = None,
    cwd: str | None = None,
    interrupt: bool = False,
    only_running: bool = False,
    as_json: bool,
) -> int:
    try:
        async with HubClient(hub_url) as client:
            if action == "catalog":
                cat = await client.list_mcp_catalog(cwd=cwd)
                if as_json:
                    sys.stdout.write(cat.model_dump_json() + "\n")
                else:
                    for item in cat.items:
                        blocked = f"\tblocked={item.blocked_reason}" if item.blocked_reason else ""
                        sys.stdout.write(
                            f"{item.name}\t{item.source.value}\t{item.transport.value}"
                            f"\tenabled={item.enabled}{blocked}\n"
                        )
                return EXIT_COMPLETED

            if action == "status":
                if agent_id is not None:
                    view = await client.get_agent_mcps(agent_id)
                    if name is not None:
                        matched = next((m for m in view.mcps if m.name == name), None)
                        if matched is None:
                            raise HubError(
                                "MCP_NOT_MOUNTED",
                                f"MCP server '{name}' is not mounted on agent '{agent_id}'.",
                                status_code=404,
                                details={"agent_id": agent_id, "name": name},
                            )
                        if as_json:
                            payload = {
                                "agent_id": view.agent_id,
                                "agent_status": view.agent_status.value,
                                "acp_pid": view.acp_pid,
                                "conversation_id": view.conversation_id,
                                "mcp": matched.model_dump(mode="json"),
                            }
                            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
                        else:
                            sys.stdout.write(
                                f"{matched.name}\t{matched.source_kind.value}\t"
                                f"{matched.connection_state.value}\tenabled={matched.enabled}\n"
                            )
                        return EXIT_COMPLETED
                    if as_json:
                        sys.stdout.write(view.model_dump_json() + "\n")
                    else:
                        sys.stdout.write(
                            f"{view.agent_id}\tstatus={view.agent_status.value}\t"
                            f"pid={view.acp_pid or '-'}\tmcps={len(view.mcps)}\n"
                        )
                        for m in view.mcps:
                            sys.stdout.write(
                                f"  {m.name}\t{m.source_kind.value}\t"
                                f"{m.connection_state.value}\tenabled={m.enabled}\n"
                            )
                    return EXIT_COMPLETED

                runtime = await client.get_mcps_runtime(
                    project_id=project_id, cwd=cwd, name=name
                )
                if as_json:
                    sys.stdout.write(runtime.model_dump_json() + "\n")
                else:
                    for grp in runtime.items:
                        sys.stdout.write(
                            f"{grp.name}\ttotal={grp.total_agents}\tidle={grp.idle_count}\t"
                            f"running={grp.running_count}\tstopped={grp.stopped_count}\t"
                            f"closed={grp.closed_count}\terror={grp.error_count}\n"
                        )
                return EXIT_COMPLETED

            if action == "start":
                assert agent_id is not None and name is not None
                started = await client.start_agent_mcp(
                    agent_id, name=name, interrupt=interrupt, source=Origin.CLI.value
                )
                if as_json:
                    sys.stdout.write(started.model_dump_json() + "\n")
                else:
                    sys.stdout.write(
                        f"started\t{started.agent_id}\t{started.mcp_name}\t"
                        f"pid={started.acp_pid or '-'}\tresumed={started.resumed_turn_id or '-'}\n"
                    )
                return EXIT_COMPLETED

            if action == "stop":
                assert agent_id is not None and name is not None
                stopped = await client.stop_agent_mcp(
                    agent_id, name=name, interrupt=interrupt, source=Origin.CLI.value
                )
                if as_json:
                    sys.stdout.write(stopped.model_dump_json() + "\n")
                else:
                    sys.stdout.write(
                        f"stopped\t{stopped.agent_id}\t{stopped.mcp_name}\t"
                        f"pid={stopped.acp_pid or '-'}\tresumed={stopped.resumed_turn_id or '-'}\n"
                    )
                return EXIT_COMPLETED

            if action == "reconnect":
                if agent_id is not None:
                    reconnected = await client.reconnect_agent_mcp(
                        agent_id, name=name, interrupt=interrupt, source=Origin.CLI.value
                    )
                    if as_json:
                        sys.stdout.write(reconnected.model_dump_json() + "\n")
                    else:
                        target_label = reconnected.mcp_name or "*"
                        sys.stdout.write(
                            f"reconnected\t{reconnected.agent_id}\t{target_label}\t"
                            f"pid={reconnected.acp_pid or '-'}\t"
                            f"resumed={reconnected.resumed_turn_id or '-'}\n"
                        )
                    return EXIT_COMPLETED

                assert name is not None
                batch = await client.batch_reconnect_mcp(
                    name=name,
                    interrupt=interrupt,
                    only_running=only_running,
                    project_id=project_id,
                    cwd=cwd,
                    source=Origin.CLI.value,
                )
                if as_json:
                    sys.stdout.write(batch.model_dump_json() + "\n")
                else:
                    sys.stdout.write(
                        f"{batch.name}\treconnected={len(batch.reconnected_ids)}\t"
                        f"resumed={len(batch.resumed_ids)}\t"
                        f"skipped_running={len(batch.skipped_running_ids)}\t"
                        f"skipped_closed={len(batch.skipped_closed_ids)}\t"
                        f"failed={len(batch.failed)}\n"
                    )
                return EXIT_COMPLETED
    except HubError as exc:
        return _print_error(exc, as_json=as_json)
    return EXIT_ERROR


async def _cmd_runtime(
    hub_url: str,
    *,
    action: str,
    agent_ids: list[str] | None = None,
    interrupt_running: bool = False,
    as_json: bool,
) -> int:
    try:
        async with HubClient(hub_url) as client:
            if action == "status":
                snap = await client.get_runtime()
                if as_json:
                    sys.stdout.write(snap.model_dump_json() + "\n")
                else:
                    ver = snap.disk_version or "unknown"
                    sys.stdout.write(
                        f"agy={ver}\tstatus={snap.update_status.value}\t"
                        f"processes={snap.total_processes}\toutdated={snap.outdated_count} "
                        f"(idle={snap.outdated_idle_count}, running={snap.outdated_running_count})"
                        "\n"
                    )
                    for proc in snap.processes:
                        flag = "outdated" if proc.is_outdated else "current"
                        pver = proc.acp_version or "unknown"
                        sys.stdout.write(
                            f"  {proc.agent_id}\t{proc.status.value}\t{flag}\t"
                            f"v={pver}\tpid={proc.pid}\t{proc.agent_name}\n"
                        )
                return EXIT_COMPLETED
            if action == "update":
                upd = await client.update_runtime()
                if as_json:
                    sys.stdout.write(upd.model_dump_json() + "\n")
                else:
                    prev_v = upd.previous_version or "unknown"
                    cur_v = upd.current_version or "unknown"
                    state = "updated" if upd.changed else "up_to_date"
                    sys.stdout.write(
                        f"{state}\t{prev_v} -> {cur_v}\trecycled={upd.recycled_count}\n"
                    )
                return EXIT_COMPLETED
            if action == "recycle":
                if interrupt_running:
                    act = await client.interrupt_resume_runtime_processes(
                        agent_ids=agent_ids, source=Origin.CLI.value
                    )
                else:
                    act = await client.recycle_runtime_processes(agent_ids=agent_ids)
                if as_json:
                    sys.stdout.write(act.model_dump_json() + "\n")
                else:
                    sys.stdout.write(
                        f"recycled={act.recycled_count}\tresumed={act.resumed_count}\t"
                        f"skipped={act.skipped_count}\tfailed={act.failed_count}\n"
                    )
                    for item in act.results:
                        sys.stdout.write(
                            f"  {item.agent_id}\t{item.outcome.value}\t{item.reason}\n"
                        )
                return EXIT_COMPLETED
    except HubError as exc:
        return _print_error(exc, as_json=as_json)
    return EXIT_ERROR


def _add_leaf_hub_flags(p: argparse.ArgumentParser, *, inherit_json: bool = False) -> None:
    p.add_argument("--hub-url", default=argparse.SUPPRESS)
    if inherit_json:
        p.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    else:
        p.add_argument("--json", action="store_true", dest="as_json")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-agent",
        description="CLI for Antigravity Persistent Agent Hub",
    )
    parser.add_argument("--hub-url", default=None, help="Daemon HTTP URL")
    sub = parser.add_subparsers(dest="command", required=True)

    p_daemon = sub.add_parser("daemon", help="Run the persistent Agent Hub HTTP/SSE daemon")
    p_daemon.add_argument("--host", default=None, help="Bind host (default 127.0.0.1)")
    p_daemon.add_argument("--port", type=int, default=None, help="Bind port (default 4319)")
    p_daemon.add_argument("--data-dir", type=Path, default=None, help="Persistent data directory")
    p_daemon.add_argument("--gemini-dir", type=Path, default=None, help="Global ~/.gemini path")
    p_daemon.add_argument("--agy-bin", default=None, help="Path to agy executable")
    p_daemon.add_argument(
        "--auto-update",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable background agy update check on daemon startup (default: off)",
    )

    p_hub = sub.add_parser("hub", help="Inspect local Hub daemon")
    hub_sub = p_hub.add_subparsers(dest="hub_cmd", required=True)
    p_status = hub_sub.add_parser("status", help="Check local Hub health")
    _add_leaf_hub_flags(p_status)

    p_mcp = sub.add_parser("mcp", help="Run cross-project stdio MCP bridge")
    p_mcp.add_argument("--cwd", type=Path, default=None)
    p_mcp.add_argument("--hub-url", default=argparse.SUPPRESS)

    p_wait = sub.add_parser("wait", help="Block until an Agent turn reaches terminal state")
    p_wait.add_argument("agent_id")
    p_wait.add_argument("--turn", dest="turn_id", default=None)
    p_wait.add_argument("--timeout", type=float, default=300.0)
    _add_leaf_hub_flags(p_wait)

    p_list = sub.add_parser("list", help="List persistent Agents")
    p_list.add_argument("--cwd", default=None)
    p_list.add_argument("--origin", choices=["mcp", "human", "cli"], default=None)
    p_list.add_argument("--status", default=None)
    _add_leaf_hub_flags(p_list)

    p_send = sub.add_parser("send", help="Send a prompt to a persistent Agent")
    p_send.add_argument("agent_id")
    p_send.add_argument("prompt")
    p_send.add_argument("--no-interrupt", action="store_true")
    p_send.add_argument("--wait", action="store_true")
    p_send.add_argument("--timeout", type=float, default=120.0)
    _add_leaf_hub_flags(p_send)

    p_usage = sub.add_parser("usage", help="Query real-time Antigravity quota usage")
    p_usage.add_argument("--refresh", action="store_true")
    _add_leaf_hub_flags(p_usage)

    p_models = sub.add_parser("models", help="List available Antigravity models")
    p_models.add_argument("--refresh", action="store_true")
    _add_leaf_hub_flags(p_models)

    p_projects = sub.add_parser("projects", help="Manage registered workspace Projects")
    p_projects.add_argument("--hub-url", default=argparse.SUPPRESS)
    p_projects.add_argument("--json", action="store_true", dest="as_json", default=False)
    proj_sub = p_projects.add_subparsers(dest="projects_cmd", required=True)
    p_proj_list = proj_sub.add_parser("list", help="List workspace projects")
    _add_leaf_hub_flags(p_proj_list, inherit_json=True)
    p_proj_add = proj_sub.add_parser("add", help="Ensure a workspace project exists for cwd")
    p_proj_add.add_argument("cwd")
    p_proj_add.add_argument("--name", default=None)
    _add_leaf_hub_flags(p_proj_add, inherit_json=True)
    p_proj_rename = proj_sub.add_parser("rename", help="Rename a project display name")
    p_proj_rename.add_argument("project_id")
    p_proj_rename.add_argument("name")
    _add_leaf_hub_flags(p_proj_rename, inherit_json=True)
    p_proj_del = proj_sub.add_parser("delete", help="Delete an empty workspace project")
    p_proj_del.add_argument("project_id")
    _add_leaf_hub_flags(p_proj_del, inherit_json=True)

    p_sessions = sub.add_parser("sessions", help="Manage per-Agent conversation sessions")
    p_sessions.add_argument("--hub-url", default=argparse.SUPPRESS)
    p_sessions.add_argument("--json", action="store_true", dest="as_json", default=False)
    ses_sub = p_sessions.add_subparsers(dest="sessions_cmd", required=True)
    p_ses_list = ses_sub.add_parser("list", help="List an Agent's sessions")
    p_ses_list.add_argument("agent_id")
    p_ses_list.add_argument("-q", "--query", dest="q", default=None)
    _add_leaf_hub_flags(p_ses_list, inherit_json=True)
    p_ses_new = ses_sub.add_parser("new", help="Create and activate a new session")
    p_ses_new.add_argument("agent_id")
    p_ses_new.add_argument("--title", default=None)
    _add_leaf_hub_flags(p_ses_new, inherit_json=True)
    p_ses_switch = ses_sub.add_parser("switch", help="Switch an Agent's active session")
    p_ses_switch.add_argument("agent_id")
    p_ses_switch.add_argument("session_id")
    _add_leaf_hub_flags(p_ses_switch, inherit_json=True)
    p_ses_compact = ses_sub.add_parser(
        "compact", help="Compact an idle Agent's active session in-place"
    )
    p_ses_compact.add_argument("agent_id")
    p_ses_compact.add_argument("--focus", default=None)
    p_ses_compact.add_argument("--wait", action="store_true")
    p_ses_compact.add_argument("--timeout", type=float, default=120.0)
    _add_leaf_hub_flags(p_ses_compact, inherit_json=True)
    p_ses_del = ses_sub.add_parser("delete", help="Delete an inactive session")
    p_ses_del.add_argument("agent_id")
    p_ses_del.add_argument("session_id")
    _add_leaf_hub_flags(p_ses_del, inherit_json=True)

    p_mcps = sub.add_parser(
        "mcps", help="Inspect, start, stop, and hot-reconnect Agent-mounted MCP servers"
    )
    p_mcps.add_argument("--hub-url", default=argparse.SUPPRESS)
    p_mcps.add_argument("--json", action="store_true", dest="as_json", default=False)
    mcps_sub = p_mcps.add_subparsers(dest="mcps_cmd", required=True)

    p_mcps_cat = mcps_sub.add_parser("catalog", help="Discover read-only 5-file MCP catalog")
    p_mcps_cat.add_argument("--cwd", default=None)
    _add_leaf_hub_flags(p_mcps_cat, inherit_json=True)

    p_mcps_status = mcps_sub.add_parser("status", help="Inspect per-Agent or runtime MCP status")
    p_mcps_status.add_argument("--agent", dest="agent_id", default=None)
    p_mcps_status.add_argument("--project-id", dest="project_id", default=None)
    p_mcps_status.add_argument("--cwd", default=None)
    p_mcps_status.add_argument("--name", default=None)
    _add_leaf_hub_flags(p_mcps_status, inherit_json=True)

    p_mcps_start = mcps_sub.add_parser("start", help="Start a stopped mounted MCP on an Agent")
    p_mcps_start.add_argument("agent_id")
    p_mcps_start.add_argument("name")
    p_mcps_start.add_argument("--interrupt", action="store_true")
    _add_leaf_hub_flags(p_mcps_start, inherit_json=True)

    p_mcps_stop = mcps_sub.add_parser("stop", help="Stop a mounted MCP on an Agent (keep config)")
    p_mcps_stop.add_argument("agent_id")
    p_mcps_stop.add_argument("name")
    p_mcps_stop.add_argument("--interrupt", action="store_true")
    _add_leaf_hub_flags(p_mcps_stop, inherit_json=True)

    p_mcps_rec = mcps_sub.add_parser(
        "reconnect", help="Reconnect MCPs on one Agent or batch-reconnect across Agents by name"
    )
    p_mcps_rec.add_argument("--agent", dest="agent_id", default=None)
    p_mcps_rec.add_argument("--name", default=None)
    p_mcps_rec.add_argument("--interrupt", action="store_true")
    p_mcps_rec.add_argument("--only-running", action="store_true")
    p_mcps_rec.add_argument("--project-id", dest="project_id", default=None)
    p_mcps_rec.add_argument("--cwd", default=None)
    _add_leaf_hub_flags(p_mcps_rec, inherit_json=True)

    p_runtime = sub.add_parser(
        "runtime", help="Inspect agy CLI version, run updates, and switch outdated ACP processes"
    )
    p_runtime.add_argument("--hub-url", default=argparse.SUPPRESS)
    p_runtime.add_argument("--json", action="store_true", dest="as_json", default=False)
    rt_sub = p_runtime.add_subparsers(dest="runtime_cmd", required=True)

    p_rt_status = rt_sub.add_parser("status", help="Show disk agy version & live ACP processes")
    _add_leaf_hub_flags(p_rt_status, inherit_json=True)

    p_rt_update = rt_sub.add_parser(
        "update", help="Run agy update and auto-recycle idle outdated ACP processes"
    )
    _add_leaf_hub_flags(p_rt_update, inherit_json=True)

    p_rt_recycle = rt_sub.add_parser(
        "recycle", help="Recycle idle outdated ACP processes or interrupt & resume running ones"
    )
    p_rt_recycle.add_argument(
        "--agent",
        dest="agent_ids",
        action="append",
        default=None,
        help="Target specific agent_id (repeatable)",
    )
    rt_mode = p_rt_recycle.add_mutually_exclusive_group()
    rt_mode.add_argument(
        "--all-idle",
        action="store_true",
        help="Recycle all idle outdated ACP processes",
    )
    rt_mode.add_argument(
        "--interrupt-running",
        action="store_true",
        help="Interrupt running outdated ACP processes and auto-resume on the new version",
    )
    _add_leaf_hub_flags(p_rt_recycle, inherit_json=True)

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
            auto_update_on_startup=args.auto_update,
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
    if args.command == "usage":
        return asyncio.run(
            _cmd_usage(cfg.hub_url, refresh=args.refresh, as_json=args.as_json)
        )
    if args.command == "models":
        return asyncio.run(
            _cmd_models(cfg.hub_url, refresh=args.refresh, as_json=args.as_json)
        )
    if args.command == "projects":
        return asyncio.run(
            _cmd_projects(
                cfg.hub_url,
                action=args.projects_cmd,
                cwd=getattr(args, "cwd", None),
                name=getattr(args, "name", None),
                project_id=getattr(args, "project_id", None),
                as_json=args.as_json,
            )
        )
    if args.command == "sessions":
        return asyncio.run(
            _cmd_sessions(
                cfg.hub_url,
                action=args.sessions_cmd,
                agent_id=args.agent_id,
                q=getattr(args, "q", None),
                title=getattr(args, "title", None),
                session_id=getattr(args, "session_id", None),
                focus=getattr(args, "focus", None),
                wait=bool(getattr(args, "wait", False)),
                timeout_sec=float(getattr(args, "timeout", 120.0)),
                as_json=args.as_json,
            )
        )
    if args.command == "mcps":
        if args.mcps_cmd == "status":
            if args.agent_id is not None and (args.project_id is not None or args.cwd is not None):
                parser.error("mcps status: --agent cannot be combined with --project-id or --cwd")
        elif args.mcps_cmd == "reconnect":
            if args.agent_id is None and args.name is None:
                parser.error("mcps reconnect: requires at least one of --agent or --name")
            if args.agent_id is not None and (
                args.project_id is not None or args.cwd is not None or args.only_running
            ):
                parser.error(
                    "mcps reconnect: --agent cannot be combined with --project-id, --cwd, "
                    "or --only-running"
                )
            if args.only_running and not args.interrupt:
                parser.error("mcps reconnect: --only-running requires --interrupt")
        return asyncio.run(
            _cmd_mcps(
                cfg.hub_url,
                action=args.mcps_cmd,
                agent_id=getattr(args, "agent_id", None),
                name=getattr(args, "name", None),
                project_id=getattr(args, "project_id", None),
                cwd=getattr(args, "cwd", None),
                interrupt=bool(getattr(args, "interrupt", False)),
                only_running=bool(getattr(args, "only_running", False)),
                as_json=args.as_json,
            )
        )
    if args.command == "runtime":
        if args.runtime_cmd == "recycle" and args.all_idle and args.agent_ids:
            parser.error("--all-idle cannot be combined with --agent")
        return asyncio.run(
            _cmd_runtime(
                cfg.hub_url,
                action=args.runtime_cmd,
                agent_ids=getattr(args, "agent_ids", None),
                interrupt_running=bool(getattr(args, "interrupt_running", False)),
                as_json=args.as_json,
            )
        )
    return EXIT_ERROR


def main(argv: Sequence[str] | None = None) -> None:
    raise SystemExit(run_cli(argv))


if __name__ == "__main__":
    main()
