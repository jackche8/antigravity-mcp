"""AST structural guards: layer direction, single-source Daemon, route-mount & pure UI."""

from __future__ import annotations

import ast
import inspect
import re
from collections.abc import Sequence
from pathlib import Path

from fastapi import Request, Response
from fastapi.routing import APIRoute

from agy_hub.api.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "agy_hub"


def _imported_modules(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


def _matches_forbidden(imported: set[str], forbidden_prefixes: tuple[str, ...]) -> list[str]:
    hits: list[str] = []
    for mod in sorted(imported):
        for prefix in forbidden_prefixes:
            if mod == prefix or mod.startswith(f"{prefix}."):
                hits.append(mod)
                break
    return hits


def _uses_os_environ(py_file: Path) -> bool:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in ("environ", "getenv")
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
        ):
            return True
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in ("environ", "getenv"):
                    return True
    return False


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


def test_layer_import_direction_and_single_source_daemon() -> None:
    logic_files = sorted((SRC_ROOT / "logic").glob("*.py"))
    biz_files = sorted((SRC_ROOT / "biz").glob("*.py"))
    mcp_files = sorted((SRC_ROOT / "mcp_bridge").glob("*.py"))
    cli_file = SRC_ROOT / "cli.py"

    # Non-vacuous scan guard
    assert len(logic_files) >= 8
    assert len(biz_files) >= 2
    assert len(mcp_files) >= 1
    assert cli_file.is_file()

    # 1. logic/* must NEVER import upper layers or frameworks, and must NEVER read os.environ
    logic_forbidden = (
        "agy_hub.biz",
        "agy_hub.api",
        "agy_hub.mcp_bridge",
        "agy_hub.cli",
        "fastapi",
        "starlette",
        "uvicorn",
        "mcp",
    )
    for py_file in logic_files:
        hits = _matches_forbidden(_imported_modules(py_file), logic_forbidden)
        assert not hits, f"{py_file.name} imports forbidden upper/framework modules: {hits}"
        assert not _uses_os_environ(py_file), (
            f"{py_file.name} reads os.environ directly; inject paths explicitly instead"
        )

    # 2. biz/* must NEVER import api/mcp_bridge/cli/fastapi/uvicorn/mcp
    biz_forbidden = (
        "agy_hub.api",
        "agy_hub.mcp_bridge",
        "agy_hub.cli",
        "fastapi",
        "starlette",
        "uvicorn",
        "mcp",
    )
    for py_file in biz_files:
        hits = _matches_forbidden(_imported_modules(py_file), biz_forbidden)
        assert not hits, f"{py_file.name} imports forbidden entry modules: {hits}"

    # 3. Single-source Daemon rule: mcp_bridge & cli NEVER access sqlite3, ACP, or ProfileStore;
    #    both MUST go through shared HubClient!
    bypass_forbidden = (
        "sqlite3",
        "agy_hub.logic.sqlite_store",
        "agy_hub.logic.acp_client",
        "agy_hub.logic.profile_store",
    )
    for py_file in [*mcp_files, cli_file]:
        mods = _imported_modules(py_file)
        hits = _matches_forbidden(mods, bypass_forbidden)
        assert not hits, f"{py_file.name} bypasses Daemon via forbidden direct imports: {hits}"

    assert "agy_hub.logic.hub_client" in _imported_modules(SRC_ROOT / "mcp_bridge" / "server.py")
    assert "agy_hub.logic.hub_client" in _imported_modules(cli_file)


def test_all_router_modules_mounted_with_concrete_signatures() -> None:
    router_files = sorted((SRC_ROOT / "api").glob("routes_*.py"))
    assert len(router_files) >= 3

    app = create_app()
    mounted = _iter_mounted_api_routes(app.routes)
    assert len(mounted) >= 20

    mounted_modules = {route.endpoint.__module__ for _, route in mounted}
    for rf in router_files:
        mod_name = f"agy_hub.api.{rf.stem}"
        assert mod_name in mounted_modules, f"Orphan unmounted router module: {mod_name}"

    for full_path, route in mounted:
        sig = inspect.signature(route.endpoint, eval_str=True)
        if "request" in sig.parameters:
            assert sig.parameters["request"].annotation is Request, full_path
        if "response" in sig.parameters:
            assert sig.parameters["response"].annotation is Response, full_path


def _strip_js_comments(source: str) -> str:
    no_block = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    return re.sub(r"//.*", "", no_block)


def test_frontend_pure_ui_isolation() -> None:
    ui_dir = SRC_ROOT / "web" / "ui"
    if not ui_dir.exists():
        # Phase 1: web/ui is built in Phase 2 (Subtask 6).
        return

    js_files = sorted(ui_dir.glob("*.js"))
    assert len(js_files) > 0, "web/ui/ exists but contains no JS modules"
    for js_file in js_files:
        code = _strip_js_comments(js_file.read_text(encoding="utf-8"))
        assert not re.search(r"\bfetch\s*\(", code), f"Pure UI {js_file.name} calls fetch()"
        assert "EventSource" not in code, f"Pure UI {js_file.name} references EventSource"
