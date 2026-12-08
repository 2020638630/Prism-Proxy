import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

import app_paths
import local_settings

REPO = Path(__file__).resolve().parents[1]
OVERRIDES = {
    "PRISM_APP_DIR",
    "PRISM_DATA_DIR",
    "ENV_FILE",
    "PROVIDERS_FILE",
    "PRICES_FILE",
    "USAGE_DIR",
    "SIG_CACHE_FILE",
}


@pytest.fixture
def split_paths(tmp_path, monkeypatch):
    for name in OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    app = tmp_path / "program"
    data = tmp_path / "user-data"
    app.mkdir()
    (app / "providers.json").write_text(
        '{"fixture": {"base_url": "https://provider.invalid/v1"}}', encoding="utf-8"
    )
    (app / "prices.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("PRISM_APP_DIR", str(app))
    monkeypatch.setenv("PRISM_DATA_DIR", str(data))
    return app, data


def test_cli_paths_and_individual_overrides(split_paths, monkeypatch):
    app, data = split_paths
    assert app_paths.logs_dir() == data / "logs"
    assert app_paths.sessions_dir() == data / "data" / "agent_sessions"
    assert app_paths.default_workspace_dir() == Path.home()
    for name, resolver in (
        ("ENV_FILE", app_paths.env_file),
        ("PROVIDERS_FILE", app_paths.providers_file),
        ("PRICES_FILE", app_paths.prices_file),
        ("USAGE_DIR", app_paths.usage_dir),
        ("SIG_CACHE_FILE", app_paths.sig_cache_file),
    ):
        override = data.parent / name
        monkeypatch.setenv(name, str(override))
        assert resolver() == override
    app_paths.ensure_user_files()
    assert not data.exists()
    for name in OVERRIDES - {"PRISM_APP_DIR"}:
        monkeypatch.delenv(name, raising=False)
    assert app_paths.data_dir() == app
    assert app_paths.default_workspace_dir() == app.parent
    assert app_paths.providers_file() == app / "providers.json"
    app_paths.ensure_user_files()


def test_concurrent_first_launch_never_overwrites_user_templates(split_paths):
    app, data = split_paths
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: app_paths.ensure_user_files(), range(8)))
    assert (data / "providers.json").read_bytes() == (
        app / "providers.json"
    ).read_bytes()
    assert (data / "prices.json").read_bytes() == (app / "prices.json").read_bytes()
    (data / "providers.json").write_text('{"user": {}}', encoding="utf-8")
    app_paths.ensure_user_files()
    assert (data / "providers.json").read_text(encoding="utf-8") == '{"user": {}}'
    assert sorted(p.name for p in data.iterdir()) == ["prices.json", "providers.json"]


def link_directory(link, target):
    if os.name == "nt":
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
        if result.returncode:
            pytest.skip("Windows Junctions unavailable")
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("direction", ["source", "destination"])
def test_template_paths_refuse_junction_or_symlink_components(
    split_paths, monkeypatch, direction
):
    app, data = split_paths
    outside = data.parent / "outside"
    outside.mkdir()
    if direction == "source":
        link = data.parent / "redirected"
        link_directory(link, app)
        monkeypatch.setenv("PRISM_APP_DIR", str(link))
    else:
        link = data
        link_directory(data, outside)
    try:
        with pytest.raises((ValueError, OSError)):
            app_paths.ensure_user_files()
        assert not list(outside.iterdir())
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()


def test_key_file_rejects_data_directory_redirect(split_paths):
    _, data = split_paths
    outside = data.parent / "outside"
    outside.mkdir()
    link_directory(data, outside)
    try:
        with pytest.raises((ValueError, OSError)):
            local_settings.write_provider_key(
                data / ".env", "FIXTURE_API_KEY", "synthetic"
            )
        assert not (outside / ".env").exists()
    finally:
        if os.name == "nt":
            data.rmdir()
        else:
            data.unlink()


