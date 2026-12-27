from __future__ import annotations

import asyncio
import json
import stat
from argparse import Namespace
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from connector.runtimes.pi.provider import PiProvider
from connector.runtimes.pi.web import run_browser


def test_pi_web_requires_loopback_host_same_origin_and_private_url(
    tmp_path: Path,
    free_tcp_port: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeRuntime:
        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    async def validate(*args: object) -> None:
        pass

    async def create_runtime(*args: object) -> FakeRuntime:
        return FakeRuntime()

    monkeypatch.setattr(PiProvider, "validate_config", validate)
    monkeypatch.setattr(PiProvider, "create_runtime", create_runtime)

    async def exercise() -> None:
        url_file = tmp_path / "url"
        args = Namespace(
            workspace=tmp_path,
            port=free_tcp_port,
            executable_path="",
            no_open=True,
            url_file=url_file,
        )
        stop = asyncio.Event()
        server = asyncio.create_task(run_browser(args, stop=stop))
        try:
            async with asyncio.timeout(5):
                while not url_file.exists():
                    if server.done():
                        await server
                    await asyncio.sleep(0.01)
                assert stat.S_IMODE(url_file.stat().st_mode) == 0o600
                url = urlsplit(url_file.read_text().strip())
                origin = f"http://{url.netloc}"
                ws_url = f"ws://{url.netloc}/socket"
                async with httpx.AsyncClient(trust_env=False) as client:
                    assert (
                        await client.get(origin, headers={"Host": "foreign.test"})
                    ).status_code == 403
                    response = await client.get(origin + "/chat.js")
                    assert response.headers.get_list("content-type") == [
                        "text/javascript; charset=utf-8"
                    ]
                    assert (
                        "frame-ancestors 'none'"
                        in response.headers["content-security-policy"]
                    )
                with pytest.raises(InvalidStatus) as exc:
                    async with connect(
                        ws_url, proxy=None, origin="https://foreign.test"
                    ):
                        pytest.fail("foreign browser origin was accepted")
                assert exc.value.response.status_code == 403
                async with connect(ws_url, proxy=None, origin=origin) as ws:
                    await ws.send("a" * 43)
                    with pytest.raises(ConnectionClosed):
                        await ws.recv()
                    assert ws.close_code == 1008
                async with connect(ws_url, proxy=None, origin=origin) as ws:
                    await ws.send(url.fragment)
                    state = json.loads(await ws.recv())
                    assert state["status"] == "idle" and state["cwd"] == str(
                        tmp_path.resolve()
                    )
        finally:
            stop.set()
            await server

    asyncio.run(exercise())
