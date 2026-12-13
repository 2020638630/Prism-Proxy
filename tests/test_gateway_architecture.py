"""Regression checks for the HTTP composition and event boundaries."""

import logging

import anyio
import pytest

import prism_gateway as gateway
from agent_events import Signal, as_sse


def test_app_factory_preserves_schema_and_order_without_restarting_services(
    monkeypatch,
):
    def unexpected(*args, **kwargs):
        pytest.fail("creating an ASGI app must not repeat process initialization")

    monkeypatch.setattr(gateway.gateway_bootstrap, "initialize_runtime", unexpected)
    monkeypatch.setattr(gateway.USAGE, "touch_alive", unexpected)
    handlers = tuple(logging.getLogger().handlers)
    other = gateway.create_app()

    assert other is not gateway.app
    assert other.openapi() == gateway.app.openapi()
    assert tuple(logging.getLogger().handlers) == handlers
    assert other.state.services().usage is gateway.USAGE
    assert other.state.services().sessions is gateway.SESSIONS
    assert other.state.services().settings is gateway.GATEWAY_SETTINGS
    paths = [r.path for r in other.routes]
    assert paths == [r.path for r in gateway.app.routes]
    base = "/v1/agent/sessions/"
    for path in ("search", "archived"):
        assert paths.index(base + path) < paths.index(base + "{session_id}")


@pytest.mark.parametrize("close_after_heartbeat", [True, False])
def test_sse_wire_format_and_generator_cleanup(close_after_heartbeat):
    closed = []

    async def source():
        try:
            yield {"text": "换行\n内容"}
            yield Signal.APPROVAL_HEARTBEAT
            yield Signal.DONE
            pytest.fail("consumed data after completion")
        finally:
            closed.append(True)

    async def run():
        stream = as_sse(source())
        assert await anext(stream) == 'data: {"text": "换行\\n内容"}\n\n'
        assert await anext(stream) == ": waiting for approval\n\n"
        if close_after_heartbeat:
            await stream.aclose()
        else:
            assert [s async for s in stream] == ["data: [DONE]\n\n"]
        assert closed == [True]

    anyio.run(run)
