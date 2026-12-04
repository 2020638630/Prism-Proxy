"""Strict request schema and stateless tool recovery rules."""

import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_ADVICE_BODY_BYTES = 8 * 1024
_MAX_BATCH_CALLS = 16
_TEXT_FILE_SUFFIXES = {".java", ".md"}
_SOURCE_IMAGE_ERROR = (
    "the {suffix} extension does not declare a supported image format; "
    "read_image accepts PNG/JPEG/WebP/GIF files, including extension-less files in those formats"
)
_READ_SOURCE_HINT = (
    "Recovery suggestion: for this file, use read with {arguments}. "
    "For a separate image, keep using read_image with the actual supported image path "
    "(for example, the referenced PNG itself)."
)
_SCHEMA_ANNOTATIONS = {"title", "description", "default", "examples", "$comment"}
ToolId = Annotated[str, Field(max_length=32, pattern=r"^[A-Za-z0-9_-]+$")]
ReadCapability = Literal["read_text", "read_image", "list_files", "search_text"]
ErrorKind = Literal[
    "capability_mismatch",
    "invalid_arguments",
    "not_found",
    "permission_denied",
    "transient",
    "unknown",
]


class Candidate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: ToolId
    capability: ReadCapability | Literal["other"]


class AdviceRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: int = Field(ge=1, le=1)
    failed_tool_id: ToolId
    error_kind: ErrorKind
    expected_capability: ReadCapability | None = None
    same_failure_count: int = Field(ge=1, le=100)
    safe_read_retry: bool = False
    candidates: list[Candidate] = Field(max_length=16)

    @model_validator(mode="after")
    def unique_candidate_ids(self):
        if len({candidate.id for candidate in self.candidates}) != len(self.candidates):
            raise ValueError("Candidate IDs must be unique")
        return self


class Advice(BaseModel):
    version: Literal[1] = 1
    action: Literal["use_tool", "retry_later", "pause", "abstain"]
    reason: Literal[
        "permission_denied",
        "unique_read_candidate",
        "ambiguous_read_candidates",
        "repeated_deterministic_failure",
        "no_read_candidate",
        "first_deterministic_failure",
        "first_safe_read_retry",
        "unsafe_retry",
        "retry_budget_exhausted",
        "unknown_error",
    ]
    candidate_id: ToolId | None = None


def _unique_json_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("JSON object keys must be unique")
    return obj


def parse_advice_request(body: bytearray) -> AdviceRequest:
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_json_object)
    return AdviceRequest.model_validate(data)


def advise(request: AdviceRequest) -> Advice:
    if request.error_kind == "permission_denied":
        return Advice(action="pause", reason="permission_denied")

    if request.error_kind == "capability_mismatch":
        matches = [
            candidate.id
            for candidate in request.candidates
            if candidate.capability == request.expected_capability
            and candidate.id != request.failed_tool_id
        ]
        if len(matches) == 1:
            return Advice(
                action="use_tool",
                reason="unique_read_candidate",
                candidate_id=matches[0],
            )
        if matches:
            return Advice(action="abstain", reason="ambiguous_read_candidates")
        if request.same_failure_count >= 2:
            return Advice(action="pause", reason="repeated_deterministic_failure")
        return Advice(action="abstain", reason="no_read_candidate")

    if request.error_kind in ("invalid_arguments", "not_found"):
        if request.same_failure_count >= 2:
            return Advice(action="pause", reason="repeated_deterministic_failure")
        return Advice(action="abstain", reason="first_deterministic_failure")

    if request.error_kind == "transient":
        if not request.safe_read_retry:
            return Advice(action="pause", reason="unsafe_retry")
        if request.same_failure_count > 1:
            return Advice(action="pause", reason="retry_budget_exhausted")
        return Advice(action="retry_later", reason="first_safe_read_retry")

    return Advice(action="abstain", reason="unknown_error")


def _has_text_reader(tools: object) -> bool:
    if not isinstance(tools, list):
        return False
    reader = None
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            continue
        function = tool.get("function")
        if not isinstance(function, dict) or function.get("name") != "read":
            continue
        if reader is not None:
            return False
        reader = function
    if reader is None:
        return False
    schema = reader.get("parameters")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return False
    object_keys = _SCHEMA_ANNOTATIONS | {
        "type",
        "properties",
        "required",
        "additionalProperties",
    }
    if schema.keys() - object_keys or not isinstance(
        schema.get("additionalProperties", True), bool
    ):
        return False
    properties = schema.get("properties")
    path = properties.get("file_path") if isinstance(properties, dict) else None
    required = schema.get("required", [])
    return (
        isinstance(path, dict)
        and path.get("type") == "string"
        and not path.keys() - (_SCHEMA_ANNOTATIONS | {"type"})
        and required in ([], ["file_path"])
    )


