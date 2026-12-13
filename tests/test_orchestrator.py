"""Offline orchestration gates: real Pi tools, local routes and recorded usage."""

import json
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import anyio
import httpx
import pytest

import pi_orchestrator as orch
import pi_runtime
import prism_gateway as vp
from agent_sessions import AgentSessionStore
from conftest import local_test_client
from test_agent_python_runtime import _gateway, _call, _sse
from test_usage_observation import rows
from usage import Usage

ORIGIN = {"Origin": "http://127.0.0.1:4000"}
GATEWAY = "http://127.0.0.1:4000/v1"


def create(workspace, **overrides):
    fields = dict(
        session_id=uuid4(),
        workspace_path=str(workspace),
        workspace_permission="auto_edit",
        planner_model="fixture/planner",
        executor_model="fixture/executor",
        reviewer_model="fixture/reviewer",
        prompt="Inspect the sample",
    )
    return orch.Create(**{**fields, **overrides})


def answer(value):
    return (
        _sse(
            [{"index": 0, "delta": {"content": value}, "finish_reason": "stop"}],
            usage={"prompt_tokens": 8, "completion_tokens": 2},
        )
        + "data: [DONE]\n\n"
    )


def begin(store, body, action="plan", plan_id=None):
    return orch.begin(
        store, body, GATEWAY, "", lambda model: False, action=action, plan_id=plan_id
    )


async def drain(response, decision=None):
    events = []
    try:
        async with anyio.create_task_group() as tasks:
            async for frame in response.body_iterator:
                if frame.startswith("data: {"):
                    payload = json.loads(frame[6:])
                    events.append(payload)
                    if "pi_edit" in payload and decision:
                        tasks.start_soon(decision, payload["pi_edit"])
    finally:
        response.release()
    return events


def run(store, body, action="plan", plan_id=None):
    return anyio.run(drain, begin(store, body, action, plan_id))


def test_plan_protocol_read_only_revise_cancel_restore(tmp_path, monkeypatch):
    store = AgentSessionStore(tmp_path / "sessions")
    monkeypatch.setattr(vp, "SESSIONS", store)
    requests = []
    _gateway(
        monkeypatch,
        iter(
            [
                _call("write", "bad", {"file_path": "bad.txt", "content": "wrong"}),
                answer('{"steps":["inspect"]}'),
                answer('{"steps":["inspect tests"]}'),
            ]
        ),
        requests,
    )
    body = create(tmp_path, enabled_mcp_servers=["external"])
    with local_test_client(vp.app) as client:
        payload = body.model_dump(mode="json")
        assert client.post("/v1/agent/plans", json=payload).status_code == 403
        result = client.post("/v1/agent/plans", json=payload, headers=ORIGIN)
        assert result.status_code == 200, result.text
        events = [
            json.loads(line[6:])
            for line in result.text.splitlines()
            if line.startswith("data: {")
        ]
        plan = events[-1]["pi_plan"]
        assert (
            plan["state"] == "awaiting_approval" and events[-1]["event"] == "plan_ready"
        )
        assert any(
            e.get("pi_tool") == "write" and e["status"] == "error" for e in events
        )
        assert all(
            {"role", "model", "task_id", "plan_id", "revision", "stage"} <= event.keys()
            for event in events
        )
        assert not (tmp_path / "bad.txt").exists()
        names = {tool["function"]["name"] for tool in requests[0][1]["tools"]}
        assert "read" in names and not names.intersection(
            {"write", "edit", "delete", "run_command"}
        )
        sid = payload["session_id"]
        with store.turn(sid):
            pass
        # Simulate a fresh process reading persisted data.
        monkeypatch.setattr(vp, "SESSIONS", AgentSessionStore(store.root))
        url = "/v1/agent/plans/" + plan["plan_id"]
        assert client.get(url, params={"session_id": sid}).json() == plan
        assert client.get("/v1/agent/sessions/" + sid).json()["plans"] == [plan]
        action = {"session_id": sid, "revision": 1}
        revised = client.post(
            url + "/revise",
            headers=ORIGIN,
            json={**action, "feedback": "include tests"},
        )
        assert '"revision": 2' in revised.text and "inspect tests" in revised.text
        assert (
            client.post(url + "/execute", headers=ORIGIN, json=action).status_code
            == 409
        )
        assert (
            client.post(
                url + "/cancel", headers=ORIGIN, json={**action, "revision": 2}
            ).json()["state"]
            == "cancelled"
        )
        assert (
            client.post(
                url + "/execute", headers=ORIGIN, json={**action, "revision": 2}
            ).json()["error"]["state"]
            == "cancelled"
        )
        assert client.get(url, params={"session_id": str(uuid4())}).status_code == 404


