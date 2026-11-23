"""Streaming 64 KiB chunked attachment staging, sanitization, atomic finalize & cleanup."""

from __future__ import annotations

import mimetypes
import os
import re
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from agy_hub.logic.models import HubError, UploadAttachmentResponse

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 64 * 1024

_SAFE_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_FORBIDDEN_NAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_FALLBACK_FILENAME = "attachment.bin"
_MAX_STEM_BYTES = 140
_MAX_SUFFIX_BYTES = 24


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


@dataclass(frozen=True)
class StagedUpload:
    """Completed staging artifact awaiting atomic finalize under the agent lock."""

    staging_path: Path
    safe_filename: str
    size_bytes: int
    mime_type: str


def _validate_agent_id(agent_id: str) -> str:
    cleaned = agent_id.strip()
    if not _SAFE_AGENT_ID_RE.match(cleaned) or cleaned in (".", ".."):
        raise HubError(
            "INVALID_AGENT_ID",
            f"Invalid agent_id for upload storage: {agent_id!r}",
            status_code=400,
            details={"agent_id": agent_id},
        )
    return cleaned


def sanitize_upload_filename(raw_name: str | None) -> str:
    """Strip traversal/control chars, preserve CJK + safe extension, and add a unique prefix."""
    base = ""
    if raw_name:
        no_nul = raw_name.replace("\x00", "")
        parts = [seg for seg in re.split(r"[/\\]+", no_nul) if seg]
        if parts:
            base = parts[-1]

    cleaned = _FORBIDDEN_NAME_CHARS_RE.sub("_", base).strip()
    cleaned = cleaned.strip(". ")
    if not cleaned or cleaned in (".", ".."):
        cleaned = _FALLBACK_FILENAME
    else:
        p = Path(cleaned)
        suffix = _truncate_utf8(p.suffix, _MAX_SUFFIX_BYTES)
        stem = p.stem if suffix else cleaned
        stem = _truncate_utf8(stem.strip(". "), _MAX_STEM_BYTES).strip(". ")
        if not stem:
            cleaned = f"attachment{suffix}" if suffix else _FALLBACK_FILENAME
        else:
            cleaned = f"{stem}{suffix}"

    ts_ms = int(time.time() * 1000)
    short_id = uuid.uuid4().hex[:6]
    return f"{ts_ms}_{short_id}_{cleaned}"


class UploadStore:
    """Manages bounded streaming uploads under `<data_dir>/tmp/uploads/`."""

    def __init__(
        self,
        uploads_dir: Path,
        *,
        max_bytes: int = MAX_UPLOAD_BYTES,
        chunk_bytes: int = UPLOAD_CHUNK_BYTES,
    ) -> None:
        self._uploads_dir = uploads_dir
        self._max_bytes = max_bytes
        self._chunk_bytes = chunk_bytes

    @property
    def uploads_dir(self) -> Path:
        return self._uploads_dir

    @property
    def staging_dir(self) -> Path:
        return self._uploads_dir / ".staging"

    def agent_dir(self, agent_id: str) -> Path:
        safe_id = _validate_agent_id(agent_id)
        return self._uploads_dir / safe_id

    async def stage_async_reader(
        self,
        *,
        read_chunk: Callable[[int], Awaitable[bytes]],
        filename: str | None,
        content_type: str | None = None,
    ) -> StagedUpload:
        """Stream chunks into `.staging/<uuid8>.tmp` (0o600), aborting immediately on >50 MiB."""
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(self.staging_dir, 0o700)

        staging_path = self.staging_dir / f"{uuid.uuid4().hex[:8]}.tmp"
        fd = os.open(
            str(staging_path),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        total_bytes = 0
        try:
            with os.fdopen(fd, "wb") as fp:
                while True:
                    chunk = await read_chunk(self._chunk_bytes)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > self._max_bytes:
                        raise HubError(
                            "ATTACHMENT_TOO_LARGE",
                            f"Attachment exceeds maximum allowed size of {self._max_bytes} bytes.",
                            status_code=413,
                            details={"max_bytes": self._max_bytes},
                        )
                    fp.write(chunk)
        except BaseException:
            with suppress(OSError):
                staging_path.unlink(missing_ok=True)
            raise

        if total_bytes == 0:
            with suppress(OSError):
                staging_path.unlink(missing_ok=True)
            raise HubError(
                "EMPTY_ATTACHMENT",
                "Uploaded attachment is empty (0 bytes).",
                status_code=400,
            )

        safe_name = sanitize_upload_filename(filename)
        resolved_mime = (
            (content_type or "").strip()
            or mimetypes.guess_type(safe_name)[0]
            or "application/octet-stream"
        )
        return StagedUpload(
            staging_path=staging_path,
            safe_filename=safe_name,
            size_bytes=total_bytes,
            mime_type=resolved_mime,
        )

    def discard_staged_upload(self, staging_path: Path) -> None:
        """Best-effort cleanup of an abandoned staging file."""
        with suppress(OSError):
            staging_path.unlink(missing_ok=True)

    def finalize_staged_upload(
        self,
        staging_path: Path,
        agent_id: str,
        safe_filename: str,
        *,
        size_bytes: int | None = None,
        mime_type: str | None = None,
    ) -> UploadAttachmentResponse:
        """Atomically move a staged file into `<uploads_dir>/<agent_id>/<safe_filename>`."""
        target_dir = self.agent_dir(agent_id)
        staging_root = self.staging_dir.resolve()
        resolved_staging = staging_path.resolve()
        try:
            resolved_staging.relative_to(staging_root)
        except ValueError as exc:
            raise HubError(
                "INVALID_STAGING_PATH",
                "Staging path must reside inside the upload staging directory.",
                status_code=400,
            ) from exc
        if not resolved_staging.is_file():
            raise HubError(
                "STAGING_NOT_FOUND",
                "Staged upload file does not exist.",
                status_code=400,
            )
        if "/" in safe_filename or "\\" in safe_filename or "\x00" in safe_filename:
            raise HubError(
                "INVALID_FILENAME",
                "Finalized filename must not contain path separators or NUL bytes.",
                status_code=400,
            )

        target_dir.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(target_dir, 0o700)

        dest_path = target_dir / safe_filename
        os.replace(resolved_staging, dest_path)
        with suppress(OSError):
            os.chmod(dest_path, 0o600)

        final_size = size_bytes if size_bytes is not None else dest_path.stat().st_size
        final_mime = (
            (mime_type or "").strip()
            or mimetypes.guess_type(safe_filename)[0]
            or "application/octet-stream"
        )
        return UploadAttachmentResponse(
            path=str(dest_path.resolve()),
            filename=safe_filename,
            size_bytes=final_size,
            mime_type=final_mime,
        )

    def cleanup_agent_uploads(self, agent_id: str) -> None:
        """Delete all uploaded attachments belonging to an agent (safe if directory absent)."""
        target_dir = self.agent_dir(agent_id)
        if target_dir.exists():
            shutil.rmtree(target_dir, ignore_errors=True)
