import json
import logging
from uuid import uuid4

import httpx

from agent_sessions import AgentSessionStore
from conftest import local_test_client
from test_proxy import FakeClient, _ns, chunk
import prism_gateway as vp

ORIGIN = {"Origin": "http://127.0.0.1:4000"}


def test_session_routes_restore_compact_and_archive(monkeypatch, tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    monkeypatch.setattr(vp, "SESSIONS", store)
    session_id = str(uuid4())
    store.start(session_id, model="gemini-3.8-flash", title="Synthetic project")
    store.append_messages(
        session_id, [{"role": "user", "content": "Inspect sample.java"}]
    )
    store.append_messages(
        session_id, [{"role": "assistant", "content": "The sample compiles."}]
    )

    def capture(request):
        assert str(request.url) == "http://127.0.0.1:4000/v1/chat/completions"
        assert request.headers["x-session-id"] == session_id
        payload = json.loads(request.content)
        assert payload["model"] == "gemini-3.8-flash"
        assert "sample.java" in payload["messages"][-1]["content"]
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Continue from sample.java."}}]},
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        vp.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(capture), **kwargs),
    )
    url = f"/v1/agent/sessions/{session_id}"
    with local_test_client(vp.app) as client:
        assert (
            client.get(url, headers={"Origin": "http://example.invalid"}).status_code
            == 403
        )
        assert (
            client.get("/v1/agent/sessions").json()["sessions"][0]["session_id"]
            == session_id
        )
        restored = client.get(url).json()
        assert restored["turns"][0]["user"] == "Inspect sample.java"
        assert (
            client.post(
                url + "/compact", json={"model": "gemini-3.8-flash"}
            ).status_code
            == 403
        )
        assert client.post(
            url + "/compact", headers=ORIGIN, json={"model": "gemini-3.8-flash"}
        ).json() == {"summary": "Continue from sample.java."}
        assert "Continue from sample.java." in store.history(session_id)[0]["content"]
        assert client.get(url).json()["turns"][0]["reply"] == "The sample compiles."
        assert client.delete(url, headers=ORIGIN).json() == {"status": "archived"}
        assert client.get(url).status_code == 404


