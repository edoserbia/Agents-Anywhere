from __future__ import annotations

import asyncio
import json
import os
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from connector.launch import LaunchTarget
from connector.runtime_protocol import RuntimeUnavailableError, RuntimeUpstreamError

WIRE_LIMIT = 16 * 1024 * 1024


def cli_env(target: LaunchTarget) -> dict[str, str]:
    # npm's Pi launcher may be an absolute nvm path but still use /usr/bin/env node.
    env = os.environ.copy()
    env["PATH"] = str(Path(target.path).parent) + os.pathsep + env.get("PATH", "")
    return env


class PiRpc:
    """One RPC process. Commands and unsolicited events share the same stream."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=4096)
        self.reader = asyncio.create_task(self._read())
        self._close_lock = asyncio.Lock()

    @classmethod
    async def open(cls, target: LaunchTarget, cwd: Path, *args: str) -> PiRpc:
        try:
            process = await asyncio.create_subprocess_exec(
                *target.command(
                    ("--mode", "rpc", "--no-approve", "--no-extensions", *args)
                ),
                cwd=cwd,
                env=cli_env(target),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                # Provider diagnostics may include secrets. Do not send them to the server.
                stderr=asyncio.subprocess.DEVNULL,
                limit=WIRE_LIMIT,
            )
        except OSError as exc:
            raise RuntimeUnavailableError(
                "Could not launch Pi Agent in the workspace"
            ) from exc
        return cls(process)

    async def call(self, command: str, **fields: Any) -> dict[str, Any]:
        if self.reader.done():
            raise RuntimeUpstreamError("Pi RPC disconnected")
        request_id = uuid4().hex
        reply = asyncio.get_running_loop().create_future()
        self.pending[request_id] = reply
        try:
            stdin = self.process.stdin
            assert stdin is not None
            stdin.write(
                (
                    json.dumps({"type": command, "id": request_id, **fields}) + "\n"
                ).encode()
            )
            async with asyncio.timeout(12):
                await stdin.drain()
                result = await reply
        except (ConnectionError, TimeoutError) as exc:
            raise RuntimeUpstreamError(f"Pi RPC did not respond to {command}") from exc
        finally:
            self.pending.pop(request_id, None)
            if not reply.done():
                reply.cancel()
            elif not reply.cancelled():
                reply.exception()
        if result.get("success") is not True:
            raise RuntimeUpstreamError(
                f"Pi rejected {command}; check the local Pi configuration"
            )
        data = result.get("data")
        return data if isinstance(data, dict) else {}

    async def next_event(self) -> dict[str, Any]:
        event = await self.events.get()
        if event is None:
            raise RuntimeUpstreamError("Pi RPC exited before the run settled")
        return event

    async def _read(self) -> None:
        stdout = self.process.stdout
        assert stdout is not None
        try:
            while line := await stdout.readline():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise TypeError("invalid Pi RPC record")
                if row.get("type") == "response":
                    request_id = row.get("id")
                    future = (
                        self.pending.get(request_id)
                        if isinstance(request_id, str)
                        else None
                    )
                    if future is not None and not future.done():
                        future.set_result(row)
                else:
                    self.events.put_nowait(row)
        except (ValueError, TypeError, OSError, asyncio.QueueFull):
            # Treat invalid framing and an overrun as a failed run, not as success.
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeUpstreamError("Pi RPC disconnected"))
            if self.events.full():
                self.events.get_nowait()
            self.events.put_nowait(None)

    async def close(self) -> None:
        async with self._close_lock:
            await self._close()

    async def _close(self) -> None:
        if self.process.stdin:
            self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), 2)
        except TimeoutError:
            with suppress(ProcessLookupError):
                self.process.kill()
            await self.process.wait()
        finally:
            self.reader.cancel()
            with suppress(asyncio.CancelledError):
                await self.reader
