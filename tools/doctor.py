#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""启动前体检：Python / 依赖 / .env / 鉴权 / 端口。

由 *.bat 启动脚本调用，也可以单独跑一遍排查「服务起来了，但每个请求都 500」。

    python tools/doctor.py            # 体检（端口取 .env 里的 PROXY_PORT）
    python tools/doctor.py --port 4001

退出码：0 = 可以启动（可能带告警）；1 = 有致命问题，起来也用不了。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(ROOT, ".env")
PROVIDERS_FILE = os.path.join(ROOT, "providers.json")

# 与代理一致：重定向到文件/管道时也按 UTF-8 输出，别被 GBK 写坏中文
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except Exception:
        pass

MIN_PY = (3, 12)

# (import 名, pip 名, 说明)
REQUIRED = [
    ("fastapi", "fastapi", ""),
    ("uvicorn", "uvicorn", ""),
    ("dotenv", "python-dotenv", ""),
    ("pydantic", "pydantic", ""),
    ("httpx", "httpx", ""),
    ("google.genai", "google-genai", ""),
]
OPTIONAL = [
    ("anthropic", "anthropic[vertex]", "claude-* 通道"),
    ("mcp", "mcp", "tools/criteria_mcp.py 任务卡体检"),
]

lines: list[tuple[str, str]] = []
fatal = 0
warns = 0


def say(level: str, text: str, detail: str = "") -> None:
    global fatal, warns
    if level == "FAIL":
        fatal += 1
    elif level == "WARN":
        warns += 1
    lines.append((level, text))
    if detail:
        for d in detail.splitlines():
            lines.append(("", "      " + d))


def check_python() -> None:
    v = sys.version_info
    ver = "%d.%d.%d" % (v.major, v.minor, v.micro)
    if v[:2] < MIN_PY:
        say(
            "FAIL",
            "Python %s 版本过低（需要 %d.%d+）" % (ver, *MIN_PY),
            "本机 python: " + sys.executable,
        )
    else:
        say("OK", "Python %s  %s" % (ver, sys.executable))


def _missing(mod: str) -> bool:
    try:
        return importlib.util.find_spec(mod) is None
    except (ImportError, ValueError):
        return True


def check_deps() -> None:
    bad = []
    for mod, pip, _ in REQUIRED:
        if _missing(mod):
            bad.append(pip)
    if bad:
        say(
            "FAIL",
            "缺少依赖：" + ", ".join(bad),
            "修复：双击 setup.bat，或 python -m pip install -r requirements.txt",
        )
    else:
        say("OK", "运行依赖齐备（%d 个）" % len(REQUIRED))

    opt_bad = []
    for mod, pip, why in OPTIONAL:
        if _missing(mod):
            opt_bad.append("%s(%s)" % (pip, why))
    if opt_bad:
        say(
            "WARN",
            "可选依赖未装，相关功能不可用：" + ", ".join(opt_bad),
            "需要就 python -m pip install -r requirements-dev.txt",
        )


def _raw_env(path: str) -> dict[str, str]:
    """不依赖 python-dotenv 的兜底解析（缺依赖时也能查配置）。"""
    vals: dict[str, str] = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.split(" #")[0].strip().strip('"').strip("'")
            vals[k.strip()] = v
    return vals


def check_env_file() -> dict[str, str]:
    if not os.path.exists(ENV_FILE):
        say("FAIL", "找不到 .env", "修复：复制 .env.example 为 .env，填入 Key")
        return {}
    try:
        from dotenv import dotenv_values  # 与代理保持同一套解析规则

        vals = {k: v for k, v in dotenv_values(ENV_FILE).items() if v is not None}
    except Exception:
        vals = _raw_env(ENV_FILE)
    say("OK", ".env 已存在")
    return vals


