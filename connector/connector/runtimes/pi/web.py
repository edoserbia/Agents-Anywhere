"""A local, single-workspace browser console for the installed Pi CLI."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import signal
import tempfile
import webbrowser
from argparse import Namespace
from collections.abc import Mapping
from http import HTTPStatus
from importlib.resources import files
from pathlib import Path
from typing import Any
from uuid import uuid4

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import RuntimeProtocolError, RuntimeTimelineItem
from connector.runtime_protocol.host import RuntimeHostClient
from connector.runtimes.pi.provider import PiProvider

MAX_PROMPT = 16_000
MAX_ROWS = 200
MAX_ROW_TEXT = 16_000
ASSETS = {
    "/": ("index.html", "text/html"),
    "/chat.css": ("chat.css", "text/css"),
    "/chat.js": ("chat.js", "text/javascript"),
}


class BrowserHost(RuntimeHostClient):
    connector_id = "local-pi-web"

    def __init__(self, store: JsonKeyValueStore) -> None:
        self.store = store
        self.rows: dict[str, dict[str, Any]] = {}
        self.status: dict[str, Any] = {"status": "idle"}
        self.listeners: set[asyncio.Event] = set()

    @property
    def runtime_kv(self) -> JsonKeyValueStore:
        return self.store

    def add_row(self, row: dict[str, Any]) -> None:
        self.rows[row["id"]] = row
        if len(self.rows) > MAX_ROWS:
            self.rows.pop(next(iter(self.rows)))
        self.changed()

    def changed(self) -> None:
        for listener in self.listeners:
            listener.set()

    async def session_meta_upsert(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def session_capabilities_update(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def session_turn_ended(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def session_state_update(
        self,
        session_id: str,
        runtime: str,
        status: str | None = None,
        selections: Mapping[str, str | None] | None = None,
        external_session_id: str | None = None,
        *,
        error: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        self.status = {
            "status": status,
            "error": (error or {}).get("message"),
            "model": metadata,
        }
        self.changed()

    async def timeline_item_upsert(self, item: RuntimeTimelineItem) -> None:
        content = item.content
        text = content.get("text") or content.get("message") or ""
        args = content.get("command") or content.get("input") or ""
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False, indent=2)
        self.add_row(
            {
                "id": item.id,
                "type": item.type,
                "role": item.role,
                "kind": content.get("kind"),
                "status": item.status,
                "title": str(content.get("title") or "")[:200],
                "text": str(text)[:MAX_ROW_TEXT],
                "args": args[:MAX_ROW_TEXT],
                "output": str(content.get("output") or "")[:MAX_ROW_TEXT],
            }
        )


async def run_browser(args: Namespace, *, stop: asyncio.Event | None = None) -> None:
    workspace = Path(args.workspace).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError("Pi Web requires an existing workspace directory")
    if not 1024 <= args.port <= 65535:
        raise ValueError("Pi Web port must be between 1024 and 65535")
    origin = f"http://127.0.0.1:{args.port}"
    token = secrets.token_urlsafe(32)
    assets = files(__package__).joinpath("web_assets")
    loop = asyncio.get_running_loop()
    registered = []
    if stop is None:
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
                registered.append(sig)
            except (NotImplementedError, RuntimeError):  # Windows / non-main thread
                pass

    def http_request(ws: ServerConnection, request: Request) -> Response | None:
        # Exact Host prevents DNS rebinding. WebSocket serve also checks Origin.
        if request.headers.get_all("Host") != [f"127.0.0.1:{args.port}"]:
            return ws.respond(
                HTTPStatus.FORBIDDEN, "Pi Web is available only on localhost.\n"
            )
        if request.path == "/socket":
            return None
        asset = ASSETS.get(request.path)
        if asset is None:
            return ws.respond(HTTPStatus.NOT_FOUND, "Not found.\n")
        name, media_type = asset
        response = ws.respond(
            HTTPStatus.OK, assets.joinpath(name).read_text(encoding="utf-8")
        )
        del response.headers["Content-Type"]
        response.headers["Content-Type"] = f"{media_type}; charset=utf-8"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; "
            f"connect-src ws://127.0.0.1:{args.port}; base-uri 'none'; form-action 'none'"
        )
        return response

    try:
        with tempfile.TemporaryDirectory(prefix="aa-pi-web-") as directory:
            provider = PiProvider()
            config = await provider.validate_config(
                {"executablePath": args.executable_path}
            )
            host = BrowserHost(JsonKeyValueStore(Path(directory) / "sessions.json"))
            runtime = await provider.create_runtime(config, host)
            await runtime.start()
            session_id = uuid4().hex
            submitting = asyncio.Lock()

            async def send_state(ws: ServerConnection) -> None:
                changed = asyncio.Event()
                host.listeners.add(changed)
                changed.set()
                known: dict[str, dict[str, Any]] = {}
                try:
                    while True:
                        await changed.wait()
                        changed.clear()
                        rows = host.rows.copy()
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "state",
                                    "rows": [
                                        row
                                        for key, row in rows.items()
                                        if known.get(key) is not row
                                    ],
                                    "removed": list(known.keys() - rows.keys()),
                                    "cwd": str(workspace),
                                    **host.status,
                                }
                            )
                        )
                        known = rows
                finally:
                    host.listeners.discard(changed)

            async def chat(ws: ServerConnection) -> None:
                try:
                    async with asyncio.timeout(5):
                        supplied = await ws.recv()
                    if (
                        not isinstance(supplied, str)
                        or not re.fullmatch(r"[\w-]{43}", supplied, re.ASCII)
                        or not secrets.compare_digest(supplied, token)
                    ):
                        await ws.close(1008, "Open Pi Web from its local launcher.")
                        return
                except (TimeoutError, ConnectionClosed):
                    return
                sender = asyncio.create_task(send_state(ws))
                try:
                    async for data in ws:
                        try:
                            request = json.loads(data)
                            if not isinstance(request, dict):
                                raise TypeError()
                            if request.get("type") == "stop":
                                await runtime.interrupt_session(session_id)
                            elif request.get("type") == "prompt":
                                text = request.get("text")
                                if (
                                    not isinstance(text, str)
                                    or not text.strip()
                                    or len(text) > MAX_PROMPT
                                ):
                                    raise ValueError()
                                async with submitting:
                                    if host.status.get("status") in {
                                        "starting",
                                        "running",
                                    }:
                                        await ws.send(
                                            json.dumps(
                                                {
                                                    "type": "error",
                                                    "text": "Pi 正在处理另一条消息。",
                                                }
                                            )
                                        )
                                        continue
                                    host.status = {
                                        **host.status,
                                        "status": "starting",
                                        "error": None,
                                    }
                                    rid = uuid4().hex
                                    host.add_row(
                                        {
                                            "id": rid,
                                            "type": "message",
                                            "role": "user",
                                            "text": text,
                                        }
                                    )
                                    try:
                                        await runtime.create_and_start_session(
                                            session_id,
                                            text,
                                            cwd=str(workspace),
                                            client_message_id=rid,
                                        )
                                    except RuntimeProtocolError:
                                        host.status = {
                                            **host.status,
                                            "status": "error",
                                            "error": "未能启动 Pi。请检查本机 Pi 配置和工作目录。",
                                        }
                                        host.changed()
                            else:
                                raise ValueError()
                        except (TypeError, ValueError, RuntimeProtocolError):
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "error",
                                        "text": "操作未完成。请检查当前会话状态。",
                                    }
                                )
                            )
                except ConnectionClosed:
                    pass
                finally:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)

            try:
                async with serve(
                    chat,
                    "127.0.0.1",
                    args.port,
                    origins=[origin],
                    process_request=http_request,
                    max_size=MAX_PROMPT * 6 + 256,
                    compression=None,
                    server_header=None,
                ):
                    print(
                        f"Pi Web: {origin}/ (local workspace: {workspace})", flush=True
                    )
                    url = f"{origin}/#{token}"
                    if args.url_file:
                        # Used by headless verification or a trusted launcher in a private directory.
                        fd = os.open(
                            Path(args.url_file).expanduser(),
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                            0o600,
                        )
                        with os.fdopen(fd, "w", encoding="utf-8") as f:
                            f.write(url + "\n")
                    if not args.no_open:
                        await asyncio.to_thread(webbrowser.open, url)
                    await stop.wait()
            finally:
                await runtime.stop()
    finally:
        for sig in registered:
            loop.remove_signal_handler(sig)
