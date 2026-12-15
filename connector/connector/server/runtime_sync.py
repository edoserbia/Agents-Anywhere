from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from pydantic import ValidationError

from connector.core.config import ConnectorConfig
from connector.logging import logger
from connector.runtime_protocol import (
    AgentRuntime,
    RuntimeHostClient,
    RuntimeStatus,
    RuntimeSupervisor,
    RuntimeTimelineItem,
    RuntimeTimelineSnapshot,
    RuntimeUnavailableError,
    RuntimeUnsupportedError,
    SessionMeta,
    SessionNotice,
    SessionSourceObservation,
    SessionState,
)
from connector.server.errors import ConnectorNetworkError
from connector.server.runtime_host import _drop_none, _timeline_item_payload
from connector.server.runtime_rpc_payloads import session_notice_payload

NotificationSender = Callable[[str, dict[str, Any]], Awaitable[None]]
IngestNotificationSender = Callable[[list[dict[str, Any]]], Awaitable[None]]
PreferencesReader = Callable[[], dict[str, Any]]
SyncStateFlusher = Callable[[], Awaitable[bool]]
ACTIVE_SESSION_SYNC_SKIP_STATUSES: frozenset[RuntimeStatus] = frozenset(
    {"waiting", "pending", "running", "waiting_approval", "stopping"}
)
# Sessions attached through the Codex IPC follower stream their own timeline
# items, so the scanner must stay out of their way. Every other active session —
# a turn a CLI or the Codex app-server daemon is writing from another process —
# is only observable by reading it, and skipping that read is what froze its
# timeline for as long as the turn ran.
LIVE_STREAM_ATTACHMENTS: frozenset[str] = frozenset({"ipc"})
# A slow read must not be repeated at the same rate: the effective interval
# grows with the measured cost of the previous read.
ACTIVE_SYNC_READ_BACKOFF = 4.0
ACTIVE_SYNC_MIN_INTERVAL_SECONDS = 30.0
VALIDATION_ERROR_LOG_LIMIT = 5
# Recovery reads exist to reconcile deletions for sessions whose inventory
# marker did not change. Doing all of them in one startup pass turns a machine
# with a few hundred Codex threads into minutes of app-server reads, and a
# user's turn start queues behind them. Recover a bounded batch per cycle and
# let the next cycles finish the rest.
RECOVERY_SESSIONS_PER_CYCLE = 8


def _monotonic() -> float:
    """Clock for the active-session read schedule; tests replace it."""

    return time.monotonic()


