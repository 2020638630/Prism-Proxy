import base64
import json
from uuid import uuid4

import anyio
import httpx
import pytest
from agent_events import as_sse

from agent_sessions import AgentSessionStore
import pi_runtime


def _sse(choices=(), usage=None):
    frame = {"choices": choices}
    if usage is not None:
        frame["usage"] = usage
    return "data: " + json.dumps(frame) + "\n\n"


def _call(name, call_id, args):
    arguments = json.dumps(args)
    split = arguments.find("\\") + 1 or len(arguments) // 2
    return (
        _sse(
            [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": arguments[:split],
                                },
                            }
                        ]
                    },
                }
            ]
        )
        + _sse(
            [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "function": {"arguments": arguments[split:]}}
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        )
        + _sse(usage={"prompt_tokens": 10, "completion_tokens": 4})
        + "data: [DONE]\n\n"
    )


def _gateway(monkeypatch, streams, requests):
    def handle(request):
        assert request.url == "http://127.0.0.1:4000/v1/chat/completions"
        requests.append((dict(request.headers), json.loads(request.content)))
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, text=next(streams)
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        pi_runtime.httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs),
    )


def _request(session, permission="ask"):
    return pi_runtime.PiRequest(
        model="mock-model",
        prompt="Use the workspace",
        session_id=session,
        workspace=True,
        workspace_permission=permission,
    )


async def _turn(request, workspace, store, approvals=None):
    frames = []

    async def decide(proposal):
        if approvals is not None:
            try:
                approvals.append(
                    await pi_runtime.decide_change(
                        proposal["id"], str(request.session_id), True, True
                    )
                )
            except ValueError as error:
                approvals.append(str(error))

    async with anyio.create_task_group() as tasks:
        async for line in as_sse(
            pi_runtime.turn_events(
                request, "http://127.0.0.1:4000/v1", "test-key", workspace, store, False
            )
        ):
            if line.startswith("data: {"):
                frame = json.loads(line.removeprefix("data: "))
                frames.append(frame)
                if proposal := frame.get("pi_edit"):
                    tasks.start_soon(decide, proposal)
    return frames


def test_python_agent_streams_reasoning_usage_and_preserves_escaped_auto_write(
    monkeypatch, tmp_path
):
    value = 'class Main {\r\n    String literal = "quoted\\\\path";\r\n}\r\n'
    next_stream = (
        _sse([{"index": 0, "delta": {"reasoning_content": "checked"}}])
        + _sse(
            [{"index": 0, "delta": {"content": "all set"}, "finish_reason": "stop"}],
            usage={"prompt_tokens": 15, "completion_tokens": 3},
        )
        + "data: [DONE]\n\n"
    )
    requests = []
    _gateway(
        monkeypatch,
        iter(
            [
                _call(
                    "write", "call_write", {"file_path": "Main.java", "content": value}
                ),
                next_stream,
            ]
        ),
        requests,
    )
    store = AgentSessionStore(tmp_path / ".sessions")
    session = str(uuid4())
    events = anyio.run(_turn, _request(session, "auto_edit"), tmp_path, store)
    assert not [event["error"] for event in events if "error" in event]
    assert not [event for event in events if "pi_edit" in event]
    edit = next(event["pi_auto_edit"] for event in events if "pi_auto_edit" in event)
    assert edit["path"] == "Main.java" and edit["operation"] == "create"
    assert (tmp_path / "Main.java").read_bytes() == value.encode("utf-8")
    assert {"pi_thinking": "checked"} in events
    assert {
        "pi_usage": {
            "prompt_tokens": 25,
            "completion_tokens": 7,
            "estimated_context_tokens": 15,
        }
    } in events
    first_headers, first_request = requests[0]
    assert (
        first_headers["x-session-id"] == session
        and first_headers["x-pi-reasoning"] == "1"
    )
    assert (
        first_headers["x-pi-workspace-write"] == "1"
        and first_headers["authorization"] == "Bearer test-key"
    )
    assert first_request["stream_options"] == {"include_usage": True}
    _, followup_request = requests[1]
    assert followup_request["messages"][-1]["tool_call_id"] == "call_write"
    assistant = followup_request["messages"][-2]
    assert (
        json.loads(assistant["tool_calls"][0]["function"]["arguments"])["content"]
        == value
    )
    assert (
        store.get(session)["turns"][-1]["auto_edits"][0]["undo_id"] == edit["undo_id"]
    )
    assert store.undo(session, edit["undo_id"])["status"] == "undone"
    assert not (tmp_path / "Main.java").exists()


