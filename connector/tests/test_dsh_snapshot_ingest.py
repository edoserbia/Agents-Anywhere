from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from connector.server import ingest as ingest_module
from connector.server.ingest import ConnectorIngestClient


def _client():
    async def token(_force: bool) -> str:
        return "test-only"

    return ConnectorIngestClient(
        server_url="http://test",
        access_token_provider=token,
        http_client_getter=lambda: None,
        http_client_factory=lambda timeout: None,  # type: ignore[arg-type,return-value]
    )


def _item(item_id: str) -> dict[str, object]:
    return {
        "id": item_id,
        "sessionId": "session",
        "type": "message",
        "role": "assistant",
        "status": "done",
        "orderSeq": 1,
        "revision": 1,
        "content": {"text": "x" * 30},
        "source": {"runtime": "dsh"},
        "contentHash": "sha256:" + "0" * 64,
    }


def test_snapshot_is_paged_with_meta_on_the_first_timeline_sync(monkeypatch) -> None:
    async def exercise() -> None:
        client = _client()
        batches: list[list[dict[str, object]]] = []
        capture = AsyncMock(side_effect=lambda notices: batches.append(notices))
        client.ingest_notifications = capture  # type: ignore[method-assign]
        monkeypatch.setattr(ingest_module, "SNAPSHOT_PAGE_BYTES", 100)

        await client.ingest_snapshot(
            "dsh",
            "rti_phone",
            "session",
            {
                "externalSessionId": "native",
                "title": "Title",
                "cwd": "/repo",
                "lastActivityAt": "2026-12-15T00:00:00Z",
                "sourceState": {"availability": "available"},
            },
            [_item("a"), _item("b"), _item("c")],
        )

        assert len(batches) == 3
        first = batches[0]
        assert [notice["method"] for notice in first] == [
            "session.meta.upsert",
            "session.source.updated",
            "timeline.sync",
        ]
        assert first[0]["params"]["title"] == "Title"
        assert first[1]["params"]["availability"] == "available"
        assert first[2]["params"]["complete"] is True
        assert [item["id"] for item in first[2]["params"]["items"]] == ["a"]
        assert [notice["method"] for notice in batches[1]] == ["timeline.sync"]
        assert batches[1][0]["params"]["complete"] is False
        assert [item["id"] for item in batches[2][0]["params"]["items"]] == ["c"]

    asyncio.run(exercise())
