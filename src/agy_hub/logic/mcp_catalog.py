"""Read-only 3-source MCP server catalog discovery and secret-safe resolution."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agy_hub.logic.models import (
    HubError,
    McpCatalogItem,
    McpCatalogRef,
    McpCatalogResponse,
    McpCatalogSource,
    McpServerStored,
    McpTransport,
)

# Deterministic precedence for short-name resolution: project_agy > project_mcp > global
SOURCE_PRECEDENCE: tuple[McpCatalogSource, ...] = (
    McpCatalogSource.PROJECT_AGY,
    McpCatalogSource.PROJECT_MCP,
    McpCatalogSource.GLOBAL,
)


@dataclass(frozen=True)
class ResolvedCatalogEntry:
    """Internal catalog entry holding raw env/headers for runtime profile generation only."""

    source: McpCatalogSource
    source_path: str
    server: McpServerStored

    def to_public(self) -> McpCatalogItem:
        pub = self.server.to_public()
        return McpCatalogItem(
            name=pub.name,
            source=self.source,
            source_path=self.source_path,
            transport=pub.transport,
            command=pub.command,
            args=pub.args,
            cwd=pub.cwd,
            url=pub.url,
            enabled=pub.enabled,
            env_keys=pub.env_keys,
            header_keys=pub.header_keys,
        )


@dataclass(frozen=True)
class InternalCatalogResult:
    cwd: str | None
    entries: list[ResolvedCatalogEntry]
    warnings: list[str]

    def to_public(self) -> McpCatalogResponse:
        return McpCatalogResponse(
            cwd=self.cwd,
            items=[entry.to_public() for entry in self.entries],
            warnings=list(self.warnings),
        )


def strip_jsonc_comments(text: str) -> str:
    """Strip // and /* */ comments outside JSON string literals without harming URLs."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue

        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i = min(n, i + 2)
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _walk_up_to_git_root(cwd: Path) -> list[Path]:
    """Return directories from resolved cwd upward up to & including nearest .git root.

    If no .git ancestor exists, returns [resolved_cwd] only (never walks to filesystem root).
    """
    start = cwd.resolve()
    chain: list[Path] = []
    cur = start
    while True:
        chain.append(cur)
        if (cur / ".git").exists():
            return chain
        parent = cur.parent
        if parent == cur:
            return [start]
        cur = parent


def find_project_agy_mcp_configs(cwd: Path) -> list[Path]:
    """Find .agents/mcp_config.json and .agent/mcp_config.json from cwd up to .git root."""
    configs: list[Path] = []
    for directory in _walk_up_to_git_root(cwd):
        for rel in (".agents/mcp_config.json", ".agent/mcp_config.json"):
            candidate = directory / rel
            if candidate.is_file():
                configs.append(candidate)
    return configs


def _extract_server_map(
    raw_obj: Any,
    *,
    allow_flat: bool,
    path: Path,
    warnings: list[str],
) -> dict[str, Any]:
    if not isinstance(raw_obj, dict):
        warnings.append(f"Ignored {path}: expected top-level JSON object")
        return {}
    if "mcpServers" in raw_obj:
        servers = raw_obj["mcpServers"]
        if isinstance(servers, dict):
            return {str(k): v for k, v in servers.items()}
        warnings.append(f"Ignored {path}: 'mcpServers' must be a JSON object")
        return {}
    if allow_flat:
        return {str(k): v for k, v in raw_obj.items() if isinstance(v, dict)}
    return {}


