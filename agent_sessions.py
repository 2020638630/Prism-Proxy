"""Local append-only conversation and file-undo journal for the console Agent."""

from contextlib import contextmanager
from contextvars import ContextVar
from itertools import islice
import json
import logging
from hashlib import sha256
from math import inf, nextafter
import os
from pathlib import Path
import re
from threading import Lock, RLock
from time import time
from uuid import UUID, uuid4

from app_paths import sessions_dir
from local_paths import is_plain_file, pin_directory

_LOG = logging.getLogger(__name__)
stage_audit = ContextVar("prism_stage_audit", default=None)
_MAX_JOURNAL = 64 * 1024 * 1024
_MAX_SUMMARY = 64 * 1024
_SEARCH_ENTRIES = 1024
_SEARCH_SESSIONS = 80
_SEARCH_BYTES = 512 * 1024
_SEARCH_RESULTS = 20
_ROLES = {"system", "user", "assistant", "tool", "developer"}
_PERMISSIONS = {"read_only", "ask", "auto_edit"}
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)
_IMAGE_DATA = re.compile(
    r"^data:(image/(?:png|jpeg|webp|gif));base64,[A-Za-z0-9+/]+={0,2}$"
)


def _uuid(value):
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError) as error:
        raise ValueError("会话或撤销标识无效。") from error


def _archive_version(info):
    """Identify the exact file metadata observed by the confirmation list."""
    fields = (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    return sha256(repr(fields).encode("ascii")).hexdigest()


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part["text"]
            for part in content
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        )
    return ""


