"""Read-only local filesystem directory browser for project selection."""

from __future__ import annotations

import os
from pathlib import Path

from agy_hub.logic.models import FsDirEntry, FsListResponse, HubError


def _safe_has_git(dir_path: Path) -> bool:
    try:
        return (dir_path / ".git").exists()
    except (PermissionError, OSError):
        return False


def _safe_has_mcp_config(dir_path: Path) -> bool:
    try:
        return (
            (dir_path / ".agents" / "mcp_config.json").is_file()
            or (dir_path / ".agent" / "mcp_config.json").is_file()
            or (dir_path / ".mcp.json").is_file()
        )
    except (PermissionError, OSError):
        return False


def list_directories(
    path: str | None = None,
    *,
    include_hidden: bool = False,
    default_root: Path | None = None,
) -> FsListResponse:
    """List direct child directories sorted case-insensitively with git & MCP indicators.

    Defaults to `Path.home()` when `path` is omitted/blank. Skips individual unreadable child
    entries while failing loudly with `400 INVALID_PATH` or `403 PATH_PERMISSION_DENIED` if the
    requested target directory itself does not exist, is not a directory, or is unreadable.
    """
    if path is None or not path.strip():
        target = (default_root if default_root is not None else Path.home()).expanduser().resolve()
    else:
        raw = path.strip()
        if "\x00" in raw:
            raise HubError(
                "INVALID_PATH",
                "Path must not contain NUL bytes.",
                status_code=400,
                details={"path": raw},
            )
        try:
            target = Path(raw).expanduser().resolve()
        except OSError as exc:
            raise HubError(
                "INVALID_PATH",
                f"Invalid directory path '{raw}': {exc}",
                status_code=400,
                details={"path": raw},
            ) from exc

    if not target.exists() or not target.is_dir():
        raise HubError(
            "INVALID_PATH",
            f"Directory does not exist or is not a directory: {target}",
            status_code=400,
            details={"path": str(target)},
        )

    entries: list[FsDirEntry] = []
    try:
        with os.scandir(target) as it:
            for item in it:
                name = item.name
                if not include_hidden and name.startswith("."):
                    continue
                try:
                    if not item.is_dir(follow_symlinks=True):
                        continue
                except (PermissionError, OSError):
                    continue
                child_path = Path(item.path)
                entries.append(
                    FsDirEntry(
                        name=name,
                        path=str(child_path),
                        has_git=_safe_has_git(child_path),
                        has_mcp_config=_safe_has_mcp_config(child_path),
                    )
                )
    except PermissionError as exc:
        raise HubError(
            "PATH_PERMISSION_DENIED",
            f"Permission denied reading directory: {target}",
            status_code=403,
            details={"path": str(target)},
        ) from exc
    except OSError as exc:
        raise HubError(
            "INVALID_PATH",
            f"Failed to read directory '{target}': {exc}",
            status_code=400,
            details={"path": str(target)},
        ) from exc

    entries.sort(key=lambda e: (e.name.casefold(), e.name))
    parent_path = str(target.parent) if target.parent != target else None
    return FsListResponse(current_path=str(target), parent_path=parent_path, entries=entries)
