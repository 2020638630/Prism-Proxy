"""Read official model catalogs without issuing inference requests or editing config."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sys

from dotenv import load_dotenv
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import openai_compat as compat

# Pin credential-bearing destinations, even if providers.json is edited.
SOURCES = {
    "amd": "https://developer.amd.com.cn/radeon/api/v1/models",
    "aistudio": "https://generativelanguage.googleapis.com/v1beta/models",
    "deepseek": "https://api.deepseek.com/v1/models",
    "glm": "https://open.bigmodel.cn/api/paas/v4/models",
    "groq": "https://api.groq.com/openai/v1/models",
    "nvidia": "https://integrate.api.nvidia.com/v1/models",
    "ollama": "http://127.0.0.1:11434/api/tags",
    "openai": "https://api.openai.com/v1/models",
    "openrouter": "https://openrouter.ai/api/v1/models",
    "siliconflow": "https://api.siliconflow.cn/v1/models",
}
PUBLIC = {"nvidia", "openrouter", "ollama"}


def _prices_per_million(row):
    prices = row.get("pricing")
    if not isinstance(prices, dict):
        return {}
    result = {}
    for name in ("prompt", "completion", "input_cache_read"):
        try:
            value = Decimal(str(prices[name]))
        except (KeyError, InvalidOperation):
            continue
        if value.is_finite() and value >= 0:
            result[name] = format(value * 1_000_000, "f")
    return result


def audit_catalog(provider, cfg):
    url = SOURCES[provider]
    scope = (
        "installed"
        if provider == "ollama"
        else "public" if provider in PUBLIC else "account"
    )
    result = {"provider": provider, "catalog": url, "scope": scope}
    if not cfg:
        return {**result, "error": "provider_not_configured"}

    headers = {}
    if provider not in PUBLIC:
        key = compat._api_key(cfg)
        if not key:
            return {**result, "error": "missing_key"}
        headers = (
            {"x-goog-api-key": key}
            if provider == "aistudio"
            else {"Authorization": f"Bearer {key}"}
        )

    params = {"pageSize": 1000} if provider == "aistudio" else {}
    if provider == "siliconflow":
        params["sub_type"] = "chat"
    rows = {}
    seen_tokens = set()
    try:
        timeout = httpx.Timeout(18, connect=7)
        with compat._client(url, cfg, timeout=timeout) as client:
            while True:
                response = client.get(
                    url, params=params, headers=headers, follow_redirects=False
                )
                if response.status_code != 200:
                    return {**result, "status": response.status_code}
                data = response.json()
                values = data.get(
                    "models" if provider in {"aistudio", "ollama"} else "data"
                )
                if not isinstance(values, list):
                    return {**result, "error": "unexpected_catalog_schema"}
                for row in values:
                    if provider == "aistudio" and "generateContent" not in row.get(
                        "supportedGenerationMethods", []
                    ):
                        continue
                    model = row.get("id") or row.get("name")
                    if isinstance(model, str) and model:
                        rows[model.removeprefix("models/")] = row
                token = data.get("nextPageToken") if provider == "aistudio" else None
                if not token:
                    break
                if token in seen_tokens or len(seen_tokens) >= 20:
                    return {**result, "error": "catalog_pagination_incomplete"}
                seen_tokens.add(token)
                params["pageToken"] = token
    except (httpx.HTTPError, ValueError, AttributeError, TypeError) as exc:
        return {**result, "error": type(exc).__name__}

    chosen = cfg.get("models") or []
    result.update(
        status=200,
        count=len(rows),
        listed=[model for model in chosen if model in rows],
        missing=[model for model in chosen if model not in rows],
        other_ids=sorted(rows.keys() - set(chosen)),
    )
    if provider in {"amd", "openrouter"}:
        unit = "pts" if provider == "amd" else "USD"
        result[f"catalog_pricing_{unit}_per_million"] = {
            model: rates
            for model, row in rows.items()
            if (rates := _prices_per_million(row))
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("providers", nargs="*", choices=SOURCES, metavar="PROVIDER")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env", override=False)
    providers = compat.load_providers(str(ROOT / "providers.json"))
    selected = args.providers or list(SOURCES)
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(
            pool.map(lambda name: audit_catalog(name, providers.get(name)), selected)
        )
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
