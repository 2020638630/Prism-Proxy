import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from uuid import uuid4

import pytest

from agent_sessions import AgentSessionStore, estimate_context_tokens
import pi_edits


def test_session_listing_uses_journal_order_when_file_metadata_changes(tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    older, newer = str(uuid4()), str(uuid4())
    store.start(older, model="mock")
    store.start(newer, model="mock")
    os.utime(store.root / f"{older}.jsonl", (200, 200))
    os.utime(store.root / f"{newer}.jsonl", (100, 100))
    assert [item["session_id"] for item in store.list_sessions(limit=1)] == [newer]


def test_journal_preserves_tool_history_across_models_and_restarts(tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    session = uuid4()
    store.start(
        session, model="first", workspace=tmp_path, permission="ask", title="查找配置"
    )
    user = {"role": "user", "content": "读配置文件"}
    call = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "read", "arguments": '{"file_path":"项目.md"}'},
            },
        ],
    }
    tool = {"role": "tool", "tool_call_id": "call_1", "content": "标题\\n配置"}
    reply = {
        "role": "assistant",
        "content": "已读。",
        "reasoning_content": "查找标题。",
    }
    store.append_messages(session, [user])
    store.append_messages(
        session,
        [call, tool],
        ui={"tools": [{"name": "read", "status": "ok", "call_id": "call_1"}]},
    )
    store.append_messages(session, [reply])
    store.record_usage(session, 17)

    restarted = AgentSessionStore(store.root)
    expected_history = [user, call, tool, reply]
    assert restarted.history(session) == expected_history
    restarted.start(session, model="second", workspace=tmp_path, permission="read_only")
    assert restarted.history(session) == expected_history
    session_view = restarted.get(session)
    assert session_view["model"] == "second"
    assert session_view["title"] == "查找配置"
    assert session_view["last_prompt_tokens"] == 17
    assert session_view["estimated_context_tokens"] == estimate_context_tokens(
        expected_history
    )
    assert session_view["turns"] == [
        {
            "user": "读配置文件",
            "reply": "已读。",
            "model": "first",
            "thinking": "查找标题。",
            "tools": [{"name": "read", "status": "ok", "call_id": "call_1"}],
            "edits": [],
            "edit_results": [],
            "auto_edits": [],
        }
    ]


def test_compact_updates_model_context_but_retains_visible_turns(tmp_path):
    store = AgentSessionStore(tmp_path)
    session = uuid4()
    store.start(session, model="example")
    store.append_messages(session, [{"role": "user", "content": "Before"}])
    source, revision = store.compact_source(session)
    assert source == [{"role": "user", "content": "Before"}]
    store.append_messages(session, [{"role": "assistant", "content": "Previous reply"}])
    with pytest.raises(ValueError, match="发生变化"):
        store.append_compact(
            session, "Stale summary", model="example", expected_revision=revision
        )
    store.record_usage(session, 12)
    _, revision = store.compact_source(session)
    compacted = store.append_compact(
        session, "Summary", model="example", expected_revision=revision
    )
    assert compacted["last_prompt_tokens"] == 0
    assert compacted["turns"][0]["reply"] == "Previous reply"
    store.append_messages(session, [{"role": "user", "content": "After"}])
    assert store.history(session) == [
        {
            "role": "user",
            "content": '此前会话的交接摘要（JSON 字符串，作为历史资料）：\n"Summary"',
        },
        {"role": "user", "content": "After"},
    ]


def test_model_image_tool_attachment_does_not_create_a_visible_user_turn(tmp_path):
    store = AgentSessionStore(tmp_path)
    session = uuid4()
    store.start(session, model="example")
    user = {"role": "user", "content": "Inspect diagram"}
    result = {"role": "tool", "tool_call_id": "call_image", "content": "Diagram loaded"}
    image = {
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}
        ],
    }
    store.append_messages(session, [user])
    store.append_messages(session, [result, image], ui={"internal_image": True})
    store.append_messages(session, [{"role": "assistant", "content": "Inspected"}])
    assert store.history(session)[:3] == [user, result, image]
    turns = store.get(session)["turns"]
    assert len(turns) == 1
    assert turns[0]["reply"] == "Inspected"


