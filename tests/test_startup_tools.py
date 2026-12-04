"""Startup configuration and Windows process-control regressions, offline."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_tool(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def doctor(monkeypatch):
    module = load_tool("doctor")
    monkeypatch.setattr(module, "check_python", lambda: None)
    monkeypatch.setattr(module, "check_deps", lambda: None)
    monkeypatch.setattr(module, "check_port", lambda *args: None)
    monkeypatch.setattr(module, "check_env_file", lambda: {})
    monkeypatch.setattr(module, "_usable_providers", lambda env: [])
    monkeypatch.setattr(sys, "argv", ["doctor"])
    for key in list(os.environ):
        if key.startswith(("GEMINI_", "GOOGLE_", "VERTEX_", "PROXY_")):
            monkeypatch.delenv(key)
    return module


def test_doctor_defaults_to_without_vertex(doctor):
    assert doctor.main() == 0
    assert any("Vertex 已停用" in message for _, message in doctor.lines)


def test_empty_config_checks_vertex_auth_when_enabled(doctor, monkeypatch):
    monkeypatch.setenv("VERTEX_ENABLED", "1")
    assert doctor.main() == 1
    assert any("GEMINI_API_KEY" in message for _, message in doctor.lines)


def test_doctor_uses_process_credentials(doctor, monkeypatch, tmp_path):
    creds = tmp_path / "sa.json"
    creds.write_text("{}")
    monkeypatch.setenv("VERTEX_SA_JSON", str(creds))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    monkeypatch.setattr(
        doctor,
        "check_env_file",
        lambda: {"VERTEX_ENABLED": "1", "VERTEX_AUTH": "service_account"},
    )
    assert doctor.main() == 0


@pytest.mark.parametrize("port", ["oops", "0", "65536"])
def test_doctor_reports_invalid_port(doctor, monkeypatch, port):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("PROXY_PORT", port)
    assert doctor.main() == 1


def test_doctor_custom_provider_and_inline_key(tmp_path):
    doctor = load_tool("doctor")
    path = tmp_path / "providers.json"
    path.write_text(
        json.dumps(
            {
                "test": {
                    "base_url": "https://example.com",
                    "api_key_env": "KEY",
                    "api_key": "fake",
                }
            }
        )
    )
    assert doctor._usable_providers({"PROVIDERS_FILE": str(path)}) == ["test"]
    assert doctor._usable_providers({"PROVIDERS_FILE": str(path), "KEY": ""}) == []


@pytest.mark.parametrize("text", ["PROXY_PORT = '4101'\n", "export PROXY_PORT=4101\n"])
def test_script_port_uses_dotenv_rules(tmp_path, monkeypatch, text):
    config = load_tool("script_config")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / ".env").write_text(text)
    assert config.resolve_port({"PROXY_PORT": "4102"}, "4103") == 4101


def test_script_port_fallbacks(tmp_path, monkeypatch):
    config = load_tool("script_config")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    assert config.resolve_port({"PROXY_PORT": "4102"}, "4103") == 4103
    assert config.resolve_port({"PROXY_PORT": "4102"}) == 4102
    assert config.resolve_port({}) == 4000


def test_empty_file_port_matches_runtime_default(tmp_path, monkeypatch):
    config = load_tool("script_config")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    (tmp_path / ".env").write_text("PROXY_PORT=\n")
    assert config.resolve_port({"PROXY_PORT": "4102"}, "4103") == 4000


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("key", ["", "synthetic-gateway-key"])
def test_gateway_check_auth_and_explicit_live_mode(monkeypatch, capsys, live, key):
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    smoke = load_tool("check_gateway")
    requests = []

    def respond(request):
        path = request.url.path
        requests.append(path)
        expected = f"Bearer {key}" if key and path != "/healthz" else None
        assert request.headers.get("Authorization") == expected
        if request.method == "GET":
            return httpx.Response(200, json={})
        body = json.loads(request.content)
        assert body["model"] == "demo/model"
        if body.get("stream"):
            return httpx.Response(200, text="data: {}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{}]})

    with httpx.Client(
        base_url="http://127.0.0.1:4000", transport=httpx.MockTransport(respond)
    ) as client:
        smoke.check_gateway(client, key, "demo/model", live=live)
    assert requests == ["/healthz", "/v1/models"] + ["/v1/chat/completions"] * (
        2 if live else 0
    )
    assert "synthetic-gateway-key" not in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "win32", reason="Windows foreground integration")
def test_foreground_passes_port_and_exit_code(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tmp_path / ".env").write_text("# isolated test\n")
    (tmp_path / "start_proxy.bat").write_bytes((ROOT / "start_proxy.bat").read_bytes())
    (tools / "script_config.bat").write_text(
        '@echo off\nset "PY=' + sys.executable + '"\nset "PORT=%~1"\nexit /b 0\n'
    )
    (tools / "doctor.py").write_text("# No live configuration is inspected.\n")
    (tmp_path / "prism_gateway.py").write_text(
        "import os, sys\nfrom pathlib import Path\n"
        "Path('observed-port').write_text(os.environ['PROXY_PORT'])\nsys.exit(7)\n"
    )
    # Pick an unused port; no service is launched or terminated.
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    env = dict(os.environ, NO_PAUSE="1")
    result = subprocess.run(
        ["cmd", "/d", "/c", str(tmp_path / "start_proxy.bat"), port],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 7, result.stdout
    assert (tmp_path / "observed-port").read_text() == port


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch integration")
def test_batch_config_parses_quoted_port(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "script_config.py").write_bytes(
        (ROOT / "tools/script_config.py").read_bytes()
    )
    batch = (
        (ROOT / "tools/script_config.bat")
        .read_text()
        .replace(
            'set "PY=%~dp0..\\.venv\\Scripts\\python.exe"',
            'set "PY=' + sys.executable + '"',
        )
    )
    (tools / "script_config.bat").write_text(batch)
    (tmp_path / ".env").write_text("export PROXY_PORT = '4101'\n")
    runner = tmp_path / "check.bat"
    runner.write_text(
        "@echo off\ncall tools\\script_config.bat 4102\nif errorlevel 1 exit /b 1\necho RESULT=%PORT%\n"
    )
    result = subprocess.run(
        ["cmd", "/d", "/c", str(runner)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "RESULT=4101" in result.stdout


@pytest.mark.skipif(
    sys.platform != "win32", reason="Windows PowerShell process validation"
)
@pytest.mark.parametrize("owned", [False, True])
def test_stop_validates_process_before_killing(tmp_path, owned):
    root = str(tmp_path).replace("'", "''")
    command = (
        ('python.exe "' + str(tmp_path / "prism_gateway.py") + '"')
        if owned
        else ('python.exe other_app.py "' + str(tmp_path / "prism_gateway.py") + '"')
    )
    script = str(ROOT / "tools/stop_proxy.ps1").replace("'", "''")
    wrapper = tmp_path / "check.ps1"
    wrapper.write_text(
        "function netstat { $global:LASTEXITCODE = 0; ' TCP 127.0.0.1:4101 0.0.0.0:0 LISTENING 42424' }\n"
        + "function Get-CimInstance { param($ClassName, $Filter) [pscustomobject]@{ Name='python.exe'; ProcessId=42424; ExecutablePath='fake'; CommandLine='"
        + command.replace("'", "''")
        + "' } }\n"
        + "function Stop-Process { param($Id, [switch]$Force) Write-Output 'STOP-CALLED' }\n"
        + "function Wait-Process { param($Id, $Timeout, $ErrorAction) }\n"
        + "function Get-Process { param($Id, $ErrorAction) }\n"
        + "& '"
        + script
        + "' -ProjectRoot '"
        + root
        + "' -Port 4101\nexit $LASTEXITCODE\n",
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(wrapper),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert (result.returncode == 0) == owned, result.stderr
    assert ("STOP-CALLED" in result.stdout) == owned
