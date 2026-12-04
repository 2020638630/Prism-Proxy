import json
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