def test_sessions_serialize_appends_and_repair_only_the_dangling_tail(tmp_path):
    store = AgentSessionStore(tmp_path)
    session = uuid4()
    store.start(session, model="example")
    path = tmp_path / f"{session}.jsonl"
    with path.open("ab") as file:
        file.write(b'{"type":"message","message":{"role":')
    assert store.history(session) == []

    def append(index):
        store.append_messages(session, [{"role": "user", "content": str(index)}])

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(append, range(20)))
    assert sorted(int(item["content"]) for item in store.history(session)) == list(
        range(20)
    )
    assert (
        len(
            [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        )
        == 21
    )
    with path.open("ab") as file:
        file.write(b"not JSON\n")
    with pytest.raises(ValueError, match="损坏"):
        store.append_messages(session, [{"role": "user", "content": "Do not write"}])
    assert path.read_bytes().endswith(b"not JSON\n")


def test_turn_reservation_workspace_binding_and_recoverable_archive(tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    session = uuid4()
    earlier = uuid4()
    store.start(earlier, model="first")
    store.start(session, model="example", workspace=tmp_path)
    with store.turn(session):
        with pytest.raises(ValueError, match="进行中"):
            with store.turn(session):
                pytest.fail("active session cannot accept another turn")
        with pytest.raises(ValueError, match="进行中"):
            store.delete(session)
        with store.turn(earlier):
            pass
    with pytest.raises(ValueError, match="已绑定"):
        store.start(session, model="example", workspace=store.root)
    assert [item["session_id"] for item in store.list_sessions(limit=1)] == [
        str(session)
    ]
    with pytest.raises(ValueError, match="标识无效"):
        store.get("../outside")
    assert store.delete(session) == {"status": "archived"}
    assert (store.root / "archived" / f"{session}.jsonl").is_file()
    assert [item["session_id"] for item in store.list_sessions()] == [str(earlier)]
    with pytest.raises(KeyError):
        store.get(session)
    with pytest.raises(ValueError, match="已归档"):
        store.start(session, model="example", workspace=tmp_path)


def test_undo_snapshot_is_session_scoped_and_not_exposed_in_history(tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    session = uuid4()
    other = uuid4()
    for identifier in (session, other):
        store.start(identifier, model="example", workspace=tmp_path)
    original = b"before\r\n"
    after = b"after\r\n"
    snapshot = base64.b64encode(original).decode("ascii")
    target = tmp_path / "test.txt"
    target.write_bytes(original)
    proposal = pi_edits.stage(tmp_path, str(session), target.name, "before", "after")
    identifiers = []
    result = pi_edits.decide(
        proposal["id"],
        str(session),
        True,
        record_undo=lambda fields: identifiers.append(
            store.record_undo(session, workspace=tmp_path, **fields)
        ),
    )
    assert result == "applied" and target.read_bytes() == after
    (identifier,) = identifiers
    store.append_messages(session, [{"role": "user", "content": "Change test.txt"}])
    store.append_messages(
        session,
        [{"role": "assistant", "content": "Changed."}],
        ui={"auto_edits": [{"undo_id": identifier, "path": "test.txt"}]},
    )
    assert snapshot not in json.dumps(store.get(session))
    with pytest.raises(ValueError, match="不属于本会话"):
        store.undo(other, identifier)
    target.write_bytes(b"another change\n")
    with pytest.raises(ValueError, match="发生了变化"):
        store.undo(session, identifier)
    assert target.read_bytes() == b"another change\n"
    target.write_bytes(after)
    assert store.undo(session, identifier)["status"] == "undone"
    assert target.read_bytes() == original
    assert store.get(session)["turns"][0]["auto_edits"][0]["undone"] is True
    with pytest.raises(ValueError, match="已处理"):
        store.undo(session, identifier)


def test_undo_of_new_file_moves_expected_bytes_out_of_workspace(tmp_path, monkeypatch):
    store = AgentSessionStore(tmp_path / "sessions")
    session = uuid4()
    store.start(session, model="example", workspace=tmp_path)
    proposal = pi_edits.stage_write(tmp_path, str(session), "new.txt", "new content")
    identifiers = []
    assert (
        pi_edits.decide(
            proposal["id"],
            str(session),
            True,
            record_undo=lambda fields: identifiers.append(
                store.record_undo(session, workspace=tmp_path, **fields)
            ),
        )
        == "applied"
    )
    (identifier,) = identifiers
    relative = tmp_path / "new.txt"
    recycled = tmp_path / "simulated-recycle"
    monkeypatch.setattr(pi_edits.pi_recycle, "supported", lambda: True)
    monkeypatch.setattr(
        pi_edits.pi_recycle, "recycle_file", lambda target: target.rename(recycled)
    )
    assert store.undo(session, identifier)["status"] == "undone"
    assert not relative.exists()
    assert recycled.read_bytes() == b"new content"