def test_python_agent_remembers_only_exact_safe_commands_in_approving_session(
    monkeypatch, tmp_path
):
    requests = []
    finish = (
        _sse([{"index": 0, "delta": {"content": "done"}, "finish_reason": "stop"}])
        + "data: [DONE]\n\n"
    )
    version = "git --version"
    check = "pytest -q"
    _gateway(
        monkeypatch,
        iter(
            [
                _call("run_command", "version_first", {"command": version}),
                _call("run_command", "version_next", {"command": version}),
                _call("run_command", "pytest_once", {"command": check}),
                finish,
                _call("run_command", "version_other_session", {"command": version}),
                finish,
            ]
        ),
        requests,
    )
    calls = []

    async def command(workspace, text, timeout, *, allowed_prefix=None):
        calls.append((workspace, text, allowed_prefix))
        return pi_runtime.agent_tools.CommandResult(
            "output from mocked command", 0, False
        )

    monkeypatch.setattr(pi_runtime.agent_tools, "run_command", command)
    monkeypatch.setattr(pi_runtime, "_command_permissions", pi_runtime.OrderedDict())
    session = str(uuid4())
    approvals = []
    store = AgentSessionStore(tmp_path / ".sessions")
    events = anyio.run(_turn, _request(session), tmp_path, store, approvals)
    assert not [event["error"] for event in events if "error" in event]
    proposals = [event["pi_edit"] for event in events if "pi_edit" in event]
    assert [item["command"] for item in proposals] == [version, check]
    assert [item["suggested_prefix"] for item in proposals] == [version, None]
    assert approvals == ["applied", "applied"]
    assert calls == [
        (tmp_path, version, version),
        (tmp_path, version, version),
        (tmp_path, check, None),
    ]
    assert requests[1][1]["messages"][-1]["content"] == "output from mocked command"
    assert store.get(session)["turns"][0]["edit_results"][-1]["status"] == "applied"
    other = anyio.run(_turn, _request(str(uuid4())), tmp_path, store, [])
    assert any(event.get("pi_edit", {}).get("command") == version for event in other)


@pytest.mark.parametrize(
    ("returncode", "timed_out", "reason"),
    [(3, False, "退出码为 3"), (None, True, "超时")],
)
def test_python_agent_surfaces_command_exit_failure(
    monkeypatch, tmp_path, returncode, timed_out, reason
):
    finish = (
        _sse(
            [
                {
                    "index": 0,
                    "delta": {"content": "observed failure"},
                    "finish_reason": "stop",
                }
            ]
        )
        + "data: [DONE]\n\n"
    )
    requests = []
    _gateway(
        monkeypatch,
        iter([_call("run_command", "build", {"command": "pytest -q"}), finish]),
        requests,
    )

    async def command(*args, **kwargs):
        return pi_runtime.agent_tools.CommandResult(
            "[mock] failed test output", returncode, timed_out
        )

    monkeypatch.setattr(pi_runtime.agent_tools, "run_command", command)
    approvals = []
    store = AgentSessionStore(tmp_path / ".sessions")
    events = anyio.run(_turn, _request(str(uuid4())), tmp_path, store, approvals)
    assert reason in approvals[0]
    assert reason in next(
        event["pi_edit_result"]["message"]
        for event in events
        if "pi_edit_result" in event
    )
    tool = next(event for event in events if event.get("pi_tool") == "run_command")
    assert (tool["status"], tool["returncode"], tool["timed_out"]) == (
        "error",
        returncode,
        timed_out,
    )
    assert requests[1][1]["messages"][-1]["content"] == "[mock] failed test output"


