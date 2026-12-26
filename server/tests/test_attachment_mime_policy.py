import asyncio

import pytest

from agent_server.services.session_run import SessionRunConflictError, SessionRunService


class RuntimeRpc:
    def __init__(self, metadata):
        self.metadata = metadata

    async def request(self, connector_id, method, params, *, timeout):
        assert connector_id == "connector"
        assert method == "runtime.capabilities"
        assert params == {"runtime": "dsh", "runtimeId": "instance"}
        return {"capabilitySet": {"revision": 1, "capabilities": [{
            "capabilityId": "runtime.attachment", "runtime": "dsh", "scope": "runtime",
            "runtimeId": "instance", "supported": True, "available": True,
            "allowed": True, "metadata": self.metadata,
        }]}}


def test_runtime_attachment_gate_uses_mime_metadata():
    async def run():
        service = SessionRunService(None, RuntimeRpc({"allowedMimeTypes": ["image/png", "image/jpeg", "image/webp", "image/gif"]}), None)
        await service._require_runtime_capability("connector", "dsh", "instance", "runtime.attachment",
                                                  attachment_media_types=["image/png", "IMAGE/JPEG"])
        for mime in ["application/pdf", "image/svg+xml", "image/avif", "application/octet-stream"]:
            with pytest.raises(SessionRunConflictError, match="attachment type is not supported"):
                await service._require_runtime_capability("connector", "dsh", "instance", "runtime.attachment",
                                                          attachment_media_types=[mime])
    asyncio.run(run())


@pytest.mark.parametrize("metadata, permitted", [({}, True), ({"allowedMimeTypes": []}, False), ({"allowedMimeTypes": None}, False), ({"allowedMimeTypes": ["image/*"]}, False)])
def test_missing_policy_is_compatible_but_empty_or_invalid_policy_refuses(metadata, permitted):
    async def run():
        service = SessionRunService(None, RuntimeRpc(metadata), None)
        request = service._require_runtime_capability("connector", "dsh", "instance", "runtime.attachment",
                                                      attachment_media_types=["application/pdf"])
        if permitted:
            await request
        else:
            with pytest.raises(SessionRunConflictError):
                await request
    asyncio.run(run())