@pytest.mark.parametrize(
    "scenario", ["none", "reject", "restore", "changed", "unconfigured"]
)
def test_review_gate_and_exclusive_executor(tmp_path, monkeypatch, scenario):
    store = AgentSessionStore(tmp_path / "sessions")
    body = create(
        tmp_path,
        workspace_permission="ask" if scenario == "reject" else "auto_edit",
        reviewer_model=None if scenario == "unconfigured" else "fixture/reviewer",
    )
    path = tmp_path / "sample.txt"
    path.write_bytes(b"old\n")
    sequence = [answer('{"steps":["inspect sample"]}')]
    if scenario != "none":
        sequence.append(
            _call("write", "first", {"file_path": path.name, "content": "new\n"})
        )
    if scenario == "restore":
        sequence.append(
            _call("write", "second", {"file_path": path.name, "content": "old\n"})
        )
    sequence.append(answer("Task complete."))
    if scenario == "changed":
        sequence.append(answer('{"verdict":"warn","suggestions":["check case"]}'))
    requests = []
    _gateway(monkeypatch, iter(sequence), requests)
    plan = run(store, body)[-1]["pi_plan"]
    action = orch.Action(session_id=body.session_id, revision=1)
    response = begin(store, action, "execute", plan["plan_id"])
    with pytest.raises(orch.Conflict) as busy:
        begin(store, action, "execute", plan["plan_id"])
    assert busy.value.state == "executing"

    async def reject(proposal):
        await pi_runtime.decide_change(proposal["id"], str(body.session_id), False)

    events = anyio.run(drain, response, reject)
    assert events[-1]["pi_plan"]["state"] == "completed", events[-1]
    with pytest.raises(orch.Conflict):
        begin(store, action, "execute", plan["plan_id"])
    reviews = [r for _, r in requests if r["model"].endswith("reviewer")]
    assert len(reviews) == int(scenario == "changed")
    if reviews:
        assert "tools" not in reviews[0]
        patches = json.loads(reviews[0]["messages"][-1]["content"])
        assert patches == [
            {
                "path": "sample.txt",
                "operation": "edit",
                "diff": "--- a/sample.txt\n+++ b/sample.txt\n@@ -1 +1 @@\n-old\n+new\n",
            }
        ]
        assert events[-1]["pi_plan"]["review"]["verdict"] == "warn"
    assert store.get(body.session_id)["turns"][-1]["stage"] == "execute"
    assert not orch._stage_requests


