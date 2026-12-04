from fastapi import FastAPI
import pytest

from conftest import local_test_client
import proxy_access
from proxy_access import RejectedOriginLog, configured_origins, validate_bind
import prism_gateway as vp


def test_untrusted_browser_does_not_reach_admission(monkeypatch):
    def unexpected(*args):
        pytest.fail("Rejected request reached admission or upstream")

    monkeypatch.setattr(vp.USAGE, "admit", unexpected)
    monkeypatch.setattr(vp, "get_client", unexpected)
    client = local_test_client(vp.app)
    for headers in (
        {"Origin": "https://other.invalid"},
        {"Host": "other.invalid", "Origin": "http://other.invalid"},
        {"Origin": "null"},
    ):
        result = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"messages": [{"role": "user", "content": "offline"}]},
        )
        assert result.status_code == 403
        assert "access-control-allow-origin" not in result.headers
    assert client.get("/stats", headers={"Host": "other.invalid"}).status_code == 403
    assert client.get("/dashboard").status_code == 200
    assert (
        client.get(
            "/v1/models", headers={"Origin": "http://127.0.0.1:4000"}
        ).status_code
        == 200
    )
    assert (
        local_test_client(vp.app, peer="192.0.2.2").get("/v1/models").status_code == 403
    )


def test_key_preflight_and_cross_origin_errors():
    app = FastAPI()
    vp._install_access_policy(app, "test-key", " https://CHAT.example.org/ ")

    @app.api_route("/v1/{path:path}", methods=["GET", "POST"])
    @app.get("/healthz")
    def endpoint():
        return {"ok": True}

    client = local_test_client(app, peer="192.0.2.2")
    origin = {"Origin": "https://chat.example.org"}
    for path in ("models", "models/id", "chat/completions", "images/generations"):
        response = client.get("/v1/" + path, headers=origin)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert response.headers["access-control-allow-origin"] == origin["Origin"]
        assert "test-key" not in response.text
        assert (
            client.get(
                "/v1/" + path, headers={**origin, "Authorization": "Bearer test-key"}
            ).status_code
            == 200
        )
    response = client.options(
        "/v1/chat/completions",
        headers={
            **origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type,x-session-id,x-stainless-lang",
        },
    )
    assert response.status_code == 200
    assert "x-stainless-lang" in response.headers["access-control-allow-headers"]
    assert client.get("/healthz").status_code == 200


def test_access_configuration_checks():
    assert configured_origins(
        "HTTPS://Chat.Example:443/, http://localhost:3000", ""
    ) == ["https://chat.example", "http://localhost:3000"]
    with pytest.raises(ValueError, match="PROXY_API_KEY"):
        configured_origins("*", "")
    with pytest.raises(ValueError):
        configured_origins("https://example.org/path", "key")
    with pytest.raises(ValueError, match="PROXY_API_KEY"):
        validate_bind("0.0.0.0", "")
    validate_bind("0.0.0.0", "key")


@pytest.mark.parametrize(
    "origins, preflight_status", [("", 403), ("https://allowed.invalid", 400)]
)
def test_origin_rejection_logs_preflight_and_shares_cooldown(
    monkeypatch, caplog, origins, preflight_status
):
    app = FastAPI()
    vp._install_access_policy(app, "", origins)
    client = local_test_client(app)
    now = 100.0
    monkeypatch.setattr(proxy_access, "monotonic", lambda: now)
    headers = {"Origin": "https://other.invalid"}
    with caplog.at_level("WARNING", logger="proxy-access"):
        assert (
            client.options(
                "/v1/chat/completions",
                headers={**headers, "Access-Control-Request-Method": "POST"},
            ).status_code
            == preflight_status
        )
        assert client.get("/v1/models", headers=headers).status_code == 403
        now += 59
        assert client.get("/v1/models", headers=headers).status_code == 403
        now += 1
        assert client.get("/v1/models", headers=headers).status_code == 403

    messages = [r.getMessage() for r in caplog.records if r.name == "proxy-access"]
    assert len(messages) == 2
    assert "OPTIONS 预检" in messages[0]
    assert "普通请求" in messages[1]
    assert all("https://other.invalid" in s and "CORS_ORIGINS" in s for s in messages)


def test_origin_logging_sanitizes_values_and_bounds_state(monkeypatch, caplog):
    monkeypatch.setattr(proxy_access, "monotonic", lambda: 100.0)
    rejected = RejectedOriginLog(capacity=3)
    with caplog.at_level("WARNING", logger="proxy-access"):
        rejected.warn("https://other.\r\ninvalid", preflight=False)
        rejected.warn("https://user:password@other.invalid/private", preflight=False)
        rejected.warn("https://" + "x" * 250, preflight=False)
        for i in range(20):
            rejected.warn(f"https://rotating-{i}.invalid", preflight=False)
        rejected.warn("https://other.invalid", preflight=False)
    messages = [r.getMessage() for r in caplog.records if r.name == "proxy-access"]
    assert len(rejected.recent) == len(messages) == 3
    assert "https://other.invalid" in messages[0]
    assert "无效来源" in messages[1] and "password" not in messages[1]
    assert "x" * 192 in messages[2] and "x" * 193 not in messages[2]
    assert all("\r" not in line and "\n" not in line for line in messages)
