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
    assert len(session_view["turns"]) == 1
    turn = dict(session_view["turns"][0])
    user_at = turn.pop("user_at")
    reply_at = turn.pop("reply_at")
    assert isinstance(user_at, float) and isinstance(reply_at, float)
    assert reply_at >= user_at
    assert turn == {
        "user": "读配置文件",
        "reply": "已读。",
        "model": "first",
        "thinking": "查找标题。",
        "tools": [{"name": "read", "status": "ok", "call_id": "call_1"}],
        "edits": [],
        "edit_results": [],
        "auto_edits": [],
    }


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


@pytest.mark.parametrize("alias_kind", ["symlink", "junction"])
def test_archive_operations_require_a_plain_archive_directory(tmp_path, alias_kind):
    store = AgentSessionStore(tmp_path / "sessions")
    active = uuid4()
    archived = uuid4()
    store.start(active, model="mock")
    store.start(archived, model="mock")
    store.delete(archived)
    external = tmp_path / "other"
    archive_dir = store.root / "archived"
    archive_dir.rename(external)
    archive_record = external / f"{archived}.jsonl"
    original = archive_record.read_bytes()
    if alias_kind == "junction":
        if os.name != "nt":
            pytest.skip("Windows Junction")
        import _winapi

        _winapi.CreateJunction(str(external), str(archive_dir))
    else:
        try:
            archive_dir.symlink_to(external, target_is_directory=True)
        except OSError:
            pytest.skip("Symlinks unavailable")
    try:
        with pytest.raises(ValueError):
            store.list_archived_sessions()
        with pytest.raises(ValueError):
            store.delete(active)
        with pytest.raises(ValueError):
            store.restore(archived)
        with pytest.raises(ValueError):
            store.purge_archived(archived)
        assert archive_record.read_bytes() == original
        assert store.get(active)
        with pytest.raises(KeyError):
            store.get(archived)
    finally:
        if alias_kind == "junction":
            archive_dir.rmdir()
        else:
            archive_dir.unlink()


