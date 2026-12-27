from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, time_ns
from typing import Any
from uuid import uuid4

from connector.launch import LaunchTarget
from connector.logging import logger
from connector.runtime_protocol import (
    AgentRuntime,
    RuntimeAttachment,
    RuntimeCapability,
    RuntimeCapabilitySet,
    RuntimeConfig,
    RuntimeConflictError,
    RuntimeIdentity,
    RuntimeInvalidRequestError,
    RuntimeModelCatalog,
    RuntimeOperationResult,
    RuntimeProtocolError,
    RuntimeUnavailableError,
    RuntimeUpstreamError,
    SessionState,
)
from connector.runtime_protocol.host import RuntimeHostClient
from connector.runtime_protocol.models import RuntimeStatus
from connector.runtimes.pi.catalog import (
    catalog_item,
    model_key,
    resolve_selection,
    selection_id,
)
from connector.runtimes.pi.rpc import PiRpc
from connector.runtimes.pi.timeline import ORDER_RANGE, RUN_FAILED, TurnTimeline

RUNTIME = "pi"
CATALOG_TTL = 30
FLUSH_INTERVAL = 0.15
MAX_ACTIVE = 8
ERROR = {
    "code": "pi_run_failed",
    "message": RUN_FAILED,
}


@dataclass
class ActiveRun:
    rpc: PiRpc
    task: asyncio.Task[None] | None = None
    cancelled: bool = False


