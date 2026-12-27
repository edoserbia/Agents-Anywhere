from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from connector.runtime_protocol import RuntimeTimelineItem
from connector.runtime_protocol.timeline import (
    MarkdownMessageContent,
    MessageTimelineItem,
    PlatformTimelineItem,
    ReasoningSystemContent,
    SystemTimelineItem,
    TimelineContent,
    TimelineSource,
    ToolCallContent,
    ToolTimelineItem,
)

CONTENT_LIMIT = 64 * 1024
ORDER_RANGE = 100_000


def _text(blocks: Any) -> str:
    if isinstance(blocks, str):
        return blocks[:CONTENT_LIMIT]
    if not isinstance(blocks, list):
        return ""
    return "\n".join(
        block["text"]
        for block in blocks
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    )[:CONTENT_LIMIT]


@dataclass
class Entry:
    index: int
    revision: int
    content: TimelineContent
    status: str


@dataclass
class TurnTimeline:
    session_id: str
    external_id: str
    turn_id: str
    order_base: int
    entries: dict[str, Entry] = field(default_factory=dict)
    dirty: dict[str, None] = field(default_factory=dict)
    message_number: int = 0
    blocks: dict[tuple[str, int], str] = field(default_factory=dict)
    model_failed: bool = False

    def put(self, key: str, content: TimelineContent, status: str) -> None:
        previous = self.entries.get(key)
        if previous is None and len(self.entries) >= ORDER_RANGE - 1:
            return
        if (
            previous is not None
            and previous.status == status
            and previous.content == content
        ):
            return
        self.entries[key] = Entry(
            previous.index if previous else len(self.entries) + 1,
            previous.revision + 1 if previous else 1,
            content,
            status,
        )
        self.dirty[key] = None

    def accept(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        message = event.get("message")
        if kind == "agent_start":
            self.model_failed = False  # Pi may retry a failed low-level run.
        elif (
            kind == "message_start"
            and isinstance(message, dict)
            and message.get("role") == "assistant"
        ):
            self.message_number += 1
            self.blocks.clear()
        elif kind == "message_update":
            update = event.get("assistantMessageEvent")
            if isinstance(update, dict):
                delta = update.get("delta")
                index = update.get("contentIndex")
                update_type = update.get("type")
                if (
                    isinstance(index, int)
                    and isinstance(delta, str)
                    and update_type in {"text_delta", "thinking_delta"}
                ):
                    block_kind = "text" if update_type == "text_delta" else "thinking"
                    key = block_kind, index
                    buf = (self.blocks.get(key, "") + delta)[:CONTENT_LIMIT]
                    self.blocks[key] = buf
                    self._message_block(block_kind, index, buf, "inProgress")
        elif (
            kind == "message_end"
            and isinstance(message, dict)
            and message.get("role") == "assistant"
        ):
            reason = message.get("stopReason")
            self.model_failed = reason == "error"
            blocks = message.get("content")
            if isinstance(blocks, list):
                for index, block in enumerate(blocks):
                    if not isinstance(block, dict):
                        continue
                    block_kind = block.get("type")
                    if (
                        block_kind in {"text", "thinking"}
                        and isinstance(text := block.get(block_kind), str)
                        and text
                    ):
                        self._message_block(
                            block_kind,
                            index,
                            text,
                            "failed" if self.model_failed else "done",
                        )
        elif kind in {
            "tool_execution_start",
            "tool_execution_update",
            "tool_execution_end",
        }:
            self._tool(event)

    def _message_block(self, kind: str, index: int, text: str, status: str) -> None:
        content_class = (
            MarkdownMessageContent if kind == "text" else ReasoningSystemContent
        )
        self.put(
            f"{self.message_number}:{kind}:{index}",
            content_class(text=text[:CONTENT_LIMIT]),
            status,
        )

    def _tool(self, event: dict[str, Any]) -> None:
        call_id = event.get("toolCallId")
        if not isinstance(call_id, str):
            return
        key = "tool:" + call_id
        tool = event.get("toolName")
        previous = self.entries.get(key)
        prior = (
            previous.content
            if previous is not None and isinstance(previous.content, ToolCallContent)
            else None
        )
        args = event.get("args")
        if (
            args is not None
            and len(serialized := json.dumps(args, ensure_ascii=False)) > CONTENT_LIMIT
        ):
            args = serialized[:CONTENT_LIMIT]
        final = event.get("type") == "tool_execution_end"
        result = event.get("result" if final else "partialResult")
        command = args.get("command") if isinstance(args, dict) else None
        self.put(
            key,
            ToolCallContent(
                title=tool
                if isinstance(tool, str)
                else (prior.title if prior else "Tool"),
                command=command[:CONTENT_LIMIT]
                if isinstance(command, str)
                else (prior.command if prior else None),
                input=args if args is not None else (prior.input if prior else None),
                output=_text(result.get("content"))
                if isinstance(result, dict)
                else (prior.output if prior else None),
            ),
            ("failed" if event.get("isError") else "done") if final else "running",
        )

    def finish(self, outcome: str) -> None:
        for key, entry in self.entries.items():
            if entry.status in {"running", "inProgress"}:
                self.put(
                    key, entry.content, "done" if outcome == "completed" else "failed"
                )

    def drain(self) -> list[RuntimeTimelineItem]:
        items: list[RuntimeTimelineItem] = []
        for key in self.dirty:
            entry = self.entries[key]
            item_type: type[PlatformTimelineItem]
            if isinstance(entry.content, MarkdownMessageContent):
                item_type, kind, role = MessageTimelineItem, "message", "assistant"
            elif isinstance(entry.content, ReasoningSystemContent):
                item_type, kind, role = SystemTimelineItem, "system", "assistant"
            else:
                item_type, kind, role = ToolTimelineItem, "tool", None
            items.append(
                item_type(
                    id=f"pi:{self.turn_id}:{entry.index}",
                    type=kind,
                    status=entry.status,
                    role=role,  # type: ignore[arg-type]
                    content=entry.content,
                    turn_id=self.turn_id,
                    revision=entry.revision,
                    source=TimelineSource(
                        runtime="pi",
                        external_session_id=self.external_id,
                        turn_id=self.turn_id,
                    ),
                ).to_platform_item(self.session_id, self.order_base + entry.index)
            )
        self.dirty.clear()
        return items