@dataclass(frozen=True)
class FormatFailure:
    call_ids: frozenset[str]
    tool: str
    rule: str
    file_path: str | None = None


def _classify_format_failure(call: dict, result: dict) -> tuple[str, str, str] | None:
    if result.get("name") not in (None, "read_image"):
        return None
    function = call.get("function")
    if (
        call.get("type") != "function"
        or not isinstance(function, dict)
        or function.get("name") != "read_image"
    ):
        return None
    arguments = function.get("arguments")
    if not isinstance(arguments, str) or len(arguments) > 4096:
        return None
    try:
        params = json.loads(arguments, object_pairs_hook=_unique_json_object)
    except (ValueError, RecursionError):
        return None
    path = params.get("file_path") if isinstance(params, dict) else None
    if (
        not isinstance(path, str)
        or len(path) > 1024
        or any(ord(char) < 32 for char in path)
    ):
        return None
    suffix = PurePosixPath(path.replace("\\", "/")).suffix.lower()
    if suffix not in _TEXT_FILE_SUFFIXES:
        return None
    expected = (
        f'Error: cannot read "{path}": {_SOURCE_IMAGE_ERROR.format(suffix=suffix)}'
    )
    if result.get("content") != expected:
        return None
    return function["name"], "source_image_mismatch", path


def _format_failure_batch(
    messages: list[dict], end: int
) -> tuple[FormatFailure | None, int]:
    """Match one complete assistant call batch against its trailing tool results."""
    results = {}
    while end > 0 and messages[end - 1].get("role") == "tool":
        result = messages[end - 1]
        call_id = result.get("tool_call_id")
        if (
            not isinstance(call_id, str)
            or not call_id
            or call_id in results
            or len(results) >= _MAX_BATCH_CALLS
        ):
            return None, end
        results[call_id] = result
        end -= 1

    assistant = messages[end - 1] if end > 0 else {}
    calls = assistant.get("tool_calls")
    if assistant.get("role") != "assistant" or not isinstance(calls, list):
        return None, end
    if not results or len(calls) != len(results):
        return None, end

    tool_rule = None
    call_ids = frozenset(results)
    for call in calls:
        call_id = call.get("id") if isinstance(call, dict) else None
        result = results.pop(call_id, None) if isinstance(call_id, str) else None
        if result is None:
            return None, end
        matched = _classify_format_failure(call, result)
        if matched is None:
            return None, end
        tool, rule, path = matched
        if tool_rule is not None and (tool, rule) != tool_rule:
            return None, end
        tool_rule = (tool, rule)

    return (
        FormatFailure(call_ids, tool, rule, path if len(call_ids) == 1 else None),
        end - 1,
    )


def next_tool_suppression(body: dict) -> FormatFailure | None:
    """Identify the transition to two consecutive failure batches."""
    messages = body.get("messages") or []
    if len(messages) < 4 or body.get("tool_choice") not in (None, "auto"):
        return None
    latest, end = _format_failure_batch(messages, len(messages))
    if latest is None:
        return None
    previous, end = _format_failure_batch(messages, end)
    if previous is None or not previous.call_ids.isdisjoint(latest.call_ids):
        return None
    if (previous.tool, previous.rule) != (latest.tool, latest.rule):
        return None
    earlier, _ = _format_failure_batch(messages, end)
    if earlier is not None and (earlier.tool, earlier.rule) == (
        latest.tool,
        latest.rule,
    ):
        return None
    if latest.rule == "source_image_mismatch" and not _has_text_reader(
        body.get("tools")
    ):
        return None
    return latest


def apply_chat_recovery_hint(body: dict) -> bool:
    """Append a path-specific advisory hint to a matched tool result in place."""
    messages = body.get("messages") or []
    if len(messages) < 2 or body.get("tool_choice") not in (None, "auto"):
        return False
    failure, _ = _format_failure_batch(messages, len(messages))
    if (
        failure is None
        or failure.file_path is None
        or not _has_text_reader(body.get("tools"))
    ):
        return False
    decision = advise(
        AdviceRequest(
            version=1,
            failed_tool_id="f1",
            error_kind="capability_mismatch",
            expected_capability="read_text",
            same_failure_count=1,
            candidates=[Candidate(id="c1", capability="read_text")],
        )
    )
    if decision.action != "use_tool" or decision.candidate_id != "c1":
        return False
    result = messages[-1]
    arguments = json.dumps({"file_path": failure.file_path}, ensure_ascii=False)
    result["content"] += "\n\n" + _READ_SOURCE_HINT.format(arguments=arguments)
    return True