def test_no_review_for_undone_checkpoints():
    changes = orch.Changes()
    changes.observe("note.md", None, b"temporary", "abc")
    assert changes.diff({"abc"}) == []
    changes.observe("note.md", b"temporary", None, None)
    assert changes.diff(set()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows junction")
def test_plan_rejects_junctions_in_session_and_workspace(tmp_path):
    import _winapi

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    _winapi.CreateJunction(str(real), str(link))
    try:
        with pytest.raises((OSError, ValueError)):
            begin(AgentSessionStore(link), create(tmp_path))
        with pytest.raises((OSError, ValueError)):
            begin(AgentSessionStore(tmp_path / "sessions"), create(link))
        assert not list(real.iterdir())
    finally:
        link.rmdir()


def test_substituted_session_root_rejected(tmp_path):
    source = tmp_path / "real"
    source.mkdir()
    link = tmp_path / "linked"
    try:
        link.symlink_to(source, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    with pytest.raises((OSError, ValueError)):
        begin(AgentSessionStore(link), create(tmp_path))
    assert not list(source.iterdir())


@pytest.mark.parametrize("block_review", [False, True])
def test_all_roles_use_real_gateway_ledger_and_budget(
    tmp_path, monkeypatch, block_review
):
    store = AgentSessionStore(tmp_path / "sessions")
    usage = Usage(str(tmp_path / "usage"))
    secret = "sk-" + "test" * 9
    (tmp_path / "new.txt").write_text(secret, encoding="utf-8")
    usage.mode = "block"
    usage.daily_req = 3 if block_review else 100
    usage.rpm = 3 if block_review else 0
    monkeypatch.setattr(vp, "USAGE", usage)
    cfg = {
        "models": ["planner", "executor", "reviewer"],
        "base_url": "http://127.0.0.1:9999/v1",
    }
    monkeypatch.setattr(
        vp.compat,
        "resolve",
        lambda model, *args: ("fixture", model.split("/")[-1], cfg),
    )

    @asynccontextmanager
    async def loopback():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=vp.app)
        ) as client:
            yield client

    monkeypatch.setattr(pi_runtime, "_loopback_client", loopback)
    outputs = iter(
        [
            answer('{"steps":["write"]}'),
            _call("write", "create", {"file_path": "new.txt", "content": "hello"}),
            answer("ok"),
            answer('{"verdict":"pass","suggestions":[]}'),
        ]
    )
    calls = []

    def chunks(cfg, payload):
        calls.append(payload["model"])
        if payload["model"] == "reviewer":
            sent = payload["messages"][-1]["content"]
            assert "hello" in sent and "new.txt" in sent and secret not in sent
        for line in next(outputs).splitlines():
            if line.startswith("data: {"):
                yield json.loads(line[6:])

    monkeypatch.setattr(vp.compat, "iter_chunks", chunks)
    body = create(tmp_path)
    plan = run(store, body)[-1]["pi_plan"]
    events = run(
        store,
        orch.Action(session_id=body.session_id, revision=1),
        "execute",
        plan["plan_id"],
    )
    assert events[-1]["pi_plan"]["state"] == (
        "failed" if block_review else "completed"
    ), events[-1]
    expected = ["plan", "execute", "execute"] + ([] if block_review else ["review"])
    records = rows(usage)
    assert [r["observation"]["stage"] for r in records] == expected
    assert [r["model"] for r in records] == ["fixture/" + m for m in calls]
    assert all(
        r["in"] > 0 and r["observation"]["plan_id"] == plan["plan_id"] for r in records
    )


@pytest.mark.parametrize("file_only", [False, True])
def test_committed_checkpoint_rollback_prevents_review(
    tmp_path, monkeypatch, file_only
):
    store = AgentSessionStore(tmp_path / "sessions")
    body = create(tmp_path)
    requests = []
    _gateway(
        monkeypatch,
        iter(
            [
                answer('{"steps":["write"]}'),
                _call(
                    "write", "create", {"file_path": "temporary.txt", "content": "abc"}
                ),
                answer("done"),
            ]
        ),
        requests,
    )
    plan = run(store, body)[-1]["pi_plan"]
    response = begin(
        store,
        orch.Action(session_id=body.session_id, revision=1),
        "execute",
        plan["plan_id"],
    )

    async def rollback_while_streaming():
        rolled = False
        async for frame in response.body_iterator:
            if not frame.startswith("data: {"):
                continue
            event = json.loads(frame[6:])
            if checkpoint := event.get("pi_checkpoint"):
                result = store.rollback(
                    body.session_id,
                    checkpoint["turn_id"],
                    file_path=checkpoint["path"] if file_only else None,
                )
                rolled = result["status"] == "rolled_back"
            if event.get("event") == "plan_completed":
                assert rolled
        assert rolled

    anyio.run(rollback_while_streaming)
    assert not (tmp_path / "temporary.txt").exists()
    assert [r["model"] for _, r in requests] == [
        "fixture/planner",
        "fixture/executor",
        "fixture/executor",
    ]
    assert store.plan(body.session_id, plan["plan_id"])["state"] == "completed"


