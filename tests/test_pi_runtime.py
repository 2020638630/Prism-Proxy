from contextlib import contextmanager
import json
import socket
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest
import uvicorn

from conftest import local_test_client
from agent_sessions import AgentSessionStore
import pi_runtime
import pi_edits
from test_proxy import FakeClient, chunk, resp_calls
import prism_gateway as vp


def test_pi_is_local_and_missing_workspace_is_reported(tmp_path):
    body = {
        "model": "gemini-3.8-flash",
        "messages": [{"role": "user", "content": "hi"}],
        "session_id": str(uuid4()),
        "workspace": True,
        "workspace_path": str(tmp_path / "missing"),
    }
    with local_test_client(vp.app) as client:
        assert client.post("/v1/agent/chat", json=body).status_code == 403
        response = client.post(
            "/v1/agent/chat", json=body, headers={"Origin": "http://127.0.0.1:4000"}
        )
        assert response.status_code == 400
        assert "工作区" in response.json()["error"]["message"]


def test_pi_workspace_selection_and_edit_decisions(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    note = folder / "notes.md"
    note.write_bytes(b"before\r\nlast\r\n")
    session = str(uuid4())
    headers = {"Origin": "http://127.0.0.1:4000"}
    with local_test_client(vp.app) as client:
        assert (
            client.post("/v1/agent/workspace", json={"path": str(folder)}).status_code
            == 403
        )
        selection = client.post(
            "/v1/agent/workspace", headers=headers, json={"path": str(folder)}
        )
        assert selection.json() == {
            "name": "project",
            "path": str(folder.resolve()),
            "instructions_file": None,
        }
        assert (
            client.post(
                "/v1/agent/workspace", headers=headers, json={"path": "relative"}
            ).status_code
            == 400
        )

        def decide(proposal, approve, session_id=session):
            return client.post(
                f"/v1/agent/changes/{proposal['id']}",
                headers=headers,
                json={"session_id": session_id, "approve": approve},
            )

        proposal = pi_edits.stage(
            folder.resolve(), session, "notes.md", "before\n", "after\n"
        )
        assert note.read_bytes() == b"before\r\nlast\r\n"
        assert "-before\n+after" in proposal["diff"]
        assert decide(proposal, True, str(uuid4())).status_code == 409
        assert decide(proposal, True).json()["status"] == "applied"
        assert note.read_bytes() == b"after\r\nlast\r\n"
        assert decide(proposal, True).status_code == 409

        rejected = pi_edits.stage(
            folder.resolve(), session, "notes.md", "after", "rejected"
        )
        assert decide(rejected, False).json()["status"] == "rejected"
        stale = pi_edits.stage(folder.resolve(), session, "notes.md", "after", "stale")
        note.write_bytes(b"user changed it")
        assert decide(stale, True).status_code == 409
        assert note.read_bytes() == b"user changed it"
        with pytest.raises(ValueError, match="相对路径"):
            pi_edits.stage(folder.resolve(), session, "../notes.md", "old", "new")

        page = folder / "report.html"
        html = "<h1>报告</h1>\n"
        creation = pi_edits.stage_create(folder.resolve(), session, page.name, html)
        assert creation["operation"] == "create"
        assert creation["diff"] == html
        assert not page.exists()
        assert decide(creation, True, str(uuid4())).status_code == 409
        assert decide(creation, True).json()["status"] == "applied"
        assert page.read_bytes() == html.encode()
        edit = pi_edits.stage(folder.resolve(), session, page.name, "报告", "预览")
        assert decide(edit, True).json()["status"] == "applied"
        assert page.read_bytes() == "<h1>预览</h1>\n".encode()

        config = folder / "sample.yaml"
        creation = pi_edits.stage_create(
            folder.resolve(), session, config.name, "enabled: true\n"
        )
        config.write_text("manual change", encoding="utf-8")
        assert decide(creation, True).status_code == 409
        assert config.read_text(encoding="utf-8") == "manual change"
        rejected = pi_edits.stage_create(
            folder.resolve(), session, "Main.java", "class Main {}"
        )
        assert decide(rejected, False).json()["status"] == "rejected"
        assert not (folder / "Main.java").exists()
        source = 'class Main {\r\n    String path = "C:\\\\Temp";\r\n}\r\n'
        creation = pi_edits.stage_create(folder.resolve(), session, "Main.java", source)
        assert decide(creation, True).json()["status"] == "applied"
        assert (folder / "Main.java").read_bytes() == source.encode()
        with pytest.raises(ValueError, match="相对路径"):
            pi_edits.stage_create(folder.resolve(), session, "../escape.html", html)
        with pytest.raises(ValueError, match="扩展名"):
            pi_edits.stage_create(folder.resolve(), session, "script.exe", "some text")


def test_pi_delete_requires_approval_and_recycles_only_the_reviewed_file(
    tmp_path, monkeypatch
):
    root = tmp_path.resolve()
    target = root / "sample.java"
    target.write_text("class Sample {}", encoding="utf-8")
    recycled = []

    def recycle(path):
        recycled.append(path)
        path.rename(root / "mock-recycle-bin")

    monkeypatch.setattr(pi_edits.pi_recycle, "supported", lambda: True)
    monkeypatch.setattr(pi_edits.pi_recycle, "recycle_file", recycle)
    session = str(uuid4())
    headers = {"Origin": "http://127.0.0.1:4000"}

    with local_test_client(vp.app) as client:

        def decide(proposal, approve, session_id=session):
            return client.post(
                f"/v1/agent/changes/{proposal['id']}",
                headers=headers,
                json={"session_id": session_id, "approve": approve},
            )

        def stage():
            return pi_edits.stage_delete(root, session, target.name)

        proposal = stage()
        assert proposal["operation"] == "delete"
        assert proposal["path"] == "sample.java"
        assert proposal["size"] == target.stat().st_size
        assert target.exists() and not recycled
        assert decide(proposal, True, str(uuid4())).status_code == 409
        assert decide(proposal, False).json() == {"status": "rejected"}
        proposal = stage()
        target.write_text("class Updated {}", encoding="utf-8")
        assert decide(proposal, True).status_code == 409
        assert target.exists() and not recycled

        def unavailable(_):
            raise OSError("Recycle Bin is unavailable")

        with monkeypatch.context() as scoped:
            scoped.setattr(pi_edits.pi_recycle, "recycle_file", unavailable)
            failed = decide(stage(), True)
            assert failed.status_code == 409
            assert "回收站" in failed.json()["error"]["message"]
        assert target.exists()

        proposal = stage()
        assert decide(proposal, True).json() == {"status": "recycled"}
        assert decide(proposal, True).status_code == 409
        assert recycled == [target] and not target.exists()
        assert (root / "mock-recycle-bin").read_text(
            encoding="utf-8"
        ) == "class Updated {}"
        with pytest.raises(ValueError, match="相对路径"):
            pi_edits.stage_delete(root, session, "../sample.java")


@contextmanager
def _pi_workspace_server(monkeypatch, fake, tmp_path):
    monkeypatch.setattr(vp, "get_client", lambda: fake)
    store = AgentSessionStore(tmp_path / ".sessions")
    monkeypatch.setattr(vp, "SESSIONS", store)
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", 0))
        except PermissionError:
            pytest.skip("Loopback sockets are unavailable in this environment")
        base = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(vp.app, lifespan="off", log_level="warning")
        )
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 5
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started
            with httpx.Client(
                base_url=base, headers={"Origin": base}, trust_env=False, timeout=10
            ) as client:
                yield client, store
        finally:
            server.should_exit = True
            thread.join(timeout=5)