def test_python_agent_projects_images_and_provider_reasoning_on_model_switch(
    monkeypatch, tmp_path
):
    finish = (
        _sse([{"index": 0, "delta": {"content": "portable"}, "finish_reason": "stop"}])
        + "data: [DONE]\n\n"
    )
    requests = []
    _gateway(monkeypatch, iter([finish]), requests)
    session = str(uuid4())
    model = "deepseek-v4.1-flash-maas"
    store = AgentSessionStore(tmp_path / ".sessions")
    store.start(session, model=model, workspace=str(tmp_path), permission="ask")
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    turn = {
        "role": "user",
        "content": [{"type": "text", "text": "original screenshot"}, image],
    }
    assistant = {
        "role": "assistant",
        "content": "",
        "reasoning_content": "provider-specific thought",
        "tool_calls": [
            {
                "id": "read_first",
                "type": "function",
                "function": {"name": "read", "arguments": '{"file_path":"text.txt"}'},
            }
        ],
    }
    tool = {"role": "tool", "tool_call_id": "read_first", "content": "observed text"}
    final = {
        "role": "assistant",
        "content": "finished",
        "reasoning_content": "final provider thought",
    }
    store.append_messages(session, [turn, assistant, tool, final], ui={"model": model})
    same = pi_runtime.project_history(
        store.history_with_models(session), model, image_input=True
    )
    assert same[1]["reasoning_content"] == "provider-specific thought"
    assert same[3]["reasoning_content"] == "final provider thought"
    assert same[0]["content"][1] == image
    events = anyio.run(_turn, _request(session), tmp_path, store)
    assert not [event["error"] for event in events if "error" in event]
    outbound = requests[0][1]["messages"]
    assert outbound[1]["content"][0]["text"] == "original screenshot"
    assert outbound[1]["content"][1]["type"] == "text"
    assert "reasoning_content" not in outbound[2]
    assert "reasoning_content" not in outbound[4]
    assert (
        outbound[2]["tool_calls"][0]["id"]
        == outbound[3]["tool_call_id"]
        == "read_first"
    )
    assert store.history(session)[0]["content"][1] == image


def test_python_agent_rejects_new_images_for_text_model_before_calling_gateway(
    monkeypatch, tmp_path
):
    requests = []
    _gateway(monkeypatch, iter([]), requests)
    request = pi_runtime.PiRequest(
        model="mock-model",
        prompt="What is in this image?",
        session_id=uuid4(),
        images=[{"mimeType": "image/png", "data": "AAAA"}],
    )
    events = anyio.run(
        _turn, request, tmp_path, AgentSessionStore(tmp_path / ".sessions")
    )
    assert "不支持图片输入" in events[-1]["error"]["message"]
    assert not requests


def test_python_agent_ordered_workflow_skips_image_when_document_fails(
    monkeypatch, tmp_path
):
    requests = []
    finish = (
        _sse(
            [
                {
                    "index": 0,
                    "delta": {"content": "read document and image"},
                    "finish_reason": "stop",
                }
            ]
        )
        + "data: [DONE]\n\n"
    )
    _gateway(monkeypatch, iter([finish]), requests)
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a3ioAAAAASUVORK5CYII="
    (tmp_path / "screen.png").write_bytes(base64.b64decode(png))
    (tmp_path / "first.md").write_text("FIRST_MARKER", encoding="utf-8")
    workspace_store = AgentSessionStore(tmp_path / ".sessions")

    def request(documents):
        return pi_runtime.PiRequest(
            model="mock-model",
            prompt="Read the files",
            session_id=uuid4(),
            workspace=True,
            read_workflow={"documents": documents, "image": "screen.png"},
        )

    failed = anyio.run(
        _turn, request(["first.md", "missing.md"]), tmp_path, workspace_store
    )
    assert [
        (frame["pi_tool"], frame["path"], frame["status"])
        for frame in failed
        if "pi_tool" in frame
    ] == [
        ("read", "first.md", "ok"),
        ("read", "missing.md", "error"),
    ]
    assert not requests
    complete = anyio.run(_turn, request(["first.md"]), tmp_path, workspace_store)
    assert [
        (frame["pi_tool"], frame["status"]) for frame in complete if "pi_tool" in frame
    ] == [("read", "ok"), ("read_image", "ok")]
    assert "tools" not in requests[0][1]
    outbound = requests[0][1]["messages"][-1]["content"]
    assert "FIRST_MARKER" in outbound[-2]["text"]
    assert outbound[-1]["image_url"]["url"] == f"data:image/png;base64,{png}"