def test_interrupted_executor_is_terminal_in_fresh_store(tmp_path, monkeypatch):
    store = AgentSessionStore(tmp_path / "sessions")
    body = create(tmp_path)
    _gateway(monkeypatch, iter([answer('{"steps":["run"]}')]), [])
    plan = run(store, body)[-1]["pi_plan"]
    action = orch.Action(session_id=body.session_id, revision=1)
    pending = begin(store, action, "execute", plan["plan_id"])
    recovered = AgentSessionStore(store.root)
    assert recovered.get(body.session_id)["plans"][0]["state"] == "failed"
    with pytest.raises(orch.Conflict):
        begin(recovered, action, "execute", plan["plan_id"])
    pending.release()
    with store.turn(body.session_id):
        pass


def test_simultaneous_approvals_only_one_executor(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    store = AgentSessionStore(tmp_path / "sessions")
    body = create(tmp_path)
    requests = []
    _gateway(monkeypatch, iter([answer('{"steps":["run"]}'), answer("done")]), requests)
    plan = run(store, body)[-1]["pi_plan"]
    action = orch.Action(session_id=body.session_id, revision=1)
    gate = Barrier(6)

    def approve():
        gate.wait(timeout=5)
        try:
            return begin(store, action, "execute", plan["plan_id"])
        except orch.Conflict:
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(approve) for _ in range(6)]
        winners = [
            response for future in futures if (response := future.result(timeout=10))
        ]
    assert len(winners) == 1
    assert anyio.run(drain, winners[0])[-1]["pi_plan"]["state"] == "completed"
    assert [req["model"] for _, req in requests] == [
        "fixture/planner",
        "fixture/executor",
    ]


def test_invalid_structured_plan_is_terminal(tmp_path, monkeypatch):
    store = AgentSessionStore(tmp_path / "sessions")
    body = create(tmp_path)
    _gateway(monkeypatch, iter([answer("unstructured")]), [])
    events = run(store, body)
    last = events[-1]
    assert last["pi_plan"]["state"] == "failed" and "error" in last
    with pytest.raises(orch.Conflict):
        begin(
            store,
            orch.Action(session_id=body.session_id, revision=1),
            "execute",
            last["plan_id"],
        )
    with store.turn(body.session_id):
        pass


@pytest.mark.parametrize(
    "approve", [True, False, None], ids=["approve", "reject", "disconnect"]
)
def test_executor_approval_survives_heartbeats(tmp_path, monkeypatch, approve):
    store = AgentSessionStore(tmp_path / "sessions")
    body = create(tmp_path, workspace_permission="ask", reviewer_model=None)
    monkeypatch.setattr(pi_runtime, "_approval_heartbeat", 0.01)
    requests = []
    _gateway(
        monkeypatch,
        iter(
            [
                answer('{"steps":["create sample"]}'),
                _call(
                    "write", "first", {"file_path": "sample.txt", "content": "sample"}
                ),
                answer("Finished."),
            ]
        ),
        requests,
    )
    plan = run(store, body)[-1]["pi_plan"]
    action = orch.Action(session_id=body.session_id, revision=1)
    response = begin(store, action, "execute", plan["plan_id"])
    session = str(body.session_id)

    async def wait_and_decide():
        count = 0
        proposal = None
        events = []
        try:
            with anyio.fail_after(5):
                async with anyio.create_task_group() as tasks:
                    async for frame in response.body_iterator:
                        if frame.startswith(":"):
                            assert frame == ": waiting for approval\n\n"
                            assert not (tmp_path / "sample.txt").exists()
                            count += 1
                            if count == 2:
                                if approve is None:
                                    await response.body_iterator.aclose()
                                    break
                                tasks.start_soon(
                                    pi_runtime.decide_change,
                                    proposal["id"],
                                    session,
                                    approve,
                                )
                        elif frame.startswith("data: {"):
                            event = json.loads(frame[6:])
                            assert "error" not in event, event.get("error")
                            if "pi_edit" in event:
                                proposal = event["pi_edit"]
                            events.append(event)
        finally:
            response.release()
        assert count >= 2
        assert proposal["id"] not in pi_runtime._active_approvals
        if approve is None:
            with pytest.raises(ValueError):
                await pi_runtime.decide_change(proposal["id"], session, True)
            return
        assert events[-1]["pi_plan"]["state"] == "completed"
        assert len([e for e in events if "pi_edit_result" in e]) == 1

    anyio.run(wait_and_decide)
    assert (tmp_path / "sample.txt").exists() == bool(approve)
    assert len(requests) == (2 if approve is None else 3)
    with store.turn(session):
        expected = "failed" if approve is None else "completed"
        assert store.plan(session, plan["plan_id"])["state"] == expected


