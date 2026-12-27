from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from connector.launch import (
    LaunchTarget,
    command_name,
    expand_vars,
    launch_target,
    path_exists_for_launch,
)
from connector.runtime_protocol import (
    RuntimeConfig,
    RuntimeConfigSchema,
    RuntimeInvalidRequestError,
    RuntimeProvider,
    RuntimeTypeDescriptor,
    RuntimeUnavailableError,
)
from connector.runtime_protocol.host import RuntimeHostClient
from connector.runtimes.pi.rpc import cli_env
from connector.runtimes.pi.runtime import PiRuntime

RUNTIME = "pi"
MIN_VERSION = (1, 12, 0)
FEATURES = {
    "createAndStartSession": True,
    "startTurn": True,
    "interruptTurn": True,
    "modelCatalog": True,
    "sessionState": True,
}


class PiProvider(RuntimeProvider):
    runtime_type = RUNTIME
    display_name = "Pi Agent"
    description = "Run Pi coding agent in a local workspace"
    implementation_type = "local-cli"

    def __init__(self) -> None:
        self._path = ""

    async def get_config_schema(self) -> RuntimeConfigSchema:
        return RuntimeConfigSchema(
            runtime=RUNTIME,
            revision=1,
            schema={
                "type": "object",
                "properties": {
                    "executablePath": {"type": "string", "title": "Pi executable path"},
                },
                "additionalProperties": False,
            },
            ui_schema={"executablePath": {"component": "path"}},
            defaults={"executablePath": ""},
        )

    async def discover(self) -> RuntimeTypeDescriptor:
        try:
            target, version = await probe(self._path)
        except RuntimeUnavailableError as exc:
            return RuntimeTypeDescriptor(
                runtime_type=RUNTIME,
                display_name=self.display_name,
                description=self.description,
                implementation_type=self.implementation_type,
                available=False,
                reason=str(exc),
                capabilities=FEATURES,
                config_schema=await self.get_config_schema(),
            )
        return RuntimeTypeDescriptor(
            runtime_type=RUNTIME,
            display_name=self.display_name,
            description=self.description,
            implementation_type=self.implementation_type,
            available=True,
            capabilities=FEATURES,
            config_schema=await self.get_config_schema(),
            metadata={"cliVersion": version, "executablePath": target.path},
        )

    async def validate_config(self, values: Mapping[str, Any]) -> RuntimeConfig:
        path = values.get("executablePath", "")
        if (
            set(values) - {"executablePath"}
            or not isinstance(path, str)
            or "\0" in path
        ):
            raise RuntimeInvalidRequestError(
                "Pi config accepts only an executablePath string"
            )
        path = path.strip()
        if path and not Path(expand_vars(path)).is_absolute():
            raise RuntimeInvalidRequestError("Pi executablePath must be absolute")
        target, version = await probe(path)
        self._path = path
        return RuntimeConfig(
            runtime=RUNTIME,
            revision=1,
            values={"executablePath": path},
            metadata={"cliVersion": version, "executablePath": target.path},
        )

    async def create_runtime(
        self, config: RuntimeConfig, host: RuntimeHostClient
    ) -> PiRuntime:
        target = launch_target("pi", str(config.metadata["executablePath"]))
        return PiRuntime(config, host, target)


async def probe(path: str) -> tuple[LaunchTarget, str]:
    target = (
        launch_target("configured", expand_vars(path)) if path else command_name("pi")
    )
    if target is None or not path_exists_for_launch(target.path):
        raise RuntimeUnavailableError(
            "Install Pi Agent >= 1.12.0 or set its executable path"
        )
    # Preserve npm's symlink location: the matching Node is often in the same bin directory.
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *target.command(("--version",)),
            env=cli_env(target),
            cwd=Path.home(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), 5)
    except (OSError, TimeoutError) as exc:
        raise RuntimeUnavailableError(
            "Pi --version failed; check Pi and Node on the local device"
        ) from exc
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
    match = re.fullmatch(rb"v?(\d+)\.(\d+)\.(\d+)\s*", stdout.strip())
    if (
        proc.returncode
        or not match
        or tuple(int(part) for part in match.groups()) < MIN_VERSION
    ):
        raise RuntimeUnavailableError(
            "Pi Agent 1.12.0 or a newer stable release is required"
        )
    return target, stdout.decode().strip()
