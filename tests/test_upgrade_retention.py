"""Exercise the installed gateway with a v1.1 journal, in a fresh isolated interpreter."""

import csv
from contextlib import asynccontextmanager, contextmanager
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

OLD = "71563dd7-e955-4e65-ab42-7431b7af93fa"
MODEL = "legacy/custom-text"
SECRET = "fixture-upstream-only"
KEY = "fixture-gateway-only"


def snapshot(root):
    return {
        p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file()
    }


@contextmanager
def readonly_app(root):
    if os.name == "nt":
        who = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"])
        sid = next(csv.reader([who.decode("ascii", errors="replace").strip()]))[-1]
        assert sid.startswith("S-1-")
        acl = ["icacls", str(root)]
        subprocess.run([*acl, "/deny", "*" + sid + ":(OI)(CI)(WD,AD)"], check=True)
        try:
            yield
        finally:
            subprocess.run([*acl, "/remove:d", "*" + sid], check=True)
    else:
        for path in root.iterdir():
            path.chmod(0o444)
        root.chmod(0o555)
        try:
            yield
        finally:
            root.chmod(0o755)
            for path in root.iterdir():
                path.chmod(0o644)


def test_two_step_upgrade_preserves_user_data(tmp_path):
    from tools.bundle_runtime import APP_FILES

    repo = Path(__file__).resolve().parents[1]
    app, data = tmp_path / "program", tmp_path / "user"
    app.mkdir()
    data.mkdir()
    for name in APP_FILES:
        shutil.copyfile(repo / name, app / name)
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "SYSTEMROOT",
            "WINDIR",
            "PATH",
            "PATHEXT",
            "HOME",
            "USERPROFILE",
            "LOCALAPPDATA",
            "APPDATA",
            "LANG",
            "TEMP",
            "TMP",
            "TMPDIR",
            "COMSPEC",
        }
    }
    env.update(
        PRISM_APP_DIR=str(app), PRISM_DATA_DIR=str(data), LOG_TO_FILE="0", PREFLIGHT="0"
    )
    original = snapshot(app)
    with readonly_app(app):
        subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve())],
            cwd=tmp_path,
            env=env,
            check=True,
            timeout=90,
        )
    assert snapshot(app) == original


