"""Registry, policy and cancellation checks. No real commands or MCP servers."""

from uuid import uuid4

import anyio
import pytest

import agent_tools
from agent_registry import Policy
import mcp_client
import pi_runtime as runtime


@pytest.mark.parametrize("permission", ["read_only", "ask", "auto_edit"])
def test_catalog_matches_execution_policy_and_is_not_mutated_by_requests(permission):
    registry = agent_tools.tool_registry(
        permission, image_capable=True, recycle_available=True
    )
    reads = [
        "tree",
        "find",
        "grep",
        "read",
        "git_status",
        "git_diff",
        "git_log",
        "outline",
        "read_image",
    ]
    expected = {name: Policy.READ for name in reads}
    if permission != "read_only":
        edit = Policy.AUTO_EDIT if permission == "auto_edit" else Policy.ASK_FILE
        expected.update(
            edit=edit,
            write=edit,
            run_command=Policy.SESSION_COMMAND,
            delete=Policy.ASK_FILE,
        )
    definitions = registry.definitions()
    assert [item["function"]["name"] for item in definitions] == list(expected)
    for name, policy in expected.items():
        entry = registry.get(name)
        assert entry.policy is policy
        assert callable(entry.reader) == (policy is Policy.READ)
    definitions[0]["function"]["name"] = "spoofed"
    assert registry.get("spoofed") is None
    assert registry.definitions()[0]["function"]["name"] == "tree"
    restricted = agent_tools.tool_registry(permission)
    assert restricted.get("delete") is restricted.get("read_image") is None


def external(tmp_path, name, risk="network"):
    server = mcp_client.Server("fixture", tmp_path / "unused", (), None, risk)
    return mcp_client.Tool(
        server, "demo", {"type": "function", "function": {"name": name}}
    )


@pytest.mark.parametrize("risk", ["network", "write"])
def test_external_tools_are_per_turn_always_ask_and_added_atomically(tmp_path, risk):
    base = agent_tools.tool_registry("auto_edit")
    name = "mcp_fixture_demo"
    server_tool = external(tmp_path, name, risk)
    full = base.with_mcp({name: server_tool})
    assert full.get(name).policy is Policy.ASK_MCP
    assert full.get(name).external is server_tool
    assert base.get(name) is None
    with pytest.raises(ValueError):
        full.with_mcp({name: server_tool})
    for key, entry in [
        ("write", external(tmp_path, "write")),
        ("mcp_other", server_tool),
        ("mcp_other", external(tmp_path, "mcp_other", "read")),
    ]:
        with pytest.raises(ValueError):
            base.with_mcp({name: server_tool, key: entry})
        assert base.get(name) is None
        assert base.get("write").policy is Policy.AUTO_EDIT


@pytest.mark.parametrize("name", ["write", "run_command", "mcp_fixture_demo"])
def test_disconnected_approvals_are_final(tmp_path, monkeypatch, name):
    def forbidden(*args, **kwargs):
        pytest.fail("no action is allowed after disconnect")

    monkeypatch.setattr(mcp_client, "call", forbidden)
    monkeypatch.setattr(agent_tools, "run_command", forbidden)
    session = str(uuid4())
    registry = agent_tools.tool_registry("ask").with_mcp(
        {"mcp_fixture_demo": external(tmp_path, "mcp_fixture_demo")}
    )
    args = {
        "write": '{"file_path":"note.md","content":"new"}',
        "run_command": '{"command":"git status"}',
        "mcp_fixture_demo": "{}",
    }
    call = {"id": "fixture", "function": {"name": name, "arguments": args[name]}}

    async def run():
        clock = runtime._TurnClock(anyio.current_time() + 10)
        events = runtime._tool_frames(
            tmp_path, session, call, registry, None, clock, runtime._ToolResult()
        )
        proposal = (await anext(events))["pi_edit"]
        identifier = proposal["id"]
        assert identifier in runtime._active_approvals
        await events.aclose()
        assert identifier not in runtime._active_approvals
        with pytest.raises(ValueError):
            await runtime.decide_change(identifier, session, True)
        assert not (tmp_path / "note.md").exists()

    anyio.run(run)
