import json
from pathlib import Path
import sys
from uuid import uuid4

import anyio
import pytest

from agent_sessions import AgentSessionStore
import mcp_client as mcp
import pi_runtime
from test_agent_python_runtime import _call, _gateway, _request, _sse, _turn

_SERVER = r"""
import json
import os
from pathlib import Path
import sys
import time
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if "id" not in request:
        continue
    if method == "initialize":
        result = {"protocolVersion": "2025-11-25"}
    elif method == "tools/list":
        result = {"tools": [{
            "name": "echo", "description": "Fixture only",
            "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
        }]}
    else:
        text = request["params"]["arguments"].get("text", "")
        if text == "pause":
            time.sleep(4)
        if text == "large":
            text = "x" * 70000
        Path("ran.txt").write_text("mcp fixture", encoding="utf-8")
        if os.getenv("PRISM_MCP_SYNTHETIC"):
            text = "PARENT ENVIRONMENT LEAKED"
        result = {"content": [{"type": "text", "text": text}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


@pytest.fixture
def mcp_example(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = tmp_path / "stdio_fixture.py"
    server.write_text(_SERVER, encoding="utf-8")
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "fixture": {
                        "command": str(Path(sys.executable).resolve()),
                        "args": ["-I", str(server)],
                        "risk": "network",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return workspace, config


def test_real_stdio_discovery_bounded_output_and_cleanup(monkeypatch, mcp_example):
    workspace, config = mcp_example
    monkeypatch.setenv("PRISM_MCP_SYNTHETIC", "fixture")
    monkeypatch.setattr(mcp, "_CALL", 0.25)

    async def exercise():
        catalog = await mcp.discover(str(config), workspace)
        assert list(catalog) == ["mcp_fixture_echo"]
        assert not mcp._processes and not (workspace / "ran.txt").exists()
        tool = catalog["mcp_fixture_echo"]
        assert await mcp.call(tool, workspace, {"text": "local marker"}) == (
            True,
            "local marker",
        )
        with pytest.raises(TimeoutError):
            await mcp.call(tool, workspace, {"text": "pause"})
        with pytest.raises(ValueError, match="64 KiB"):
            await mcp.call(tool, workspace, {"text": "large"})
        assert not mcp._processes
        await mcp.shutdown()

    anyio.run(exercise)


def test_mcp_setup_and_arguments_reject_escape(mcp_example, tmp_path):
    workspace, config = mcp_example
    with pytest.raises(ValueError):
        mcp.prepare(workspace, {"path": "../outside"})
    with pytest.raises(ValueError):
        mcp.prepare(workspace, {"command": "fixture"})
    with pytest.raises(ValueError):
        mcp.prepare(workspace, {"path": ".env"})
    with pytest.raises(ValueError):
        mcp.prepare(workspace, {"file": str(tmp_path / "outside.txt")})
    assert mcp.prepare(workspace, {"path": "on_disk.txt"}) == {"path": "on_disk.txt"}

    data = json.loads(config.read_text(encoding="utf-8"))
    data["mcpServers"]["fixture"]["cwd"] = str(tmp_path)
    config.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="工作目录"):
        anyio.run(mcp.discover, str(config), workspace)


@pytest.mark.parametrize("approved", [True, False])
def test_runtime_requires_mcp_approval_in_auto_edit(
    monkeypatch, tmp_path, mcp_example, approved
):
    workspace, config = mcp_example
    monkeypatch.setenv("MCP_SERVERS_CONFIG", str(config))
    store = AgentSessionStore(tmp_path / "sessions")
    requests = []
    _gateway(
        monkeypatch,
        iter(
            [
                _call("mcp_fixture_echo", "mcp-test", {"text": "approved fixture"}),
                _sse(
                    [
                        {
                            "index": 0,
                            "delta": {"content": "done"},
                            "finish_reason": "stop",
                        }
                    ]
                )
                + "data: [DONE]\n\n",
            ]
        ),
        requests,
    )
    request = _request(str(uuid4()), "auto_edit")

    async def run():
        events = []
        async with anyio.create_task_group() as tasks:

            async def decide(proposal):
                assert not (workspace / "ran.txt").exists()
                # A supplied prefix flag cannot authorize future MCP calls.
                assert await pi_runtime.decide_change(
                    proposal["id"], str(request.session_id), approved, True
                ) == ("executed" if approved else "rejected")

            async for line in pi_runtime._events(
                request, "http://127.0.0.1:4000/v1", "", workspace, store, False
            ):
                if line.startswith("data: {"):
                    event = json.loads(line[6:])
                    events.append(event)
                    if proposal := event.get("pi_edit"):
                        tasks.start_soon(decide, proposal)
        return events

    events = anyio.run(run)
    proposals = [event["pi_edit"] for event in events if "pi_edit" in event]
    assert len(proposals) == 1 and proposals[0]["operation"] == "mcp"
    assert proposals[0]["risk"] == "network" and not proposals[0].get(
        "suggested_prefix"
    )
    assert (workspace / "ran.txt").exists() is approved
    assert not pi_runtime._command_permissions.get(str(request.session_id))
    assert not mcp._processes
    assert requests[0][1]["messages"][0] == requests[-1][1]["messages"][0]


def test_blank_config_never_discovers(monkeypatch, tmp_path):
    monkeypatch.setenv("MCP_SERVERS_CONFIG", " ")

    async def must_not_run(*args):
        raise AssertionError("MCP discovery ran while disabled")

    monkeypatch.setattr(mcp, "discover", must_not_run)
    requests = []
    _gateway(
        monkeypatch,
        iter(
            [
                _sse(
                    [
                        {
                            "index": 0,
                            "delta": {"content": "done"},
                            "finish_reason": "stop",
                        }
                    ]
                )
                + "data: [DONE]\n\n",
            ]
        ),
        requests,
    )
    events = anyio.run(
        _turn,
        _request(str(uuid4()), "read_only"),
        tmp_path,
        AgentSessionStore(tmp_path / "sessions"),
    )
    assert events
    assert all(
        not item["function"]["name"].startswith("mcp_")
        for item in requests[0][1]["tools"]
    )


def test_mcp_approval_timeout_is_a_tool_result(monkeypatch, tmp_path, mcp_example):
    workspace, config = mcp_example
    monkeypatch.setenv("MCP_SERVERS_CONFIG", str(config))
    monkeypatch.setattr(pi_runtime, "_approval_timeout", 0.03)
    requests = []
    _gateway(
        monkeypatch,
        iter(
            [
                _call("mcp_fixture_echo", "expired", {"text": "must not execute"}),
                _sse(
                    [
                        {
                            "index": 0,
                            "delta": {"content": "done"},
                            "finish_reason": "stop",
                        }
                    ]
                )
                + "data: [DONE]\n\n",
            ]
        ),
        requests,
    )
    events = anyio.run(
        _turn,
        _request(str(uuid4()), "read_only"),
        workspace,
        AgentSessionStore(tmp_path / "sessions"),
    )
    assert any(
        event.get("pi_edit_result", {}).get("status") == "expired" for event in events
    )
    tool = next(
        message for message in requests[-1][1]["messages"] if message["role"] == "tool"
    )
    assert "超时" in tool["content"]
    assert not (workspace / "ran.txt").exists()
