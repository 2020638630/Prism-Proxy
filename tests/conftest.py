import json
import os
from pathlib import Path
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

# 测试不打真实网络、不写生产日志、不污染真实用量账本
# （必须在 import 代理模块之前设置）
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["ENV_FILE"] = os.path.join(
    tempfile.mkdtemp(prefix="proxy-env-test-"), ".env"
)
os.environ["LOG_TO_FILE"] = "0"
os.environ["PREFLIGHT"] = "0"
os.environ["PROXY_API_KEY"] = ""
os.environ["VERTEX_ENABLED"] = "1"
os.environ["DEFAULT_MODEL"] = "gemini-3.8-flash"
os.environ["CORS_ORIGINS"] = ""
os.environ["USAGE_DIR"] = tempfile.mkdtemp(prefix="proxy-usage-test-")
os.environ["SIG_CACHE_FILE"] = os.path.join(
    tempfile.mkdtemp(prefix="proxy-sig-test-"), "sig.jsonl"
)

# 让 tests/ 能 import 到项目根目录下的代理模块
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def local_test_client(app, base_url="http://127.0.0.1:4000", *, peer="127.0.0.1"):
    """Use a realistic socket peer and Host with Starlette's in-memory transport."""

    async def transport(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": (peer, 52000)}
        await app(scope, receive, send)

    return TestClient(transport, base_url=base_url)


@pytest.fixture(autouse=True)
def _reset_logging():
    """每个用例结束后强制回到「仅控制台」，避免个别用例的临时文件 handler 泄漏，
    把测试请求写进 logs/proxy.log（曾经污染过真实日志）。"""
    yield
    try:
        import prism_gateway as vp

        os.environ["LOG_TO_FILE"] = "0"
        vp.setup_logging()
    except Exception:
        pass


@pytest.fixture
def image_catalog(tmp_path, monkeypatch):
    import openai_compat as compat

    catalog = json.loads(
        Path(compat.__file__).with_name("providers.json").read_text(encoding="utf-8")
    )
    catalog["fixture-image"] = {
        "base_url": "http://127.0.0.1:8000/v1",
        "api_key_env": "FIXTURE_IMAGE_API_KEY",
        "models": ["fixture-draw"],
        "image_generation": True,
    }
    path = tmp_path / "providers.json"
    path.write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.setattr(compat, "CONFIG_FILE", str(path))
    monkeypatch.delenv("FIXTURE_IMAGE_API_KEY", raising=False)
