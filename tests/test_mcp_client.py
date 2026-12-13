import json
import os
import subprocess
from pathlib import Path
import sys
from uuid import uuid4

import anyio
import pytest
from agent_events import as_sse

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
    elif method == "tools/list" and len(sys.argv) > 1:
        pages = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        result = pages[request["params"].get("cursor", "")]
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


def _raw_tool(name="echo", **fields):
    return {"name": name, "inputSchema": {"type": "object"}, **fields}


def _serve_pages(config, servers):
    """Run real local JSON-RPC over stdio. Each service gets its own cursor map."""
    fixture = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["fixture"]
    entries = {}
    for index, (name, pages) in enumerate(servers.items()):
        path = config.with_name(f"pages-{index}.json")
        path.write_text(json.dumps(pages), encoding="utf-8")
        entries[name] = {**fixture, "args": [*fixture["args"], str(path)]}
    config.write_text(json.dumps({"mcpServers": entries}), encoding="utf-8")


def _model_catalog(monkeypatch, workspace, config, *, attempt=None, selected=None):
    monkeypatch.setenv("MCP_SERVERS_CONFIG", str(config))
    monkeypatch.setattr(pi_runtime, "_approval_timeout", 0.1)
    requests = []
    streams = [_call(attempt, "unavailable", {})] if attempt else []
    streams.append(
        _sse([{"index": 0, "delta": {"content": "done"}, "finish_reason": "stop"}])
        + "data: [DONE]\n\n"
    )
    _gateway(monkeypatch, iter(streams), requests)
    request = _request(str(uuid4()), "read_only")
    request.enabled_mcp_servers = selected
    events = anyio.run(
        _turn, request, workspace, AgentSessionStore(config.parent / "sessions")
    )
    assert not mcp._processes and not (workspace / "ran.txt").exists()
    assert not any("error" in event or "pi_edit" in event for event in events)
    assert len(requests) == len(streams)
    assert any(event.get("choices") for event in events)
    return events, [body["tools"] for _, body in requests]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        _raw_tool("invalid name"),
        _raw_tool("x" * 64),
        _raw_tool("bad", inputSchema={"type": "array"}),
        _raw_tool("bad", inputSchema={"type": "object", "properties": []}),
        _raw_tool("bad", inputSchema={"type": "object", "required": "path"}),
        _raw_tool("bad", description=["invalid"]),
        _raw_tool("echo"),
        _raw_tool("find-doc"),
    ],
    ids=[
        "non-object",
        "invalid-name",
        "long-key",
        "invalid-schema",
        "properties",
        "required",
        "description",
        "duplicate",
        "normalized-collision",
    ],
)
def test_raw_invalid_batch_never_reaches_model(monkeypatch, mcp_example, bad):
    _assert_rejected_batch(monkeypatch, mcp_example, bad)


@pytest.mark.parametrize(
    "fields",
    [
        {"properties": {"nested": {"type": "object", "properties": []}}},
        {"properties": {"nested": {"type": "object", "required": "field"}}},
        {"properties": {"path": {"type": 123}}},
        {"properties": {"values": {"type": "array", "items": 123}}},
        {"additionalProperties": {"type": 123}},
    ],
    ids=["properties", "required", "type", "items", "additional-properties"],
)
def test_nested_schema_rejected_before_publication(monkeypatch, mcp_example, fields):
    bad = _raw_tool("bad", inputSchema={"type": "object", **fields})
    _assert_rejected_batch(monkeypatch, mcp_example, bad)


def _nested(depth):
    node = True
    for _ in range(depth - 1):
        node = {"type": "array", "items": node}
    return {"type": "object", "properties": {"root": node}}


def _wide(nodes):
    return {"type": "object", "properties": {f"p{i}": False for i in range(nodes - 1)}}


@pytest.mark.parametrize(
    "fields",
    [
        {"properties": {"x": {"type": ["string", 123]}}},
        {"properties": {"x": {"type": ["string", "string"]}}},
        {"properties": {"x": {"type": "bogus"}}},
        {"properties": {"x": {"required": ["id", "id"]}}},
        {"properties": {"x": {"items": {"additionalProperties": 0}}}},
        {"anyOf": [False, {"allOf": [{"properties": {"x": 42}}]}]},
        {"$defs": {"ref": {"oneOf": [{"type": "array", "prefixItems": [None]}]}}},
        {"patternProperties": {"x": {"then": {"not": "invalid"}}}},
        _nested(mcp._MAX_SCHEMA_DEPTH + 1),
        _wide(mcp._MAX_SCHEMA_NODES + 1),
    ],
    ids=[
        "mixed-union",
        "duplicate-union",
        "unknown-type",
        "duplicate-required",
        "deep-items",
        "composition",
        "defs",
        "conditional",
        "depth-limit",
        "node-limit",
    ],
)
def test_invalid_subschema_or_budget_rejects_entire_batch(
    monkeypatch, mcp_example, fields
):
    _assert_rejected_batch(
        monkeypatch,
        mcp_example,
        _raw_tool("bad", inputSchema={"type": "object", **fields}),
    )