def test_only_opted_in_local_agent_streams_gemini_thoughts(monkeypatch):
    part = _ns(text="Synthetic reasoning", thought=True, function_call=None)
    chunk_with_thought = chunk("Synthetic answer")
    chunk_with_thought.candidates[0].content.parts.insert(0, part)
    fake = FakeClient([[chunk_with_thought], [chunk_with_thought]])
    monkeypatch.setattr(vp, "get_client", lambda: fake)
    payload = {
        "model": "gemini-3.8-flash",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    with local_test_client(vp.app) as client:
        regular = client.post("/v1/chat/completions", json=payload)
        agent = client.post(
            "/v1/chat/completions", headers={"x-pi-reasoning": "1"}, json=payload
        )
    assert regular.status_code == agent.status_code == 200
    assert "Synthetic reasoning" not in regular.text
    assert '"reasoning_content": "Synthetic reasoning"' in agent.text
    assert '"content": "Synthetic answer"' in agent.text
    assert fake.models.calls[-1][2].thinking_config.include_thoughts is True


def test_restored_session_keeps_vision_attachment_and_per_message_model(tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    session_id = str(uuid4())
    url = "data:image/png;base64,AAAA"
    image_message = {
        "role": "user",
        "content": [
            {"type": "text", "text": "Inspect the image"},
            {"type": "image_url", "image_url": {"url": url}},
        ],
    }
    store.start(session_id, model="gemini-3.8-flash")
    store.append_messages(
        session_id, [image_message, {"role": "assistant", "content": "Vision response"}]
    )
    store.start(session_id, model="deepseek/deepseek-flash")
    store.append_messages(
        session_id,
        [
            {"role": "user", "content": "Continue"},
            {
                "role": "assistant",
                "content": "Text response",
                "reasoning_content": "Synthetic provider reasoning",
            },
        ],
    )
    tagged = store.history_with_models(session_id)
    assert [model for _, model in tagged] == ["gemini-3.8-flash"] * 2 + [
        "deepseek/deepseek-flash"
    ] * 2
    assert tagged[0][0] == image_message
    assert tagged[-1][0]["reasoning_content"] == "Synthetic provider reasoning"
    assert store.get(session_id)["turns"][0]["attachments"][0]["url"] == url


def test_workspace_folder_browse_route(tmp_path):
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    notes = tmp_path / "notes"
    notes.mkdir()
    (tmp_path / ".secret").mkdir()
    (tmp_path / "readme.txt").write_text("ignore file\n", encoding="utf-8")

    with local_test_client(vp.app) as client:
        assert (
            client.get(
                "/local/pi-workspace/browse",
                headers={"Origin": "http://example.invalid"},
            ).status_code
            == 403
        )

        root_res = client.get("/local/pi-workspace/browse")
        assert root_res.status_code == 200
        root_data = root_res.json()
        assert root_data["roots"] and isinstance(root_data["shortcuts"], list)
        assert isinstance(root_data["entries"], list)

        target_res = client.get(
            "/local/pi-workspace/browse", params={"path": str(tmp_path)}
        )
        assert target_res.status_code == 200
        payload = target_res.json()
        assert payload["path"] == str(tmp_path.resolve())
        assert payload["parent"] == str(tmp_path.resolve().parent)
        assert [(e["name"], e["is_repo"]) for e in payload["entries"]] == [
            ("demo-repo", True),
            ("notes", False),
        ]

        assert (
            client.get(
                "/local/pi-workspace/browse",
                params={"path": str(tmp_path / "missing")},
            ).status_code
            == 400
        )
        assert (
            client.get(
                "/local/pi-workspace/browse", params={"path": "relative/path"}
            ).status_code
            == 400
        )


def test_archived_sessions_restore_purge_and_turn_timestamps(monkeypatch, tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    monkeypatch.setattr(vp, "SESSIONS", store)
    first_id, second_id = str(uuid4()), str(uuid4())
    for sid, title in ((first_id, "First"), (second_id, "Second")):
        store.start(sid, model="gemini-3.8-flash", title=title)
        store.append_messages(sid, [{"role": "user", "content": f"hello {title}"}])
        store.append_messages(sid, [{"role": "assistant", "content": f"reply {title}"}])

    with local_test_client(vp.app) as client:
        detail = client.get(f"/v1/agent/sessions/{first_id}").json()
        assert isinstance(detail["turns"][0]["user_at"], float)
        assert isinstance(detail["turns"][0]["reply_at"], float)

        assert (
            client.get(
                "/v1/agent/sessions/archived",
                headers={"Origin": "http://example.invalid"},
            ).status_code
            == 403
        )
        assert client.get("/v1/agent/sessions/archived").json() == {"sessions": []}

        assert (
            client.delete(f"/v1/agent/sessions/{first_id}", headers=ORIGIN).status_code
            == 200
        )
        assert (
            client.delete(f"/v1/agent/sessions/{second_id}", headers=ORIGIN).status_code
            == 200
        )
        archived = client.get("/v1/agent/sessions/archived").json()["sessions"]
        assert {item["session_id"] for item in archived} == {first_id, second_id}
        assert all(isinstance(item["archived_at"], float) for item in archived)

        restored = client.post(
            f"/v1/agent/sessions/archived/{first_id}/restore", headers=ORIGIN
        )
        assert restored.status_code == 200
        assert restored.json() == {"status": "restored", "session_id": first_id}
        assert [
            s["session_id"] for s in client.get("/v1/agent/sessions").json()["sessions"]
        ] == [first_id]

        purged_one = client.delete(
            f"/v1/agent/sessions/archived/{second_id}", headers=ORIGIN
        )
        assert purged_one.status_code == 200
        assert client.get("/v1/agent/sessions/archived").json() == {"sessions": []}
        assert (
            client.delete(
                f"/v1/agent/sessions/archived/{second_id}", headers=ORIGIN
            ).status_code
            == 404
        )

        client.delete(f"/v1/agent/sessions/{first_id}", headers=ORIGIN)
        endpoint = "/v1/agent/sessions/archived"
        visible = client.get(endpoint).json()["sessions"]
        purged_all = client.request(
            "DELETE", endpoint, headers=ORIGIN, json=_purge_selection(visible)
        )
        assert purged_all.status_code == 200
        assert purged_all.json() == {"status": "purged", "purged": 1}
        assert client.get("/v1/agent/sessions/archived").json() == {"sessions": []}


def _purge_selection(rows):
    return {
        "targets": [
            {
                "session_id": row["session_id"],
                "archive_version": row["archive_version"],
            }
            for row in rows
        ]
    }


def _archive_example(store, number):
    session_id = str(uuid4())
    store.start(session_id, model="gemini-3.8-flash", title=f"Example {number}")
    store.delete(session_id)
    return session_id


def test_bulk_purge_only_deletes_confirmed_visible_entries(monkeypatch, tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    monkeypatch.setattr(vp, "SESSIONS", store)
    identifiers = {_archive_example(store, number) for number in range(103)}
    archive = store.root / "archived"
    damaged = archive / f"{uuid4()}.jsonl"
    damaged.write_bytes(b"unreadable journal\n")
    stray = archive / "notes.jsonl"
    stray.write_bytes(b"synthetic fixture\n")
    endpoint = "/v1/agent/sessions/archived"

    with local_test_client(vp.app) as client:
        rows = client.get(endpoint).json()["sessions"]
        visible = {row["session_id"] for row in rows}
        assert len(visible) == 100
        assert visible <= identifiers

        late = _archive_example(store, "created after confirmation")
        assert client.delete(endpoint, headers=ORIGIN).status_code == 422
        assert all(
            (archive / f"{identifier}.jsonl").is_file() for identifier in visible
        )

        response = client.request(
            "DELETE", endpoint, headers=ORIGIN, json=_purge_selection(rows)
        )
        assert response.status_code == 200
        assert response.json() == {"status": "purged", "purged": 100}
        survivors = {path.stem for path in archive.glob("*.jsonl")}
        assert survivors == (identifiers - visible) | {late, damaged.stem, stray.stem}


def test_bulk_purge_stale_confirmation_does_not_delete_other_entries(
    monkeypatch, tmp_path
):
    store = AgentSessionStore(tmp_path / "sessions")
    monkeypatch.setattr(vp, "SESSIONS", store)
    unchanged = _archive_example(store, "unchanged")
    changed = _archive_example(store, "changed")
    endpoint = "/v1/agent/sessions/archived"

    with local_test_client(vp.app) as client:
        rows = client.get(endpoint).json()["sessions"]
        by_id = {row["session_id"]: row for row in rows}
        selection = _purge_selection([by_id[unchanged], by_id[changed]])
        store.restore(changed)
        store.append_messages(changed, [{"role": "user", "content": "new message"}])
        store.delete(changed)

        duplicate = _purge_selection([by_id[unchanged], by_id[unchanged]])
        assert (
            client.request(
                "DELETE", endpoint, headers=ORIGIN, json=duplicate
            ).status_code
            == 409
        )
        response = client.request("DELETE", endpoint, headers=ORIGIN, json=selection)
        assert response.status_code == 409
        assert "重新确认" in response.json()["error"]["message"]
        assert {
            row["session_id"] for row in client.get(endpoint).json()["sessions"]
        } == {
            unchanged,
            changed,
        }


def test_chat_spa_and_legacy_query_share_local_access_guard(monkeypatch, tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<main>SPA fixture</main>", encoding="utf-8")
    monkeypatch.setattr(vp, "WEB_ROOT", tmp_path)
    with local_test_client(vp.app) as client:
        for path in ("/chat", "/model-settings?tab=chat"):
            response = client.get(path)
            assert response.status_code == 200
            assert response.text == "<main>SPA fixture</main>"
            assert response.headers["cache-control"] == "no-store"
            assert (
                client.get(
                    path, headers={"Origin": "https://example.invalid"}
                ).status_code
                == 403
            )
    with local_test_client(vp.app, peer="192.0.2.1") as client:
        assert client.get("/chat").status_code == 403


def test_update_and_fork_routes_preserve_source_journal(monkeypatch, tmp_path):
    from proxy_access import ProxyAccessMiddleware, RejectedOriginLog

    store = AgentSessionStore(tmp_path / "sessions")
    monkeypatch.setattr(vp, "SESSIONS", store)
    source = str(uuid4())
    store.start(source, model="fake")
    store.append_messages(source, [{"role": "user", "content": "Original request"}])
    store.append_messages(source, [{"role": "assistant", "content": "Original answer"}])
    path = f"/v1/agent/sessions/{source}"
    journal = store.root / f"{source}.jsonl"
    original = journal.read_bytes()
    turn = {"turn_index": 0, "user_at": store.get(source)["turns"][0]["user_at"]}
    auth = {"Authorization": "Bearer synthetic-test-key"}
    headers = {**ORIGIN, **auth}
    app = ProxyAccessMiddleware(
        vp.app,
        key="synthetic-test-key",
        origins=[],
        rejected_origins=RejectedOriginLog(),
    )
    with local_test_client(app) as client:
        assert (
            client.patch(path, json={"title": "Denied"}, headers=ORIGIN).status_code
            == 401
        )
        assert client.post(path + "/fork", json=turn, headers=ORIGIN).status_code == 401
        assert (
            client.patch(path, json={"title": "Denied"}, headers=auth).status_code
            == 403
        )
        assert (
            client.patch(path, json={"pinned": "yes"}, headers=headers).status_code
            == 422
        )
        assert (
            client.patch(path, json={"title": "  "}, headers=headers).status_code == 409
        )

        metadata = client.patch(
            path, json={"title": "Renamed", "pinned": True}, headers=headers
        )
        assert metadata.status_code == 200
        assert metadata.json()["title"] == "Renamed"
        assert metadata.json()["pinned"] is True
        after_metadata = journal.read_bytes()
        assert after_metadata.startswith(original)

        conflict = client.post(
            path + "/fork", json={**turn, "user_at": 0.0}, headers=headers
        )
        assert conflict.status_code == 409
        result = client.post(path + "/fork", json=turn, headers=headers)
        assert result.status_code == 201
        branch = result.json()
        assert branch["session_id"] != source
        assert branch["forked_from"] == source
        assert branch["fork_turn_index"] == 0
        assert branch["turns"] == []
        assert (
            client.get(
                f"/v1/agent/sessions/{branch['session_id']}", headers=headers
            ).json()
            == branch
        )
        assert journal.read_bytes() == after_metadata


def test_search_route_has_local_gateway_auth_and_no_cache(monkeypatch, tmp_path):
    store = AgentSessionStore(tmp_path / "sessions")
    monkeypatch.setattr(vp, "SESSIONS", store)
    monkeypatch.setattr(vp.GATEWAY_SETTINGS, "key", "search-fixture-key")
    session_id = str(uuid4())
    store.start(session_id, model="mock", title="A different title")
    store.append_messages(
        session_id, [{"role": "user", "content": "A searchable marker"}]
    )
    path = "/v1/agent/sessions/search"
    headers = {"Authorization": "Bearer search-fixture-key", **ORIGIN}
    with local_test_client(vp.app) as client:
        assert client.get(path, params={"q": "marker"}).status_code == 401
        assert (
            client.get(
                path,
                params={"q": "marker"},
                headers={**headers, "Origin": "http://example.invalid"},
            ).status_code
            == 403
        )
        assert (
            client.get(path, params={"q": "x" * 121}, headers=headers).status_code
            == 400
        )
        response = client.get(path, params={"q": "marker"}, headers=headers)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["sessions"][0]["session_id"] == session_id


def test_search_terms_are_omitted_from_gateway_access_logs():
    url = "/v1/agent/sessions/search?q=private-testing-phrase"
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "fixture",
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", url, "1.1", 200),
        None,
    )
    assert vp._omit_search_query(record)
    assert "private-testing-phrase" not in record.getMessage()
    assert "/v1/agent/sessions/search HTTP" in record.getMessage()