def _usable_providers(env: dict[str, str]) -> list[str]:
    """providers.json 里 base_url 非空、且 key（若要）已填的 provider。"""
    try:
        with open(env.get("PROVIDERS_FILE") or PROVIDERS_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        return []
    out = []
    for name, conf in cfg.items():
        if name.startswith("_") or not isinstance(conf, dict):
            continue
        if not (conf.get("base_url") or "").strip():
            continue
        key_env = (conf.get("api_key_env") or "").strip()
        if key_env:
            key = env[key_env] if key_env in env else conf.get("api_key") or ""
            if not key.strip():
                continue
        out.append(name)
    return out


def check_auth(env: dict[str, str]) -> None:
    """与 prism_gateway.py 的 _auth_mode() 保持同一判定。"""
    if (env.get("VERTEX_ENABLED", "").strip().lower() or "0") not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        providers = [name for name in _usable_providers(env) if name != "vertex-maas"]
        if providers:
            say("OK", "Vertex 已停用；已配置通道：" + ", ".join(providers))
        else:
            say("WARN", "Vertex 已停用，当前没有通过配置检查的其他通道")
        return
    auth = (env.get("VERTEX_AUTH") or "auto").strip().lower()
    key = (env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY") or "").strip()
    project = (env.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    location = (env.get("GOOGLE_CLOUD_LOCATION") or "").strip()
    sa = (env.get("VERTEX_SA_JSON") or "").strip()
    adc = (env.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()

    cred = (
        sa
        if sa and os.path.exists(sa)
        else (adc if adc and os.path.exists(adc) else "")
    )
    has_sa = bool(cred)

    if auth == "service_account":
        mode = "service_account"
    elif auth == "api_key":
        mode = "api_key"
    else:
        mode = "service_account" if (has_sa and project and location) else "api_key"

    if mode == "service_account":
        if not has_sa:
            say(
                "FAIL",
                "鉴权=service_account，但服务账号 JSON 不存在：%s"
                % (sa or adc or "<未配置>"),
                "两条路任选：\n"
                "  a) 把 JSON 放回该路径（或改 .env 的 VERTEX_SA_JSON 指到实际位置）\n"
                "  b) 改用 API Key：VERTEX_AUTH=auto（配了 SA 会自动优先用它）",
            )
        elif not (project and location):
            say(
                "FAIL",
                "鉴权=service_account 需要 GOOGLE_CLOUD_PROJECT 与 GOOGLE_CLOUD_LOCATION",
                "控制台里填「项目 ID」（不是项目编号），location 填 global",
            )
        else:
            say(
                "OK",
                "鉴权 service_account  project=%s  location=%s" % (project, location),
            )
    else:
        if key:
            say(
                "OK",
                "鉴权 api_key（Express）project=%s  location=%s  key 已填(%d 字符)"
                % (project or "<未配>", location or "<未配>", len(key)),
            )
        else:
            provs = _usable_providers(env)
            if provs:
                say(
                    "WARN",
                    "GEMINI_API_KEY 未填，gemini-* 不可用；provider 通道可用："
                    + ", ".join(provs),
                    "用法：model 写成 provider/模型名，如 deepseek/deepseek-flash",
                )
            else:
                say(
                    "FAIL",
                    "GEMINI_API_KEY 未填，且 providers.json 里没有可用通道",
                    "在 .env 填 GEMINI_API_KEY（AIza... / AQ...），或填某个 provider 的 key",
                )
    if key and not (project and location):
        say(
            "WARN",
            "缺少 GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_LOCATION，Agent Platform 类型的 Key 会 404",
        )


def check_port(host: str, port: int) -> None:
    host = host or "127.0.0.1"
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
    except OSError as e:
        if e.errno in (48, 98, 10048) or getattr(e, "winerror", None) == 10048:
            say(
                "WARN",
                "端口 %s:%d 已被占用（服务可能已在运行）" % (host, port),
                "要重启请先运行 stop_proxy.bat",
            )
        else:
            say("FAIL", "无法绑定 %s:%d：%s" % (host, port, e.strerror))
        return
    finally:
        s.close()
    say("OK", "端口 %s:%d 空闲" % (host, port))


def main() -> int:
    ap = argparse.ArgumentParser(description="prism 启动前体检")
    ap.add_argument("--port", type=int, default=0, help="监听端口（默认取 .env）")
    ap.add_argument("--quiet", action="store_true", help="只输出结论")
    args = ap.parse_args()

    print("=" * 52)
    print(" prism 启动前体检")
    print(" 目录: %s" % ROOT)
    print("=" * 52)

    check_python()
    check_deps()
    env = dict(os.environ)
    env.update(check_env_file())
    check_auth(env)
    host = (env.get("PROXY_HOST") or "127.0.0.1").strip()
    try:
        port = args.port or int((env.get("PROXY_PORT") or "4000").strip() or 4000)
        if not 1 <= port <= 65535:
            raise ValueError("port must be between 1 and 65535")
        check_port(host, port)
    except (ValueError, OverflowError) as exc:
        say("FAIL", "端口配置无效：%s" % exc)

    if not args.quiet:
        for level, text in lines:
            print(("[%s] " % level if level else "      ") + text)

    print("-" * 52)
    if fatal:
        print("结论：%d 个致命问题，修完再启动（服务即使起来也会报错）" % fatal)
    elif warns:
        print("结论：可以启动（%d 条提示，见上）" % warns)
    else:
        print("结论：一切正常，可以启动")
    return 1 if fatal else 0


if __name__ == "__main__":
    sys.exit(main())
