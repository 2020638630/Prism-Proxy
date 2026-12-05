import base64
import hashlib
import os
import sys

import anyio
import pytest

import agent_tools as tools
import pi_edits


def test_search_and_read_apply_the_same_workspace_rules(tmp_path):
    for dir_name in ("src/deep", "node_modules/pkg", "target/classes", ".git", ".venv"):
        (tmp_path / dir_name).mkdir(parents=True)
    (tmp_path / "src/deep/Main.java").write_text(
        "class Main {}\nTODO [ literal\n", encoding="utf-8"
    )
    (tmp_path / ".gitignore").write_bytes(b"target/\n")
    (tmp_path / ".env.example").write_bytes(b"NAME=example\n")
    (tmp_path / "src/settings.properties").write_bytes(b"key=value\n")
    (tmp_path / "Dockerfile").write_bytes(b"FROM scratch\n")
    private = [
        ".env",
        ".env.local",
        ".git/config",
        "src/private.key",
        "src/id_ed25519.pub",
    ]
    ignored = ["node_modules/pkg/dep.js", "target/classes/Main.java", ".venv/dep.py"]
    for name in private + ignored:
        (tmp_path / name).write_text("DO NOT PRINT", encoding="utf-8")
    (tmp_path / "bad.txt").write_bytes(b"prefix\x00binary")
    (tmp_path / "broken.txt").write_bytes(b"\xff")
    assert tools.read_file(tmp_path, ".gitignore") == "target/\n"
    assert tools.read_file(tmp_path, ".env.example") == "NAME=example\n"
    assert tools.read_file(tmp_path, "src\\settings.properties") == "key=value\n"
    assert tools.read_file(tmp_path, "Dockerfile") == "FROM scratch\n"
    assert tools.read_file(tmp_path, "target/classes/Main.java") == "DO NOT PRINT"
    assert tools._find(tmp_path, "*.java") == "src/deep/Main.java"
    assert (
        tools._grep(tmp_path, r"class\s+Main") == "src/deep/Main.java:1: class Main {}"
    )
    assert tools._grep(tmp_path, "[") == "src/deep/Main.java:2: TODO [ literal"
    assert "DO NOT PRINT" not in tools._grep(tmp_path, "DO NOT PRINT", file_glob="*")
    for protected in private + [
        "bad.txt",
        "broken.txt",
        "../elsewhere",
        "C:\\outside.txt",
        "NUL .txt",
        "//server/share/file",
    ]:
        with pytest.raises(ValueError):
            tools.read_file(tmp_path, protected)