def _normalize_server_entry(
    name: str,
    raw: Any,
    *,
    path: Path,
    warnings: list[str],
) -> McpServerStored | None:
    if not isinstance(raw, dict):
        warnings.append(f"Skipped server '{name}' in {path}: definition must be an object")
        return None

    enabled = not bool(raw.get("disabled", False))
    raw_url = raw.get("url") or raw.get("serverUrl")
    raw_type = str(raw.get("type") or "").strip().lower()

    if raw_url or raw_type == "http":
        url_str = str(raw_url or "").strip()
        if not url_str:
            warnings.append(f"Skipped HTTP server '{name}' in {path}: missing 'url'")
            return None
        raw_headers = raw.get("headers")
        headers = (
            {str(k): str(v) for k, v in raw_headers.items()}
            if isinstance(raw_headers, dict)
            else {}
        )
        return McpServerStored(
            name=name,
            transport=McpTransport.HTTP,
            url=url_str,
            headers=headers,
            enabled=enabled,
        )

    command = str(raw.get("command") or "").strip()
    if not command:
        warnings.append(f"Skipped server '{name}' in {path}: missing 'command' or 'url'")
        return None

    raw_args = raw.get("args")
    args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
    raw_env = raw.get("env")
    env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
    raw_cwd = raw.get("cwd")
    srv_cwd = str(raw_cwd).strip() if isinstance(raw_cwd, str) and raw_cwd.strip() else None

    return McpServerStored(
        name=name,
        transport=McpTransport.STDIO,
        command=command,
        args=args,
        env=env,
        cwd=srv_cwd,
        enabled=enabled,
    )


def _load_mcp_config_file(
    path: Path,
    *,
    source: McpCatalogSource,
    allow_flat: bool,
    allow_jsonc: bool,
    warnings: list[str],
) -> list[ResolvedCatalogEntry]:
    if not path.is_file():
        return []
    try:
        raw_text = path.read_text(encoding="utf-8")
        cleaned = strip_jsonc_comments(raw_text) if allow_jsonc else raw_text
        parsed = json.loads(cleaned)
    except (OSError, json.JSONDecodeError) as exc:
        warnings.append(f"Failed to parse {path}: {exc}")
        return []

    server_map = _extract_server_map(parsed, allow_flat=allow_flat, path=path, warnings=warnings)
    entries: list[ResolvedCatalogEntry] = []
    for name, raw_def in server_map.items():
        clean_name = name.strip()
        if not clean_name:
            continue
        spec = _normalize_server_entry(clean_name, raw_def, path=path, warnings=warnings)
        if spec is not None:
            entries.append(
                ResolvedCatalogEntry(source=source, source_path=str(path), server=spec)
            )
    return entries


def discover_mcp_catalog_internal(
    global_gemini_dir: Path,
    cwd: Path | None = None,
) -> InternalCatalogResult:
    """Discover MCP servers read-only across global, project_agy, and project_mcp."""
    resolved_cwd: Path | None = None
    if cwd is not None:
        resolved_cwd = cwd.expanduser().resolve()
        if not resolved_cwd.is_dir():
            raise HubError(
                "INVALID_CWD",
                f"Project directory does not exist or is not a directory: {cwd}",
                status_code=400,
                details={"cwd": str(cwd)},
            )

    warnings: list[str] = []
    entries: list[ResolvedCatalogEntry] = []
    seen_keys: set[tuple[McpCatalogSource, str]] = set()

    def _add(items: list[ResolvedCatalogEntry]) -> None:
        for item in items:
            key = (item.source, item.server.name)
            if key not in seen_keys:
                seen_keys.add(key)
                entries.append(item)

    if resolved_cwd is not None:
        for agy_cfg in find_project_agy_mcp_configs(resolved_cwd):
            _add(
                _load_mcp_config_file(
                    agy_cfg,
                    source=McpCatalogSource.PROJECT_AGY,
                    allow_flat=False,
                    allow_jsonc=True,
                    warnings=warnings,
                )
            )
        _add(
            _load_mcp_config_file(
                resolved_cwd / ".mcp.json",
                source=McpCatalogSource.PROJECT_MCP,
                allow_flat=True,
                allow_jsonc=True,
                warnings=warnings,
            )
        )

    _add(
        _load_mcp_config_file(
            global_gemini_dir / "config" / "mcp_config.json",
            source=McpCatalogSource.GLOBAL,
            allow_flat=False,
            allow_jsonc=True,
            warnings=warnings,
        )
    )

    return InternalCatalogResult(
        cwd=str(resolved_cwd) if resolved_cwd is not None else None,
        entries=entries,
        warnings=warnings,
    )