def test_gateway_writes_only_to_data_and_keeps_legacy_env(split_paths):
    app, data = split_paths
    dotenv = app / ".env"
    dotenv.write_text(
        "PREFLIGHT=0\nLOG_TO_FILE=1\nCOMPAT_TEST_MODE=legacy\nFIXTURE_API_KEY=legacy-fixture\n",
        encoding="utf-8",
    )
    before = {p.name: p.read_bytes() for p in app.iterdir()}
    for p in app.iterdir():
        p.chmod(stat.S_IREAD)
    app.chmod(0o555)
    # On Windows the read-only attribute is not a directory ACL, so the child
    # also rejects attempted program writes on every platform via an audit hook.
    paths = {
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "HOME",
        "PATH",
        "LOCALAPPDATA",
        "APPDATA",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in paths}
    env.update(
        PRISM_APP_DIR=str(app),
        PRISM_DATA_DIR=str(data),
        COLAB_CLI_PATH="",
        STUDIO_SHARE_SCRIPT_PATH="",
    )
    script = r"""
import os, sys
from pathlib import Path
from uuid import uuid4
program = Path(os.environ['PRISM_APP_DIR'])
data = Path(os.environ['PRISM_DATA_DIR'])
def guard(event, args):
    target = None
    if event == 'open' and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
        target = args[0]
    elif event in ('os.mkdir', 'os.remove', 'os.rmdir'):
        target = args[0]
    elif event == 'os.rename':
        target = args[1]
    if isinstance(target, (str, bytes)) and Path(os.fsdecode(target)).absolute().is_relative_to(program):
        raise AssertionError('program directory write attempted')
sys.addaudithook(guard)
sys.path.insert(0, sys.argv[1])
import prism_gateway as vp
import app_paths
import usage
from local_settings import BudgetSettings, write_provider_key

assert os.environ['COMPAT_TEST_MODE'] == 'legacy'
assert vp.WEB_ROOT == program / 'web'
assert Path(vp.LOG_DIR) == data / 'logs'
assert Path(vp.compat.CONFIG_FILE) == data / 'providers.json'
assert Path(usage._price_path()) == data / 'prices.json'
assert Path(vp._SIG_FILE) == data / 'data' / 'sig-cache.jsonl'
assert vp.agent_tools._JOURNAL_ROOT == vp.SESSIONS.root == app_paths.sessions_dir()
assert app_paths.default_workspace_dir() == Path.home()
write_provider_key(app_paths.env_file(), 'FIXTURE_API_KEY', 'new-fixture')
assert os.environ['FIXTURE_API_KEY'] == 'new-fixture'
assert 'COMPAT_TEST_MODE=legacy' in (data / '.env').read_text(encoding='utf-8')
vp.USAGE.record('fixture', in_tokens=17)
vp.USAGE.save_budget(BudgetSettings(**vp.USAGE.budget_settings()))
vp.PROVIDER_SWITCHES.set_enabled('fixture', False)
vp.SESSIONS.start(uuid4(), model='fixture')
assert list(app_paths.usage_dir().glob('*.jsonl'))
assert list(app_paths.sessions_dir().glob('*.jsonl'))
assert app_paths.budget_settings_file().is_file()
assert app_paths.provider_switches_file().is_file()
assert list(app_paths.logs_dir().glob('*.log'))
"""
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", script, str(REPO)],
            env=env,
            cwd=data.parent,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=40,
        )
        assert result.returncode == 0, result.stderr
        assert {p.name: p.read_bytes() for p in app.iterdir()} == before
        user_config = data / "providers.json"
        user_config.write_text(json.dumps({"user": {}}), encoding="utf-8")
        app_paths.ensure_user_files()
        assert json.loads(user_config.read_text(encoding="utf-8")) == {"user": {}}
    finally:
        app.chmod(0o755)
        for p in app.iterdir():
            p.chmod(stat.S_IREAD | stat.S_IWRITE)
