"""Shared configuration parsing for Windows scripts and startup checks."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


def effective_env(path=None):
    values = dict(os.environ)
    values.update(
        {k: v for k, v in dotenv_values(path or ROOT / ".env").items() if v is not None}
    )
    return values


def resolve_port(env, argument=""):
    file_values = dotenv_values(ROOT / ".env")
    file_port = file_values.get("PROXY_PORT")
    value = (
        (file_port or "4000")
        if file_port is not None
        else argument or env.get("PROXY_PORT") or "4000"
    )
    port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError("PROXY_PORT must be between 1 and 65535")
    return port


def main():
    try:
        env = effective_env()
        port = resolve_port(env, sys.argv[1] if len(sys.argv) > 1 else "")
        model = env.get("DEFAULT_MODEL") or "aistudio/gemini-3.8-flash"
        # These values are consumed by cmd.exe; reject shell syntax.
        if any(c in model for c in '\r\n"&|<>%^'):
            raise ValueError("DEFAULT_MODEL contains unsupported shell characters")
        print("PORT=" + str(port))
        print("MODEL=" + model)
        return 0
    except (ValueError, OSError) as exc:
        print("Configuration error: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
