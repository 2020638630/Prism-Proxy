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


def test_fixed_contract():
    schema = gateway.app.openapi()
    paths = schema["paths"]
    expected = {
        "/": "get",
        "/chat": "get",
        "/dashboard": "get",
        "/healthz": "get",
        "/local/budget-settings": "get put",
        "/local/gateway-settings": "get",
        "/local/gateway-settings/default-model": "put",
        "/local/gateway-settings/proxy-key": "delete put",
        "/local/mcp-servers": "get",
        "/local/mcp-servers/{name}": "delete put",
        "/local/mcp-servers/{name}/{action}": "post",
        "/local/model-prices": "get put",
        "/local/pi-workspace": "get",
        "/local/pi-workspace/browse": "get",
        "/local/provider-settings": "get",
        "/local/provider-settings/custom": "post",
        "/local/provider-settings/custom/{name}": "delete put",
        "/local/provider-settings/{name}": "put",
        "/local/provider-settings/{name}/fetch-models": "post",
        "/local/provider-settings/{name}/key": "delete put",
        "/local/provider-settings/{name}/models": "put",
        "/model-settings": "get",
        "/settings": "get",
        "/stats": "get",
        "/v1/agent/approvals/{identifier}": "post",
        "/v1/agent/changes/{identifier}": "post",
        "/v1/agent/chat": "post",
        "/v1/agent/plans": "post",
        "/v1/agent/plans/{plan_id}": "get",
        "/v1/agent/plans/{plan_id}/cancel": "post",
        "/v1/agent/plans/{plan_id}/execute": "post",
        "/v1/agent/plans/{plan_id}/revise": "post",
        "/v1/agent/sessions": "get",
        "/v1/agent/sessions/archived": "delete get",
        "/v1/agent/sessions/archived/{session_id}": "delete",
        "/v1/agent/sessions/archived/{session_id}/restore": "post",
        "/v1/agent/sessions/search": "get",
        "/v1/agent/sessions/{session_id}": "delete get patch",
        "/v1/agent/sessions/{session_id}/compact": "post",
        "/v1/agent/sessions/{session_id}/fork": "post",
        "/v1/agent/sessions/{session_id}/turns/{turn_id}/rollback": "post",
        "/v1/agent/undo/{undo_id}": "post",
        "/v1/agent/workspace": "post",
        "/v1/chat/completions": "post",
        "/v1/images/generations": "post",
        "/v1/messages": "post",
        "/v1/models": "get",
        "/v1/models/{model_id}": "get",
        "/v1/tool-recovery/advice": "post",
    }
    assert {
        path: " ".join(sorted(methods)) for path, methods in paths.items()
    } == expected
    for path, model in {
        "/v1/agent/chat": "PiRequest",
        "/v1/agent/plans/{plan_id}/execute": "Action",
        "/v1/chat/completions": "ChatRequest",
    }.items():
        operation = paths[path]["post"]
        body = operation["requestBody"]
        assert body["required"] is True
        assert (
            body["content"]["application/json"]["schema"]["$ref"]
            == f"#/components/schemas/{model}"
        )
        assert set(operation["responses"]) == {"200", "422"}
    models = schema["components"]["schemas"]
    assert set(models["PiRequest"]["required"]) == {"model", "session_id"}
    assert set(models["Action"]["required"]) == {"session_id", "revision"}
    assert models["Action"]["properties"]["revision"]["minimum"] == 1
    assert (
        models["PiRequest"]["properties"]["workspace_permission"]["default"]
        == "read_only"
    )
