from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from connector.core.json_kv import JsonKeyValueStore
from connector.launch import LaunchTarget
from connector.runtime_protocol import RuntimeConfig, RuntimeInvalidRequestError
from connector.runtime_protocol.host import RuntimeHostClient
from connector.runtimes.pi.catalog import catalog_item, resolve_selection, selection_id
from connector.runtimes.pi.provider import PiProvider
from connector.runtimes.pi.rpc import PiRpc
from connector.runtimes.pi.runtime import PiRuntime
from connector.runtimes.pi.timeline import TurnTimeline

MODEL = {
    "provider": "provider-a",
    "id": "model",
    "name": "Model",
    "reasoning": True,
    "thinkingLevelMap": {"off": None, "max": "max", "medium": None},
}


def test_catalog_preserves_provider_and_pi_level_constraints() -> None:
    item = catalog_item(MODEL, ("provider-a", "model"))
    assert item is not None
    assert item.metadata["isDefault"]
    levels = {level.id: level.selection_id for level in item.reasoning_items}
    assert {"max", "high"} <= levels.keys()
    assert not {"off", "xhigh", "medium"} & levels.keys()
    other = {**MODEL, "provider": "provider-b"}
    assert resolve_selection([other, MODEL], levels["max"]) == (
        ("provider-a", "model"),
        "max",
    )
    assert resolve_selection([other], levels["max"]) is None


def test_delta_then_final_reuses_timeline_item() -> None:
    timeline = TurnTimeline("sess", "native", "turn", 0)
    timeline.accept({"type": "message_start", "message": {"role": "assistant"}})
    timeline.accept(
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "text_delta",
                "contentIndex": 0,
                "delta": "partial",
            },
        }
    )
    (first,) = timeline.drain()
    assert first.status == "inProgress"
    timeline.accept(
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "authoritative final"},
                ],
            },
        }
    )
    (final,) = timeline.drain()
    assert final.id == first.id and final.order_seq == first.order_seq
    assert final.revision > first.revision and final.status == "done"
    assert final.content["text"] == "authoritative final"


def test_provider_rejects_relative_command() -> None:
    with pytest.raises(RuntimeInvalidRequestError):
        asyncio.run(PiProvider().validate_config({"executablePath": "./pi"}))


class Host(RuntimeHostClient):
    connector_id = "pi-tests"
    session_state_update = AsyncMock()
    session_meta_upsert = AsyncMock()
    session_capabilities_update = AsyncMock()
    timeline_item_upsert = AsyncMock()
    session_turn_ended = AsyncMock()

    def __init__(self, root: Path) -> None:
        self.store = JsonKeyValueStore(root / "kv.json")

    @property
    def runtime_kv(self) -> JsonKeyValueStore:
        return self.store


class FakeRpc:
    def __init__(self, session_dir: str, native: str) -> None:
        self.path = Path(session_dir) / f"{native}.jsonl"
        self.native = native
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.thinking = "high"

    async def call(self, command: str, **fields: Any) -> dict[str, Any]:
        if command == "get_state":
            return {
                "model": MODEL,
                "sessionId": self.native,
                "sessionFile": str(self.path),
                "thinkingLevel": self.thinking,
            }
        if command == "get_available_models":
            return {"models": [MODEL]}
        if command == "get_available_thinking_levels":
            return {"levels": ["high", "max"]}
        if command == "set_thinking_level":
            self.thinking = fields["level"]
            return {}
        if command == "prompt":
            self.path.touch()
            return {"disposition": "started"}
        if command == "abort":
            await self.events.put({"type": "agent_settled", "aborted": True})
            return {}
        raise AssertionError(command)

    async def next_event(self) -> dict[str, Any]:
        return await self.events.get()

    async def close(self) -> None:
        pass


