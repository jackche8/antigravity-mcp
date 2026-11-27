"""Shared HTTP client for Daemon REST API (reused by both mcp_bridge and CLI)."""

from __future__ import annotations

from typing import Any

import httpx

from agy_hub.logic.models import (
    AgentDetail,
    AgentListResponse,
    AgentMcpActionResponse,
    AgentMcpListResponse,
    AgentSummary,
    CancelAgentResponse,
    CompactSessionResponse,
    DeleteAgentResponse,
    DeletePresetResponse,
    DeleteProjectResponse,
    DeleteSessionResponse,
    EnsureProjectResponse,
    HealthResponse,
    HelpResponse,
    HubError,
    McpBatchReconnectResponse,
    McpCatalogResponse,
    McpRuntimeResponse,
    MessagesResponse,
    MetaResponse,
    ModelsResponse,
    Preset,
    PresetListResponse,
    ProcessActionResponse,
    Project,
    ProjectListResponse,
    RuntimeSnapshot,
    RuntimeUpdateResponse,
    SendMessageResponse,
    SessionListResponse,
    SessionSummary,
    UsageResponse,
    WaitTurnResponse,
)


class HubClient:
    """Thin async HTTP client translating Daemon errors & unreachable failures cleanly."""

    def __init__(
        self,
        hub_url: str,
        *,
        default_timeout_sec: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._hub_url = hub_url.rstrip("/")
        self._default_timeout_sec = default_timeout_sec
        self._client = httpx.AsyncClient(
            base_url=self._hub_url,
            timeout=httpx.Timeout(default_timeout_sec),
            transport=transport,
        )

    @property
    def hub_url(self) -> str:
        return self._hub_url

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> HubClient:
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.aclose()

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        read_timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        timeout = (
            httpx.Timeout(connect=10.0, read=read_timeout_sec, write=10.0, pool=10.0)
            if read_timeout_sec is not None
            else httpx.Timeout(self._default_timeout_sec)
        )
        try:
            resp = await self._client.request(
                method,
                path,
                params=clean_params or None,
                json=json_body,
                timeout=timeout,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.NetworkError) as exc:
            raise HubError(
                "HUB_UNREACHABLE",
                f"Cannot reach agy-hub daemon at {self._hub_url}. "
                "Start it with: agy-agent daemon",
                status_code=503,
                details={
                    "hub_url": self._hub_url,
                    "start_command": "agy-agent daemon",
                    "cause": str(exc),
                },
            ) from exc
        except httpx.TimeoutException as exc:
            raise HubError(
                "HUB_TIMEOUT",
                f"Request {method} {path} to {self._hub_url} timed out: {exc}",
                status_code=504,
                details={"hub_url": self._hub_url, "path": path},
            ) from exc

        try:
            data = resp.json()
        except ValueError:
            data = None

        if resp.is_error:
            if isinstance(data, dict) and isinstance(data.get("error"), dict):
                err = data["error"]
                raise HubError(
                    str(err.get("code") or f"HTTP_{resp.status_code}"),
                    str(err.get("message") or resp.text),
                    status_code=resp.status_code,
                    details=err.get("details") if isinstance(err.get("details"), dict) else {},
                )
            raise HubError(
                f"HTTP_{resp.status_code}",
                resp.text.strip() or f"HTTP {resp.status_code} from {path}",
                status_code=resp.status_code,
            )

        if not isinstance(data, dict):
            raise HubError(
                "INVALID_HUB_RESPONSE",
                f"Expected JSON object from {method} {path}, received: {type(data).__name__}",
                status_code=502,
            )
        return data

    # ------------------------------------------------------------------
    # Meta & Catalog
    # ------------------------------------------------------------------

    async def health(self) -> HealthResponse:
        return HealthResponse.model_validate(await self._request_json("GET", "/api/health"))

    async def get_meta(self) -> MetaResponse:
        return MetaResponse.model_validate(await self._request_json("GET", "/api/meta"))

    async def get_help(self) -> HelpResponse:
        return HelpResponse.model_validate(await self._request_json("GET", "/api/help"))

    async def list_mcp_catalog(self, *, cwd: str | None = None) -> McpCatalogResponse:
        return McpCatalogResponse.model_validate(
            await self._request_json("GET", "/api/mcp-catalog", params={"cwd": cwd})
        )

    async def get_usage(self, *, refresh: bool = False) -> UsageResponse:
        # Live `agy -p "/usage"` can take ~22-45s on the daemon; use a 60s read timeout.
        return UsageResponse.model_validate(
            await self._request_json(
                "GET",
                "/api/usage",
                params={"refresh": refresh},
                read_timeout_sec=60.0,
            )
        )

    async def get_models(self, *, refresh: bool = False) -> ModelsResponse:
        return ModelsResponse.model_validate(
            await self._request_json("GET", "/api/models", params={"refresh": refresh})
        )

    # ------------------------------------------------------------------
    # Runtime Version & Live ACP Process Switching
    # ------------------------------------------------------------------

    async def get_runtime(self) -> RuntimeSnapshot:
        return RuntimeSnapshot.model_validate(await self._request_json("GET", "/api/runtime"))

    async def update_runtime(self) -> RuntimeUpdateResponse:
        # `agy update` binary download & verification can take up to 120s; use 150s read timeout.
        return RuntimeUpdateResponse.model_validate(
            await self._request_json("POST", "/api/runtime/update", read_timeout_sec=150.0)
        )

    async def recycle_runtime_processes(
        self, *, agent_ids: list[str] | None = None
    ) -> ProcessActionResponse:
        body: dict[str, Any] = {"agent_ids": agent_ids} if agent_ids is not None else {}
        return ProcessActionResponse.model_validate(
            await self._request_json("POST", "/api/runtime/processes/recycle", json_body=body)
        )

    async def interrupt_resume_runtime_processes(
        self, *, agent_ids: list[str] | None = None, source: str = "cli"
    ) -> ProcessActionResponse:
        body: dict[str, Any] = {"source": source}
        if agent_ids is not None:
            body["agent_ids"] = agent_ids
        return ProcessActionResponse.model_validate(
            await self._request_json(
                "POST",
                "/api/runtime/processes/interrupt-resume",
                json_body=body,
                read_timeout_sec=60.0,
            )
        )

    # ------------------------------------------------------------------
    # Projects
    # ------------------------------------------------------------------

    async def list_projects(self) -> ProjectListResponse:
        return ProjectListResponse.model_validate(await self._request_json("GET", "/api/projects"))

    async def ensure_project(
        self, cwd: str, *, name: str | None = None
    ) -> EnsureProjectResponse:
        body: dict[str, Any] = {"cwd": cwd}
        if name is not None:
            body["name"] = name
        return EnsureProjectResponse.model_validate(
            await self._request_json("POST", "/api/projects", json_body=body)
        )

    async def update_project(self, project_id: str, payload: dict[str, Any]) -> Project:
        return Project.model_validate(
            await self._request_json("PATCH", f"/api/projects/{project_id}", json_body=payload)
        )

    async def delete_project(self, project_id: str) -> DeleteProjectResponse:
        return DeleteProjectResponse.model_validate(
            await self._request_json("DELETE", f"/api/projects/{project_id}")
        )

    # ------------------------------------------------------------------
    # Presets
    # ------------------------------------------------------------------

    async def list_presets(self, *, created_by: str | None = None) -> PresetListResponse:
        return PresetListResponse.model_validate(
            await self._request_json("GET", "/api/presets", params={"created_by": created_by})
        )

    async def get_preset(self, preset_id: str) -> Preset:
        return Preset.model_validate(await self._request_json("GET", f"/api/presets/{preset_id}"))

    async def create_preset(self, payload: dict[str, Any]) -> Preset:
        return Preset.model_validate(
            await self._request_json("POST", "/api/presets", json_body=payload)
        )

    async def update_preset(self, preset_id: str, payload: dict[str, Any]) -> Preset:
        return Preset.model_validate(
            await self._request_json("PATCH", f"/api/presets/{preset_id}", json_body=payload)
        )

    async def delete_preset(self, preset_id: str) -> DeletePresetResponse:
        return DeletePresetResponse.model_validate(
            await self._request_json("DELETE", f"/api/presets/{preset_id}")
        )

    # ------------------------------------------------------------------
    # Agents & Turns
    # ------------------------------------------------------------------

    async def list_agents(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        status: str | None = None,
        created_by: str | None = None,
        q: str | None = None,
    ) -> AgentListResponse:
        return AgentListResponse.model_validate(
            await self._request_json(
                "GET",
                "/api/agents",
                params={
                    "project_id": project_id,
                    "cwd": cwd,
                    "status": status,
                    "created_by": created_by,
                    "q": q,
                },
            )
        )

    async def get_agent(
        self,
        agent_id: str,
        *,
        include_turns: bool = True,
        turn_limit: int = 50,
    ) -> AgentDetail:
        return AgentDetail.model_validate(
            await self._request_json(
                "GET",
                f"/api/agents/{agent_id}",
                params={"include_turns": include_turns, "turn_limit": turn_limit},
            )
        )

    async def create_agent(self, payload: dict[str, Any]) -> AgentDetail:
        return AgentDetail.model_validate(
            await self._request_json("POST", "/api/agents", json_body=payload)
        )

    async def update_agent(self, agent_id: str, payload: dict[str, Any]) -> AgentDetail:
        return AgentDetail.model_validate(
            await self._request_json("PATCH", f"/api/agents/{agent_id}", json_body=payload)
        )

    async def clone_agent(
        self, agent_id: str, payload: dict[str, Any] | None = None
    ) -> AgentDetail:
        return AgentDetail.model_validate(
            await self._request_json(
                "POST", f"/api/agents/{agent_id}/clone", json_body=payload or {}
            )
        )

    async def send_message(
        self,
        agent_id: str,
        payload: dict[str, Any],
    ) -> SendMessageResponse:
        wait_flag = bool(payload.get("wait", False))
        timeout_sec = float(payload.get("timeout_sec") or 120.0)
        read_timeout = (timeout_sec + 30.0) if wait_flag else self._default_timeout_sec
        return SendMessageResponse.model_validate(
            await self._request_json(
                "POST",
                f"/api/agents/{agent_id}/send",
                json_body=payload,
                read_timeout_sec=read_timeout,
            )
        )

    async def cancel_agent(
        self, agent_id: str, *, reason: str | None = None
    ) -> CancelAgentResponse:
        body: dict[str, Any] = {"reason": reason} if reason is not None else {}
        return CancelAgentResponse.model_validate(
            await self._request_json("POST", f"/api/agents/{agent_id}/cancel", json_body=body)
        )

    async def close_agent(self, agent_id: str) -> AgentSummary:
        return AgentSummary.model_validate(
            await self._request_json("POST", f"/api/agents/{agent_id}/close")
        )

    async def reopen_agent(self, agent_id: str) -> AgentSummary:
        return AgentSummary.model_validate(
            await self._request_json("POST", f"/api/agents/{agent_id}/reopen")
        )

    async def delete_agent(self, agent_id: str) -> DeleteAgentResponse:
        return DeleteAgentResponse.model_validate(
            await self._request_json("DELETE", f"/api/agents/{agent_id}")
        )

    async def get_messages(
        self,
        agent_id: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
        include_trace: bool = True,
    ) -> MessagesResponse:
        return MessagesResponse.model_validate(
            await self._request_json(
                "GET",
                f"/api/agents/{agent_id}/messages",
                params={
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "limit": limit,
                    "offset": offset,
                    "include_trace": include_trace,
                },
            )
        )

    async def wait_for_turn(
        self,
        agent_id: str,
        *,
        turn_id: str | None = None,
        timeout_sec: float = 300.0,
    ) -> WaitTurnResponse:
        return WaitTurnResponse.model_validate(
            await self._request_json(
                "GET",
                f"/api/agents/{agent_id}/wait",
                params={"turn_id": turn_id, "timeout_sec": timeout_sec},
                read_timeout_sec=timeout_sec + 30.0,
            )
        )

    # ------------------------------------------------------------------
    # Multi-Session Management
    # ------------------------------------------------------------------

    async def list_sessions(
        self, agent_id: str, *, q: str | None = None
    ) -> SessionListResponse:
        return SessionListResponse.model_validate(
            await self._request_json(
                "GET",
                f"/api/agents/{agent_id}/sessions",
                params={"q": q},
            )
        )

    async def create_session(
        self, agent_id: str, *, title: str | None = None
    ) -> SessionSummary:
        body: dict[str, Any] = {"title": title} if title is not None else {}
        return SessionSummary.model_validate(
            await self._request_json(
                "POST",
                f"/api/agents/{agent_id}/sessions",
                json_body=body,
            )
        )

    async def activate_session(self, agent_id: str, session_id: str) -> AgentDetail:
        return AgentDetail.model_validate(
            await self._request_json(
                "POST",
                f"/api/agents/{agent_id}/sessions/{session_id}/activate",
            )
        )

    async def delete_session(self, agent_id: str, session_id: str) -> DeleteSessionResponse:
        return DeleteSessionResponse.model_validate(
            await self._request_json(
                "DELETE",
                f"/api/agents/{agent_id}/sessions/{session_id}",
            )
        )

    async def compact_session(
        self,
        agent_id: str,
        *,
        focus: str | None = None,
        wait: bool = False,
        timeout_sec: float = 120.0,
    ) -> CompactSessionResponse:
        body: dict[str, Any] = {
            "wait": wait,
            "timeout_sec": timeout_sec,
        }
        if focus is not None:
            body["focus"] = focus
        read_timeout = (timeout_sec + 30.0) if wait else self._default_timeout_sec
        return CompactSessionResponse.model_validate(
            await self._request_json(
                "POST",
                f"/api/agents/{agent_id}/compact",
                json_body=body,
                read_timeout_sec=read_timeout,
            )
        )

    # ------------------------------------------------------------------
    # Per-Agent MCP Lifecycle Controls & Batch Reconnect Runtime
    # ------------------------------------------------------------------

    async def get_agent_mcps(self, agent_id: str) -> AgentMcpListResponse:
        return AgentMcpListResponse.model_validate(
            await self._request_json("GET", f"/api/agents/{agent_id}/mcps")
        )

    async def start_agent_mcp(
        self,
        agent_id: str,
        *,
        name: str,
        interrupt: bool = False,
        source: str = "cli",
    ) -> AgentMcpActionResponse:
        return AgentMcpActionResponse.model_validate(
            await self._request_json(
                "POST",
                f"/api/agents/{agent_id}/mcps/start",
                json_body={"name": name, "interrupt": interrupt, "source": source},
                read_timeout_sec=60.0,
            )
        )

    async def stop_agent_mcp(
        self,
        agent_id: str,
        *,
        name: str,
        interrupt: bool = False,
        source: str = "cli",
    ) -> AgentMcpActionResponse:
        return AgentMcpActionResponse.model_validate(
            await self._request_json(
                "POST",
                f"/api/agents/{agent_id}/mcps/stop",
                json_body={"name": name, "interrupt": interrupt, "source": source},
                read_timeout_sec=60.0,
            )
        )

    async def reconnect_agent_mcp(
        self,
        agent_id: str,
        *,
        name: str | None = None,
        interrupt: bool = False,
        source: str = "cli",
    ) -> AgentMcpActionResponse:
        return AgentMcpActionResponse.model_validate(
            await self._request_json(
                "POST",
                f"/api/agents/{agent_id}/mcps/reconnect",
                json_body={"name": name, "interrupt": interrupt, "source": source},
                read_timeout_sec=60.0,
            )
        )

    async def get_mcps_runtime(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        name: str | None = None,
    ) -> McpRuntimeResponse:
        return McpRuntimeResponse.model_validate(
            await self._request_json(
                "GET",
                "/api/mcps/runtime",
                params={"project_id": project_id, "cwd": cwd, "name": name},
            )
        )

    async def batch_reconnect_mcp(
        self,
        *,
        name: str,
        interrupt: bool = False,
        only_running: bool = False,
        project_id: str | None = None,
        cwd: str | None = None,
        source: str = "cli",
    ) -> McpBatchReconnectResponse:
        body: dict[str, Any] = {
            "name": name,
            "interrupt": interrupt,
            "only_running": only_running,
            "source": source,
        }
        if project_id is not None:
            body["project_id"] = project_id
        if cwd is not None:
            body["cwd"] = cwd
        return McpBatchReconnectResponse.model_validate(
            await self._request_json(
                "POST",
                "/api/mcps/reconnect",
                json_body=body,
                read_timeout_sec=180.0,
            )
        )