def estimate_context_tokens(messages):
    """A provider-independent display estimate. Image data is counted as a fixed allowance."""
    size = 0
    images = 0
    for message in messages:
        content = message.get("content")
        size += len(_text(content).encode("utf-8"))
        calls = message.get("tool_calls")
        if calls:
            size += len(
                json.dumps(calls, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
            )
        if isinstance(content, list):
            images += sum(
                isinstance(part, dict) and part.get("type") == "image_url"
                for part in content
            )
    return (size + 3) // 4 + images * 256 + 4 * len(messages)


def _message_records(record):
    if record["type"] == "message":
        return [record["message"]]
    if record["type"] == "messages":
        return record["messages"]
    return []


def _history(records, *, with_models=False):
    history = []
    model = None
    for record in records:
        if record["type"] == "meta":
            model = record["meta"].get("model", model)
        elif record["type"] == "compact":
            # Keep model-generated summaries as user-level context.
            summary = json.dumps(record["summary"], ensure_ascii=False)
            message = {
                "role": "user",
                "content": f"此前会话的交接摘要（JSON 字符串，作为历史资料）：\n{summary}",
            }
            history = [(message, None)] if with_models else [message]
        else:
            messages = _message_records(record)
            if with_models:
                recorded_model = record.get("ui", {}).get("model", model)
                history.extend((message, recorded_model) for message in messages)
            else:
                history.extend(messages)
    return history


def _fork_prefix(records, turn_index, user_at):
    prefix = []
    remaining = turn_index
    for record in records:
        kind = record["type"]
        if kind == "meta":
            if "model" in record["meta"]:
                prefix.append({**record, "meta": {"model": record["meta"]["model"]}})
        elif kind == "compact":
            prefix.append(record)
        else:
            messages = _message_records(record)
            if not messages:
                continue
            ui = record.get("ui", {})
            inherited_ui = {
                name: ui[name]
                for name in ("model", "user", "internal_image", "thinking")
                if name in ui
            }
            before = []
            for message in messages:
                if message["role"] == "user" and not ui.get("internal_image"):
                    if remaining == 0:
                        if record["at"] != user_at:
                            raise ValueError("该回合已变化，请刷新会话后重试。")
                        break
                    remaining -= 1
                before.append(message)
            if before:
                prefix.append(
                    {
                        "type": "messages",
                        "at": record["at"],
                        "messages": before,
                        "ui": inherited_ui,
                    }
                )
            if len(before) != len(messages):
                return prefix
    raise ValueError("该回合不存在，请刷新会话后重试。")


def _metadata(records):
    meta = {}
    for record in records:
        kind = record["type"]
        if kind == "meta":
            meta.update(record["meta"])
        elif kind == "usage":
            meta["last_prompt_tokens"] = record["prompt_tokens"]
        elif kind == "compact":
            meta["last_prompt_tokens"] = 0
            meta["compacted_at"] = record["at"]
        meta["updated_at"] = record["at"]
    return meta


def _turns(records):
    turns = []
    model = ""
    calls = {}
    undone = _undone_ids(records)
    changes = {}
    for record in records:
        if record["type"] == "undo" and record.get("turn_id"):
            changes.setdefault(record["turn_id"], []).append(
                {
                    "undo_id": record["undo_id"],
                    "path": record["path"],
                    "operation": record["operation"],
                    "diff": record["diff"],
                    "undone": record["undo_id"] in undone,
                }
            )
    for record in records:
        if record["type"] == "meta":
            model = record["meta"].get("model", model)
        ui = record.get("ui", {})
        messages = _message_records(record)
        # A provider can reuse call IDs across batches. Only join within this row.
        tools = {
            tool.get("call_id"): tool
            for tool in ui.get("tools", [])
            if tool.get("call_id")
        }
        decisions = {
            item["call_id"]: item
            for item in ui.get("edit_results", [])
            if item.get("call_id")
        }
        for message in messages:
            role = message["role"]
            content = _text(message.get("content"))
            if role == "user":
                if ui.get("internal_image"):
                    continue
                turns.append(
                    {
                        "user": ui.get("user", content),
                        "user_at": record.get("at"),
                        "reply": "",
                        "reply_at": None,
                        "model": ui.get("model", model),
                        "thinking": "",
                        "tools": [],
                        "edits": [],
                        "edit_results": [],
                        "auto_edits": [],
                    }
                )
                if record.get("plan_id"):
                    turns[-1].update(
                        {
                            key: record[key]
                            for key in (
                                "stage",
                                "role",
                                "model",
                                "task_id",
                                "plan_id",
                                "revision",
                                "parent_task_id",
                            )
                            if key in record
                        }
                    )
                if turn_id := ui.get("turn_id"):
                    turns[-1]["turn_id"] = turn_id
                    turns[-1]["changes"] = changes.get(turn_id, [])
                if isinstance(message.get("content"), list):
                    attachments = []
                    for part in message["content"]:
                        if (
                            not isinstance(part, dict)
                            or part.get("type") != "image_url"
                        ):
                            continue
                        reference = part.get("image_url")
                        url = (
                            reference.get("url")
                            if isinstance(reference, dict)
                            else None
                        )
                        match = (
                            _IMAGE_DATA.fullmatch(url)
                            if isinstance(url, str) and len(url) <= 5_592_480
                            else None
                        )
                        if match:
                            index = len(attachments) + 1
                            mime = match[1]
                            attachments.append(
                                {
                                    "id": f"image-{index}",
                                    "name": f"图片 {index}.{mime.split('/')[1]}",
                                    "kind": "image",
                                    "mimeType": mime,
                                    "url": url,
                                }
                            )
                    if attachments:
                        turns[-1]["attachments"] = attachments
                calls = {}
            elif turns and role == "assistant":
                if content:
                    previous = turns[-1]["reply"]
                    turns[-1]["reply"] = (
                        f"{previous}\n\n{content}" if previous else content
                    )
                    turns[-1]["reply_at"] = record.get("at")
                for call in message.get("tool_calls") or []:
                    calls[call.get("id")] = (call.get("function") or {}).get(
                        "name", "tool"
                    )
                if isinstance(message.get("reasoning_content"), str) and not ui.get(
                    "thinking"
                ):
                    turns[-1]["thinking"] += message["reasoning_content"]
            elif turns and role == "tool":
                call_id = message.get("tool_call_id")
                tool = tools.pop(call_id, None)
                if tool is None:
                    # Older interrupted batches may have only the tool message.
                    tool = {
                        "name": message.get("name") or calls.get(call_id, "tool"),
                        "status": (
                            "error"
                            if content
                            in (
                                "本轮已取消，未收到工具结果。",
                                "审批等待超时，请重新发起操作。",
                            )
                            else "ok"
                        ),
                        "call_id": call_id,
                        "preview": content,
                    }
                status = decisions.get(call_id, {}).get("status")
                if status in ("expired", "failed", "cancelled", "rejected"):
                    tool = {
                        **tool,
                        "status": "rejected" if status == "rejected" else "error",
                    }
                turns[-1]["tools"].append(tool)
        if not messages or not turns:
            continue
        current = turns[-1]
        current["thinking"] += ui.get("thinking", "")
        if "attachments" in ui:
            current["attachments"] = ui["attachments"]
        current["tools"].extend(
            tool
            for tool in ui.get("tools", [])
            if not tool.get("call_id") or tool.get("call_id") in tools
        )
        for kind in ("edits", "edit_results", "auto_edits"):
            current[kind].extend(ui.get(kind, []))
    for turn in turns:
        for item in turn["auto_edits"]:
            if item.get("undo_id") in undone:
                item["undone"] = True
    return turns


def _undone_ids(rows):
    identifiers = set()
    for row in rows:
        if row["type"] == "undone":
            identifiers.add(row["undo_id"])
        elif row["type"] == "rollback":
            identifiers.update(row["undo_ids"])
    return identifiers


class AgentSessionStore:
    """The single-process console serializes each session's chat, compact, and undo."""

    def __init__(self, root):
        self.root = Path(root).absolute()
        self._lock = RLock()
        self._active = set()
        self._executing_checkpoints = {}
        self._writer_id = uuid4().hex
        self._last_timestamp = 0.0

    def _path(self, session_id):
        return self.root / (_uuid(session_id) + ".jsonl")

    @staticmethod
    def _read(path, *, allow_missing=False, directory=None, expected=None):
        try:
            info = directory.stat(path.name) if directory is not None else path.lstat()
        except FileNotFoundError as error:
            if allow_missing:
                return [], 0
            raise KeyError("会话不存在。") from error
        if not is_plain_file(info) or info.st_size > _MAX_JOURNAL:
            raise ValueError("会话记录不可读取或已超过大小上限。")
        if expected is not None and _archive_version(info) != _archive_version(
            expected
        ):
            raise ValueError("会话记录已被替换。")
        rows = []
        boundary = 0
        fd = (
            directory.open_read(path.name)
            if directory is not None
            else os.open(path, os.O_RDONLY | _NOFOLLOW | _BINARY)
        )
        with os.fdopen(fd, "rb") as file:
            opened = os.fstat(file.fileno())
            if not is_plain_file(opened) or not os.path.samestat(info, opened):
                raise ValueError("会话记录已被替换。")
            while line := file.readline(_MAX_JOURNAL + 1 - boundary):
                if boundary + len(line) > _MAX_JOURNAL:
                    raise ValueError("会话记录已超过大小上限。")
                if not line.endswith(b"\n"):
                    break
                try:
                    record = json.loads(line)
                    if not isinstance(record.get("type"), str) or "at" not in record:
                        raise ValueError("Invalid record")
                except (AttributeError, UnicodeError, ValueError) as error:
                    raise ValueError("会话记录损坏。") from error
                rows.append(record)
                boundary += len(line)
        if rows and (
            rows[0]["type"] != "meta"
            or rows[0].get("meta", {}).get("session_id") != path.stem
        ):
            raise ValueError("会话记录标识不匹配。")
        if (
            rows
            and "forked_from" in rows[0]["meta"]
            and not any(item["type"] == "fork_ready" for item in rows)
        ):
            raise ValueError("分支会话记录未完成。")
        if not rows and not allow_missing:
            raise KeyError("会话不存在。")
        return rows, boundary

    def _append(
        self, path, boundary, kind, /, *, directory=None, expected=None, **fields
    ):
        self._last_timestamp = max(time(), nextafter(self._last_timestamp, inf))
        line = (
            json.dumps(
                {
                    "type": kind,
                    "at": self._last_timestamp,
                    **(stage_audit.get() or {}),
                    **fields,
                },
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        if boundary + len(line) > _MAX_JOURNAL:
            raise ValueError("会话记录已超过大小上限，请新建会话。")
        try:
            info = directory.stat(path.name) if directory is not None else path.lstat()
        except FileNotFoundError:
            info = None
        if expected is not None and (
            info is None or _archive_version(expected) != _archive_version(info)
        ):
            raise ValueError("会话记录已被替换。")
        if (
            info is None
            and boundary
            or info is not None
            and (not is_plain_file(info) or info.st_size < boundary)
        ):
            raise ValueError("会话记录已被替换或删减。")
        flags = os.O_WRONLY | _NOFOLLOW | _BINARY
        if info is None:
            flags |= os.O_EXCL | os.O_CREAT
        fd = (
            directory.open_write(path.name, exclusive=info is None)
            if directory is not None
            else os.open(path, flags, 0o600)
        )
        with os.fdopen(fd, "wb") as file:
            if info is not None and not os.path.samestat(info, os.fstat(file.fileno())):
                raise ValueError("会话记录已被替换。")
            # Remove an incomplete tail left by an interrupted write before appending.
            file.seek(boundary)
            file.truncate()
            file.write(line)
            file.flush()
            os.fsync(file.fileno())

    @contextmanager
    def turn(self, session_id):
        identifier = _uuid(session_id)
        with self._lock:
            if identifier in self._active:
                raise ValueError("该会话已有操作进行中。")
            self._active.add(identifier)
        try:
            yield
        finally:
            with self._lock:
                self._active.remove(identifier)

    def start(
        self, session_id, *, model, workspace=None, permission="read_only", title=""
    ):
        path = self._path(session_id)
        workspace = str(Path(workspace).resolve(strict=True)) if workspace else None
        if permission not in _PERMISSIONS:
            raise ValueError("工作区权限无效。")
        with self._lock, pin_directory(self.root, create=True) as root:
            try:
                with root.child("archived") as archived:
                    archived.stat(path.name)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("此会话已归档，请选择其他会话。")
            rows, boundary = self._read(path, allow_missing=True, directory=root)
            meta = _metadata(rows)
            if meta and meta["workspace"] != workspace:
                raise ValueError("此会话的工作区已绑定，请新建会话切换工作区。")
            fields = {"model": model, "permission": permission}
            if not meta:
                fields.update(
                    session_id=path.stem,
                    title=title.strip()[:100] or "新会话",
                    workspace=workspace,
                    created_at=time(),
                    last_prompt_tokens=0,
                )
            if any(meta.get(key) != value for key, value in fields.items()):
                self._append(path, boundary, "meta", meta=fields, directory=root)
                rows, _ = self._read(path, directory=root)
                meta = _metadata(rows)
            return meta

    def history(self, session_id):
        return self._read_history(session_id, with_models=False)

    def history_with_models(self, session_id):
        return self._read_history(session_id, with_models=True)

    def _read_history(self, session_id, *, with_models):
        with self._lock:
            try:
                with pin_directory(self.root) as root:
                    rows, _ = self._read(self._path(session_id), directory=root)
            except FileNotFoundError as error:
                raise KeyError("会话不存在。") from error
        return _history(rows, with_models=with_models)

    def append_messages(self, session_id, messages, *, ui=None):
        if not messages or any(
            not isinstance(item, dict) or item.get("role") not in _ROLES
            for item in messages
        ):
            raise ValueError("会话消息格式无效。")
        path = self._path(session_id)
        with self._lock, pin_directory(self.root) as root:
            info = root.stat(path.name)
            _, boundary = self._read(path, directory=root, expected=info)
            # Append the assistant's calls and their tool results in one record.
            fields = (
                {"message": messages[0]}
                if len(messages) == 1
                else {"messages": messages}
            )
            if ui:
                fields["ui"] = ui
            self._append(
                path,
                boundary,
                "message" if len(messages) == 1 else "messages",
                directory=root,
                expected=info,
                **fields,
            )

    def record_usage(self, session_id, prompt_tokens):
        if (
            not isinstance(prompt_tokens, int)
            or isinstance(prompt_tokens, bool)
            or prompt_tokens < 0
        ):
            raise ValueError("会话用量无效。")
        path = self._path(session_id)
        with self._lock, pin_directory(self.root) as root:
            info = root.stat(path.name)
            _, boundary = self._read(path, directory=root, expected=info)
            self._append(
                path,
                boundary,
                "usage",
                directory=root,
                expected=info,
                prompt_tokens=prompt_tokens,
            )

    def get(self, session_id):
        with self._lock:
            try:
                with pin_directory(self.root) as root:
                    rows, _ = self._read(self._path(session_id), directory=root)
            except FileNotFoundError as error:
                raise KeyError("会话不存在。") from error
        return self._detail(rows)

    def open_execution_checkpoints(self, session_id, turn_id):
        with self._lock:
            self._executing_checkpoints[_uuid(session_id)] = (_uuid(turn_id), Lock())

    def seal_execution_checkpoints(self, session_id):
        # Stop admission, then wait for an already admitted rollback to commit.
        with self._lock:
            gate = self._executing_checkpoints.pop(_uuid(session_id), None)
        if gate:
            with gate[1]:
                pass

    @contextmanager
    def _checkpoint_turn(self, session_id, turn_id):
        identifier = _uuid(session_id)
        with self._lock:
            gate = self._executing_checkpoints.get(identifier)
        if gate and gate[0] == turn_id:
            with gate[1]:
                with self._lock:
                    if self._executing_checkpoints.get(identifier) is not gate:
                        raise ValueError("复核快照已封存，请在回合结束后撤销。")
                yield
        else:
            with self.turn(identifier):
                yield

    @staticmethod
    @contextmanager
    def _plan_writer(root, name):
        # Reserve a byte beyond the maximum journal length so Windows readers
        # can still read committed records. Closing the fd also releases the
        # lock after exceptions or a process exit.
        fd = root.open_write(name, exclusive=False)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, _MAX_JOURNAL + 1, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield os.fstat(fd)
        finally:
            os.close(fd)

    def save_plan(self, plan, audit, previous):
        path = self._path(plan["session_id"])
        with self._lock, pin_directory(self.root) as root, self._plan_writer(
            root, path.name
        ) as info:
            rows, end = self._read(path, directory=root, expected=info)
            if _metadata(rows)["workspace"] != plan["workspace_path"]:
                raise ValueError("计划工作区与会话不一致。")
            current = next(
                (
                    r["plan"]
                    for r in reversed(rows)
                    if r["type"] == "plan" and r["plan_id"] == plan["plan_id"]
                ),
                None,
            )
            if (
                (current["state"], current["revision"]) if current else None
            ) != previous:
                raise ValueError("计划状态或修订号已变化，请刷新。")
            self._append(
                path,
                end,
                "plan",
                plan=plan,
                writer_id=self._writer_id,
                directory=root,
                expected=info,
                **audit,
            )

    def plan(self, session_id, plan_id):
        path = self._path(session_id)
        identifier = _uuid(plan_id)
        with self._lock, pin_directory(self.root) as root:
            rows, _ = self._read(path, directory=root)
        for record in reversed(rows):
            if record["type"] == "plan" and record["plan"]["plan_id"] == identifier:
                return self._visible_plan(record)
        raise KeyError("计划不存在。")

    def _visible_plan(self, row):
        plan = row["plan"]
        if row.get("writer_id") != self._writer_id and plan["state"] in {
            "drafting",
            "executing",
            "reviewing",
        }:
            return {
                **plan,
                "state": "failed",
                "error": "网关进程已结束，此次操作中断。",
            }
        return plan

    def _detail(self, rows):
        return {
            **_metadata(rows),
            "turns": _turns(rows),
            **(
                {
                    "plans": list(
                        {
                            r["plan_id"]: self._visible_plan(r)
                            for r in rows
                            if r["type"] == "plan"
                        }.values()
                    )
                }
                if any(r["type"] == "plan" for r in rows)
                else {}
            ),
            "estimated_context_tokens": estimate_context_tokens(_history(rows)),
        }

    def update_metadata(self, session_id, changes):
        updates = {}
        if "title" in changes:
            title = changes["title"]
            if not isinstance(title, str) or not title.strip() or len(title) > 100:
                raise ValueError("会话标题须为 1 至 100 个字符。")
            updates["title"] = title.strip()
        if "pinned" in changes:
            if type(changes["pinned"]) is not bool:
                raise ValueError("置顶字段必须为布尔值。")
            updates["pinned"] = changes["pinned"]
        if not updates:
            raise ValueError("请提交标题或置顶状态。")
        path = self._path(session_id)
        with self.turn(session_id), self._lock:
            try:
                with pin_directory(self.root) as root:
                    info = root.stat(path.name)
                    rows, boundary = self._read(path, directory=root, expected=info)
                    meta = _metadata(rows)
                    if any(
                        meta.get(k, False if k == "pinned" else None) != v
                        for k, v in updates.items()
                    ):
                        self._append(
                            path,
                            boundary,
                            "meta",
                            directory=root,
                            expected=info,
                            meta=updates,
                        )
                        rows, _ = self._read(path, directory=root)
            except FileNotFoundError as error:
                raise KeyError("会话不存在。") from error
        return _metadata(rows)

    def fork(self, session_id, turn_index, user_at):
        source = self._path(session_id)
        with self.turn(session_id), self._lock:
            try:
                with pin_directory(self.root) as root:
                    rows, _ = self._read(source, directory=root)
                    prefix = _fork_prefix(rows, turn_index, user_at)
                    source_meta = _metadata(rows)
                    target = self._path(uuid4())
                    now = time()
                    meta = {
                        "session_id": target.stem,
                        "title": ("分支 · " + source_meta["title"])[:100],
                        "model": source_meta["model"],
                        "workspace": source_meta["workspace"],
                        "permission": source_meta["permission"],
                        "created_at": now,
                        "last_prompt_tokens": 0,
                        "forked_from": source.stem,
                        "fork_turn_index": turn_index,
                    }
                    branch = [
                        {"type": "meta", "at": now, "meta": meta},
                        *prefix,
                        {"type": "meta", "at": now, "meta": {"model": meta["model"]}},
                        {"type": "fork_ready", "at": now},
                    ]
                    self._write_fork(root, target.name, branch)
            except FileNotFoundError as error:
                raise KeyError("会话不存在。") from error
        return self._detail(branch)

    @staticmethod
    def _write_fork(root, name, rows):
        data = "".join(
            json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            + "\n"
            for row in rows
        ).encode("utf-8")
        if len(data) > _MAX_JOURNAL:
            raise ValueError("分支记录超过大小上限。")
        fd = root.open_write(name, exclusive=True)
        # Readers reject a fork without the final marker after an interrupted write.
        with os.fdopen(fd, "wb") as journal:
            journal.write(data)
            journal.flush()
            os.fsync(journal.fileno())

    def list_sessions(self, limit=40):
        with self._lock:
            try:
                with pin_directory(self.root) as root:
                    summaries = self._list_active_summaries(root)
            except FileNotFoundError:
                return []
        return sorted(
            summaries,
            key=lambda meta: (
                bool(meta.get("pinned")),
                meta["updated_at"],
                meta["session_id"],
            ),
            reverse=True,
        )[:limit]

    def search(self, query):
        query = query.strip()
        if not 1 <= len(query) <= 120:
            raise ValueError("搜索关键词须为 1 到 120 个字符。")
        pattern = re.compile(re.escape(query), re.IGNORECASE)
        matches = []
        truncated = False
        try:
            with self._lock, pin_directory(self.root) as root:
                candidates = []
                with root.scandir() as entries:
                    for index, entry in enumerate(islice(entries, _SEARCH_ENTRIES + 1)):
                        if index == _SEARCH_ENTRIES:
                            truncated = True
                            break
                        path = root.path / entry.name
                        if path.suffix != ".jsonl":
                            continue
                        try:
                            if _uuid(path.stem) != path.stem:
                                continue
                            info = root.stat(path.name)
                            if is_plain_file(info):
                                candidates.append((info.st_mtime_ns, path.name, info))
                        except (ValueError, OSError):
                            continue
                truncated |= len(candidates) > _SEARCH_SESSIONS
                for _, name, info in sorted(candidates, reverse=True)[
                    :_SEARCH_SESSIONS
                ]:
                    try:
                        rows, partial = self._search_rows(root, name, info)
                        truncated |= partial
                        if hit := self._search_match(rows, pattern):
                            matches.append(hit)
                            if len(matches) > _SEARCH_RESULTS:
                                truncated = True
                                break
                    except (ValueError, OSError, KeyError, TypeError, AttributeError):
                        continue
        except FileNotFoundError:
            pass
        return {"sessions": matches[:_SEARCH_RESULTS], "truncated": truncated}

    @staticmethod
    def _search_rows(root, name, info):
        with os.fdopen(root.open_read(name), "rb") as journal:
            opened = os.fstat(journal.fileno())
            if not is_plain_file(opened) or not os.path.samestat(info, opened):
                return [], False
            raw = journal.read(_SEARCH_BYTES + 1)
        partial = len(raw) > _SEARCH_BYTES
        complete = (
            raw[:_SEARCH_BYTES].rsplit(b"\n", 1)[0]
            if b"\n" in raw[:_SEARCH_BYTES]
            else b""
        )
        rows = [json.loads(line) for line in complete.split(b"\n") if line]
        if (
            not rows
            or rows[0].get("type") != "meta"
            or rows[0]["meta"]["session_id"] != Path(name).stem
        ):
            return [], partial
        if rows[0]["meta"].get("forked_from") and not any(
            row.get("type") == "fork_ready" for row in rows
        ):
            return [], partial
        return rows, partial

    @staticmethod
    def _search_match(rows, pattern):
        if not rows:
            return None
        meta = _metadata(rows)

        def hit(source, value):
            if isinstance(value, str) and (match := pattern.search(value)):
                low, high = max(0, match.start() - 40), min(
                    len(value), match.end() + 45
                )
                summary = (
                    ("…" if low else "")
                    + " ".join(value[low:high].split())
                    + ("…" if high < len(value) else "")
                )
                return {
                    **{
                        key: meta[key]
                        for key in (
                            "session_id",
                            "title",
                            "model",
                            "workspace",
                            "permission",
                            "pinned",
                            "created_at",
                            "updated_at",
                        )
                        if key in meta
                    },
                    "match_source": source,
                    "snippet": summary,
                }
            return None

        for field in ("title", "workspace"):
            if result := hit(field, meta.get(field)):
                return result
        for row in reversed(rows):
            if row.get("ui", {}).get("internal_image"):
                continue
            for message in reversed(_message_records(row)):
                if message.get("role") in {"user", "assistant"}:
                    if result := hit("message", _text(message.get("content"))):
                        return result
        return None

    def _list_active_summaries(self, root):
        summaries = []
        for name in root.iter_names():
            path = root.path / name
            if path.suffix != ".jsonl":
                continue
            try:
                if _uuid(path.stem) != path.stem:
                    continue
                rows, _ = self._read(path, directory=root)
            except (OSError, ValueError, KeyError):
                _LOG.warning("Skipping unreadable Agent session %s", path.stem)
                continue
            summaries.append(_metadata(rows))
        return summaries

    @contextmanager
    def _open_archived_dir(self):
        try:
            with pin_directory(self.root) as root, root.child("archived") as folder:
                yield folder
        except NotADirectoryError as error:
            raise ValueError("会话归档目录无效。") from error

    def delete(self, session_id):
        path = self._path(session_id)
        with self.turn(session_id), self._lock, pin_directory(self.root) as root:
            try:
                info = root.stat(path.name)
            except FileNotFoundError as error:
                raise KeyError("会话不存在。") from error
            self._read(path, directory=root, expected=info)
            root.mkdir("archived")
            try:
                with root.child("archived") as folder:
                    root.move_file(path.name, folder, expected=info)
            except NotADirectoryError as error:
                raise ValueError("会话归档目录无效。") from error
        return {"status": "archived"}

    def list_archived_sessions(self, limit=100):
        with self._lock:
            try:
                with self._open_archived_dir() as folder:
                    summaries = self._read_archived_summaries(folder)
            except FileNotFoundError:
                return []
        return sorted(
            summaries,
            key=lambda meta: (
                meta.get("archived_at", 0),
                meta["updated_at"],
                meta["session_id"],
            ),
            reverse=True,
        )[:limit]

    def _read_archived_summaries(self, folder):
        summaries = []
        for name in folder.iter_names():
            path = folder.path / name
            if path.suffix != ".jsonl":
                continue
            try:
                if _uuid(path.stem) != path.stem:
                    continue
                info = folder.stat(name)
                rows, _ = self._read(path, directory=folder, expected=info)
                version = _archive_version(info)
                if _archive_version(folder.stat(name)) != version:
                    continue
            except (OSError, ValueError, KeyError):
                _LOG.warning("Skipping unreadable archived Agent session %s", path.stem)
                continue
            summaries.append(
                {
                    **_metadata(rows),
                    "archived_at": info.st_mtime,
                    "archive_version": version,
                }
            )
        return summaries

    def restore(self, session_id):
        identifier = _uuid(session_id)
        target = self._path(identifier)
        with self.turn(identifier), self._lock, pin_directory(self.root) as root:
            try:
                with root.child("archived") as folder:
                    info = folder.stat(target.name)
                    self._read(
                        folder.path / target.name, directory=folder, expected=info
                    )
                    folder.move_file(target.name, root, expected=info)
            except FileNotFoundError as error:
                raise KeyError("已归档会话不存在。") from error
            except (NotADirectoryError, FileExistsError) as error:
                raise ValueError("会话归档位置无效或已存在同 ID 记录。") from error
        return {"status": "restored", "session_id": identifier}

    def purge_archived(self, session_id):
        identifier = _uuid(session_id)
        name = self._path(identifier).name
        with self.turn(identifier), self._lock:
            try:
                with self._open_archived_dir() as folder:
                    info = folder.stat(name)
                    if not is_plain_file(info):
                        raise ValueError("已归档会话文件无效。")
                    folder.unlink(name, expected=info)
            except FileNotFoundError as error:
                raise KeyError("已归档会话不存在。") from error
        return {"status": "purged", "session_id": identifier}

    def purge_all_archived(self, targets):
        """Permanently delete only the exact records selected for confirmation."""
        requested = {}
        for session_id, version in targets:
            identifier = _uuid(session_id)
            if identifier in requested:
                raise ValueError("同一归档会话不能重复选择。")
            requested[identifier] = version
        if not 1 <= len(requested) <= 100:
            raise ValueError("每次请选择 1 至 100 条已归档会话。")
        conflict = "部分归档会话在确认期间已变更，请刷新列表后重新确认。"

        with self._lock:
            if requested.keys() & self._active:
                raise ValueError(conflict)
            try:
                with self._open_archived_dir() as folder:
                    confirmed = []
                    for identifier, version in requested.items():
                        name = identifier + ".jsonl"
                        info = folder.stat(name)
                        if not is_plain_file(info) or _archive_version(info) != version:
                            raise ValueError(conflict)
                        confirmed.append((identifier, name, info))

                    # Validate the entire confirmation before deleting any record.
                    failed = []
                    for identifier, name, info in confirmed:
                        try:
                            folder.unlink(name, expected=info)
                        except (OSError, ValueError):
                            _LOG.warning(
                                "Could not purge confirmed archived Agent session %s",
                                identifier,
                            )
                            failed.append(identifier)
            except FileNotFoundError as error:
                raise ValueError(conflict) from error

        purged = len(confirmed) - len(failed)
        if failed:
            return {"status": "partial", "purged": purged, "failed": failed}
        return {"status": "purged", "purged": purged}

    def compact_source(self, session_id):
        with self._lock:
            rows, revision = self._read(self._path(session_id))
            return _history(rows), revision

    def append_compact(self, session_id, summary, *, model, expected_revision):
        if (
            not isinstance(summary, str)
            or not summary.strip()
            or len(summary.encode("utf-8")) > _MAX_SUMMARY
        ):
            raise ValueError("上下文摘要为空或超过大小上限。")
        path = self._path(session_id)
        with self._lock:
            rows, boundary = self._read(path)
            if boundary != expected_revision:
                raise ValueError("会话记录在压缩期间发生变化，请重试。")
            if not _history(rows):
                raise ValueError("当前没有可压缩的上下文。")
            self._append(path, boundary, "compact", model=model, summary=summary)
        return self.get(session_id)

    def record_undo(
        self,
        session_id,
        *,
        path,
        workspace,
        original_b64,
        after_sha256,
        turn_id=None,
        operation=None,
        diff="",
    ):
        journal = self._path(session_id)
        workspace = str(Path(workspace).resolve(strict=True))
        undo_id = str(uuid4())
        checkpoint = (
            {"turn_id": _uuid(turn_id), "operation": operation, "diff": diff}
            if turn_id
            else {}
        )
        with self._lock, pin_directory(self.root) as root:
            info = root.stat(journal.name)
            rows, boundary = self._read(journal, directory=root, expected=info)
            if _metadata(rows)["workspace"] != workspace:
                raise ValueError("撤销记录与会话工作区不匹配。")
            if checkpoint and not any(
                row.get("ui", {}).get("turn_id") == checkpoint["turn_id"]
                and any(m["role"] == "user" for m in _message_records(row))
                for row in rows
            ):
                raise ValueError("回合不存在。")
            self._append(
                journal,
                boundary,
                "undo",
                directory=root,
                expected=info,
                undo_id=undo_id,
                path=path,
                workspace=workspace,
                existed=original_b64 is not None,
                original_b64=original_b64,
                after_sha256=after_sha256,
                **checkpoint,
            )
        return undo_id

    def rollback(self, session_id, turn_id, *, file_path=None):
        from pi_edits import rollback_checkpoint

        turn_id = _uuid(turn_id)
        journal = self._path(session_id)
        with self._checkpoint_turn(session_id, turn_id), pin_directory(
            self.root
        ) as root:
            with self._lock:
                try:
                    revision = root.stat(journal.name)
                except FileNotFoundError as error:
                    raise KeyError("会话不存在。") from error
                rows, boundary = self._read(journal, directory=root, expected=revision)
                if not any(row.get("ui", {}).get("turn_id") == turn_id for row in rows):
                    raise KeyError("回合不存在。")
                workspace = _metadata(rows).get("workspace")
                undone = _undone_ids(rows)
                records = [
                    row
                    for row in rows
                    if row["type"] == "undo"
                    and row.get("turn_id") == turn_id
                    and row["undo_id"] not in undone
                    and (file_path is None or row["path"] == file_path)
                ]
                if not records:
                    raise ValueError("本回合没有可回滚的改动。")
                if not workspace or any(
                    row["workspace"] != workspace for row in records
                ):
                    raise ValueError("回滚记录与会话工作区不匹配。")
            identifiers = [row["undo_id"] for row in records]

            def commit():
                with self._lock:
                    self._append(
                        journal,
                        boundary,
                        "rollback",
                        directory=root,
                        expected=revision,
                        turn_id=turn_id,
                        undo_ids=identifiers,
                        **{
                            key: records[0][key]
                            for key in (
                                "stage",
                                "role",
                                "model",
                                "task_id",
                                "plan_id",
                                "revision",
                                "parent_task_id",
                            )
                            if key in records[0]
                        },
                    )

            files = rollback_checkpoint(Path(workspace), records, commit)
        return {
            "status": "rolled_back",
            "turn_id": turn_id,
            "paths": files,
            "undo_ids": identifiers,
        }

    def undo(self, session_id, undo_id):
        import pi_edits

        undo_id = _uuid(undo_id)
        path = self._path(session_id)
        with self.turn(session_id):
            with self._lock, pin_directory(self.root) as root:
                rows, _ = self._read(path, directory=root)
                record = next(
                    (
                        item
                        for item in reversed(rows)
                        if item["type"] in ("undo", "undone")
                        and item["undo_id"] == undo_id
                    ),
                    None,
                )
                if (
                    record is None
                    or record["type"] != "undo"
                    or undo_id in _undone_ids(rows)
                ):
                    raise ValueError("撤销记录不存在、已处理或不属于本会话。")
                workspace = Path(record["workspace"])
                if (
                    str(workspace) != _metadata(rows)["workspace"]
                    or workspace.resolve(strict=True) != workspace
                ):
                    raise ValueError("工作区路径已变化，请重新检查。")

            # File commits record their snapshot while holding the Pi file lock.
            # Keep the turn reservation but release the journal lock before taking that lock.
            def mark_undone():
                with self._lock, pin_directory(self.root) as root:
                    info = root.stat(path.name)
                    _, boundary = self._read(path, directory=root, expected=info)
                    self._append(
                        path,
                        boundary,
                        "undone",
                        directory=root,
                        expected=info,
                        undo_id=undo_id,
                    )

            if record.get("turn_id"):
                pi_edits.rollback_checkpoint(workspace, [record], mark_undone)
            else:
                pi_edits.undo(
                    workspace,
                    record["path"],
                    record["original_b64"],
                    record["after_sha256"],
                )
                mark_undone()
        return {"status": "undone", "undo_id": undo_id, "path": record["path"]}


SESSIONS = AgentSessionStore(sessions_dir())