def test_waits_for_settled_resume_binding_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rpcs: list[FakeRpc] = []

    async def open_rpc(target: LaunchTarget, cwd: Path, *args: str) -> FakeRpc:
        assert cwd == tmp_path
        rpc = FakeRpc(args[1], args[3])
        rpcs.append(rpc)
        return rpc

    monkeypatch.setattr(PiRpc, "open", open_rpc)

    async def run() -> None:
        host = Host(tmp_path)
        host.session_turn_ended.reset_mock()
        config = RuntimeConfig("pi", 1, metadata={"cliVersion": "1.12.0"})
        target = LaunchTarget("test", "/pi")
        runtime = PiRuntime(config, host, target)
        await runtime.start()
        model = selection_id(("provider-a", "model"), "max")
        result = await runtime.create_and_start_session(
            "sess", "hi", cwd=str(tmp_path), selections={"model": model}
        )
        external = result.result["externalSessionId"]
        assert rpcs[0].thinking == "max"
        await rpcs[0].events.put({"type": "agent_end"})
        await asyncio.sleep(0)
        host.session_turn_ended.assert_not_awaited()
        task = runtime._runs["sess"].task
        assert task is not None
        await rpcs[0].events.put({"type": "agent_settled", "aborted": False})
        await asyncio.wait_for(task, 3)
        assert host.session_turn_ended.await_args.args[-1] == "completed"
        await runtime.stop()
        resumed = PiRuntime(config, host, target)
        await resumed.start()
        with pytest.raises(RuntimeInvalidRequestError, match="identity"):
            await resumed.start_turn("sess", "wrong-native-id", "follow-up")
        await resumed.start_turn("sess", external, "follow-up")
        assert rpcs[1].native == rpcs[0].native
        task = resumed._runs["sess"].task
        assert task is not None
        await resumed.interrupt_session("sess")
        await asyncio.wait_for(task, 3)
        assert host.session_turn_ended.await_args.args[-1] == "cancelled"
        await resumed.stop()

    asyncio.run(run())


def test_model_wait_retry_and_provider_failure_are_visible_without_leaking_errors() -> (
    None
):
    timeline = TurnTimeline("sess", "native", "turn", 0)
    timeline.accept({"type": "turn_start"})
    (waiting,) = timeline.drain()
    assert waiting.type == "tool" and waiting.status == "running"
    secret = "https://host.invalid/?key=fake-private-value"
    timeline.accept(
        {
            "type": "message_start",
            "message": {"role": "assistant", "stopReason": "error"},
        }
    )
    timeline.accept(
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": f"ECONNRESET {secret}",
            },
        }
    )
    timeline.accept(
        {
            "type": "auto_retry_start",
            "attempt": 1,
            "maxAttempts": 3,
            "errorMessage": f"ECONNRESET {secret}",
        }
    )
    failed, retry = timeline.drain()
    assert failed.id == waiting.id and failed.status == "failed"
    assert retry.status == "running" and "1/3" in retry.content["title"]
    assert "Check the network or proxy" in retry.content["output"]
    timeline.accept({"type": "auto_retry_end", "success": False})
    timeline.finish("failed")
    retry_end, error = timeline.drain()
    assert retry_end.id == retry.id and retry_end.status == "failed"
    assert error.type == "system" and error.content["kind"] == "error"
    assert secret not in repr((failed, retry, retry_end, error))


def test_tool_keeps_running_identity_and_partial_output() -> None:
    timeline = TurnTimeline("sess", "native", "turn", 0)
    base = {"toolCallId": "call", "toolName": "bash"}
    timeline.accept(
        {**base, "type": "tool_execution_start", "args": {"command": "echo check"}}
    )
    (running,) = timeline.drain()
    assert running.status == "running"
    timeline.accept(
        {
            **base,
            "type": "tool_execution_update",
            "partialResult": {"content": [{"type": "text", "text": "check"}]},
        }
    )
    (partial,) = timeline.drain()
    timeline.accept({**base, "type": "tool_execution_end", "result": {"content": []}})
    (final,) = timeline.drain()
    assert final.id == partial.id == running.id
    assert final.order_seq == partial.order_seq == running.order_seq
    assert final.revision > partial.revision > running.revision
    assert final.content["output"] == "check"
    assert final.content["command"] == "echo check" and final.status == "done"