def test_read_rejects_symlink_outside_and_resolved_private_path(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    private = work / ".env"
    private.write_text("private", encoding="utf-8")
    try:
        (work / "visible.txt").symlink_to(outside)
        (work / "visible2.txt").symlink_to(private)
    except (NotImplementedError, OSError):
        pytest.skip("symbolic links are unavailable")
    with pytest.raises(ValueError, match="超出"):
        tools.read_file(work, "visible.txt")
    with pytest.raises(ValueError, match="保护"):
        tools.read_file(work, "visible2.txt")


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction")
def test_workspace_rejects_windows_junction_escape(tmp_path):
    import _winapi

    public = tmp_path / "workspace"
    private = tmp_path / "external"
    public.mkdir()
    private.mkdir()
    (private / "outside.txt").write_text("synthetic outside file", encoding="utf-8")
    link = public / "alias"
    _winapi.CreateJunction(str(private), str(link))
    try:
        with pytest.raises(ValueError, match="超出"):
            tools.read_file(public, "alias/outside.txt")
        assert "alias" not in tools._tree(public)
        assert "outside.txt" not in tools.workspace_overview(public)
        with pytest.raises(ValueError):
            tools._tree(public, "alias")
    finally:
        link.rmdir()


def test_only_proxy_session_journal_is_inaccessible(tmp_path, monkeypatch):
    proxy_root = tmp_path / "proxy"
    other_root = tmp_path / "project"
    proxy_journal = proxy_root / "data" / "agent_sessions"
    monkeypatch.setattr(tools, "_JOURNAL_ROOT", proxy_journal)
    for root in (proxy_root, other_root):
        target = root / "data" / "agent_sessions" / "record.jsonl"
        target.parent.mkdir(parents=True)
        target.write_text("test journal text", encoding="utf-8")
    assert "record.jsonl" not in tools._find(proxy_root, "*")
    assert "test journal text" not in tools._grep(proxy_root, "test journal text")
    with pytest.raises(ValueError, match="保护"):
        tools.read_file(proxy_root, "data/agent_sessions/record.jsonl")
    with pytest.raises(ValueError, match="保护"):
        tools._find(proxy_journal, "*")
    with pytest.raises(ValueError, match="保护"):
        pi_edits.stage_write(
            proxy_root, "session", "data/agent_sessions/new.jsonl", "new"
        )
    assert (
        tools.read_file(other_root, "data/agent_sessions/record.jsonl")
        == "test journal text"
    )
    assert "record.jsonl" in tools._find(other_root, "*")


def test_read_image_requires_valid_magic_and_capability(tmp_path):
    gif = bytes.fromhex(
        "47494638396101000100800000000000ffffff21f90401000000002c00000000010001000002024401003b"
    )
    image = tmp_path / "test.gif"
    image.write_bytes(gif)
    result = tools.read_image(tmp_path, image.name)
    assert result.mime_type == "image/gif"
    assert base64.b64decode(result.data) == gif
    image.write_bytes(b"GIF89a" + b"x" * 20)
    with pytest.raises(ValueError, match="图片"):
        tools.read_image(tmp_path, image.name)
    image.write_bytes(b"\0" * (tools.MAX_IMAGE_BYTES + 1))
    with pytest.raises(ValueError, match="4096 KiB"):
        tools.read_image(tmp_path, image.name)

    def names(permission, **flags):
        return {
            tool["function"]["name"]
            for tool in tools.tool_definitions(permission, **flags)
        }

    assert names("read_only", recycle_available=True) == {
        "tree",
        "find",
        "grep",
        "read",
    }
    assert names("ask", image_capable=True, recycle_available=True) == {
        "find",
        "tree",
        "grep",
        "read",
        "read_image",
        "edit",
        "write",
        "delete",
        "run_command",
    }


def _fixture_file(root, name, content=""):
    file = root / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content, encoding="utf-8")
    return file


def test_tree_depth_priority_file_folding_and_truncation(tmp_path):
    _fixture_file(tmp_path, "pom.xml", "<project/>")
    _fixture_file(tmp_path, "README.md")
    _fixture_file(tmp_path, "src/main/java/pkg/Main.java")
    for index in range(18):
        _fixture_file(tmp_path, f"source-{index:02}.txt")
    shallow = tools._tree(tmp_path, max_depth=1)
    assert shallow.startswith("pom.xml\nREADME.md\n")
    assert "src/ (1 dirs, 0 files)" in shallow
    assert "main/" not in shallow and "… (+6 more files)" in shallow
    assert "pkg/ (0 dirs, 1 files)" in tools._tree(tmp_path, max_depth=4)
    for index in range(30):
        (tmp_path / f"module-{index:02}").mkdir()
    bounded = tools._tree(tmp_path, max_entries=20)
    assert len(bounded.splitlines()) == 21
    assert "结果已截断" in bounded
    for args in (
        {"max_depth": 0},
        {"max_depth": 5},
        {"max_depth": True},
        {"max_entries": 19},
        {"max_entries": 301},
    ):
        with pytest.raises(ValueError):
            tools._tree(tmp_path, **args)


