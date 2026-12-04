"""Check a locally running Prism gateway from the Windows launcher."""

import argparse
import json

import httpx

from script_config import effective_env, resolve_port


def check_gateway(
    client: httpx.Client, api_key: str, model: str, *, live: bool
) -> None:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    for path in ("/healthz", "/v1/models"):
        response = client.get(path, headers=headers if path == "/v1/models" else {})
        response.raise_for_status()
        print(f"GET {path} · HTTP {response.status_code}")

    if not live:
        return

    print(f"推理自测 · {model}")
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with exactly: PRISM OK"}],
    }
    path = "/v1/chat/completions"
    response = client.post(path, json=payload, headers=headers, timeout=180)
    response.raise_for_status()
    if not response.json().get("choices"):
        raise ValueError("非流式响应缺少 choices")
    print(f"POST {path} · HTTP {response.status_code}")

    with client.stream(
        "POST", path, json={**payload, "stream": True}, headers=headers, timeout=180
    ) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if not line.startswith("data:"):
                continue
            data = line.removeprefix("data:").strip()
            if data == "[DONE]":
                print(f"POST {path} · HTTP {response.status_code} · SSE 已结束")
                return
            if "error" in json.loads(data):
                raise ValueError("流式响应报告推理失败")
        raise ValueError("流式响应缺少结束标记")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", nargs="?")
    parser.add_argument("model", nargs="?")
    parser.add_argument("--live", action="store_true", help="额外发送两次真实推理请求")
    args = parser.parse_args()
    env = effective_env()
    model = args.model or env.get("DEFAULT_MODEL") or "aistudio/gemini-3.8-flash"
    try:
        port = resolve_port(env, args.port or "")
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", timeout=15, trust_env=False
        ) as client:
            check_gateway(
                client, env.get("PROXY_API_KEY", "").strip(), model, live=args.live
            )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        print(f"{exc.request.url.path} · HTTP {status}")
        if status == 401:
            print("请核对本机 PROXY_API_KEY 与运行中的网关配置。")
        return 1
    except httpx.RequestError as exc:
        print(f"请求本机网关失败（{type(exc).__name__}）。请检查服务和监听端口。")
        return 1
    except ValueError as exc:
        print(f"自测失败：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