def _workspace_turn(root, session):
    return {
        "model": "gemini-3.8-flash",
        "messages": [{"role": "user", "content": "测试工作区审批"}],
        "session_id": session,
        "workspace": True,
        "workspace_path": str(root),
        "workspace_permission": "ask",
    }


def _approval_event(lines, event):
    for line in lines:
        if line.startswith("data: {"):
            frame = json.loads(line.removeprefix("data: "))
            if event in frame:
                return frame[event]
    pytest.fail(f"Pi stream did not emit {event}")


def _decide(client, proposal, session, approve=True):
    return client.post(
        f"/v1/agent/changes/{proposal['id']}",
        json={"session_id": session, "approve": approve},
    )


def _tool_results(fake):
    return [
        str(part.function_response.response)
        for _, contents, _ in fake.models.calls[1:]
        for part in contents[-1].parts
        if part.function_response
    ]


def test_pi_workspace_approves_create_edit_and_recycle_inside_one_turn(
    monkeypatch, tmp_path
):
    target = tmp_path / "Example.java"
    recycled = tmp_path / "mock-recycle-bin"
    monkeypatch.setattr(pi_edits.pi_recycle, "supported", lambda: True)
    monkeypatch.setattr(
        pi_edits.pi_recycle, "recycle_file", lambda path: path.rename(recycled)
    )
    monkeypatch.setattr(pi_runtime, "_approval_heartbeat", 0.05)
    fake = FakeClient(
        [
            [
                resp_calls(
                    [
                        (
                            "write",
                            {"file_path": target.name, "content": "class Example {}"},
                        )
                    ]
                )
            ],
            [
                resp_calls(
                    [
                        (
                            "edit",
                            {
                                "file_path": target.name,
                                "old_text": "Example",
                                "new_text": "Updated",
                            },
                        )
                    ]
                )
            ],
            [resp_calls([("delete", {"file_path": target.name})])],
            [chunk("三项操作已完成")],
        ]
    )
    session = str(uuid4())
    with _pi_workspace_server(monkeypatch, fake, tmp_path) as (client, store):
        with client.stream(
            "POST", "/v1/agent/chat", json=_workspace_turn(tmp_path, session)
        ) as response:
            lines = response.iter_lines()
            for index, (operation, status, before, after) in enumerate(
                [
                    ("create", "applied", None, "class Example {}"),
                    ("edit", "applied", "class Example {}", "class Updated {}"),
                    ("delete", "recycled", "class Updated {}", None),
                ],
                start=1,
            ):
                proposal = _approval_event(lines, "pi_edit")
                assert (
                    proposal["path"] == target.name
                    and proposal["operation"] == operation
                )
                assert next(line for line in lines if line) == ": waiting for approval"
                assert len(fake.models.calls) == index
                assert (target.read_text() if target.exists() else None) == before
                assert _decide(client, proposal, str(uuid4())).status_code == 409
                assert _decide(client, proposal, session).json() == {"status": status}
                assert _decide(client, proposal, session).status_code == 409
                assert (target.read_text() if target.exists() else None) == after
                assert _approval_event(lines, "pi_edit_result") == {
                    "id": proposal["id"],
                    "status": status,
                }
            assert (
                _approval_event(lines, "choices")[0]["delta"]["content"]
                == "三项操作已完成"
            )
            assert "data: [DONE]" in list(lines)
        _wait_for_release(store, session)
    assert recycled.read_text() == "class Updated {}"
    assert ["was written to disk" in result for result in _tool_results(fake)] == [
        True,
        True,
        False,
    ]
    assert "system Recycle Bin" in _tool_results(fake)[-1]


