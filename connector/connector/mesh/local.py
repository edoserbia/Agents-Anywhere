"""The local MeshCall router that the DSH plugin connects to.

The desktop app keeps its existing JSON-RPC control channel. The DSH plugin,
however, discovers a Connector through ``~/.agents-anywhere/dsh-bridge/connector.json``
and serves ``aa.dsh.v2.Bridge`` on the Connector's local router. That router is
independent of the control channel, so it can run beside it without changing
how the desktop drives the Connector.
"""

from __future__ import annotations

from contextlib import suppress
from typing import Any

from connector.logging import install_rpc_log_sink, logger


class LocalBridgeRuntime:
    """Own the process-wide router, DSH sync service and runtime log service."""

    def __init__(self) -> None:
        self._hub: Any = None
        self._logs: Any = None
        self._sink: Any = None

    async def start(self) -> None:
        from connector.core import runtime_owner
        from connector.mesh.hub import LocalHub, set_local_hub
        from connector.mesh.logs import LogsService, open_log_hub
        from connector.runtimes.dsh.bridge.host import host_for

        self._logs = open_log_hub(
            runtime_owner.system_home() / ".agents-anywhere" / "logs"
        )
        self._sink = install_rpc_log_sink(self._logs.notify)
        hub = LocalHub()
        self._hub = hub
        set_local_hub(hub)
        try:
            await hub.start()
            dsh_host = host_for(hub)
            # MeshCall freezes its service list once serving starts, so the DSH
            # service and logs are mounted together before advertising either.
            await hub.mount(dsh_host.service(), LogsService(self._logs))
            dsh_host.publish()
        except Exception as exc:  # noqa: BLE001 - control still works without DSH
            logger.warning(
                "local DSH bridge unavailable; continuing without it error_type={} error={}",
                type(exc).__name__,
                exc,
            )
            # A serving Router without the DSH service can never mount it
            # later. Leave no half-started router behind so the DSH runtime's
            # own first-use path can create and publish one.
            with suppress(Exception):
                await hub.stop()
            set_local_hub(None)
            self._hub = None

    async def stop(self) -> None:
        from connector.mesh.hub import set_local_hub

        hub, self._hub = self._hub, None
        if hub is not None:
            try:
                await hub.stop()
            finally:
                set_local_hub(None)
        sink, self._sink = self._sink, None
        if sink is not None:
            await sink.close()
        logs, self._logs = self._logs, None
        if logs is not None:
            logs.close()
