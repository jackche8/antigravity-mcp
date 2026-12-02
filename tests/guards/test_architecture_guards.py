"""AST structural guards: layer direction, single-source Daemon, route-mount & pure UI."""

from __future__ import annotations

import ast
import inspect
import re
import shutil
import subprocess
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


_JS_REGEX_PRECEDING_PUNCT = frozenset("([,{;:?!=+-*%&|^~<>")
_JS_REGEX_PRECEDING_KEYWORDS = frozenset(
    {
        "return",
        "case",
        "throw",
        "in",
        "of",
        "typeof",
        "void",
        "delete",
        "else",
        "do",
        "yield",
        "await",
        "new",
    }
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ALLOWED_EN_LOCALE_TOGGLE_LINE_RE = re.compile(
    r"""^\s*'rail\.localeToggle'\s*:\s*'中文'\s*,?\s*$"""
)


def _can_start_js_regex(prev_token: str) -> bool:
    if not prev_token:
        return True
    if len(prev_token) == 1 and prev_token in _JS_REGEX_PRECEDING_PUNCT:
        return True
    return prev_token in _JS_REGEX_PRECEDING_KEYWORDS


def _strip_js_comments(source: str) -> str:
    """Strip // and /* */ JS comments while respecting string, template, and regex literals."""
    out: list[str] = []
    n = len(source)
    i = 0
    prev_token = ""
    tpl_brace_stack: list[int] = []

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue

        if ch == "/" and nxt == "*":
            i += 2
            while i < n:
                if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    i += 2
                    break
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            continue

        if ch == "/" and _can_start_js_regex(prev_token):
            out.append(ch)
            i += 1
            in_class = False
            while i < n:
                rc = source[i]
                out.append(rc)
                i += 1
                if rc == "\\" and i < n:
                    out.append(source[i])
                    i += 1
                elif rc == "[":
                    in_class = True
                elif rc == "]":
                    in_class = False
                elif rc == "/" and not in_class or rc == "\n":
                    break
            while i < n and source[i].isalpha():
                out.append(source[i])
                i += 1
            prev_token = "REGEX"
            continue

        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                sc = source[i]
                out.append(sc)
                i += 1
                if sc == "\\" and i < n:
                    out.append(source[i])
                    i += 1
                elif sc == quote:
                    break
            prev_token = "STR"
            continue

        if ch == "`" or (ch == "}" and tpl_brace_stack and tpl_brace_stack[-1] == 0):
            if ch == "}":
                tpl_brace_stack.pop()
            out.append(ch)
            i += 1
            while i < n:
                tc = source[i]
                if tc == "\\" and i + 1 < n:
                    out.append(tc)
                    out.append(source[i + 1])
                    i += 2
                elif tc == "`":
                    out.append(tc)
                    i += 1
                    prev_token = "STR"
                    break
                elif tc == "$" and i + 1 < n and source[i + 1] == "{":
                    out.append("${")
                    i += 2
                    tpl_brace_stack.append(0)
                    prev_token = "{"
                    break
                else:
                    out.append(tc)
                    i += 1
            continue

        if tpl_brace_stack:
            if ch == "{":
                tpl_brace_stack[-1] += 1
            elif ch == "}":
                tpl_brace_stack[-1] -= 1

        if ch.isalpha() or ch in ("_", "$"):
            start = i
            while i < n and (source[i].isalnum() or source[i] in ("_", "$")):
                i += 1
            word = source[start:i]
            out.append(word)
            prev_token = word
            continue

        if ch.isdigit():
            start = i
            while i < n and (source[i].isalnum() or source[i] in (".", "_")):
                i += 1
            out.append(source[start:i])
            prev_token = "NUM"
            continue

        out.append(ch)
        if not ch.isspace():
            prev_token = ch
        i += 1

    return "".join(out)


def _strip_html_comments(source: str) -> str:
    return re.sub(
        r"<!--.*?-->",
        lambda m: "\n" * m.group(0).count("\n"),
        source,
        flags=re.DOTALL,
    )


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


def test_frontend_i18n_catalog_symmetry_and_coverage() -> None:
    """Verify EN/ZH i18n runtime contract, catalog symmetry, and zero stray CJK in web code."""
    web_dir = SRC_ROOT / "web"
    ui_dir = web_dir / "ui"
    biz_dir = web_dir / "biz"
    index_html = web_dir / "index.html"
    i18n_entry = ui_dir / "i18n.js"

    # Non-vacuous file discovery guards
    ui_files = sorted(ui_dir.glob("*.js"))
    biz_files = sorted(biz_dir.glob("*.js"))
    assert len(ui_files) >= 15, f"Expected >=15 web/ui/*.js files, got {len(ui_files)}"
    assert len(biz_files) >= 5, f"Expected >=5 web/biz/*.js files, got {len(biz_files)}"
    assert index_html.is_file(), f"Missing {index_html}"
    assert i18n_entry.is_file(), f"Missing {i18n_entry}"

    # Part A: Node ESM runtime & catalog parity check
    node_bin = shutil.which("node")
    assert node_bin is not None, "node executable is required on PATH for i18n guard verification"

    node_script = r"""
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';

const mod = await import(pathToFileURL(process.argv[1]).href);
const { DEFAULT_LOCALE, SUPPORTED_LOCALES, I18N_DICTIONARIES, normalizeLocale, t } = mod;

assert.equal(DEFAULT_LOCALE, 'en', 'DEFAULT_LOCALE must be en');
assert.deepEqual([...SUPPORTED_LOCALES], ['en', 'zh'], 'SUPPORTED_LOCALES must be [en, zh]');

// normalizeLocale contract
for (const zhRaw of ['zh', 'zh-CN', 'zh-Hans', ' ZH-cn ']) {
  assert.equal(normalizeLocale(zhRaw), 'zh', `Expected zh for ${JSON.stringify(zhRaw)}`);
}
for (const enRaw of ['en', 'en-US', '', null, undefined, 'xx-corrupt', 123]) {
  assert.equal(normalizeLocale(enRaw), 'en', `Expected en fallback for ${JSON.stringify(enRaw)}`);
}

// Strict EN/ZH key symmetry, non-empty values, placeholder parity, and CJK guard on EN
const enDict = I18N_DICTIONARIES.en;
const zhDict = I18N_DICTIONARIES.zh;
assert.ok(enDict && zhDict, 'I18N_DICTIONARIES must expose en and zh');

const enKeys = Object.keys(enDict);
const zhKeys = Object.keys(zhDict);
assert.ok(enKeys.length > 100, `Expected >100 i18n keys, got ${enKeys.length}`);

const enKeySet = new Set(enKeys);
const zhKeySet = new Set(zhKeys);
const missingInZh = enKeys.filter((k) => !zhKeySet.has(k));
const extraInZh = zhKeys.filter((k) => !enKeySet.has(k));
assert.deepEqual(
  { missingInZh, extraInZh },
  { missingInZh: [], extraInZh: [] },
  `EN/ZH key mismatch: missing=${JSON.stringify(missingInZh)} extra=${JSON.stringify(extraInZh)}`,
);

const placeholderRe = /\{(\w+)\}/g;
const cjkRe = /[\u4e00-\u9fff]/;
const extractVars = (str) =>
  Array.from(new Set(Array.from(str.matchAll(placeholderRe), (m) => m[1]))).sort();

assert.equal(enDict['rail.localeToggle'], '中文', 'EN rail.localeToggle must be 中文');

for (const key of enKeys) {
  const enVal = enDict[key];
  const zhVal = zhDict[key];
  assert.equal(typeof enVal, 'string', `en[${key}] must be string`);
  assert.equal(typeof zhVal, 'string', `zh[${key}] must be string`);
  assert.ok(enVal.trim().length > 0, `en[${key}] must be non-empty`);
  assert.ok(zhVal.trim().length > 0, `zh[${key}] must be non-empty`);
  assert.deepEqual(
    extractVars(enVal),
    extractVars(zhVal),
    `Placeholder mismatch for "${key}": en=${JSON.stringify(enVal)} zh=${JSON.stringify(zhVal)}`,
  );
  if (key !== 'rail.localeToggle') {
    assert.ok(!cjkRe.test(enVal), `Unexpected CJK in en[${key}]: ${JSON.stringify(enVal)}`);
  }
}

// t() interpolation & missing-key contract
assert.equal(t('common.minutesAgo', { count: 0 }, 'en'), '0m ago', 'count=0 must render "0"');
assert.equal(t('common.minutesAgo', { count: 0 }, 'zh'), '0 分钟前', 'zh count=0 must render "0"');
assert.equal(
  t('origin.title', { label: '$&$$1' }, 'en'),
  'Origin: $&$$1',
  't() must preserve $& and $$ verbatim in substituted values',
);
assert.equal(
  t('__missing_key__', {}, 'en'),
  '__missing_key__',
  'Missing key must return key itself loudly',
);
assert.equal(
  t('__missing_key__', {}, 'zh'),
  '__missing_key__',
  'Missing key in zh must return key itself loudly',
);
assert.equal(t('common.retry', {}, 'xx-corrupt'), 'Retry', 'Corrupt locale must fall back to en');
"""

    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", node_script, str(i18n_entry)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Node i18n catalog verification failed (rc={proc.returncode}):\n"
        f"{proc.stdout}\n{proc.stderr}"
    )

    # Part B: Quote-aware zero-stray-CJK source scan across index.html, web/biz/*.js, web/ui/*.js
    stray_hits: list[str] = []

    html_code = _strip_html_comments(index_html.read_text(encoding="utf-8"))
    for lineno, line in enumerate(html_code.splitlines(), start=1):
        if _CJK_RE.search(line):
            stray_hits.append(f"index.html:{lineno}: {line.strip()}")

    for js_file in [*biz_files, *ui_files]:
        if js_file.name == "i18n_zh.js":
            continue
        code = _strip_js_comments(js_file.read_text(encoding="utf-8"))
        rel = js_file.relative_to(web_dir)
        allowed_toggle_hits = 0
        for lineno, line in enumerate(code.splitlines(), start=1):
            if not _CJK_RE.search(line):
                continue
            if js_file.name == "i18n_en.js" and _ALLOWED_EN_LOCALE_TOGGLE_LINE_RE.match(line):
                allowed_toggle_hits += 1
                if allowed_toggle_hits == 1:
                    continue
            stray_hits.append(f"{rel}:{lineno}: {line.strip()}")
        if js_file.name == "i18n_en.js":
            assert allowed_toggle_hits == 1, (
                f"Expected exactly 1 'rail.localeToggle': '中文' line in i18n_en.js, "
                f"found {allowed_toggle_hits}"
            )

    assert not stray_hits, "Found unlocalized CJK strings in web source:\n" + "\n".join(stray_hits)