@pytest.mark.parametrize(
    "decision",
    ["reject", "stale", "timeout", "disconnect", "disconnect_after_approval"],
)
def test_pi_workspace_handles_approval_failures(monkeypatch, tmp_path, decision):
    target = tmp_path / "Example.java"
    target.write_text("class Example {}")
    if decision == "timeout":
        monkeypatch.setattr(pi_runtime, "_approval_timeout", 0.1)
    fake = FakeClient(
        [
            [
                resp_calls(
                    [
                        (
                            "edit",
                            {
                                "file_path": target.name,
                                "old_text": "Example",
                                "new_text": "Updated",
                            },
                        )
                    ]
                )
            ],
            [chunk("已收到工具结果")],
        ]
    )
    session = str(uuid4())
    with _pi_workspace_server(monkeypatch, fake, tmp_path) as (client, store):
        with client.stream(
            "POST", "/v1/agent/chat", json=_workspace_turn(tmp_path, session)
        ) as response:
            lines = response.iter_lines()
            proposal = _approval_event(lines, "pi_edit")
            if decision in ("reject", "stale"):
                if decision == "stale":
                    target.write_text("class ManuallyChanged {}")
                    assert _decide(client, proposal, session).status_code == 409
                else:
                    assert _decide(client, proposal, session, approve=False).json() == {
                        "status": "rejected"
                    }
                result = _approval_event(lines, "pi_edit_result")
                assert result["status"] == (
                    "failed" if decision == "stale" else "rejected"
                )
                assert "data: [DONE]" in list(lines)
                result_message = (
                    "审批前发生了变化"
                    if decision == "stale"
                    else "declined the file operation"
                )
                assert result_message in _tool_results(fake)[0]
            if decision == "timeout":
                assert _approval_event(lines, "pi_edit_result")["status"] == "expired"
                assert "超时" in _approval_event(lines, "error")["message"]
            if decision == "disconnect_after_approval":
                assert _decide(client, proposal, session).json() == {
                    "status": "applied"
                }
                assert _approval_event(lines, "pi_edit_result")["status"] == "applied"
        _wait_for_release(store, session)
        assert _decide(client, proposal, session).status_code == 409
        if decision != "disconnect_after_approval":
            assert len(fake.models.calls) == (
                2 if decision in ("reject", "stale") else 1
            )
    expected = {
        "stale": "class ManuallyChanged {}",
        "disconnect_after_approval": "class Updated {}",
    }
    assert target.read_text() == expected.get(decision, "class Example {}")