def discover_mcp_catalog(
    global_gemini_dir: Path,
    cwd: Path | None = None,
) -> McpCatalogResponse:
    """Public redacted MCP catalog response (secrets NEVER exposed)."""
    return discover_mcp_catalog_internal(global_gemini_dir, cwd).to_public()


def resolve_mcp_server_names(
    names: Sequence[str],
    global_gemini_dir: Path,
    cwd: Path | None,
) -> list[McpCatalogRef]:
    """Resolve short MCP names with precedence project_agy > project_mcp > global."""
    catalog = discover_mcp_catalog_internal(global_gemini_dir, cwd)
    by_name_and_source: dict[tuple[str, McpCatalogSource], ResolvedCatalogEntry] = {
        (entry.server.name, entry.source): entry for entry in catalog.entries
    }

    refs: list[McpCatalogRef] = []
    seen_refs: set[tuple[str, McpCatalogSource]] = set()
    unknown: list[str] = []

    for raw_name in names:
        name = raw_name.strip()
        matched: McpCatalogRef | None = None
        for source in SOURCE_PRECEDENCE:
            if (name, source) in by_name_and_source:
                matched = McpCatalogRef(name=name, source=source)
                break
        if matched is None:
            unknown.append(raw_name)
        else:
            key = (matched.name, matched.source)
            if key not in seen_refs:
                seen_refs.add(key)
                refs.append(matched)

    if unknown:
        available = [
            {"name": e.server.name, "source": e.source.value} for e in catalog.entries
        ]
        avail_str = ", ".join(f"{e.server.name}({e.source.value})" for e in catalog.entries)
        raise HubError(
            "UNKNOWN_MCP_SERVER",
            f"Unknown MCP server name(s): {', '.join(unknown)}. "
            f"Available: {avail_str or 'none'}",
            status_code=400,
            details={"unknown_names": unknown, "available_servers": available},
        )
    return refs


def resolve_catalog_refs_for_profile(
    refs: Sequence[McpCatalogRef],
    global_gemini_dir: Path,
    cwd: Path,
) -> list[McpServerStored]:
    """Resolve persisted catalog refs directly from disk (with live env/headers) or fail-closed."""
    if not refs:
        return []
    catalog = discover_mcp_catalog_internal(global_gemini_dir, cwd)
    lookup = {(entry.server.name, entry.source): entry.server for entry in catalog.entries}

    resolved: list[McpServerStored] = []
    missing: list[dict[str, str]] = []
    for ref in refs:
        spec = lookup.get((ref.name, ref.source))
        if spec is None:
            missing.append({"name": ref.name, "source": ref.source.value})
        else:
            resolved.append(spec)

    if missing:
        missing_desc = ", ".join(f"{m['name']}({m['source']})" for m in missing)
        raise HubError(
            "MCP_CATALOG_MISSING",
            f"Referenced catalog MCP server(s) missing on disk for cwd '{cwd}': {missing_desc}",
            status_code=400,
            details={"missing_refs": missing, "cwd": str(cwd)},
        )
    return resolved


def dedupe_catalog_refs(refs: Sequence[McpCatalogRef]) -> list[McpCatalogRef]:
    """Deduplicate catalog refs by (name, source) while preserving first-seen order."""
    seen: set[tuple[str, str]] = set()
    out: list[McpCatalogRef] = []
    for ref in refs:
        key = (ref.name, ref.source.value)
        if key not in seen:
            seen.add(key)
            out.append(ref)
    return out


def list_workspace_agy_server_names(cwd: Path) -> set[str]:
    """Return server names from .agents/.agent/mcp_config.json (cwd up to .git root)."""
    warnings: list[str] = []
    names: set[str] = set()
    for cfg in find_project_agy_mcp_configs(cwd):
        for entry in _load_mcp_config_file(
            cfg,
            source=McpCatalogSource.PROJECT_AGY,
            allow_flat=False,
            allow_jsonc=True,
            warnings=warnings,
        ):
            names.add(entry.server.name)
    return names