class PiRuntime(AgentRuntime):
    def __init__(
        self, config: RuntimeConfig, host: RuntimeHostClient, target: LaunchTarget
    ) -> None:
        self.config, self.host, self.target = config, host, target
        self._identity = RuntimeIdentity(
            RUNTIME, str(config.metadata["cliVersion"]), "Pi Agent"
        )
        self._store = host.runtime_kv
        namespace = hashlib.sha256(host.session_namespace.encode()).hexdigest()[:24]
        self._storage_key = f"pi.sessions.{namespace}"
        self._session_dir = self._store.path.parent / f"pi-{namespace}-sessions"
        self._sessions: dict[str, dict[str, Any]] = {}
        self._reserved: set[str] = set()
        self._runs: dict[str, ActiveRun] = {}
        self._stopping = False
        self._catalog: RuntimeModelCatalog | None = None
        self._catalog_time = 0.0
        self._catalog_lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()

    @property
    def identity(self) -> RuntimeIdentity:
        return self._identity

    @property
    def sync_mode(self) -> str:
        return "events"

    async def start(self) -> None:
        self._session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        saved = await asyncio.to_thread(self._store.get, self._storage_key)
        self._sessions = dict(saved or {})
        for session_id, row in tuple(self._sessions.items()):
            if row.get("status") == "running":
                row.update(status="idle", interrupted=True)
                await self._publish(session_id)
                await self._turn_ended(session_id, "interrupted")
                row.pop("interrupted", None)
        await self._save()

    async def stop(self) -> None:
        self._stopping = True
        runs = tuple(self._runs.values())
        await asyncio.gather(
            *(self._cancel(run) for run in runs), return_exceptions=True
        )
        tasks = tuple(run.task for run in runs if run.task is not None)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=5)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def resynchronize(
        self, session_id: str | None = None, external_session_id: str | None = None
    ) -> None:
        # Timeline effects are spooled by the Connector. Never replace them with
        # a partial snapshot or replay a prompt to recover a disconnected run.
        if session_id and self._session(session_id, external_session_id) is not None:
            await self._publish(session_id)

    async def get_config(self) -> RuntimeConfig:
        return self.config

    async def get_runtime_capabilities(self) -> RuntimeCapabilitySet:
        return self._capabilities()

    async def get_session_capabilities(
        self,
        session_id: str,
        external_session_id: str | None = None,
    ) -> RuntimeCapabilitySet:
        self._session(session_id, external_session_id)
        return self._capabilities(session_id)

    def _capabilities(self, session_id: str | None = None) -> RuntimeCapabilitySet:
        running = self._sessions.get(session_id or "", {}).get("status") == "running"
        capabilities = {
            "catalog.model": True,
            "catalog.effort": True,
            "session.send_message": not running,
            "session.interrupt": session_id is None or running,
        }
        return RuntimeCapabilitySet(
            runtime=RUNTIME,
            revision=1,
            session_id=session_id,
            capabilities=tuple(
                RuntimeCapability(
                    capability_id=key,
                    scope="session" if session_id else "runtime",
                    runtime=RUNTIME,
                    session_id=session_id,
                    available=available,
                    unavailable_reason=None
                    if available
                    else ("pi_running" if running else "pi_idle"),
                )
                for key, available in capabilities.items()
            ),
        )

    async def list_model_catalog(
        self, query: str | None = None, limit: int = 100
    ) -> RuntimeModelCatalog:
        async with self._catalog_lock:
            if self._catalog is None or monotonic() - self._catalog_time >= CATALOG_TTL:
                rpc = await PiRpc.open(self.target, Path.home(), "--no-session")
                try:
                    state = await rpc.call("get_state")
                    response = await rpc.call("get_available_models")
                    default = model_key(state.get("model") or {})
                    models = tuple(
                        item
                        for model in response.get("models", [])
                        if isinstance(model, dict)
                        if (item := catalog_item(model, default)) is not None
                    )
                    self._catalog = RuntimeModelCatalog(
                        RUNTIME,
                        time_ns() // 1_000_000,
                        tuple(
                            sorted(
                                models,
                                key=lambda item: (
                                    not item.metadata["isDefault"],
                                    item.title.casefold(),
                                ),
                            )
                        ),
                    )
                    self._catalog_time = monotonic()
                finally:
                    await rpc.close()
            catalog = self._catalog
        needle = (query or "").casefold()
        models = tuple(
            item
            for item in catalog.models
            if needle in item.title.casefold() or needle in item.id.casefold()
        )
        return RuntimeModelCatalog(RUNTIME, catalog.revision, models[: max(0, limit)])

    async def get_session_state(
        self, session_id: str, external_session_id: str | None = None
    ) -> SessionState | None:
        row = self._session(session_id, external_session_id)
        if row is None:
            return None
        status: RuntimeStatus = row["status"]
        return SessionState(
            session_id,
            row["external"],
            RUNTIME,
            status,
            selections=row.get("selections", {}),
            error={**ERROR, "message": row.get("failure", RUN_FAILED)}
            if status == "error"
            else None,
            metadata={
                "modelProvider": row.get("provider"),
                "modelId": row.get("model"),
                "thinkingLevel": row.get("level"),
            },
        )

    async def create_and_start_session(
        self,
        session_id: str,
        content: str,
        title: str | None = None,
        cwd: str | None = None,
        selections: Mapping[str, str | None] | None = None,
        attachments: tuple[RuntimeAttachment, ...] = (),
        client_message_id: str | None = None,
        runtime_options: Mapping[str, Any] | None = None,
    ) -> RuntimeOperationResult:
        if runtime_options:
            raise RuntimeInvalidRequestError("Pi does not accept runtime options")
        return await self._prompt(
            session_id,
            content,
            cwd,
            title,
            None,
            selections,
            attachments,
            client_message_id,
        )

    async def start_turn(
        self,
        session_id: str,
        external_session_id: str | None,
        content: str,
        selections: Mapping[str, str | None] | None = None,
        attachments: tuple[RuntimeAttachment, ...] = (),
        client_message_id: str | None = None,
        cwd: str | None = None,
    ) -> RuntimeOperationResult:
        if self._session(session_id, external_session_id) is None:
            raise RuntimeUnavailableError(
                "The local Pi session was not found on this device"
            )
        return await self._prompt(
            session_id,
            content,
            cwd,
            None,
            external_session_id,
            selections,
            attachments,
            client_message_id,
        )

    async def _prompt(
        self,
        session_id: str,
        content: str,
        cwd: str | None,
        title: str | None,
        external: str | None,
        selections: Mapping[str, str | None] | None,
        attachments: tuple[RuntimeAttachment, ...],
        client_message_id: str | None,
    ) -> RuntimeOperationResult:
        if self._stopping:
            raise RuntimeUnavailableError("Pi runtime is stopping")
        if attachments or not content.strip():
            raise RuntimeInvalidRequestError(
                "Pi currently accepts text prompts without attachments"
            )
        prior = self._session(session_id, external)
        finishing = self._runs.get(session_id)
        if prior and prior["status"] != "running" and finishing and finishing.task:
            await asyncio.shield(finishing.task)
            prior = self._session(session_id, external)
        if (
            prior is not None
            and client_message_id
            and prior.get("clientMessageId") == client_message_id
        ):
            return self._result(session_id, prior)
        if (
            session_id in self._reserved
            or session_id in self._runs
            or len(self._reserved) + len(self._runs) >= MAX_ACTIVE
        ):
            raise RuntimeConflictError(
                "A Pi turn is already starting or the runtime is busy"
            )
        self._reserved.add(session_id)
        rpc: PiRpc | None = None
        handed_off = False
        try:
            workspace = Path(prior["cwd"] if prior else cwd or "")
            if not workspace.is_absolute() or not workspace.is_dir():
                raise RuntimeInvalidRequestError(
                    "Pi requires an existing absolute workspace directory"
                )
            workspace = workspace.resolve()
            if cwd and Path(cwd).resolve() != workspace:
                raise RuntimeInvalidRequestError(
                    "Pi sessions cannot be resumed from a different workspace"
                )
            native = prior["external"] if prior else f"aa-{uuid4().hex}"
            args = ("--session-dir", str(self._session_dir), "--session-id", native)
            rpc = await PiRpc.open(self.target, workspace, *args)
            requested = dict((prior or {}).get("pendingSelections", {}))
            requested.update(selections or {})
            state = await self._apply_selection(rpc, requested)
            if state.get("sessionId") != native:
                raise RuntimeUpstreamError("Pi returned an unexpected session identity")
            key = model_key(state.get("model") or {})
            if key is None:
                raise RuntimeUnavailableError(
                    "No Pi model is configured. Configure it on the work device first."
                )
            path = Path(str(state.get("sessionFile") or ""))
            if path.parent != self._session_dir or (
                prior
                and (prior.get("hadTranscript") or Path(prior["sessionFile"]).exists())
                and (prior["sessionFile"] != str(path) or not path.is_file())
            ):
                raise RuntimeUpstreamError(
                    "The Pi session file moved or is no longer available"
                )
            if self._stopping:
                raise RuntimeUnavailableError("Pi runtime is stopping")
            level = state.get("thinkingLevel")
            row = {
                "cwd": str(workspace),
                "external": native,
                "sessionFile": str(path),
                "hadTranscript": path.is_file(),
                "title": (prior or {}).get("title") or title,
                "status": "running",
                "turnId": uuid4().hex,
                "clientMessageId": client_message_id,
                "orderBase": (prior["orderBase"] + ORDER_RANGE) if prior else 0,
                "provider": key[0],
                "model": key[1],
                "level": level,
                "selections": {
                    "model": selection_id(
                        key, level if state["model"].get("reasoning") else None
                    )
                },
            }
            self._sessions[session_id] = row
            await self._save()
            run = ActiveRun(rpc)
            await self.host.session_meta_upsert(
                session_id,
                RUNTIME,
                external_session_id=native,
                title=row["title"],
                cwd=row["cwd"],
                ordering_time=datetime.now(UTC).isoformat(),
            )
            if self._stopping:
                raise RuntimeUnavailableError("Pi runtime is stopping")
            result = await rpc.call("prompt", message=content)
            if result.get("disposition") != "started":
                raise RuntimeUpstreamError("Pi did not start a run for this prompt")
            await self._publish(session_id)
            if self._stopping:
                await self._cancel(run)
                raise RuntimeUnavailableError("Pi runtime is stopping")
            self._runs[session_id] = run
            run.task = asyncio.create_task(self._consume(session_id, run, row))
            handed_off = True
            return self._result(session_id, row)
        finally:
            try:
                if rpc is not None and not handed_off:
                    await rpc.close()
                    row = self._sessions.get(session_id)
                    if row is not None and row.get("status") == "running":
                        row["status"] = "error"
                        await self._save()
                        await self._publish(session_id)
            finally:
                self._reserved.discard(session_id)

    async def _apply_selection(
        self,
        rpc: PiRpc,
        selections: Mapping[str, str | None],
    ) -> dict[str, Any]:
        state = await rpc.call("get_state")
        requested = selections.get("model")
        if not requested:
            return state
        response = await rpc.call("get_available_models")
        target = resolve_selection(response.get("models", []), requested)
        if target is None:
            raise RuntimeInvalidRequestError(
                "This Pi model selection is no longer available"
            )
        (provider, model), level = target
        if model_key(state.get("model") or {}) != (provider, model):
            await rpc.call("set_model", provider=provider, modelId=model)
        if level is None:
            level = selections.get("effort")
        if level is not None:
            allowed = (await rpc.call("get_available_thinking_levels")).get(
                "levels", []
            )
            if level not in allowed:
                raise RuntimeInvalidRequestError(
                    f"Pi model does not support thinking level {level}"
                )
            await rpc.call("set_thinking_level", level=level)
        return await rpc.call("get_state")

    async def update_session_selections(
        self,
        session_id: str,
        external_session_id: str | None,
        selections: Mapping[str, str | None],
    ) -> RuntimeOperationResult:
        row = self._session(session_id, external_session_id)
        if row is None:
            raise RuntimeUnavailableError("The local Pi session was not found")
        if self._stopping or session_id in self._runs or session_id in self._reserved:
            raise RuntimeConflictError("Select a Pi model between turns")
        if set(selections) != {"model"}:
            raise RuntimeInvalidRequestError("Pi only supports model selection")
        self._reserved.add(session_id)
        try:
            requested = selections.get("model")
            if requested:
                catalog = await self.list_model_catalog(limit=10_000)
                if not any(
                    requested == item.selection_id
                    or any(
                        requested == level.selection_id
                        for level in item.reasoning_items
                    )
                    for item in catalog.models
                ):
                    raise RuntimeInvalidRequestError(
                        "This Pi model selection is no longer available"
                    )
            row["pendingSelections"] = dict(selections)
            row["selections"] = dict(selections)
            await self._save()
            await self._publish(session_id)
            return RuntimeOperationResult(
                result={
                    "sessionId": session_id,
                    "externalSessionId": row["external"],
                    "selections": dict(selections),
                }
            )
        finally:
            self._reserved.discard(session_id)

    async def interrupt_session(
        self, session_id: str, reason: str | None = None
    ) -> RuntimeOperationResult:
        run = self._runs.get(session_id)
        if run is None:
            raise RuntimeConflictError("No Pi turn is running")
        await self._cancel(run)
        return RuntimeOperationResult(result={"sessionId": session_id})

    async def _cancel(self, run: ActiveRun) -> None:
        run.cancelled = True
        try:
            await run.rpc.call("abort")
        except RuntimeProtocolError:
            await run.rpc.close()

    async def _consume(
        self, session_id: str, run: ActiveRun, row: dict[str, Any]
    ) -> None:
        timeline = TurnTimeline(
            session_id, row["external"], row["turnId"], row["orderBase"]
        )
        outcome = "failed"
        next_flush = monotonic() + FLUSH_INTERVAL
        try:
            while True:
                try:
                    async with asyncio.timeout(
                        max(0.001, next_flush - monotonic()) if timeline.dirty else None
                    ):
                        event = await run.rpc.next_event()
                except TimeoutError:
                    event = {}
                timeline.accept(event)
                if event.get("type") == "agent_settled":
                    outcome = (
                        "cancelled"
                        if event.get("aborted") or run.cancelled
                        else ("failed" if timeline.model_failed else "completed")
                    )
                    break
                if monotonic() >= next_flush:
                    await self._flush(timeline)
                    next_flush = monotonic() + FLUSH_INTERVAL
        except RuntimeProtocolError:
            outcome = "cancelled" if run.cancelled else "failed"
        except asyncio.CancelledError:
            outcome = "interrupted"
            raise
        except Exception:  # noqa: BLE001 - fail the turn if the event relay breaks.
            logger.error("Pi event relay failed session={}", session_id)
        finally:
            try:
                await run.rpc.close()
                timeline.finish(outcome)
                await self._flush(timeline)
                row["hadTranscript"] = Path(row["sessionFile"]).is_file()
                row["status"] = "error" if outcome == "failed" else "idle"
                if outcome == "failed":
                    row["failure"] = timeline.failure
                await self._save()
                await self._publish(session_id)
                await self._turn_ended(session_id, outcome)
            finally:
                self._runs.pop(session_id, None)

    async def _flush(self, timeline: TurnTimeline) -> None:
        for item in timeline.drain():
            await self.host.timeline_item_upsert(item)

    def _session(self, session_id: str, external: str | None) -> dict[str, Any] | None:
        row = self._sessions.get(session_id)
        if external and (row is None or external != row["external"]):
            raise RuntimeInvalidRequestError(
                "Pi session identity does not match the local binding"
            )
        return row

    async def _save(self) -> None:
        # Snapshot before crossing the thread boundary to avoid concurrent mutation.
        # Serialize writes with the runtime lock so a late write cannot undo a terminal state.
        async with self._save_lock:
            snapshot = {key: dict(value) for key, value in self._sessions.items()}
            await asyncio.to_thread(self._store.set, self._storage_key, snapshot)

    async def _publish(self, session_id: str) -> None:
        state = await self.get_session_state(session_id)
        assert state is not None
        await self.host.session_state_update(
            session_id,
            RUNTIME,
            state.status,
            state.selections,
            state.external_session_id,
            error=state.error,
            metadata=state.metadata,
        )
        await self.host.session_capabilities_update(self._capabilities(session_id))

    async def _turn_ended(self, session_id: str, outcome: str) -> None:
        row = self._sessions[session_id]
        await self.host.session_turn_ended(
            session_id, RUNTIME, row["external"], row["turnId"], outcome
        )

    @staticmethod
    def _result(session_id: str, row: dict[str, Any]) -> RuntimeOperationResult:
        return RuntimeOperationResult(
            result={"sessionId": session_id, "externalSessionId": row["external"]}
        )