def test_pi_workspace_revokes_a_proposal_staged_during_disconnect(
    monkeypatch, tmp_path
):
    target = tmp_path / "Example.java"
    target.write_text("class Example {}")
    staged = Event()
    release = Event()
    stage_proposal = pi_runtime._file_proposal
    proposals = []

    def stage_and_wait(*args):
        proposal = stage_proposal(*args)
        proposals.append(proposal)
        staged.set()
        assert release.wait(timeout=5)
        return proposal

    monkeypatch.setattr(pi_runtime, "_file_proposal", stage_and_wait)
    fake = FakeClient(
        [
            [
                resp_calls(
                    [
                        (
                            "edit",
                            {
                                "file_path": target.name,
                                "old_text": "Example",
                                "new_text": "Updated",
                            },
                        )
                    ]
                )
            ]
        ]
    )
    session = str(uuid4())
    with _pi_workspace_server(monkeypatch, fake, tmp_path) as (client, store):
        try:
            with client.stream(
                "POST", "/v1/agent/chat", json=_workspace_turn(tmp_path, session)
            ):
                assert staged.wait(timeout=5)
        finally:
            release.set()
        _wait_for_release(store, session)
        assert _decide(client, proposals[0], session).status_code == 409
    assert target.read_text() == "class Example {}"


def _wait_for_release(store, session):
    deadline = monotonic() + 5
    while session in store._active and monotonic() < deadline:
        sleep(0.01)
    assert session not in store._active


def test_pi_streams_through_gateway_with_history(monkeypatch, tmp_path):
    release = Event()

    def slow_reply():
        yield chunk("正在生成")
        release.wait(timeout=10)
        yield chunk("结束")

    fake = FakeClient([[chunk("本地"), chunk("回放")], [chunk("第二轮")], slow_reply()])
    session = str(uuid4())
    with _pi_workspace_server(monkeypatch, fake, tmp_path) as (client, store):
        try:
            for prompt, expected in [
                ("第一轮问题", "本地回放"),
                ("接着回答", "第二轮"),
            ]:
                response = client.post(
                    "/v1/agent/chat",
                    json={
                        "model": "gemini-3.8-flash",
                        "prompt": prompt,
                        "session_id": session,
                    },
                )
                assert response.status_code == 200
                lines = list(response.iter_lines())
                assert "data: [DONE]" in lines
                events = [
                    json.loads(line.removeprefix("data: "))
                    for line in lines
                    if line.startswith("data: {")
                ]
                assert (
                    "".join(
                        event["choices"][0]["delta"]["content"]
                        for event in events
                        if "choices" in event
                    )
                    == expected
                )
            history = fake.models.calls[1][1]
            assert [part.text for content in history for part in content.parts] == [
                "第一轮问题",
                "本地回放",
                "接着回答",
            ]
            with client.stream(
                "POST",
                "/v1/agent/chat",
                json={
                    "model": "gemini-3.8-flash",
                    "prompt": "断连测试",
                    "session_id": session,
                },
            ) as response:
                assert "正在生成" in next(response.iter_lines())
            _wait_for_release(store, session)
        finally:
            release.set()
    assert store.history(session)[-1]["content"] == "正在生成"
