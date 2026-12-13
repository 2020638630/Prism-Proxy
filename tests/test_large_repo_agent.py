"""Offline coverage for large-workspace exploration and turn budgets."""

from copy import deepcopy

import agent_tools
from uuid import uuid4

import anyio
import pytest
from agent_events import as_sse

import pi_runtime as runtime
from agent_sessions import AgentSessionStore


def tool_frame(number):
    return {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "delta": {
                    "tool_calls": [
                        {
                            "id": f"read-{number}",
                            "function": {
                                "name": "read",
                                "arguments": '{"file_path":"synthetic.txt"}',
                            },
                        }
                    ]
                },
            }
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 3},
    }


def text_frame(text):
    return {
        "choices": [{"finish_reason": "stop", "delta": {"content": text}}],
        "usage": {"prompt_tokens": 13, "completion_tokens": 4},
    }


def run_turn(tmp_path, monkeypatch, responses, *, read_results=()):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pom.xml").write_text(
        "<modules><module>demo</module></modules>", encoding="utf-8"
    )
    (workspace / "AGENTS.md").write_text(
        "Follow local workspace conventions.", encoding="utf-8"
    )
    store = AgentSessionStore(tmp_path / "sessions")
    request = runtime.PiRequest(
        model="synthetic-model",
        prompt="总结工作区。",
        session_id=uuid4(),
        workspace=True,
    )
    outgoing = []
    next_response = iter(responses)
    next_result = iter(read_results)

    async def fake_completion(client, gateway, body, headers, clock):
        outgoing.append(deepcopy(body))
        response = next(next_response)
        if isinstance(response, Exception):
            raise response
        yield response

    def fake_read(workspace_arg, file_path):
        assert workspace_arg == workspace
        assert file_path == "synthetic.txt"
        return next(next_result)

    original_overview = runtime.agent_tools.workspace_overview
    overview_calls = []

    def overview(root):
        overview_calls.append(root)
        return original_overview(root)

    monkeypatch.setattr(runtime, "_completion_frames", fake_completion)
    monkeypatch.setattr(runtime.agent_tools, "_read_lines", fake_read)
    monkeypatch.setattr(runtime.agent_tools, "workspace_overview", overview)

    async def consume():
        return [
            line
            async for line in as_sse(
                runtime.turn_events(
                    request, "http://127.0.0.1:4000/v1", "", workspace, store, False
                )
            )
        ]

    events = "".join(anyio.run(consume))
    assert overview_calls == [workspace]
    assert all(body["messages"][0] == outgoing[0]["messages"][0] for body in outgoing)
    journal = (store.root / f"{request.session_id}.jsonl").read_text(encoding="utf-8")
    return outgoing, events, journal


def test_tool_limit_warns_in_new_suffix_and_finishes_without_tools(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime, "_max_steps", 3)
    requests, events, journal = run_turn(
        tmp_path,
        monkeypatch,
        [tool_frame(i) for i in range(3)] + [text_frame("阶段性架构总结")],
        read_results=["raw evidence 1", "raw evidence 2", "raw evidence 3"],
    )
    assert len(requests) == 4
    assert "Workspace instructions (AGENTS.md)" in requests[0]["messages"][0]["content"]
    assert "Maven modules (1)" in requests[0]["messages"][0]["content"]
    for previous, following in zip(requests, requests[1:]):
        assert (
            following["messages"][: len(previous["messages"])] == previous["messages"]
        )
    assert "仅剩 2 步" in requests[1]["messages"][-1]["content"]
    assert "仅剩 1 步" in requests[2]["messages"][-1]["content"]
    final = requests[-1]
    assert all("tools" in request for request in requests[:-1])
    assert "tools" not in final
    assert final["messages"][-1]["content"] == runtime._FINAL_SYNTHESIS_PROMPT
    assert "pi_notice" in events and events.endswith("data: [DONE]\n\n")
    assert '"prompt_tokens": 46' in events and '"completion_tokens": 13' in events
    assert "阶段性架构总结" in journal and "raw evidence 3" in journal
    assert (
        "系统预算提醒" not in journal and runtime._FINAL_SYNTHESIS_PROMPT not in journal
    )


