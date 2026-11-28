"""Pure-stdlib structured error hierarchy for agy_sdk."""

from __future__ import annotations

from typing import Any


class AgySdkError(Exception):
    """Base structured exception with stable machine code and details."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details) if details else {}


class AgyValidationError(AgySdkError):
    """Raised when caller inputs, system prompts, cwd, or MCP catalog refs fail validation."""


class AcpError(AgySdkError):
    """Base error for ACP JSON-RPC and `agy acp` subprocess failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "ACP_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details)


class AcpRpcError(AcpError):
    """Structured JSON-RPC error returned by `agy acp`."""

    def __init__(self, rpc_code: int, message: str, data: Any = None) -> None:
        super().__init__(
            f"ACP JSON-RPC error {rpc_code}: {message}",
            code="ACP_RPC_ERROR",
            details={"rpc_code": rpc_code, "rpc_message": message, "data": data},
        )
        self.rpc_code = rpc_code
        self.rpc_message = message
        self.data = data


class AcpTimeoutError(AcpError):
    """Raised when a bounded ACP control RPC exceeds its timeout."""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code="ACP_TIMEOUT", details=details)


class AcpProcessExitedError(AcpError):
    """Raised when the `agy acp` subprocess closes stdout or exits unexpectedly."""

    def __init__(self, returncode: int | None, stderr_tail: str = "") -> None:
        detail = f" (stderr: {stderr_tail})" if stderr_tail else ""
        super().__init__(
            f"agy acp process exited with code {returncode}{detail}",
            code="ACP_PROCESS_EXITED",
            details={"returncode": returncode, "stderr_tail": stderr_tail},
        )
        self.returncode = returncode
        self.stderr_tail = stderr_tail