def exercise_upgrade():
    from fastapi.testclient import TestClient
    import httpx

    app = Path(os.environ["PRISM_APP_DIR"])
    data = Path(os.environ["PRISM_DATA_DIR"])
    sys.path.insert(0, str(app))
    workspace = data.parent / "workspace"
    workspace.mkdir()

    def put(name, value):
        path = data / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            value if isinstance(value, str) else json.dumps(value), encoding="utf-8"
        )

    put(
        ".env", f"LEGACY_API_KEY={SECRET}\nPROXY_API_KEY={KEY}\nDEFAULT_MODEL={MODEL}\n"
    )
    legacy = {
        "legacy": {
            "base_url": "https://legacy.invalid/v1",
            "models": ["custom-text"],
            "api_key_env": "LEGACY_API_KEY",
        },
        "paused": {"base_url": "https://paused.invalid/v1", "models": ["off"]},
    }
    put("providers.json", legacy)
    put("prices.json", {MODEL: {"in": 1.25, "out": 3}})
    put("data/provider-switches.json", ["paused"])
    put(
        "data/budget-settings.json",
        {
            "mode": "block",
            "rpm": 31,
            "daily_req": 120,
            "daily_tokens": 100000,
            "daily_uncached": 90000,
            "daily_cost": 10,
            "hard_mult": 2,
        },
    )
    journal = f"data/agent_sessions/{OLD}.jsonl"
    put(
        journal,
        "".join(
            json.dumps(row) + "\n"
            for row in [
                {
                    "type": "meta",
                    "at": 10,
                    "meta": {
                        "session_id": OLD,
                        "title": "Legacy journal",
                        "workspace": None,
                        "model": MODEL,
                        "permission": "read_only",
                        "created_at": 10,
                        "last_prompt_tokens": 7,
                    },
                },
                {
                    "type": "messages",
                    "at": 11,
                    "messages": [
                        {"role": "user", "content": "Old question"},
                        {"role": "assistant", "content": "Old answer"},
                    ],
                },
            ]
        ),
    )
    day = date.today().isoformat()
    put(
        f"data/usage/{day}.jsonl",
        json.dumps({"model": MODEL, "in": 100, "out": 30, "cache": 0, "ok": True})
        + "\n",
    )
    before = snapshot(data)
    import prism_gateway as gateway
    import pi_runtime

    async def local(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": ("127.0.0.1", 55555)}
        await gateway.app(scope, receive, send)

    with TestClient(local, base_url="http://127.0.0.1:4000") as client:
        assert client.get("/v1/models").status_code == 401
        client.headers.update(
            {"Authorization": "Bearer " + KEY, "Origin": "http://127.0.0.1:4000"}
        )

        def request(method, route, **kwargs):
            response = client.request(method, route, **kwargs)
            assert response.status_code == 200, (route, response.text)
            assert SECRET not in response.text and KEY not in response.text
            return response

        def read_old():
            def get(url):
                return request("GET", url).json()

            get("/healthz")
            assert MODEL in [row["id"] for row in get("/v1/models")["data"]]
            today = get("/stats")["today"]
            assert (today["requests"], today["tokens_in"], today["tokens_out"]) == (
                1,
                100,
                30,
            )
            providers = {
                p["name"]: p for p in get("/local/provider-settings")["providers"]
            }
            assert (
                providers["legacy"]["key_configured"]
                and not providers["paused"]["enabled"]
            )
            settings = get("/local/gateway-settings")
            assert (
                settings["default_model"] == MODEL and settings["proxy_key_configured"]
            )
            assert get("/local/budget-settings")["rpm"] == 31
            assert get("/local/model-prices")["prices"][MODEL]["input"] == 1.25
            assert OLD in [
                row["session_id"] for row in get("/v1/agent/sessions")["sessions"]
            ]
            assert get("/v1/agent/sessions/" + OLD)["turns"][0]["reply"] == "Old answer"

        read_old()
        assert request("GET", "/local/mcp-servers").json()["servers"] == []
        # The operational heartbeat is the only file created by ordinary startup.
        heartbeat = f"data/usage/{day}.alive"
        after = snapshot(data)
        assert after.keys() - before.keys() == {heartbeat}
        assert {k: after[k] for k in before} == before
        request(
            "POST",
            "/local/provider-settings/custom",
            json={
                "name": "added",
                "display_name": "Added",
                "base_url": "http://127.0.0.1:8765/v1",
                "models": ["new-text"],
            },
        )
        changed = snapshot(data)
        assert changed.keys() == after.keys() and {
            k for k in after if after[k] != changed[k]
        } == {"providers.json"}
        providers = json.loads((data / "providers.json").read_text(encoding="utf-8"))
        assert {k: providers[k] for k in legacy} == legacy and providers["added"][
            "models"
        ] == ["new-text"]

        request(
            "PUT",
            "/local/mcp-servers/fixture",
            json={"command": str(Path(sys.executable).resolve()), "risk": "write"},
        )
        with_mcp = snapshot(data)
        assert with_mcp.keys() - changed.keys() == {"mcp_servers.json"}
        assert all(with_mcp[k] == v for k, v in changed.items())
        assert request("GET", "/local/mcp-servers").json()["servers"] == [
            {"name": "fixture", "enabled": False, "risk": "write"}
        ]

        def planner(req):
            assert req.url.path == "/v1/chat/completions"
            data = {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": json.dumps({"steps": ["Inspect"]})},
                        "finish_reason": "stop",
                    }
                ]
            }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text="data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n",
            )

        @asynccontextmanager
        async def offline():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(planner)
            ) as transport:
                yield transport

        sid = str(uuid4())
        with patch.object(pi_runtime, "_loopback_client", offline):
            response = request(
                "POST",
                "/v1/agent/plans",
                json={
                    "session_id": sid,
                    "workspace_path": str(workspace),
                    "planner_model": MODEL,
                    "executor_model": MODEL,
                    "prompt": "Inspect the fixture",
                },
            )
        events = [
            json.loads(s[6:])
            for s in response.text.splitlines()
            if s.startswith("data: {")
        ]
        plan = events[-1]["pi_plan"]
        assert plan["state"] == "awaiting_approval"
        route = "/v1/agent/plans/" + plan["plan_id"] + "/cancel"
        assert (
            request("POST", route, json={"revision": 1, "session_id": sid}).json()[
                "state"
            ]
            == "cancelled"
        )
        assert (
            request("GET", "/v1/agent/sessions/" + sid).json()["plans"][0]["state"]
            == "cancelled"
        )
        read_old()
    final = snapshot(data)
    assert final.keys() - with_mcp.keys() == {f"data/agent_sessions/{sid}.jsonl"}
    assert all(final[k] == v for k, v in with_mcp.items())


if __name__ == "__main__":
    exercise_upgrade()