def test_discovery_hides_noise_and_keeps_java_log_package(tmp_path, monkeypatch):
    journal = tmp_path / "data" / "agent_sessions"
    monkeypatch.setattr(tools, "_JOURNAL_ROOT", journal)
    for name in (
        ".git/config",
        ".env",
        ".env.local",
        "private.key",
        "data/agent_sessions/session.jsonl",
        "log/runtime.txt",
        "logs/runtime.txt",
        "out/built.java",
        "src/main/java/com/foo/log/Business.java",
        "trace.log",
        ".flattened-pom.xml",
        "package-lock.json",
        "dist.js.map",
    ):
        _fixture_file(tmp_path, name, "example discovery text")
    result = tools._tree(tmp_path, max_depth=4)
    assert "log/" not in result and "logs/" not in result
    assert "log/ (0 dirs, 1 files)" in tools._tree(tmp_path, "src/main/java/com/foo")
    for name in (
        ".git",
        ".env",
        "private.key",
        "agent_sessions",
        "trace.log",
        "package-lock.json",
    ):
        assert name not in result
    for path in (".git", "data/agent_sessions"):
        with pytest.raises(ValueError):
            tools._tree(tmp_path, path)
    assert tools._find(tmp_path, "*.java") == "src/main/java/com/foo/log/Business.java"
    assert tools._find(tmp_path, "*.log") == "trace.log"
    assert tools._find(tmp_path, "package-lock*") == "package-lock.json"
    assert tools.read_file(tmp_path, "trace.log") == "example discovery text"
    assert tools.read_file(tmp_path, ".flattened-pom.xml") == "example discovery text"


