"""Read-only 5-file MCP server catalog discovery, anti-recursion guard, and JSON normalization."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agy_sdk.errors import AgyValidationError
from agy_sdk.types import (
    McpCatalogEntry,
    McpCatalogRef,
    McpCatalogResult,
    McpCatalogSource,
    McpServerConfig,
    McpTransport,
)

# Deterministic precedence for short-name resolution: project_agy > project_mcp > global
SOURCE_PRECEDENCE: tuple[McpCatalogSource, ...] = (
    McpCatalogSource.PROJECT_AGY,
    McpCatalogSource.PROJECT_MCP,
    McpCatalogSource.GLOBAL,
)

_SELF_HUB_NAMES: frozenset[str] = frozenset(
    {"agy-hub", "agy-mcp", "antigravity-agent-hub"}
)
_SELF_HUB_DIRECT_TOKENS: frozenset[str] = frozenset({"agy-mcp", "agy_hub.mcp_bridge"})
_HTTP_TYPE_ALIASES: frozenset[str] = frozenset({"http", "streamable-http", "sse"})


def _normalize_hub_name(name: str) -> str:
    return re.sub(r"[\s_]+", "-", name.strip().lower())


def _token_basename_lower(token: str) -> str:
    posix = token.strip().replace("\\", "/").lower()
    return posix.rsplit("/", 1)[-1]


def is_self_hub_mcp_server(
    name: str,
    command: str | None = None,
    args: Sequence[str] = (),
) -> bool:
    """Detect self-referencing agy-hub / agy-mcp servers to prevent recursive subagent spawning."""
    if _normalize_hub_name(name) in _SELF_HUB_NAMES:
        return True

    tokens: list[str] = []
    if command and command.strip():
        tokens.append(command.strip())
    for arg in args:
        if isinstance(arg, str) and arg.strip():
            tokens.append(arg.strip())

    for tok in tokens:
        posix_lower = tok.replace("\\", "/").lower()
        base = posix_lower.rsplit("/", 1)[-1]
        if base in _SELF_HUB_DIRECT_TOKENS or "agy_hub/mcp_bridge" in posix_lower:
            return True

    for i, tok_i in enumerate(tokens):
        base_i = _token_basename_lower(tok_i)
        low_i = tok_i.lower()
        if base_i == "agy-agent" or low_i == "agy_hub.cli":
            for tok_j in tokens[i + 1 :]:
                if tok_j.lower() == "mcp":
                    return True
    return False


def assert_no_self_hub_mcp_servers(servers: Sequence[McpServerConfig]) -> None:
    """Fail closed with RECURSIVE_MCP_FORBIDDEN if any server references agy-hub / agy-mcp."""
    for srv in servers:
        if is_self_hub_mcp_server(srv.name, srv.command, srv.args):
            raise AgyValidationError(
                "RECURSIVE_MCP_FORBIDDEN",
                f"Mounting self-referencing MCP server '{srv.name}' is forbidden to prevent "
                "recursive subagent spawning.",
                details={"server_name": srv.name},
            )


@dataclass(frozen=True)
class InternalCatalogEntry:
    """Internal catalog entry holding raw env/headers for runtime profile generation only."""

    source: McpCatalogSource
    source_path: str
    server: McpServerConfig

    @property
    def blocked_reason(self) -> str | None:
        if is_self_hub_mcp_server(self.server.name, self.server.command, self.server.args):
            return "RECURSIVE_MCP_FORBIDDEN"
        return None

    def to_public(self) -> McpCatalogEntry:
        return McpCatalogEntry(
            name=self.server.name,
            source=self.source,
            source_path=self.source_path,
            transport=self.server.transport,
            command=self.server.command,
            args=self.server.args,
            cwd=self.server.cwd,
            url=self.server.url,
            enabled=self.server.enabled,
            env_keys=self.server.env_keys,
            header_keys=self.server.header_keys,
            blocked_reason=self.blocked_reason,
        )


@dataclass(frozen=True)
class InternalCatalogResult:
    cwd: str | None
    entries: tuple[InternalCatalogEntry, ...]
    warnings: tuple[str, ...]

    def to_public(self) -> McpCatalogResult:
        return McpCatalogResult(
            cwd=self.cwd,
            items=tuple(entry.to_public() for entry in self.entries),
            warnings=self.warnings,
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


def find_project_gemini_settings(cwd: Path) -> list[Path]:
    """Find .gemini/settings.json from cwd up to .git root (kept separate from CASE D files)."""
    configs: list[Path] = []
    for directory in _walk_up_to_git_root(cwd):
        candidate = directory / ".gemini" / "settings.json"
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
) -> McpServerConfig | None:
    if not isinstance(raw, dict):
        warnings.append(f"Skipped server '{name}' in {path}: definition must be an object")
        return None

    enabled = not bool(raw.get("disabled", False))
    raw_url = raw.get("url") or raw.get("serverUrl")
    raw_type = str(raw.get("type") or "").strip().lower()

    if raw_url or raw_type in _HTTP_TYPE_ALIASES:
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
        return McpServerConfig(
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
    args = tuple(str(a) for a in raw_args) if isinstance(raw_args, list) else ()
    raw_env = raw.get("env")
    env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
    raw_cwd = raw.get("cwd")
    srv_cwd = str(raw_cwd).strip() if isinstance(raw_cwd, str) and raw_cwd.strip() else None

    return McpServerConfig(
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
) -> list[InternalCatalogEntry]:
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
    entries: list[InternalCatalogEntry] = []
    for name, raw_def in server_map.items():
        clean_name = name.strip()
        if not clean_name:
            continue
        spec = _normalize_server_entry(clean_name, raw_def, path=path, warnings=warnings)
        if spec is not None:
            entries.append(
                InternalCatalogEntry(source=source, source_path=str(path), server=spec)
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
            raise AgyValidationError(
                "INVALID_CWD",
                f"Project directory does not exist or is not a directory: {cwd}",
                details={"cwd": str(cwd)},
            )

    warnings: list[str] = []
    entries: list[InternalCatalogEntry] = []
    seen_keys: set[tuple[McpCatalogSource, str]] = set()

    def _add(items: list[InternalCatalogEntry]) -> None:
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
        for gem_cfg in find_project_gemini_settings(resolved_cwd):
            _add(
                _load_mcp_config_file(
                    gem_cfg,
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
    _add(
        _load_mcp_config_file(
            global_gemini_dir / "settings.json",
            source=McpCatalogSource.GLOBAL,
            allow_flat=False,
            allow_jsonc=True,
            warnings=warnings,
        )
    )

    return InternalCatalogResult(
        cwd=str(resolved_cwd) if resolved_cwd is not None else None,
        entries=tuple(entries),
        warnings=tuple(warnings),
    )


def discover_mcp_catalog(
    global_gemini_dir: Path,
    cwd: Path | None = None,
) -> McpCatalogResult:
    """Public redacted MCP catalog response (secrets NEVER exposed)."""
    return discover_mcp_catalog_internal(global_gemini_dir, cwd).to_public()


def resolve_mcp_server_names(
    names: Sequence[str],
    global_gemini_dir: Path,
    cwd: Path | None,
) -> list[McpCatalogRef]:
    """Resolve short MCP names with precedence project_agy > project_mcp > global."""
    catalog = discover_mcp_catalog_internal(global_gemini_dir, cwd)
    by_name_and_source: dict[tuple[str, McpCatalogSource], InternalCatalogEntry] = {
        (entry.server.name, entry.source): entry for entry in catalog.entries
    }

    refs: list[McpCatalogRef] = []
    seen_refs: set[tuple[str, McpCatalogSource]] = set()
    unknown: list[str] = []

    for raw_name in names:
        name = raw_name.strip()
        if is_self_hub_mcp_server(name):
            raise AgyValidationError(
                "RECURSIVE_MCP_FORBIDDEN",
                f"Mounting self-referencing MCP server '{name}' is forbidden to prevent "
                "recursive subagent spawning.",
                details={"server_name": name},
            )
        matched_entry: InternalCatalogEntry | None = None
        for source in SOURCE_PRECEDENCE:
            candidate = by_name_and_source.get((name, source))
            if candidate is not None:
                matched_entry = candidate
                break
        if matched_entry is None:
            unknown.append(raw_name)
        else:
            if matched_entry.blocked_reason is not None:
                raise AgyValidationError(
                    "RECURSIVE_MCP_FORBIDDEN",
                    f"Mounting self-referencing MCP server '{matched_entry.server.name}' is "
                    "forbidden to prevent recursive subagent spawning.",
                    details={
                        "server_name": matched_entry.server.name,
                        "source": matched_entry.source.value,
                    },
                )
            matched = McpCatalogRef(name=name, source=matched_entry.source)
            key = (matched.name, matched.source)
            if key not in seen_refs:
                seen_refs.add(key)
                refs.append(matched)

    if unknown:
        available = [
            {"name": e.server.name, "source": e.source.value}
            for e in catalog.entries
            if e.blocked_reason is None
        ]
        avail_str = ", ".join(
            f"{e.server.name}({e.source.value})"
            for e in catalog.entries
            if e.blocked_reason is None
        )
        raise AgyValidationError(
            "UNKNOWN_MCP_SERVER",
            f"Unknown MCP server name(s): {', '.join(unknown)}. "
            f"Available: {avail_str or 'none'}",
            details={"unknown_names": unknown, "available_servers": available},
        )
    return refs


@dataclass(frozen=True)
class ResolvedMcpMount:
    """Single resolved MCP mount entry across custom / catalog / inherited layers."""

    name: str
    source_kind: str
    catalog_source: McpCatalogSource | None
    source_path: str | None
    server: McpServerConfig | None
    enabled: bool
    blocked_reason: str | None = None
    missing_reason: str | None = None


@dataclass(frozen=True)
class ResolvedMcpPlan:
    """Single-source 3-layer MCP resolution plan shared by ProfileStore and McpService."""

    mounts: tuple[ResolvedMcpMount, ...]
    effective_servers: dict[str, McpServerConfig]
    explicitly_disabled_names: frozenset[str]
    warnings: tuple[str, ...] = ()


def resolve_catalog_refs_for_profile(
    refs: Sequence[McpCatalogRef],
    global_gemini_dir: Path,
    cwd: Path,
) -> list[McpServerConfig]:
    """Resolve persisted enabled catalog refs from disk (with live env/headers) or fail-closed.

    Disabled catalog refs (`enabled=False`) still undergo anti-recursion validation by name
    (and disk entry if present) while remaining exempt from `MCP_CATALOG_MISSING`.
    """
    if not refs:
        return []
    for ref in refs:
        if is_self_hub_mcp_server(ref.name):
            raise AgyValidationError(
                "RECURSIVE_MCP_FORBIDDEN",
                f"Mounting self-referencing MCP server '{ref.name}' is forbidden to prevent "
                "recursive subagent spawning.",
                details={"server_name": ref.name, "source": ref.source.value},
            )
    catalog = discover_mcp_catalog_internal(global_gemini_dir, cwd)
    lookup = {(entry.server.name, entry.source): entry for entry in catalog.entries}

    resolved: list[McpServerConfig] = []
    missing: list[dict[str, str]] = []
    for ref in refs:
        entry = lookup.get((ref.name, ref.source))
        if entry is not None and entry.blocked_reason is not None:
            raise AgyValidationError(
                "RECURSIVE_MCP_FORBIDDEN",
                f"Mounting self-referencing MCP server '{entry.server.name}' is forbidden to "
                "prevent recursive subagent spawning.",
                details={"server_name": entry.server.name, "source": entry.source.value},
            )
        if not ref.enabled:
            continue
        if entry is None:
            missing.append({"name": ref.name, "source": ref.source.value})
        else:
            resolved.append(entry.server)

    if missing:
        missing_desc = ", ".join(f"{m['name']}({m['source']})" for m in missing)
        raise AgyValidationError(
            "MCP_CATALOG_MISSING",
            f"Referenced catalog MCP server(s) missing on disk for cwd '{cwd}': {missing_desc}",
            details={"missing_refs": missing, "cwd": str(cwd)},
        )
    assert_no_self_hub_mcp_servers(resolved)
    return resolved


def resolve_agent_mcp_mounts(
    global_gemini_dir: Path,
    cwd: Path,
    *,
    inherit_mcp: bool,
    catalog_refs: Sequence[McpCatalogRef],
    mcp_servers: Sequence[McpServerConfig],
    disabled_inherited_mcps: Sequence[str] = (),
    strict: bool = True,
) -> ResolvedMcpPlan:
    """Resolve an Agent's 3-layer MCP mounts (`custom > catalog > inherited`) from one source.

    Precedence & override rules:
    - `disabled_inherited_mcps` filters ONLY the `inherited` layer; higher-precedence enabled
      `catalog` or `custom` mounts of the same name remain enabled.
    - Higher-precedence disabled mounts (`custom(enabled=False)` or `catalog(enabled=False)`)
      explicitly shadow and remove lower-precedence mounts of the same name.
    - Disabled `catalog_refs` (`enabled=False`) are exempt from `MCP_CATALOG_MISSING`, while
      anti-recursion checks remain enforced across all refs and servers.
    - Same-name multi-source `catalog_refs` converge deterministically by `SOURCE_PRECEDENCE`.
    - `strict=False` degrades missing `cwd` / missing disk refs into mount metadata instead of
      raising, supporting read-only runtime views.
    """
    disabled_inherited_set = {
        raw.strip() for raw in disabled_inherited_mcps if raw and raw.strip()
    }
    resolved_cwd = cwd.expanduser().resolve()
    cwd_valid = resolved_cwd.is_dir()
    warnings: list[str] = []
    if not cwd_valid:
        if strict:
            raise AgyValidationError(
                "INVALID_CWD",
                f"Agent cwd does not exist or is not a directory: {cwd}",
                details={"cwd": str(cwd)},
            )
        warnings.append(f"Agent cwd does not exist or is not a directory: {cwd}")

    # Anti-recursion pre-check BEFORE disk catalog reads when strict.
    if strict:
        for ref in catalog_refs:
            if is_self_hub_mcp_server(ref.name):
                raise AgyValidationError(
                    "RECURSIVE_MCP_FORBIDDEN",
                    f"Mounting self-referencing MCP server '{ref.name}' is forbidden to prevent "
                    "recursive subagent spawning.",
                    details={"server_name": ref.name, "source": ref.source.value},
                )
        assert_no_self_hub_mcp_servers(mcp_servers)

    discovered: InternalCatalogResult | None = None
    catalog_lookup: dict[tuple[str, McpCatalogSource], InternalCatalogEntry] = {}
    if inherit_mcp or catalog_refs:
        discovered = discover_mcp_catalog_internal(
            global_gemini_dir, resolved_cwd if cwd_valid else None
        )
        warnings.extend(discovered.warnings)
        catalog_lookup = {
            (entry.server.name, entry.source): entry for entry in discovered.entries
        }

    # Layer 1 (lowest): inherited (GLOBAL then PROJECT_AGY when inherit_mcp=True).
    inherited_mounts: dict[str, ResolvedMcpMount] = {}
    if inherit_mcp and discovered is not None:
        for src in (McpCatalogSource.GLOBAL, McpCatalogSource.PROJECT_AGY):
            for entry in discovered.entries:
                if entry.source != src or not entry.server.enabled:
                    continue
                srv_name = entry.server.name
                if entry.blocked_reason is not None:
                    inherited_mounts[srv_name] = ResolvedMcpMount(
                        name=srv_name,
                        source_kind="inherited",
                        catalog_source=entry.source,
                        source_path=entry.source_path,
                        server=entry.server,
                        enabled=False,
                        blocked_reason=entry.blocked_reason,
                    )
                else:
                    inherited_mounts[srv_name] = ResolvedMcpMount(
                        name=srv_name,
                        source_kind="inherited",
                        catalog_source=entry.source,
                        source_path=entry.source_path,
                        server=entry.server,
                        enabled=srv_name not in disabled_inherited_set,
                    )

    # Layer 2 (middle): catalog_refs (deterministic convergence by SOURCE_PRECEDENCE).
    missing_refs: list[dict[str, str]] = []
    for ref in catalog_refs:
        found_entry = catalog_lookup.get((ref.name, ref.source))
        if strict and found_entry is not None and found_entry.blocked_reason is not None:
            raise AgyValidationError(
                "RECURSIVE_MCP_FORBIDDEN",
                f"Mounting self-referencing MCP server '{found_entry.server.name}' is forbidden to "
                "prevent recursive subagent spawning.",
                details={
                    "server_name": found_entry.server.name,
                    "source": found_entry.source.value,
                },
            )
        if strict and ref.enabled and found_entry is None:
            missing_refs.append({"name": ref.name, "source": ref.source.value})

    if missing_refs:
        missing_desc = ", ".join(f"{m['name']}({m['source']})" for m in missing_refs)
        raise AgyValidationError(
            "MCP_CATALOG_MISSING",
            f"Referenced catalog MCP server(s) missing on disk for cwd '{cwd}': {missing_desc}",
            details={"missing_refs": missing_refs, "cwd": str(cwd)},
        )

    source_rank = {src: idx for idx, src in enumerate(SOURCE_PRECEDENCE)}
    winning_refs: dict[str, McpCatalogRef] = {}
    for ref in catalog_refs:
        prev = winning_refs.get(ref.name)
        if prev is None or source_rank[ref.source] < source_rank[prev.source]:
            winning_refs[ref.name] = ref

    catalog_mounts: dict[str, ResolvedMcpMount] = {}
    for ref_name, ref in winning_refs.items():
        ref_entry = catalog_lookup.get((ref.name, ref.source))
        blocked = (
            "RECURSIVE_MCP_FORBIDDEN"
            if is_self_hub_mcp_server(ref.name)
            else (ref_entry.blocked_reason if ref_entry is not None else None)
        )
        missing_reason = (
            f"Referenced catalog MCP server '{ref.name}' ({ref.source.value}) is missing "
            f"on disk for cwd '{cwd}'."
            if ref_entry is None
            else None
        )
        catalog_mounts[ref_name] = ResolvedMcpMount(
            name=ref_name,
            source_kind="catalog",
            catalog_source=ref.source,
            source_path=ref_entry.source_path if ref_entry is not None else None,
            server=ref_entry.server if ref_entry is not None else None,
            enabled=ref.enabled and blocked is None,
            blocked_reason=blocked,
            missing_reason=missing_reason,
        )

    # Layer 3 (highest): custom mcp_servers.
    custom_mounts: dict[str, ResolvedMcpMount] = {}
    for srv in mcp_servers:
        blocked = (
            "RECURSIVE_MCP_FORBIDDEN"
            if is_self_hub_mcp_server(srv.name, srv.command, srv.args)
            else None
        )
        custom_mounts[srv.name] = ResolvedMcpMount(
            name=srv.name,
            source_kind="custom",
            catalog_source=None,
            source_path=None,
            server=srv,
            enabled=srv.enabled and blocked is None,
            blocked_reason=blocked,
        )

    # Merge layers ascending: inherited < catalog < custom.
    merged: dict[str, ResolvedMcpMount] = {}
    for layer_map in (inherited_mounts, catalog_mounts, custom_mounts):
        for mount_name, mount in layer_map.items():
            merged[mount_name] = mount

    effective_servers: dict[str, McpServerConfig] = {}
    explicitly_disabled: set[str] = set()
    for mount_name, mount in merged.items():
        if mount.enabled and mount.server is not None and mount.blocked_reason is None:
            effective_servers[mount_name] = mount.server
        elif not mount.enabled and mount.blocked_reason is None:
            explicitly_disabled.add(mount_name)

    return ResolvedMcpPlan(
        mounts=tuple(merged.values()),
        effective_servers=effective_servers,
        explicitly_disabled_names=frozenset(explicitly_disabled),
        warnings=tuple(warnings),
    )


def _normalize_input_entry(name: str, raw: Any) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise AgyValidationError(
            "INVALID_MCP_CONFIG",
            "MCP server name must not be empty.",
        )
    if not isinstance(raw, dict):
        raise AgyValidationError(
            "INVALID_MCP_CONFIG",
            f"MCP server '{clean_name}' definition must be a JSON object.",
            details={"server_name": clean_name},
        )

    if "enabled" in raw and raw["enabled"] is not None:
        enabled = bool(raw["enabled"])
    elif "disabled" in raw:
        enabled = not bool(raw["disabled"])
    else:
        enabled = True

    raw_url = raw.get("url") if raw.get("url") is not None else raw.get("serverUrl")
    raw_transport = str(raw.get("transport") or "").strip().lower()
    raw_type = str(raw.get("type") or "").strip().lower()

    if raw_transport and raw_transport not in {"stdio", "http"}:
        raise AgyValidationError(
            "INVALID_MCP_CONFIG",
            f"MCP server '{clean_name}' has unsupported transport '{raw_transport}'.",
            details={"server_name": clean_name, "transport": raw_transport},
        )

    is_http = (
        raw_transport == "http"
        or raw_type in _HTTP_TYPE_ALIASES
        or (not raw_transport and raw_url is not None and str(raw_url).strip() != "")
    )
    if is_http:
        url = str(raw_url or "").strip()
        if not url or not (url.startswith("http://") or url.startswith("https://")):
            raise AgyValidationError(
                "INVALID_MCP_CONFIG",
                f"HTTP MCP server '{clean_name}' requires a valid http:// or https:// 'url'.",
                details={"server_name": clean_name},
            )
        out: dict[str, Any] = {
            "name": clean_name,
            "transport": "http",
            "url": url,
            "enabled": enabled,
        }
        if "headers" in raw and raw["headers"] is not None:
            raw_headers = raw["headers"]
            if not isinstance(raw_headers, dict):
                raise AgyValidationError(
                    "INVALID_MCP_CONFIG",
                    f"MCP server '{clean_name}' 'headers' must be a JSON object.",
                    details={"server_name": clean_name},
                )
            out["headers"] = {str(k): str(v) for k, v in raw_headers.items()}
        return out

    command = str(raw.get("command") or "").strip()
    if not command:
        raise AgyValidationError(
            "INVALID_MCP_CONFIG",
            f"stdio MCP server '{clean_name}' requires a non-empty 'command'.",
            details={"server_name": clean_name},
        )
    raw_args = raw.get("args")
    if raw_args is None:
        args: list[str] = []
    elif isinstance(raw_args, list):
        args = [str(a) for a in raw_args]
    else:
        raise AgyValidationError(
            "INVALID_MCP_CONFIG",
            f"MCP server '{clean_name}' 'args' must be a list of strings.",
            details={"server_name": clean_name},
        )
    out = {
        "name": clean_name,
        "transport": "stdio",
        "command": command,
        "args": args,
        "enabled": enabled,
    }
    raw_cwd = raw.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        out["cwd"] = raw_cwd.strip()
    elif raw_cwd is not None and not isinstance(raw_cwd, str):
        raise AgyValidationError(
            "INVALID_MCP_CONFIG",
            f"MCP server '{clean_name}' 'cwd' must be a string.",
            details={"server_name": clean_name},
        )
    if "env" in raw and raw["env"] is not None:
        raw_env = raw["env"]
        if not isinstance(raw_env, dict):
            raise AgyValidationError(
                "INVALID_MCP_CONFIG",
                f"MCP server '{clean_name}' 'env' must be a JSON object.",
                details={"server_name": clean_name},
            )
        out["env"] = {str(k): str(v) for k, v in raw_env.items()}
    return out


def normalize_mcp_servers_payload(raw: Any) -> list[dict[str, Any]]:
    """Normalize list / {mcpServers:{...}} / {name:{...}} / JSONC str into McpServerInput dicts.

    Preserves omitted `env`/`headers` keys (so PATCH updates retain stored secrets), while
    explicit `{}` stays `{}`. Fails loudly with `INVALID_MCP_CONFIG` on invalid input.
    """
    parsed: Any = raw
    if isinstance(parsed, str):
        if not parsed.strip():
            raise AgyValidationError(
                "INVALID_MCP_CONFIG",
                "mcp_servers JSON string must not be empty.",
            )
        try:
            parsed = json.loads(strip_jsonc_comments(parsed))
        except json.JSONDecodeError as exc:
            raise AgyValidationError(
                "INVALID_MCP_CONFIG",
                f"Invalid JSON in mcp_servers: {exc}",
            ) from exc

    if isinstance(parsed, dict):
        if "mcpServers" in parsed:
            servers_obj = parsed["mcpServers"]
            if not isinstance(servers_obj, dict):
                raise AgyValidationError(
                    "INVALID_MCP_CONFIG",
                    "'mcpServers' must be a JSON object mapping server names to configs.",
                )
            return [_normalize_input_entry(str(k), v) for k, v in servers_obj.items()]
        if not parsed:
            return []
        if not all(isinstance(v, dict) for v in parsed.values()):
            raise AgyValidationError(
                "INVALID_MCP_CONFIG",
                "Expected {'mcpServers': {...}} or {server_name: {...}} object for mcp_servers.",
            )
        return [_normalize_input_entry(str(k), v) for k, v in parsed.items()]

    if isinstance(parsed, (list, tuple)):
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(parsed):
            if not isinstance(item, dict):
                raise AgyValidationError(
                    "INVALID_MCP_CONFIG",
                    f"mcp_servers[{idx}] must be a JSON object.",
                    details={"index": idx},
                )
            raw_name = item.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise AgyValidationError(
                    "INVALID_MCP_CONFIG",
                    f"mcp_servers[{idx}] requires a non-empty string 'name'.",
                    details={"index": idx},
                )
            out.append(_normalize_input_entry(raw_name, item))
        return out

    raise AgyValidationError(
        "INVALID_MCP_CONFIG",
        f"Unsupported mcp_servers payload type '{type(parsed).__name__}'; "
        "expected list, {'mcpServers': {...}} object, or JSON string.",
    )


def parse_mcp_servers_json(raw: Any) -> tuple[McpServerConfig, ...]:
    """Parse standard mcpServers JSON/dict/list into immutable McpServerConfig instances."""
    normalized = normalize_mcp_servers_payload(raw)
    configs: list[McpServerConfig] = []
    for item in normalized:
        transport = McpTransport(item["transport"])
        configs.append(
            McpServerConfig(
                name=item["name"],
                transport=transport,
                command=item.get("command"),
                args=tuple(item.get("args") or ()),
                env=dict(item.get("env") or {}),
                cwd=item.get("cwd"),
                url=item.get("url"),
                headers=dict(item.get("headers") or {}),
                enabled=bool(item.get("enabled", True)),
            )
        )
    return tuple(configs)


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
