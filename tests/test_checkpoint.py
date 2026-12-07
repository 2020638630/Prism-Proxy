import os
from uuid import uuid4

import pytest

from agent_sessions import AgentSessionStore
from conftest import local_test_client
import pi_edits
import prism_gateway as gateway


@pytest.fixture
def checkpoint(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    store = AgentSessionStore(tmp_path / "sessions")
    session, turn = str(uuid4()), str(uuid4())
    store.start(session, model="fixture", workspace=root, permission="ask")
    store.append_messages(
        session, [{"role": "user", "content": "fixture"}], ui={"turn_id": turn}
    )
    return root, store, session, turn


def write(checkpoint, path, text):
    root, store, session, turn = checkpoint
    proposal = pi_edits.stage_write(root, session, path, text)
    assert (
        pi_edits.decide(
            proposal["id"],
            session,
            True,
            checkpoint=lambda snapshot: store.record_undo(
                session,
                workspace=root,
                turn_id=turn,
                operation=proposal["operation"],
                diff=proposal["diff"],
                **snapshot,
            ),
        )
        == "applied"
    )


def test_conflicts_preflight_all_paths_and_success_marks_entire_batch(
    checkpoint, monkeypatch
):
    root, store, session, turn = checkpoint
    monkeypatch.setattr(gateway, "SESSIONS", store)
    for name in ("a.txt", "b.txt", "c.txt"):
        (root / name).write_bytes(b"original")
        write(checkpoint, name, "agent")
    write(checkpoint, "a.txt", "agent second")
    for name in ("a.txt", "c.txt"):
        (root / name).write_bytes(b"outside")
    route = f"/v1/agent/sessions/{session}/turns/{turn}/rollback"
    origin = {"Origin": "http://127.0.0.1:4000"}
    with local_test_client(gateway.app) as client:
        assert client.post(route, json={}).status_code == 403
        response = client.post(route, headers=origin)
        assert response.status_code == 409
        assert set(response.json()["error"]["conflicts"]) == {"a.txt", "c.txt"}
        assert (root / "b.txt").read_bytes() == b"agent"
        assert not any(
            change["undone"] for change in store.get(session)["turns"][0]["changes"]
        )
        (root / "a.txt").write_bytes(b"agent second")
        (root / "c.txt").write_bytes(b"agent")
        only_one = client.post(route, headers=origin, json={"path": "a.txt"})
        assert only_one.status_code == 200 and only_one.json()["paths"] == ["a.txt"]
        assert (root / "a.txt").read_bytes() == b"original"
        assert (root / "b.txt").read_bytes() == b"agent"
        assert client.post(route, headers=origin).json()["paths"] == ["c.txt", "b.txt"]
        assert client.post(route, headers=origin).status_code == 409
        assert all(
            change["undone"] for change in store.get(session)["turns"][0]["changes"]
        )
        for name in ("a.txt", "b.txt", "c.txt"):
            assert (root / name).read_bytes() == b"original"


def test_failed_write_does_not_publish_a_checkpoint(checkpoint, monkeypatch):
    root, store, session, turn = checkpoint
    path = root / "fixture.txt"
    path.write_bytes(b"original")

    def fail(*args, **kwargs):
        raise OSError("fixture operation failed")

    monkeypatch.setattr(store, "record_undo", fail)
    with pytest.raises(OSError):
        write(checkpoint, path.name, "agent")
    assert path.read_bytes() == b"original"
    assert store.get(session)["turns"][0]["changes"] == []


def test_rollback_compensates_earlier_restores_when_journal_fails(
    checkpoint, monkeypatch
):
    root, store, session, turn = checkpoint
    for name in ("a.txt", "b.txt"):
        (root / name).write_bytes(b"original")
        write(checkpoint, name, "agent")

    def fail(*args, **kwargs):
        raise OSError("fixture journal unavailable")

    monkeypatch.setattr(store, "_append", fail)
    with pytest.raises(OSError):
        store.rollback(session, turn)
    assert all((root / name).read_bytes() == b"agent" for name in ("a.txt", "b.txt"))
    assert not any(
        change["undone"] for change in store.get(session)["turns"][0]["changes"]
    )


@pytest.mark.parametrize("junction", [False, True])
def test_checkpoint_declines_redirected_parent(checkpoint, tmp_path, junction):
    root, store, session, turn = checkpoint
    write(checkpoint, "nested/fixture.txt", "agent")
    (root / "nested").rename(root / "old")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "fixture.txt").write_bytes(b"agent")
    target = root / "nested"
    if junction:
        if os.name != "nt":
            pytest.skip("Windows Junction")
        import _winapi

        _winapi.CreateJunction(str(outside), str(target))
    else:
        try:
            target.symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("Symlinks unavailable")
    try:
        with pytest.raises(pi_edits.RollbackConflict) as error:
            store.rollback(session, turn)
        assert error.value.paths == ("nested/fixture.txt",)
        assert (outside / "fixture.txt").read_bytes() == b"agent"
    finally:
        target.rmdir() if junction else target.unlink()