def test_tree_rejects_even_an_in_workspace_symlink(tmp_path):
    _fixture_file(tmp_path, "actual/file.txt")
    try:
        (tmp_path / "alias").symlink_to(tmp_path / "actual", target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("symbolic links are unavailable")
    assert "alias" not in tools._tree(tmp_path)
    with pytest.raises(ValueError, match="链接"):
        tools._tree(tmp_path, "alias")


def test_files_only_grep_counts_matching_lines_and_honors_explicit_globs(tmp_path):
    _fixture_file(tmp_path, "z.txt", "Match match\nmatch\n")
    _fixture_file(tmp_path, "a.txt", "match\n")
    _fixture_file(tmp_path, "ignored.log", "match\n" * 5)
    assert (
        tools._grep(tmp_path, "match", files_only=True)
        == "z.txt (2 matches)\na.txt (1 matches)"
    )
    assert (
        tools._grep(tmp_path, "match", file_glob="*.log", files_only=True)
        == "ignored.log (5 matches)"
    )
    assert (
        tools._grep(tmp_path, "match", file_glob="a.txt", files_only=False)
        == "a.txt:1: match"
    )
    assert tools._grep(tmp_path, "absent", files_only=True) == "没有匹配的文本。"
    with pytest.raises(ValueError, match="files_only"):
        tools._grep(tmp_path, "match", files_only=1)


def test_overview_is_deterministic_and_parses_both_manifest_formats(tmp_path):
    _fixture_file(tmp_path, "service-b/src/A.java")
    _fixture_file(tmp_path, "service-a/src/B.java")
    _fixture_file(
        tmp_path,
        "pom.xml",
        """
        <!DOCTYPE project [<!ENTITY leak SYSTEM "file:///synthetic-private">]>
        <project><!-- <modules><module>comment</module></modules> -->
        <modules><module>service-b</module><module>service-a</module><module>&leak;</module></modules>
        </project>
    """,
    )
    _fixture_file(
        tmp_path,
        "package.json",
        '{"workspaces":{"packages":["packages/b","packages/a"]}}',
    )
    overview = tools.workspace_overview(tmp_path)
    assert overview == tools.workspace_overview(tmp_path)
    assert "Maven modules (2):\n  service-a\n  service-b" in overview
    assert "NPM/Yarn workspaces:\n  packages/a\n  packages/b" in overview
    assert "comment" not in overview and "leak" not in overview
    for index in range(100):
        (tmp_path / f"组件{index:03}-{('甲' * 40)}").mkdir()
    overview = tools.workspace_overview(tmp_path)
    assert len(overview.encode("utf-8")) <= 4096
    assert overview.endswith("... (overview truncated)")


def test_instructions_size_and_preference(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("fallback", encoding="utf-8")
    assert tools.workspace_instructions(tmp_path) == ("CLAUDE.md", "fallback")
    (tmp_path / "AGENTS.md").write_text("中文" * 5000, encoding="utf-8")
    name, content = tools.workspace_instructions(tmp_path)
    assert name == "AGENTS.md" and len(content.encode("utf-8")) <= 16 * 1024
    (tmp_path / "AGENTS.md").write_bytes(b"\x00")
    assert tools.workspace_instructions(tmp_path) == ("CLAUDE.md", "fallback")
    (tmp_path / "AGENTS.md").write_bytes(
        b"a" * (16 * 1024) + b"\xff" * tools.MAX_TEXT_BYTES
    )
    assert tools.workspace_instructions(tmp_path) == ("AGENTS.md", "a" * (16 * 1024))


def test_write_makes_parent_folders_on_approval_and_restores_exact_bytes(
    tmp_path, monkeypatch
):
    path = tmp_path / "nested" / "deep" / "settings.properties"
    pending = pi_edits.stage_write(
        tmp_path, "session", path.relative_to(tmp_path).as_posix(), "A=one\r\n"
    )
    assert not path.parent.exists()
    snapshots = []
    assert (
        pi_edits.decide(pending["id"], "session", True, record_undo=snapshots.append)
        == "applied"
    )
    assert path.read_bytes() == b"A=one\r\n"
    assert snapshots[0]["original_b64"] is None
    monkeypatch.setattr(pi_edits.pi_recycle, "supported", lambda: False)
    pi_edits.undo(tmp_path, pending["path"], None, snapshots[0]["after_sha256"])
    assert not path.exists()

    path.write_bytes(b"A=one\r\n")
    pending = pi_edits.stage_write(tmp_path, "session", pending["path"], "A=two\n")

    def record_before_write(snapshot):
        assert path.read_bytes() == b"A=one\r\n"
        snapshots.append(snapshot)

    pi_edits.decide(pending["id"], "session", True, record_undo=record_before_write)
    assert path.read_bytes() == b"A=two\r\n"
    path.write_bytes(b"A=third-party\r\n")
    with pytest.raises(ValueError, match="发生了变化"):
        pi_edits.undo(
            tmp_path,
            **{
                "name": snapshots[-1]["path"],
                "original_b64": snapshots[-1]["original_b64"],
                "after_sha256": snapshots[-1]["after_sha256"],
            },
        )
    assert path.read_bytes() == b"A=third-party\r\n"
    path.write_bytes(b"A=two\r\n")
    pi_edits.undo(
        tmp_path,
        snapshots[-1]["path"],
        snapshots[-1]["original_b64"],
        hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    assert path.read_bytes() == b"A=one\r\n"


@pytest.mark.parametrize(
    "command",
    [
        "pytest",
        "npm run build",
        "mvn test",
        "python -c anything",
        "git status",
        "git --version ; next",
        "git --version && next",
        "git --version || next",
        "git --version | next",
        "git --version > file",
        "git --version < file",
        "git --version `next`",
        "git --version $(next)",
        "git --version\nnext",
    ],
)
def test_only_exact_version_commands_offer_reusable_approval(command):
    assert tools.command_prefix(command) is None
    assert tools.command_prefix("git   --version") == "git --version"


def test_command_utf8_output_and_timeout(tmp_path):
    if os.name == "nt":
        command = "Write-Output ('起始' + ('x' * 19000) + '结束')"
        pause = "Write-Output '开始'; Start-Sleep -Seconds 20"
    else:
        command = "printf '起始'; awk 'BEGIN {for(i=0;i<19000;i++)printf \"x\"}'; printf '结束'"
        pause = "printf '开始'; sleep 20"
    result = anyio.run(tools.run_command, tmp_path, command)
    assert result.output.startswith(
        "退出码 0\n起始"
    ) and result.output.rstrip().endswith("结束")
    assert result.returncode == 0 and not result.timed_out
    assert "输出已截断" in result.output
    waited = anyio.run(tools.run_command, tmp_path, pause, 5)
    assert waited.output.startswith("命令超时（5 秒）\n开始")
    assert waited.timed_out and waited.returncode is None


def test_command_override_does_not_escalate_or_leak_secret_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PROXY_API_KEY", "redacted-test-value")
    command = (
        "Write-Output $env:PROXY_API_KEY"
        if os.name == "nt"
        else "printf '%s' \"$PROXY_API_KEY\""
    )
    result = anyio.run(tools.run_command, tmp_path, command)
    assert "redacted-test-value" not in result.output

    async def check():
        with pytest.raises(ValueError, match="不匹配"):
            await tools.run_command(
                tmp_path, "python -c anything", allowed_prefix="python --version"
            )
        version = await tools.run_command(
            tmp_path, "python --version", allowed_prefix="python --version"
        )
        assert version.returncode == 0 and "Python " in version.output

    anyio.run(check)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object assertion")
def test_command_timeout_ends_windows_descendant(tmp_path):
    import ctypes as ct
    from ctypes import wintypes as wt

    executable = sys.executable.replace("'", "''")
    command = f"& '{executable}' -u -c 'import os, time; print(os.getpid(), flush=True); time.sleep(30)'"
    result = anyio.run(tools.run_command, tmp_path, command, 5)
    assert result.timed_out
    pid = int(result.output.splitlines()[-1])
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.GetExitCodeProcess.argtypes = (wt.HANDLE, ct.POINTER(wt.DWORD))
    kernel.GetExitCodeProcess.restype = wt.BOOL
    kernel.CloseHandle.argtypes = (wt.HANDLE,)
    kernel.CloseHandle.restype = wt.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if handle:
        try:
            code = wt.DWORD()
            assert kernel.GetExitCodeProcess(handle, ct.byref(code))
            assert code.value != 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)


@pytest.mark.parametrize("alias_kind", ["symlink", "junction"])
def test_workspace_browser_rejects_directory_links(tmp_path, alias_kind):
    from prism_gateway import _browse_workspace_directory

    real = tmp_path / "real"
    nested = real / "nested"
    nested.mkdir(parents=True)
    (nested / ".git").mkdir()
    link = tmp_path / "alias"
    if alias_kind == "junction":
        if os.name != "nt":
            pytest.skip("Windows Junction")
        import _winapi

        _winapi.CreateJunction(str(real), str(link))
    else:
        try:
            link.symlink_to(real, target_is_directory=True)
        except OSError:
            pytest.skip("Symlinks unavailable")
    try:
        children = _browse_workspace_directory(str(tmp_path))["entries"]
        assert {entry["name"] for entry in children} == {"real"}
        for selection in (link, link / "nested"):
            with pytest.raises(ValueError, match="路径"):
                _browse_workspace_directory(str(selection))
        actual = _browse_workspace_directory(str(real))["entries"]
        assert actual == [{"name": "nested", "path": str(nested), "is_repo": True}]
    finally:
        if alias_kind == "junction":
            link.rmdir()
        else:
            link.unlink()


def test_pinned_directory_keeps_its_identity(tmp_path):
    from local_paths import pin_directory

    original = tmp_path / "original"
    displaced = tmp_path / "displaced"
    original.mkdir()
    (original / "inside.txt").touch()
    with pin_directory(original) as pinned:
        if os.name == "nt":
            with pytest.raises(OSError):
                original.rename(displaced)
        else:
            original.rename(displaced)
            original.mkdir()
            (original / "other.txt").touch()
        assert pinned.iter_names() == ["inside.txt"]