def test_context_pressure_prunes_earliest_output_and_preserves_recent_rounds_and_disk(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime, "_max_context_tokens", 2800)
    monkeypatch.setattr(runtime, "_max_steps", 5)
    evidence = [char * 4000 + f" full evidence {char}" for char in "ABC"]
    requests, events, journal = run_turn(
        tmp_path,
        monkeypatch,
        [tool_frame(i) for i in range(3)] + [text_frame("normal finish")],
        read_results=evidence,
    )
    assert len(requests) == 4 and "tools" in requests[-1]
    assert "已自动折叠 1 条" in events and events.count("pi_notice") == 1
    sent = [
        message["content"]
        for message in requests[-1]["messages"]
        if message["role"] == "tool"
    ]
    assert sent[0].startswith("A" * 300) and "已自动折叠早期工具输出" in sent[0]
    assert "full evidence A" not in sent[0]
    assert "full evidence B" in sent[1] and "full evidence C" in sent[2]
    assert all(raw in journal for raw in evidence)
    assert "已自动折叠" not in journal
    assert events.endswith("data: [DONE]\n\n")


def test_context_pressure_switches_to_tool_free_synthesis_if_one_round_is_too_large(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime, "_max_context_tokens", 1000)
    evidence = "B" * 8000 + " real tool tail"
    requests, events, journal = run_turn(
        tmp_path,
        monkeypatch,
        [tool_frame(1), text_frame("bounded synthesis")],
        read_results=[evidence],
    )
    assert len(requests) == 2
    final = requests[-1]
    assert "tools" not in final
    assert runtime.estimate_context_tokens(final["messages"]) <= 1000
    assert "已自动折叠早期工具输出" in str(final)
    assert "bounded synthesis" in journal and evidence in journal
    assert events.endswith("data: [DONE]\n\n")


@pytest.mark.parametrize(
    "failure", [runtime._GatewayError("synthetic upstream error"), text_frame("   ")]
)
def test_failed_or_empty_synthesis_preserves_completed_tools(
    tmp_path, monkeypatch, failure
):
    monkeypatch.setattr(runtime, "_max_steps", 1)
    requests, events, journal = run_turn(
        tmp_path,
        monkeypatch,
        [tool_frame(1), failure],
        read_results=["preserved tool result"],
    )
    assert "tools" not in requests[-1]
    assert runtime._SYNTHESIS_ERROR in events
    assert "[DONE]" not in events
    assert (
        "preserved tool result" in journal
        and runtime._FINAL_SYNTHESIS_PROMPT not in journal
    )


def test_pruner_copies_only_old_tool_messages():
    items = [
        {"role": "system", "content": "stable"},
        {"role": "user", "content": "task"},
    ]
    for char in "ABC":
        items += [
            {"role": "assistant", "tool_calls": [{"id": char}]},
            {"role": "tool", "tool_call_id": char, "content": char * 1400},
        ]
    original = deepcopy(items)
    folded, count = runtime._prune_old_tool_outputs(items)
    assert count == 1 and items == original
    assert folded[0] is items[0] and all(
        new is old for new, old in zip(folded[4:], items[4:])
    )
    assert folded[3]["tool_call_id"] == "A"


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, 30), ("bad", 30), ("2", 5), ("61", 60), (" 42 ", 42)]
)
def test_step_limit_configuration(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("AGENT_MAX_STEPS", raising=False)
    else:
        monkeypatch.setenv("AGENT_MAX_STEPS", raw)
    assert runtime._parse_int_env("AGENT_MAX_STEPS", 30, 5, 60) == expected


def test_outline_stays_bounded_in_large_source_files(tmp_path):
    path = tmp_path / "generated.py"
    path.write_text(
        "\n".join(f"def symbol_{index}(): pass" for index in range(3000)),
        encoding="utf-8",
    )
    result = agent_tools._outline(tmp_path, path=path.name)
    assert result.startswith("1-1: def symbol_0()")
    assert "大纲已截断" in result
    assert len(result.encode("utf-8")) <= 16 * 1024