def test_archived_file_symlink_is_not_restored_or_deleted(tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    session = uuid4()
    store.start(session, model="mock")
    store.delete(session)
    archived = store.root / "archived" / f"{session}.jsonl"
    original = tmp_path / "original.jsonl"
    archived.rename(original)
    try:
        archived.symlink_to(original)
    except OSError:
        pytest.skip("Symlinks unavailable")
    try:
        assert store.list_archived_sessions() == []
        with pytest.raises(ValueError):
            store.restore(session)
        with pytest.raises(ValueError):
            store.purge_archived(session)
        assert archived.is_symlink()
        assert original.is_file()
    finally:
        archived.unlink()


def test_purge_keeps_a_record_with_a_stale_file_version(tmp_path):
    from local_paths import pin_directory

    record = tmp_path / "record.jsonl"
    record.write_text("initial", encoding="utf-8")
    with pin_directory(tmp_path) as folder:
        old = folder.stat(record.name)
        record.write_text("new revision", encoding="utf-8")
        with pytest.raises(ValueError, match="替换"):
            folder.unlink(record.name, expected=old)
    assert record.read_text(encoding="utf-8") == "new revision"


@pytest.mark.skipif(os.name == "nt", reason="POSIX archive capture")
def test_posix_archive_capture_preserves_a_different_entry(tmp_path, monkeypatch):
    from local_paths import pin_directory

    record = tmp_path / "record.jsonl"
    retained = tmp_path / "retained.jsonl"
    record.write_text("initial", encoding="utf-8")
    with pin_directory(tmp_path) as folder:
        first_listing = folder.stat(record.name)
        record.rename(retained)
        record.write_text("other record", encoding="utf-8")
        # Model a stale pre-capture observation. The actual capture probes
        # its own descriptor, so it must retain the different entry.
        monkeypatch.setattr(folder, "stat", lambda _name: first_listing)
        with pytest.raises(ValueError, match="替换"):
            folder.unlink(record.name, expected=first_listing)
    assert record.read_text(encoding="utf-8") == "other record"
    assert retained.read_text(encoding="utf-8") == "initial"
    assert sorted(entry.name for entry in tmp_path.iterdir()) == [
        "record.jsonl",
        "retained.jsonl",
    ]


@pytest.mark.skipif(os.name != "nt", reason="Windows Junction")
def test_session_store_refuses_a_junction_in_the_configured_root(tmp_path):
    import _winapi

    real_data = tmp_path / "real_data"
    real_data.mkdir()
    alias = tmp_path / "alias"
    _winapi.CreateJunction(str(real_data), str(alias))
    try:
        store = AgentSessionStore(alias / "sessions")
        with pytest.raises((ValueError, OSError)):
            store.start(uuid4(), model="mock")
        assert list(real_data.iterdir()) == []
    finally:
        alias.rmdir()


def test_metadata_appends_and_keeps_pinned_sessions_at_the_top(tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    first, second = str(uuid4()), str(uuid4())
    store.start(first, model="mock", title="Original")
    path = store.root / f"{first}.jsonl"
    original = path.read_bytes()
    store.update_metadata(first, {"title": " Revised ", "pinned": True})
    store.start(second, model="mock")
    assert path.read_bytes().startswith(original)
    assert [item["session_id"] for item in store.list_sessions()] == [first, second]
    assert store.get(first)["title"] == "Revised"
    with store.turn(first), pytest.raises(ValueError, match="进行中"):
        store.update_metadata(first, {"title": "Busy"})
    store.update_metadata(first, {"pinned": False})
    store.append_messages(second, [{"role": "user", "content": "Newer"}])
    assert [item["session_id"] for item in store.list_sessions()] == [second, first]


def test_fork_preserves_prefix_and_excludes_source_undo(tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = str(uuid4())
    store.start(source, model="model-a", workspace=workspace, permission="ask")
    store.append_messages(source, [{"role": "user", "content": "First"}])
    store.append_messages(
        source,
        [{"role": "assistant", "content": "First reply"}],
        ui={"model": "model-a", "auto_edits": [{"undo_id": "original-only"}]},
    )
    store.record_undo(
        source,
        path="sample.txt",
        workspace=workspace,
        original_b64=None,
        after_sha256="0" * 64,
    )
    store.start(source, model="model-b", workspace=workspace, permission="ask")
    store.append_messages(source, [{"role": "user", "content": "Second"}])
    store.append_messages(source, [{"role": "assistant", "content": "Second reply"}])
    source_path = store.root / f"{source}.jsonl"
    original = source_path.read_bytes()
    user_at = store.get(source)["turns"][1]["user_at"]

    branch = store.fork(source, 1, user_at)
    identifier = branch["session_id"]
    assert branch["workspace"] == str(workspace.resolve())
    assert branch["permission"] == "ask"
    assert [(turn["user"], turn["reply"]) for turn in branch["turns"]] == [
        ("First", "First reply")
    ]
    assert branch["turns"][0]["auto_edits"] == []
    assert [model for _, model in store.history_with_models(identifier)] == [
        "model-a",
        "model-a",
    ]
    assert b"original-only" not in (store.root / f"{identifier}.jsonl").read_bytes()
    store.append_messages(identifier, [{"role": "user", "content": "Edited second"}])
    assert store.get(identifier)["turns"][-1]["user"] == "Edited second"
    assert source_path.read_bytes() == original
    with pytest.raises(ValueError, match="不存在"):
        store.fork(source, 2, user_at)


@pytest.mark.skipif(os.name != "nt", reason="Windows Junction")
def test_metadata_and_fork_reject_junction_in_session_root(tmp_path):
    import _winapi

    real = tmp_path / "sessions"
    store = AgentSessionStore(real)
    session_id = str(uuid4())
    store.start(session_id, model="mock")
    journal = real / f"{session_id}.jsonl"
    original = journal.read_bytes()
    alias = tmp_path / "alias"
    _winapi.CreateJunction(str(real), str(alias))
    try:
        aliased = AgentSessionStore(alias)
        for action in (
            lambda: aliased.update_metadata(session_id, {"pinned": True}),
            lambda: aliased.fork(session_id, 0, 0),
        ):
            with pytest.raises((ValueError, OSError)):
                action()
        assert journal.read_bytes() == original
    finally:
        os.rmdir(alias)


def test_search_is_bounded_and_omits_private_journal_events(monkeypatch, tmp_path):
    import agent_sessions

    store = AgentSessionStore(tmp_path / "sessions")
    first, second, archived = (str(uuid4()) for _ in range(3))
    store.start(first, model="mock", title="Needle in title")
    (tmp_path / "workspace-fixture").mkdir()
    store.start(
        second,
        model="mock",
        title="Old session",
        workspace=str(tmp_path / "workspace-fixture"),
    )
    store.append_messages(
        second,
        [
            {"role": "user", "content": "Message with NEEDLE inside"},
            {"role": "assistant", "content": "Independent response"},
            {
                "role": "tool",
                "content": "never-match-tool-output",
                "tool_call_id": "test",
            },
        ],
    )
    store.start(archived, model="mock", title="Needle in archive")
    store.delete(archived)
    assert {hit["match_source"] for hit in store.search("needle")["sessions"]} == {
        "message",
        "title",
    }
    assert (
        store.search("workspace-fixture")["sessions"][0]["match_source"] == "workspace"
    )
    assert store.search("never-match-tool-output")["sessions"] == []
    assert store.search("Needle in archive")["sessions"] == []
    monkeypatch.setattr(agent_sessions, "_SEARCH_RESULTS", 1)
    assert len(store.search("needle")["sessions"]) == 1
    assert store.search("needle")["truncated"]
    monkeypatch.setattr(agent_sessions, "_SEARCH_SESSIONS", 1)
    assert store.search("no match") == {"sessions": [], "truncated": True}
    monkeypatch.setattr(agent_sessions, "_SEARCH_SESSIONS", 4)
    monkeypatch.setattr(agent_sessions, "_SEARCH_BYTES", 8)
    assert store.search("needle") == {"sessions": [], "truncated": True}
    monkeypatch.setattr(agent_sessions, "_SEARCH_ENTRIES", 1)
    assert store.search("needle")["truncated"]


def test_search_does_not_follow_session_file_links(tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    name = str(uuid4())
    target = tmp_path / (name + ".jsonl")
    outside = AgentSessionStore(tmp_path)
    outside.start(name, model="mock", title="hidden-search-fixture")
    store.root.mkdir()
    try:
        (store.root / target.name).symlink_to(target)
    except OSError:
        pytest.skip("Symbolic links require host privileges")
    assert store.search("hidden-search-fixture")["sessions"] == []


def test_partial_tool_history_joins_decisions_by_batch_and_call_id(tmp_path):
    store = AgentSessionStore(tmp_path)
    session = uuid4()
    store.start(session, model="fixture")
    store.append_messages(session, [{"role": "user", "content": "test"}])

    def output(identifier, content):
        return {
            "role": "tool",
            "name": "write",
            "tool_call_id": identifier,
            "content": content,
        }

    store.append_messages(
        session,
        [
            output("a", "first"),
            output("b", "second"),
            output("c", "本轮已取消，未收到工具结果。"),
        ],
        ui={
            "tools": [{"name": "write", "call_id": "a", "status": "ok"}],
            "edit_results": [
                {"id": "2", "call_id": "b", "status": "expired"},
                {"id": "1", "call_id": "a", "status": "applied"},
            ],
        },
    )
    store.append_messages(
        session,
        [output("b", "done")],
        ui={"tools": [{"name": "write", "call_id": "b", "status": "ok"}]},
    )
    turn = AgentSessionStore(tmp_path).get(session)["turns"][0]
    assert [(t["call_id"], t["status"]) for t in turn["tools"]] == [
        ("a", "ok"),
        ("b", "error"),
        ("c", "error"),
        ("b", "ok"),
    ]