class RuntimeSyncRunner:
    """Keeps runtime startup and background local-session sync out of the WS loop."""

    def __init__(
        self,
        config: ConnectorConfig,
        supervisor: RuntimeSupervisor,
        host: RuntimeHostClient,
        preferences_reader: PreferencesReader,
        send_notification: NotificationSender,
        ingest_notifications: IngestNotificationSender | None = None,
        flush_sync_state: SyncStateFlusher | None = None,
    ) -> None:
        self.config = config
        self.supervisor = supervisor
        self.host = host
        self.preferences_reader = preferences_reader
        self.send_notification = send_notification
        self.ingest_notifications = ingest_notifications
        self.flush_sync_state = flush_sync_state
        self._recovery_generation = 0
        self._recovered: dict[str, int] = {}
        self._recovered_sessions: set[tuple[str, str]] = set()
        self._last_preferences: dict[str, Any] | None = None
        self._last_active_session_updates: dict[
            str, tuple[SessionMeta, SessionState]
        ] = {}
        # session_id -> (monotonic started_at, read duration) of the last
        # timeline read taken while the session was active.
        self._active_sync_progress: dict[str, tuple[float, float]] = {}

    async def sync_existing_loop(self) -> None:
        if not self.config.sync_existing_on_connect:
            logger.info("existing session sync disabled")
            return
        logger.info(
            "existing session sync loop started interval_seconds={}",
            self.config.sync_interval_seconds,
        )
        while True:
            await self.sync_existing_once()
            await self.push_preferences_if_changed()
            await asyncio.sleep(self.config.sync_interval_seconds)

    async def reconnect_event_runtimes(self) -> None:
        self._recovery_generation += 1
        self._recovered_sessions.clear()
        self._last_active_session_updates.clear()
        for runtime_id in self.supervisor.runtimes:
            try:
                runtime = self.supervisor.resolve_runtime(runtime_id)
                if runtime.sync_mode == "events":
                    await runtime.resynchronize()
            except RuntimeUnavailableError as exc:
                if not self.runtime_stopped(runtime_id):
                    logger.info(
                        "runtime event recovery skipped runtime={} reason={}",
                        runtime_id,
                        exc,
                    )
            except Exception:  # noqa: BLE001
                logger.exception("runtime event recovery deferred runtime={}", runtime_id)

    async def sync_existing_once(self) -> None:
        # Runtimes sync concurrently. They are independent — a Codex session
        # read neither reads nor writes DSH state — and running them serially let
        # one slow runtime starve the others: a single Codex read was measured at
        # 61s, longer than the DSH bridge's entire 60s batch-ACK budget, so DSH
        # could not acknowledge its stream while Codex held the loop and the
        # bridge restarted it from the first batch indefinitely.
        runtimes = list(self.supervisor.runtimes)
        if runtimes:
            await asyncio.gather(
                *(self._sync_one_runtime(runtime_id) for runtime_id in runtimes),
                return_exceptions=True,
            )
        if self.flush_sync_state is not None:
            try:
                await self.flush_sync_state()
            except Exception:  # noqa: BLE001
                logger.exception("history scanner sync state flush failed")

    async def _sync_one_runtime(self, runtime_id: str) -> None:
        """Sync one runtime's sessions, isolated from the others' failures."""
        runtime_started_at = time.monotonic()
        recovery_generation = self._recovery_generation
        recover = self._recovered.get(runtime_id, 0) != recovery_generation
        failed = False
        try:
            runtime = self.supervisor.resolve_runtime(runtime_id)
            if runtime.sync_mode == "events":
                # Event-driven runtimes stream their own updates; the scanner
                # must not duplicate them.
                return
            logger.info(
                "existing session sync runtime started runtime={}", runtime_id
            )
            entry = self.supervisor.entry(runtime_id)
            await self.push_runtime_catalogs(runtime)
            inventory_scan_token: str | None = None
            runtime_type = entry.runtime_type
            scoped_runtime_id = entry.runtime_id
            if runtime.supports_complete_session_inventory():
                inventory_scan_token = secrets.token_hex(16)
                await self._ingest_scanner_notifications(
                    [
                        _inventory_begin_notification(
                            runtime_type,
                            scoped_runtime_id,
                            inventory_scan_token,
                        )
                    ]
                )
                try:
                    sessions = await runtime.list_complete_session_inventory(
                        page_size=100,
                        force=False,
                    )
                except Exception:
                    await self._ingest_scanner_notifications(
                        [
                            _inventory_complete_notification(
                                runtime_type,
                                scoped_runtime_id,
                                inventory_scan_token,
                                (),
                                complete=False,
                            )
                        ]
                    )
                    raise
            else:
                sessions = await runtime.list_sessions(limit=100, force=False)
            timeline_sync_count = sum(
                1 for session in sessions if session_requires_timeline_sync(session)
            )
            logger.info(
                "existing session sync runtime discovered runtime={} sessions={} timeline_syncs={}",
                runtime_id,
                len(sessions),
                timeline_sync_count,
            )
            recovery_budget = RECOVERY_SESSIONS_PER_CYCLE
            for session in sessions:
                try:
                    recovery_key = (runtime_id, session.session_id)
                    sync_meta = session.metadata.get("sync")
                    oversized = isinstance(sync_meta, dict) and bool(
                        sync_meta.get("oversized")
                    )
                    recover_session = (
                        recover
                        and not oversized
                        and recovery_budget > 0
                        and recovery_key not in self._recovered_sessions
                    )
                    if recover_session:
                        recovery_budget -= 1
                        session = replace(session, metadata={
                            **dict(session.metadata),
                            "sync": {"changed": True, "requires_timeline_sync": True},
                        })
                    completed = await self.sync_existing_session(
                        runtime, session, source_in_inventory=inventory_scan_token is not None,
                        recovering=recover_session,
                    )
                    if completed is False:
                        failed = True
                    elif recover_session and recovery_generation == self._recovery_generation:
                        self._recovered_sessions.add(recovery_key)
                except ConnectorNetworkError as exc:
                    logger.warning(
                        "existing session sync network failure runtime={} session_id={} external_session_id={} error={}",
                        session.runtime,
                        session.session_id,
                        session.external_session_id,
                        exc,
                    )
                    failed = True
                    continue
                except ValidationError as exc:
                    logger.error(
                        "existing session sync validation failed runtime={} session_id={} external_session_id={} validation_errors={} details={}",
                        session.runtime,
                        session.session_id,
                        session.external_session_id,
                        exc.error_count(),
                        validation_error_summary(exc),
                    )
                    failed = True
                    continue
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "existing session sync failed runtime={} session_id={} external_session_id={}",
                        session.runtime,
                        session.session_id,
                        session.external_session_id,
                    )
                    failed = True
                    continue
            if inventory_scan_token is not None:
                await self._ingest_scanner_notifications(
                    [
                        _inventory_complete_notification(
                            runtime_type,
                            scoped_runtime_id,
                            inventory_scan_token,
                            sessions,
                            complete=True,
                        )
                    ]
                )
            if not failed:
                self._recovered[runtime_id] = recovery_generation
            logger.info(
                "existing session sync runtime completed runtime={} sessions={} elapsed_ms={:.1f}",
                runtime_id,
                len(sessions),
                (time.monotonic() - runtime_started_at) * 1000,
            )
        except RuntimeUnavailableError:
            if self.runtime_has_config(runtime_id):
                logger.info(
                    "existing session sync runtime unavailable runtime={}",
                    runtime_id,
                )
            return
        except ConnectorNetworkError as exc:
            logger.warning(
                "existing {} session sync network failure error={}",
                runtime_id,
                exc,
            )
        except TimeoutError:
            logger.warning("existing {} session sync timed out", runtime_id)
        except Exception:  # noqa: BLE001
            logger.exception("existing {} session sync failed", runtime_id)

    async def sync_existing_session(
        self,
        runtime: AgentRuntime,
        session: SessionMeta,
        *,
        source_in_inventory: bool = False,
        recovering: bool = False,
    ) -> bool | None:
        """Publish one discovered session and any required fresh timeline.

        Side effects:
        - upserts new or changed session meta to the platform
        - when the runtime marks the session as changed, reads and pushes its
          timeline snapshot, current state, and active notices
        - publishes an active session's meta and state once per distinct update
        """
        if not session_requires_timeline_sync(session):
            if session_sync_changed(session) is False:
                if session.source_state is not None and not source_in_inventory:
                    await self.host.session_source_update(
                        SessionSourceObservation(
                            session_id=session.session_id,
                            external_session_id=session.external_session_id,
                            runtime=session.runtime,
                            runtime_id=session.runtime_id,
                            state=session.source_state,
                        )
                    )
                return
            await self._ingest_scanner_notifications(
                [_session_meta_notification(session)]
            )
            return
        logger.info(
            "existing session timeline sync started runtime={} session_id={} external_session_id={}",
            session.runtime,
            session.session_id,
            session.external_session_id,
        )
        read_elapsed_ms = 0.0
        publish_elapsed_ms = 0.0
        synced_items = 0
        state = await runtime.get_session_state(
            session.session_id,
            session.external_session_id,
        )
        active = state is not None and state.status in ACTIVE_SESSION_SYNC_SKIP_STATUSES
        if active and not recovering:
            if not self._active_session_needs_sync(session, state):
                active_update = (session, state)
                if (
                    self._last_active_session_updates.get(session.session_id)
                    == active_update
                ):
                    logger.debug(
                        "existing session sync suppressed unchanged active session runtime={} session_id={} status={}",
                        session.runtime,
                        session.session_id,
                        state.status,
                    )
                    return
                await self._ingest_scanner_notifications(
                    [
                        _session_meta_notification(session),
                        _session_state_notification(state),
                    ]
                )
                self._last_active_session_updates[session.session_id] = active_update
                logger.info(
                    "existing session sync deferred active session runtime={} session_id={} status={}",
                    session.runtime,
                    session.session_id,
                    state.status,
                )
                return
            logger.info(
                "existing session timeline sync for active session without live stream runtime={} session_id={} status={}",
                session.runtime,
                session.session_id,
                state.status,
            )
        self._last_active_session_updates.pop(session.session_id, None)
        active_read_started = _monotonic()
        read_started_at = time.monotonic()
        prepared = await runtime.prepare_session_timeline_sync(
            session.session_id,
            session.external_session_id,
        )
        snapshot: RuntimeTimelineSnapshot | None = None
        if prepared is not None:
            read_elapsed_ms = (time.monotonic() - read_started_at) * 1000
            snapshot = prepared.snapshot
            synced_items = len(snapshot.items) if snapshot is not None else 0
        else:
            read_started_at = time.monotonic()
            snapshot = await runtime.get_session_snapshot(
                session.session_id,
                session.external_session_id,
            )
            read_elapsed_ms = (time.monotonic() - read_started_at) * 1000
            synced_items = len(snapshot.items)
            logger.info(
                "existing session timeline sync read runtime={} session_id={} items={} complete={} elapsed_ms={:.1f}",
                snapshot.runtime,
                snapshot.session_id,
                synced_items,
                snapshot.complete,
                read_elapsed_ms,
            )
        deferred_replacement = recovering and active and snapshot is not None and snapshot.complete
        if active and snapshot is not None:
            # A turn that is still running can keep adding items: an active
            # read is never the final timeline, so it must not replace one.
            snapshot = replace(snapshot, complete=False)
        notices = await runtime.get_session_notices(
            session.session_id,
            session.external_session_id,
        )
        notifications = [_session_meta_notification(session)]
        if snapshot is not None:
            notifications.append(
                _timeline_sync_notification(
                    snapshot,
                    fallback_item_time=session.ordering_time,
                )
            )
        if state is not None:
            notifications.append(_session_state_notification(state))
        notifications.extend(_notice_notification(notice) for notice in notices)
        publish_started_at = time.monotonic()
        await self._ingest_scanner_notifications(notifications)
        publish_elapsed_ms = (time.monotonic() - publish_started_at) * 1000
        if prepared is not None and prepared.commit is not None and not deferred_replacement:
            await prepared.commit()
        if publish_elapsed_ms >= 250 or synced_items >= 100:
            logger.info(
                "existing session timeline sync published runtime={} session_id={} items={} elapsed_ms={:.1f}",
                session.runtime,
                session.session_id,
                synced_items,
                publish_elapsed_ms,
            )
        logger.info(
            "existing session sync completed runtime={} session_id={} items={} notices={} read_elapsed_ms={:.1f} publish_elapsed_ms={:.1f}",
            session.runtime,
            session.session_id,
            synced_items,
            len(notices),
            read_elapsed_ms,
            publish_elapsed_ms,
        )
        # Keep this recovery generation pending until deletion reconciliation is
        # safe; otherwise an unchanged inventory marker could suppress its retry.
        if active:
            # Remember what this read cost, so the next active read waits longer
            # for a timeline that is expensive to project.
            self._active_sync_progress[session.session_id] = (
                active_read_started,
                max(read_elapsed_ms / 1000.0, 0.0),
            )
        return not deferred_replacement

    def _active_session_needs_sync(
        self,
        session: SessionMeta,
        state: SessionState | None,
    ) -> bool:
        """Whether an active session still has to be read because nothing streams it.

        An active session that the IPC follower projects has a live item stream;
        reading it again would duplicate what already arrived. Every other active
        session is only observable through a read, so leaving it unread keeps its
        timeline frozen for as long as the turn runs.

        Side effects:
        - records the first observation of an active session without reading it:
          recovery reads the timeline right after a restart, and repeating that
          read immediately would double the cost of every startup
        """

        attachment = (
            state.metadata.get("attachment") if state is not None else None
        )
        if attachment in LIVE_STREAM_ATTACHMENTS:
            return False
        interval = self.config.active_session_sync_interval_seconds
        if interval <= 0:
            return False
        now = _monotonic()
        progress = self._active_sync_progress.get(session.session_id)
        if progress is None:
            self._active_sync_progress[session.session_id] = (now, 0.0)
            return False
        started_at, read_seconds = progress
        effective = max(
            ACTIVE_SYNC_MIN_INTERVAL_SECONDS,
            interval,
            read_seconds * ACTIVE_SYNC_READ_BACKOFF,
        )
        return now - started_at >= effective

    async def _ingest_scanner_notifications(
        self,
        notifications: list[dict[str, Any]],
    ) -> None:
        if self.ingest_notifications is not None:
            await self.ingest_notifications(notifications)
            return
        for notification in notifications:
            await self.send_notification(
                notification["method"],
                notification["params"],
            )

    async def push_runtime_catalogs(
        self,
        runtime: AgentRuntime,
    ) -> None:
        """Read and publish runtime-level catalogs before session sync.

        Side effects:
        - reads model and permission catalogs from the runtime
        - sends catalog updates through the runtime host when available
        """

        try:
            model_catalog = await runtime.list_model_catalog(query=None, limit=200)
            await self.host.model_catalog_update(model_catalog)
        except RuntimeUnsupportedError:
            pass
        try:
            permission_catalog = await runtime.list_permission_catalog(
                query=None, limit=200
            )
            await self.host.permission_catalog_update(permission_catalog)
        except RuntimeUnsupportedError:
            pass

    async def push_preferences_if_changed(self) -> None:
        try:
            current = self.preferences_reader()
        except Exception:  # noqa: BLE001
            logger.exception("reading local preferences failed")
            return
        if not isinstance(current, dict):
            return
        # readAt is a per-call timestamp — strip it before diffing so we don't
        # push an "update" every cycle when nothing actually changed.
        if _preferences_signature(current) == _preferences_signature(
            self._last_preferences or {}
        ):
            return
        self._last_preferences = current
        await self.send_notification("connector.preferencesUpdated", current)

    def runtime_has_config(self, runtime_id: str) -> bool:
        entry = self.supervisor.entry(runtime_id)
        return entry.config is not None

    def runtime_stopped(self, runtime_id: str) -> bool:
        # The supervisor keeps stopped (and server-deleted) instances registered
        # so they can be restarted; their absence is intentional, not a failure.
        return self.supervisor.entry(runtime_id).status == "stopped"