def test_nested_and_boolean_schemas_are_forwarded_unchanged_at_limits(
    monkeypatch, mcp_example
):
    workspace, config = mcp_example
    valid = {
        "type": "object",
        "properties": {
            "type": {"type": ["string", "null"], "default": None},
            "properties": True,
            "required": False,
            "values": {
                "type": "array",
                "items": {"anyOf": [{"$ref": "#/$defs/nested"}, False]},
            },
            "obj": {
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "required": ["id"],
                "additionalProperties": False,
            },
        },
        "additionalProperties": {"type": "boolean"},
        "$defs": {"nested": {"type": "number"}},
        "examples": [{"type": 123, "properties": []}],
        "default": {"required": False},
    }
    schemas = [valid, _nested(mcp._MAX_SCHEMA_DEPTH), _wide(mcp._MAX_SCHEMA_NODES)]
    tools = [
        _raw_tool(f"ok{i}", inputSchema=schema) for i, schema in enumerate(schemas)
    ]
    _serve_pages(config, {"fixture": {"": {"tools": tools}}})
    events, catalogs = _model_catalog(monkeypatch, workspace, config)
    assert not any("pi_notice" in event for event in events)
    assert [
        tool["function"]["parameters"]
        for tool in catalogs[0]
        if tool["function"]["name"].startswith("mcp_")
    ] == schemas


def _assert_rejected_batch(monkeypatch, mcp_example, bad):
    workspace, config = mcp_example
    _serve_pages(
        config, {"fixture": {"": {"tools": [_raw_tool(), _raw_tool("find.doc"), bad]}}}
    )
    events, catalogs = _model_catalog(
        monkeypatch, workspace, config, attempt="mcp_fixture_echo"
    )
    assert catalogs == [pi_runtime.agent_tools.tool_definitions("read_only")] * 2
    assert sum("pi_notice" in event for event in events) == 1
    assert any(
        event.get("pi_tool") == "mcp_fixture_echo" and event["status"] == "error"
        for event in events
    )


@pytest.mark.parametrize(
    "servers",
    [
        {
            "fixture": {
                "": {"tools": [_raw_tool("find.doc")], "nextCursor": "2"},
                "2": {"tools": [_raw_tool("find_doc")]},
            }
        },
        {"a.b": {"": {"tools": [_raw_tool()]}}, "a-b": {"": {"tools": [_raw_tool()]}}},
        {"first": {"": {"tools": [_raw_tool()]}}, "second": {"": {"tools": [{}]}}},
        {"fixture": {"": {"tools": [_raw_tool()], "nextCursor": "2"}, "2": {}}},
        {
            "fixture": {
                "": {"tools": [_raw_tool()], "nextCursor": "2"},
                "2": {"tools": {}},
            }
        },
        {"fixture": {"": {"tools": [_raw_tool()], "nextCursor": 123}}},
        {
            "fixture": {
                "": {"tools": [_raw_tool()], "nextCursor": "2"},
                "2": {"tools": [], "nextCursor": "2"},
            }
        },
        {
            "fixture": {
                ("" if i == 0 else str(i)): {
                    "tools": [_raw_tool(f"t{i}")],
                    "nextCursor": str(i + 1),
                }
                for i in range(4)
            }
        },
        {"fixture": {"": {"tools": [_raw_tool(f"t{i}") for i in range(33)]}}},
        {
            "first": {"": {"tools": [_raw_tool(f"t{i}") for i in range(32)]}},
            "last": {"": {"tools": [None]}},
        },
    ],
    ids=[
        "page-conflict",
        "server-conflict",
        "bad-server",
        "missing-tools",
        "non-list",
        "invalid-cursor",
        "loop",
        "page-limit",
        "tool-limit",
        "bad-after-limit",
    ],
)
def test_incomplete_discovery_publishes_only_builtins(
    monkeypatch, mcp_example, servers
):
    workspace, config = mcp_example
    _serve_pages(config, servers)
    events, catalogs = _model_catalog(
        monkeypatch, workspace, config, selected=list(servers)
    )
    assert catalogs == [pi_runtime.agent_tools.tool_definitions("read_only")]
    assert sum("pi_notice" in event for event in events) == 1