def test_python_agent_read_only_refuses_unadvertised_write(monkeypatch, tmp_path):
    requests = []
    finish = (
        _sse([{"index": 0, "delta": {"content": "done"}, "finish_reason": "stop"}])
        + "data: [DONE]\n\n"
    )
    _gateway(
        monkeypatch,
        iter(
            [
                _call(
                    "write", "disallowed", {"file_path": "note.md", "content": "body"}
                ),
                finish,
            ]
        ),
        requests,
    )
    events = anyio.run(
        _turn,
        _request(str(uuid4()), "read_only"),
        tmp_path,
        AgentSessionStore(tmp_path / ".sessions"),
    )
    assert not (tmp_path / "note.md").exists()
    assert not any("pi_edit" in frame for frame in events)
    assert {item["function"]["name"] for item in requests[0][1]["tools"]} == {
        "find",
        "grep",
        "read",
        "tree",
        "git_status",
        "git_diff",
        "git_log",
        "outline",
    }
    assert "不提供这个工具" in requests[1][1]["messages"][-1]["content"]


@pytest.mark.parametrize("permission", ["read_only", "ask", "auto_edit"])
def test_new_engineering_tools_use_read_dispatch_without_approval(
    monkeypatch, tmp_path, permission
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "demo.py").write_text("def demo():\n    return 1\n", encoding="utf-8")
    requests = []
    calls = [
        _call("git_status", "status", {}),
        _call("git_diff", "diff", {"staged": False}),
        _call("git_log", "log", {"limit": 2}),
        _call("outline", "outline", {"path": "demo.py"}),
    ]
    finish = (
        _sse([{"index": 0, "delta": {"content": "done"}, "finish_reason": "stop"}])
        + "data: [DONE]\n\n"
    )
    _gateway(monkeypatch, iter([*calls, finish]), requests)
    events = anyio.run(
        _turn,
        _request(str(uuid4()), permission),
        workspace,
        AgentSessionStore(tmp_path / "sessions"),
    )
    assert not any("pi_edit" in frame for frame in events)
    assert [
        (frame["pi_tool"], frame["status"]) for frame in events if "pi_tool" in frame
    ] == [
        ("git_status", "ok"),
        ("git_diff", "ok"),
        ("git_log", "ok"),
        ("outline", "ok"),
    ]
    assert "1-2: def demo()" in requests[-1][1]["messages"][-1]["content"]
    assert all(
        body["messages"][0] == requests[0][1]["messages"][0] for _, body in requests
    )


@pytest.mark.parametrize("permission", ["ask", "auto_edit"])
def test_turn_checkpoints_include_only_applied_writes(
    monkeypatch, tmp_path, permission
):
    workspace = tmp_path / "work"
    workspace.mkdir()
    store = AgentSessionStore(tmp_path / "sessions")
    session = str(uuid4())
    requests = []
    finish = (
        _sse([{"index": 0, "delta": {"content": "done"}, "finish_reason": "stop"}])
        + "data: [DONE]\n\n"
    )
    _gateway(
        monkeypatch,
        iter(
            [
                _call(
                    "write", "first", {"file_path": "fixture.txt", "content": "first"}
                ),
                _call(
                    "write", "second", {"file_path": "fixture.txt", "content": "second"}
                ),
                finish,
            ]
        ),
        requests,
    )
    frames = anyio.run(_turn, _request(session, permission), workspace, store, [])
    changes = [frame["pi_checkpoint"] for frame in frames if "pi_checkpoint" in frame]
    assert len(changes) == 2 and len({item["turn_id"] for item in changes}) == 1
    assert [item["operation"] for item in changes] == ["create", "edit"]
    detail = store.get(session)["turns"][-1]
    assert detail["turn_id"] == changes[0]["turn_id"]
    assert [item["undo_id"] for item in detail["changes"]] == [
        item["undo_id"] for item in changes
    ]
    assert store.rollback(session, detail["turn_id"])["paths"] == ["fixture.txt"]
    assert not (workspace / "fixture.txt").exists()
    assert all(item["undone"] for item in store.get(session)["turns"][-1]["changes"])
