"""AST structural guards: layer direction, single-source Daemon, route-mount & pure UI."""

from __future__ import annotations

import ast
import inspect
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from fastapi import Request, Response, UploadFile
from fastapi.routing import APIRoute

from agy_hub.api.app import create_app
from agy_hub.config import HubConfig
from agy_hub.logic.mcp_ops import MCP_TOOL_NAMES
from agy_hub.mcp_bridge.server import build_mcp_server

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "agy_hub"
SDK_ROOT = REPO_ROOT / "libs" / "agy_sdk" / "src" / "agy_sdk"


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
            and node.attr in ("environ", "getenv", "environb")
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
        ):
            return True
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in ("environ", "getenv", "environb"):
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
    assert len(logic_files) >= 10
    assert len(biz_files) >= 5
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

    # 3. Single-source Daemon rule: mcp_bridge & cli NEVER access sqlite3, agy_sdk, ACP, or
    #    ProfileStore directly; both MUST go through shared HubClient!
    bypass_forbidden = (
        "sqlite3",
        "agy_sdk",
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


def test_agy_sdk_zero_external_deps() -> None:
    """libs/agy_sdk MUST stay 100% pure Python stdlib with zero os.environ reads."""
    sdk_files = sorted(SDK_ROOT.glob("*.py"))
    assert len(sdk_files) >= 10, f"Expected >=10 SDK modules under {SDK_ROOT}, got {len(sdk_files)}"

    allowed_top_level = sys.stdlib_module_names | {"agy_sdk", "__future__"}
    for py_file in sdk_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in allowed_top_level, (
                        f"SDK {py_file.name}:{node.lineno} imports non-stdlib module '{alias.name}'"
                    )
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".")[0]
                assert top in allowed_top_level, (
                    f"SDK {py_file.name}:{node.lineno} imports non-stdlib module '{node.module}'"
                )
        assert not _uses_os_environ(py_file), (
            f"SDK {py_file.name} reads os.environ/getenv; accept explicit paths instead"
        )


def test_no_duplicate_sdk_modules_in_hub() -> None:
    """Single-source rule: the 5 migrated SDK modules must NEVER be recreated in agy_hub/logic."""
    deleted_duplicates = (
        "acp_client.py",
        "profile_store.py",
        "mcp_catalog.py",
        "catalog.py",
        "runtime.py",
    )
    for filename in deleted_duplicates:
        dup_path = SRC_ROOT / "logic" / filename
        assert not dup_path.exists(), (
            f"Duplicate SDK module recreated in agy_hub/logic: {dup_path}; import from agy_sdk"
        )


def test_all_router_modules_mounted_with_concrete_signatures(tmp_path: Path) -> None:
    router_files = sorted((SRC_ROOT / "api").glob("routes_*.py"))
    assert len(router_files) >= 7

    gemini = tmp_path / "gemini"
    gemini.mkdir()
    app = create_app(HubConfig(data_dir=tmp_path / "data", global_gemini_dir=gemini))
    mounted = _iter_mounted_api_routes(app.routes)
    assert len(mounted) >= 49
    mounted_paths = {full_path for full_path, _ in mounted}
    assert {
        "/api/help",
        "/help",
        "/api/agents/{agent_id}/compact",
        "/api/agents/{agent_id}/mcps",
        "/api/agents/{agent_id}/mcps/start",
        "/api/agents/{agent_id}/mcps/stop",
        "/api/agents/{agent_id}/mcps/reconnect",
        "/api/mcps/runtime",
        "/api/mcps/reconnect",
        "/api/runtime",
        "/api/runtime/update",
        "/api/runtime/processes/recycle",
        "/api/runtime/processes/interrupt-resume",
    } <= mounted_paths, (
        f"Missing required /help, /compact, /mcps, or /api/runtime* routes; "
        f"mounted={sorted(mounted_paths)}"
    )

    mounted_modules = {route.endpoint.__module__ for _, route in mounted}
    for rf in router_files:
        mod_name = f"agy_hub.api.{rf.stem}"
        assert mod_name in mounted_modules, f"Orphan unmounted router module: {mod_name}"

    upload_routes_checked = 0
    for full_path, route in mounted:
        sig = inspect.signature(route.endpoint, eval_str=True)
        if "request" in sig.parameters:
            assert sig.parameters["request"].annotation is Request, full_path
        if "response" in sig.parameters:
            assert sig.parameters["response"].annotation is Response, full_path
        if "file" in sig.parameters:
            assert sig.parameters["file"].annotation is UploadFile, full_path
            upload_routes_checked += 1
    assert upload_routes_checked >= 1


async def test_mcp_bridge_exposes_exact_four_domain_op_tools() -> None:
    """Single-source OP contract: agy-mcp exposes ONLY agent/session/mcp/hub with zero legacy."""
    server = build_mcp_server("http://127.0.0.1:4319")
    tools = await server.list_tools()
    exposed_names = {t.name for t in tools}
    assert exposed_names == set(MCP_TOOL_NAMES) == {"agent", "session", "mcp", "hub"}, (
        f"Expected exact 4 domain OP tools, got: {sorted(exposed_names)}"
    )

    legacy_18 = {
        "help",
        "mcp_list_available",
        "preset_list",
        "preset_create",
        "agent_create",
        "agent_list",
        "agent_update",
        "agent_send",
        "agent_get_messages",
        "agent_cancel",
        "agent_close",
        "agent_reopen",
        "agent_delete",
        "usage_get",
        "models_list",
        "agent_session_list",
        "agent_session_create",
        "agent_session_switch",
    }
    assert exposed_names.isdisjoint(legacy_18)

    # AST check: no legacy 18 flat tool handlers remain in server.py, and mcp_ops.py stays SDK-free
    server_tree = ast.parse((SRC_ROOT / "mcp_bridge" / "server.py").read_text(encoding="utf-8"))
    defined_funcs = {
        node.name
        for node in ast.walk(server_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    leftovers = defined_funcs & legacy_18
    assert not leftovers, f"Legacy flat MCP tool handlers still in server.py: {sorted(leftovers)}"

    ops_imports = _imported_modules(SRC_ROOT / "logic" / "mcp_ops.py")
    assert not _matches_forbidden(ops_imports, ("agy_sdk",))


def _strip_js_comments(source: str) -> str:
    no_block = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    return re.sub(r"//.*", "", no_block)


def test_frontend_pure_ui_isolation() -> None:
    ui_dir = SRC_ROOT / "web" / "ui"
    assert ui_dir.is_dir(), "web/ui/ directory must exist"

    js_files = sorted(ui_dir.glob("*.js"))
    assert len(js_files) >= 12, (
        f"Expected >=12 pure UI JS modules under {ui_dir}, got {len(js_files)}"
    )
    names = {f.name for f in js_files}
    assert {"composer_popovers.js", "stream_renderer.js", "drawer_mcps.js"} <= names, (
        f"Missing required pure UI modules; got {sorted(names)}"
    )
    for js_file in js_files:
        code = _strip_js_comments(js_file.read_text(encoding="utf-8"))
        assert not re.search(r"\bfetch\s*\(", code), f"Pure UI {js_file.name} calls fetch()"
        assert "EventSource" not in code, f"Pure UI {js_file.name} references EventSource"
        assert "localStorage" not in code, f"Pure UI {js_file.name} accesses localStorage"
        assert not re.search(r"""['"]\.\./biz/""", code), (
            f"Pure UI {js_file.name} imports from ../biz/"
        )