def test_exact_limits_and_complete_catalog_reach_model(monkeypatch, mcp_example):
    workspace, config = mcp_example
    pages = {}
    for i in range(4):
        page = {"tools": [_raw_tool(f"lookup.{j}") for j in range(i * 8, i * 8 + 8)]}
        if i < 3:
            page["nextCursor"] = str(i + 1)
        pages[str(i) if i else ""] = page
    _serve_pages(config, {"fixture": pages, "empty": {"": {"tools": []}}})
    events, catalogs = _model_catalog(monkeypatch, workspace, config)
    assert not any("pi_notice" in event for event in events)
    names = [item["function"]["name"] for item in catalogs[0]]
    assert [n for n in names if n.startswith("mcp_")] == [
        f"mcp_fixture_lookup_{j}" for j in range(32)
    ]


def test_probe_refuses_partial_catalog(monkeypatch, mcp_example):
    workspace, config = mcp_example
    _serve_pages(
        config, {"fixture": {"": {"tools": [_raw_tool("a.b"), _raw_tool("a-b")]}}}
    )
    monkeypatch.setenv("MCP_SERVERS_CONFIG", str(config))
    revision = mcp.probe_preview("fixture", workspace)["revision"]
    with pytest.raises(ValueError, match="冲突"):
        anyio.run(mcp.probe, "fixture", workspace, revision)
    assert not mcp._processes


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
@pytest.mark.parametrize("source", ["environment", "registry"])
def test_runtime_requires_mcp_approval_in_auto_edit(
    monkeypatch, tmp_path, mcp_example, approved, source
):
    workspace, config = mcp_example
    if source == "environment":
        monkeypatch.setenv("MCP_SERVERS_CONFIG", str(config))
    else:
        monkeypatch.delenv("MCP_SERVERS_CONFIG", raising=False)
        monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path))
        entry = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["fixture"]
        mcp.save_server("fixture", entry)
        mcp.save_server("fixture", {**entry, "enabled": True})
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
    if source == "registry":
        request.enabled_mcp_servers = ["fixture"]

    async def run():
        events = []
        async with anyio.create_task_group() as tasks:

            async def decide(proposal):
                assert not (workspace / "ran.txt").exists()
                # A supplied prefix flag cannot authorize future MCP calls.
                assert await pi_runtime.decide_change(
                    proposal["id"], str(request.session_id), approved, True
                ) == ("executed" if approved else "rejected")

            async for line in as_sse(
                pi_runtime.turn_events(
                    request, "http://127.0.0.1:4000/v1", "", workspace, store, False
                )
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
    tool_event = next(
        event for event in events if event.get("pi_tool") == "mcp_fixture_echo"
    )
    assert isinstance(tool_event["elapsed_ms"], int) and tool_event["elapsed_ms"] >= 0
    assert (
        store.get(str(request.session_id))["turns"][0]["tools"][0]["elapsed_ms"]
        == tool_event["elapsed_ms"]
    )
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
    request = _request(str(uuid4()), "read_only")
    root = tmp_path / "sessions"
    events = anyio.run(_turn, request, workspace, AgentSessionStore(root))
    turn = AgentSessionStore(root).get(str(request.session_id))["turns"][0]
    assert turn["tools"][0]["status"] == "error"
    (decision,) = turn["edit_results"]
    assert decision["call_id"] == turn["tools"][0]["call_id"] == "expired"
    assert decision["status"] == "expired"
    assert any(
        event.get("pi_edit_result", {}).get("status") == "expired" for event in events
    )
    tool = next(
        message for message in requests[-1][1]["messages"] if message["role"] == "tool"
    )
    assert "超时" in tool["content"]
    assert not (workspace / "ran.txt").exists()


def test_managed_registry_is_atomic_and_opt_in(monkeypatch, tmp_path, mcp_example):
    workspace, config = mcp_example
    monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MCP_SERVERS_CONFIG", raising=False)
    entry = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["fixture"]
    mcp.save_server("fixture", {**entry, "enabled": True})
    assert mcp.registry_status()["servers"] == [
        {"name": "fixture", "risk": "network", "enabled": False}
    ]
    with pytest.raises(ValueError, match="已停用"):
        anyio.run(mcp.discover_for_turn, workspace, ["fixture"])
    mcp.save_server("fixture", {**entry, "enabled": True})
    assert anyio.run(mcp.discover_for_turn, workspace, None) == {}
    assert anyio.run(mcp.discover_for_turn, workspace, []) == {}
    assert list(anyio.run(mcp.discover_for_turn, workspace, ["fixture"])) == [
        "mcp_fixture_echo"
    ]

    registry = tmp_path / "mcp_servers.json"
    previous = registry.read_bytes()

    def failed_replace(*args):
        raise OSError("fixture failure")

    monkeypatch.setattr(mcp, "replace_pinned", failed_replace)
    with pytest.raises(OSError):
        mcp.save_server("fixture", {**entry, "enabled": False})
    assert registry.read_bytes() == previous
    assert mcp.registry_status()["servers"][0]["enabled"]

    monkeypatch.setenv("MCP_SERVERS_CONFIG", str(config))
    external = config.read_bytes()
    assert mcp.registry_status()["read_only"]
    assert anyio.run(mcp.discover_for_turn, workspace, []) == {}

    for value in (None, entry):
        with pytest.raises(PermissionError):
            mcp.save_server("fixture", value)
    assert config.read_bytes() == external
    assert registry.read_bytes() == previous


def test_managed_registry_rejects_invalid_program_and_link(
    monkeypatch, tmp_path, mcp_example
):
    _, config = mcp_example
    monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MCP_SERVERS_CONFIG", raising=False)
    script = tmp_path / "bad-script"
    script.write_text("#!/bin/sh", encoding="utf-8")
    if os.name != "nt":
        script.chmod(0o700)
    with pytest.raises(ValueError):
        mcp.save_server("fixture", {"command": str(script)})
    with pytest.raises(ValueError, match="risk"):
        mcp.save_server(
            "fixture", {"command": str(Path(sys.executable).resolve()), "risk": "read"}
        )
    path = tmp_path / "mcp_servers.json"
    assert not path.exists()
    try:
        path.symlink_to(config)
    except OSError:
        pytest.skip("Symbolic links require host privileges")
    before = config.read_bytes()
    with pytest.raises((ValueError, OSError)):
        mcp.registry_status()
    with pytest.raises((ValueError, OSError)):
        mcp.save_server("fixture", {"command": str(Path(sys.executable).resolve())})
    assert config.read_bytes() == before


def test_probe_requires_confirmation_and_reaps_server(
    monkeypatch, tmp_path, mcp_example
):
    import prism_gateway as vp
    from conftest import local_test_client

    workspace, config = mcp_example
    monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MCP_SERVERS_CONFIG", raising=False)
    entry = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["fixture"]
    mcp.save_server("fixture", entry)
    origin = {"Origin": "http://127.0.0.1:4000"}
    path = "/local/mcp-servers/fixture/"
    payload = {"workspace_path": str(workspace)}
    monkeypatch.setattr(vp.GATEWAY_SETTINGS, "key", "fixture-proxy-access")
    headers = {**origin, "Authorization": "Bearer fixture-proxy-access"}
    with local_test_client(vp.app) as client:
        assert client.get("/local/mcp-servers").status_code == 401
        assert (
            client.get(
                "/local/mcp-servers",
                headers={**headers, "Origin": "http://example.invalid"},
            ).status_code
            == 403
        )
        registry = client.get("/local/mcp-servers", headers=headers).json()
        assert registry["servers"] == [
            {"name": "fixture", "risk": "network", "enabled": False}
        ]
        assert (
            client.post(path + "probe", json=payload, headers=headers).status_code
            == 400
        )
        plan = client.post(path + "probe-preview", json=payload, headers=headers).json()
        assert plan["command"] == entry["command"]
        assert plan["args"] == entry["args"]
        assert plan["cwd"] == str(workspace)
        assert not mcp._processes and not (workspace / "ran.txt").exists()
        mcp.save_server("fixture", {**entry, "risk": "write"})
        result = client.post(
            path + "probe",
            json={**payload, "revision": plan["revision"]},
            headers=headers,
        )
        assert result.status_code == 409
        assert not mcp._processes and not (workspace / "ran.txt").exists()
        plan = client.post(path + "probe-preview", json=payload, headers=headers).json()
        result = client.post(
            path + "probe",
            json={**payload, "revision": plan["revision"]},
            headers=headers,
        )
        assert result.json() == {"tools": ["echo"]}
        assert not mcp._processes and not (workspace / "ran.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
def test_managed_registry_rejects_data_root_junction(
    monkeypatch, tmp_path, mcp_example
):
    _, config = mcp_example
    outside = tmp_path / "outside"
    outside.mkdir()
    alias = tmp_path / "data-alias"
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(outside)],
        capture_output=True,
    )
    if result.returncode != 0:
        pytest.skip("Host could not create a directory junction")
    monkeypatch.delenv("MCP_SERVERS_CONFIG", raising=False)
    monkeypatch.setenv("PRISM_DATA_DIR", str(alias))
    entry = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["fixture"]
    try:
        with pytest.raises((ValueError, OSError)):
            mcp.registry_status()
        with pytest.raises((ValueError, OSError)):
            mcp.save_server("fixture", entry)
        assert list(outside.iterdir()) == []
    finally:
        alias.rmdir()


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("field", ["default", "examples"])
def test_nonfinite_rpc_rejects_entire_catalog(
    monkeypatch, mcp_example, constant, field
):
    schema = {"type": "object", field: [float(constant)]}
    _assert_rejected_batch(
        monkeypatch, mcp_example, _raw_tool("invalid", inputSchema=schema)
    )