@pytest.mark.parametrize("outcome", ["disconnect", "timeout", "cancel"])
@pytest.mark.parametrize(
    "name,args",
    [
        ("write", {"file_path": "sample.txt", "content": "sample"}),
        (
            "edit",
            {"file_path": "sample.txt", "old_text": "before", "new_text": "after"},
        ),
        ("delete", {"file_path": "sample.txt"}),
        ("run_command", {"command": "pytest -q"}),
    ],
)
def test_asgi_approval_terminal_history(tmp_path, monkeypatch, outcome, name, args):
    sample = tmp_path / "sample.txt"
    if name in {"edit", "delete"}:
        sample.write_text("before", encoding="utf8")
    monkeypatch.setattr(pi_runtime.pi_recycle, "supported", lambda: True)

    def unexpected(*args, **kwargs):
        pytest.fail("unapproved operation")

    monkeypatch.setattr(pi_runtime.pi_recycle, "recycle_file", unexpected)
    monkeypatch.setattr(pi_runtime.agent_tools, "run_command", unexpected)
    store = AgentSessionStore(tmp_path / "sessions")
    body = create(tmp_path, workspace_permission="ask", reviewer_model=None)
    monkeypatch.setattr(pi_runtime, "_approval_heartbeat", 0.01)
    if outcome == "timeout":
        monkeypatch.setattr(pi_runtime, "_approval_timeout", 0.15)
    _gateway(
        monkeypatch,
        iter(
            [
                answer('{"steps":["write"]}'),
                _call(name, "c1", args),
            ]
        ),
        [],
    )
    plan = run(store, body)[-1]["pi_plan"]
    session = str(body.session_id)
    response = begin(
        store,
        orch.Action(session_id=body.session_id, revision=1),
        "execute",
        plan["plan_id"],
    )

    async def drive():
        disconnect = anyio.Event()
        beats = 0
        proposal = None

        async def receive():
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal beats, proposal
            frame = message.get("body", b"").decode()
            if frame.startswith("data: {"):
                event = json.loads(frame[6:])
                if "pi_edit" in event:
                    proposal = event["pi_edit"]
            if frame.startswith(":"):
                beats += 1
                if beats == 2:
                    if outcome == "disconnect":
                        disconnect.set()
                    elif outcome == "cancel":
                        scope.cancel()

        with anyio.fail_after(5), anyio.CancelScope() as scope:
            await response(
                {"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send
            )
        if outcome != "timeout":
            assert beats >= 2
        assert proposal["id"] not in pi_runtime._active_approvals
        with pytest.raises(ValueError):
            await pi_runtime.decide_change(proposal["id"], session, True)
        return proposal["id"]

    identifier = anyio.run(drive)
    if name in {"edit", "delete"}:
        assert sample.read_text(encoding="utf8") == "before"
    else:
        assert not sample.exists()
    with store.turn(session):
        fresh = AgentSessionStore(store.root)
        assert fresh.plan(session, plan["plan_id"])["state"] == "failed"
        turn = fresh.get(session)["turns"][-1]
    assert [(t["call_id"], t["status"]) for t in turn["tools"]] == [("c1", "error")]
    assert turn["edits"][0]["call_id"] == "c1"
    (decision,) = turn["edit_results"]
    assert decision["id"] == identifier and decision["call_id"] == "c1"
    assert decision["status"] == ("expired" if outcome == "timeout" else "failed")
    assert decision["message"]