def validation_error_summary(error: ValidationError) -> str:
    details = error.errors(
        include_url=False,
        include_context=False,
        include_input=False,
    )
    summarized: list[str] = []
    for detail in details[:VALIDATION_ERROR_LOG_LIMIT]:
        location = ".".join(str(part) for part in detail.get("loc", ())) or "<root>"
        message = str(detail.get("msg") or "validation failed")
        error_type = str(detail.get("type") or "validation_error")
        summarized.append(f"{location}: {message} [{error_type}]")
    remaining = len(details) - len(summarized)
    if remaining > 0:
        summarized.append(f"... {remaining} more")
    return "; ".join(summarized)


def _preferences_signature(prefs: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
    """Stable signature ignoring volatile `readAt`.

    Lets us detect real user-driven changes instead of re-pushing every poll
    cycle.
    """
    return tuple(sorted((k, v) for k, v in prefs.items() if k != "readAt"))


def session_requires_timeline_sync(session: SessionMeta) -> bool:
    sync = session.metadata.get("sync")
    if not isinstance(sync, dict):
        return False
    return sync.get("requires_timeline_sync") is True


def session_sync_changed(session: SessionMeta) -> bool | None:
    sync = session.metadata.get("sync")
    if not isinstance(sync, dict):
        return None
    changed = sync.get("changed")
    return changed if isinstance(changed, bool) else None


def _session_meta_notification(session: SessionMeta) -> dict[str, Any]:
    return {
        "method": "session.meta.upsert",
        "params": _drop_none(
            {
                "sessionId": session.session_id,
                "runtime": session.runtime,
                "runtimeId": session.runtime_id,
                "externalSessionId": session.external_session_id,
                "title": session.title,
                "cwd": session.cwd,
                "lastActivityAt": session.ordering_time,
                "sourceObservedAt": (
                    session.source_state.observed_at
                    if session.source_state is not None
                    else None
                ),
                "sourceState": (
                    {
                        "availability": session.source_state.availability,
                        "reason": session.source_state.reason,
                        "observedAt": session.source_state.observed_at,
                        "observationOrigin": session.source_state.observation_origin,
                    }
                    if session.source_state is not None
                    else None
                ),
                "metadata": dict(session.metadata),
            }
        ),
    }


def _inventory_begin_notification(
    runtime_type: str,
    runtime_id: str,
    scan_token: str,
) -> dict[str, Any]:
    return {
        "method": "session.inventory.begin",
        "params": {
            "runtime": runtime_type,
            "runtimeId": runtime_id,
            "scanToken": scan_token,
        },
    }


def _inventory_complete_notification(
    runtime_type: str,
    runtime_id: str,
    scan_token: str,
    sessions: tuple[SessionMeta, ...],
    *,
    complete: bool,
) -> dict[str, Any]:
    return {
        "method": "session.inventory.complete",
        "params": {
            "runtime": runtime_type,
            "runtimeId": runtime_id,
            "scanToken": scan_token,
            "complete": complete,
            "sessions": [
                _drop_none(
                    {
                        "sessionId": session.session_id,
                        "externalSessionId": session.external_session_id,
                        "sourceState": _inventory_source_state(session),
                    }
                )
                for session in sessions
            ],
        },
    }


def _inventory_source_state(session: SessionMeta) -> str | dict[str, Any]:
    if session.source_state is not None:
        return _drop_none(
            {
                "availability": session.source_state.availability,
                "reason": session.source_state.reason,
                "observedAt": session.source_state.observed_at,
                "observationOrigin": session.source_state.observation_origin,
            }
        )
    metadata = session.metadata
    if any(
        metadata.get(key) is True
        for key in (
            "hidden",
            "localArchived",
            "local_archived",
            "localDeleted",
            "local_deleted",
        )
    ):
        return "hidden"
    if metadata.get("resumeSupported") is False or metadata.get("resumable") is False:
        return "hidden"
    local_state = metadata.get("localState") or metadata.get("local_state")
    return (
        "hidden" if local_state in {"archived", "deleted", "unresumable"} else "visible"
    )


def _timeline_sync_notification(
    snapshot: RuntimeTimelineSnapshot,
    fallback_item_time: str | None = None,
) -> dict[str, Any]:
    server_items = tuple(
        item for item in snapshot.items if item.type not in {"turn.start", "turn.end"}
    )
    return {
        "method": "timeline.sync",
        "params": _drop_none(
            {
                "sessionId": snapshot.session_id,
                "runtime": snapshot.runtime,
                "runtimeId": snapshot.runtime_id,
                "externalSessionId": snapshot.external_session_id,
                "items": [
                    _runtime_timeline_item_payload(
                        item,
                        fallback_time=fallback_item_time,
                    )
                    for item in server_items
                ],
                "complete": snapshot.complete,
                "metadata": dict(snapshot.metadata),
            }
        ),
    }


def _runtime_timeline_item_payload(
    item: RuntimeTimelineItem,
    fallback_time: str | None = None,
) -> dict[str, Any]:
    payload = _timeline_item_payload(item)
    if fallback_time is not None:
        payload.setdefault("createdAt", fallback_time)
        payload.setdefault("updatedAt", fallback_time)
    return payload


def _session_state_notification(state: SessionState) -> dict[str, Any]:
    return {
        "method": "session.state.updated",
        "params": _drop_none(
            {
                "sessionId": state.session_id,
                "runtime": state.runtime,
                "runtimeId": state.runtime_id,
                "externalSessionId": state.external_session_id,
                "status": state.status,
                "statusReason": state.status_reason,
                "error": dict(state.error) if state.error is not None else None,
                "selections": dict(state.selections),
                "metadata": dict(state.metadata),
            }
        ),
    }


def _notice_notification(notice: SessionNotice) -> dict[str, Any]:
    return {"method": "notice.upsert", "params": session_notice_payload(notice)}
