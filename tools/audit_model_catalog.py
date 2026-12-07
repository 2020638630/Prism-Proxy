"""Read official model catalogs without issuing inference requests or editing config."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
import json
from math import isfinite
import os
from pathlib import Path
import sys

from dotenv import dotenv_values, load_dotenv
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import openai_compat as compat
from provider_control import ProviderStateError, ProviderSwitches, is_vertex_provider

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


def _catalog_json(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("expected JSON object")
    return data


def _valid_price(row):
    if not isinstance(row, dict):
        return False
    try:
        return all(
            not isinstance(row[key], bool)
            and isfinite(float(row[key]))
            and float(row[key]) >= 0
            for key in ("in", "out")
        )
    except (KeyError, ValueError, TypeError, OverflowError):
        return False


def check_prices(root):
    env_file = dotenv_values(root / ".env")
    vertex = os.getenv("VERTEX_ENABLED", env_file.get("VERTEX_ENABLED") or "")
    vertex_enabled = vertex.strip().lower() in {"1", "true", "yes", "on"}
    price_file = Path(
        os.getenv("PRICES_FILE") or env_file.get("PRICES_FILE") or root / "prices.json"
    )
    providers = _catalog_json(root / "providers.json")
    prices = _catalog_json(price_file)
    disabled = ProviderSwitches(root / "data" / "provider-switches.json").disabled()
    active = set()
    inactive = set()
    skipped = {}
    for provider, cfg in providers.items():
        if provider.startswith("_") or not isinstance(cfg, dict):
            continue
        models = cfg.get("native_chat_models") if provider == "aistudio" else None
        if not isinstance(models, list):
            models = cfg.get("models") or []
        for model in models:
            if not isinstance(model, str) or not model.strip():
                continue
            qualified = f"{provider}/{model}"
            if (
                not (cfg.get("base_url") or "").strip()
                or provider in disabled
                or (is_vertex_provider(provider, cfg) and not vertex_enabled)
            ):
                inactive.add(qualified)
            elif cfg.get("image_generation") is True:
                skipped[qualified] = "image_generation_not_token_billed"
            elif model.endswith(":free"):
                skipped[qualified] = "explicit_free"
            else:
                active.add(qualified)

    price_ids = {key for key in prices if not key.startswith("_")}
    covered = {model for model in active if _valid_price(prices.get(model))}
    missing = active - covered
    return {
        "mode": "offline_prices",
        "active_billable_models": len(active),
        "priced_models": len(covered),
        "coverage_percent": (
            round(100 * len(covered) / len(active), 2) if active else None
        ),
        "missing_prices": sorted(missing),
        "invalid_active_prices": sorted(missing & price_ids),
        "orphan_prices": sorted(
            model
            for model in price_ids - active - inactive - skipped.keys()
            if model.partition("/")[0] in providers
        ),
        "inactive_provider_prices": sorted(price_ids & inactive),
        "outside_provider_catalog_prices": sorted(
            model for model in price_ids if model.partition("/")[0] not in providers
        ),
        "skipped_models": dict(sorted(skipped.items())),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("providers", nargs="*", metavar="PROVIDER")
    parser.add_argument(
        "--check-prices", action="store_true", help="offline price coverage audit"
    )
    args = parser.parse_args()
    if args.check_prices:
        if args.providers:
            parser.error("--check-prices checks all enabled providers")
        try:
            result = check_prices(ROOT)
        except (
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            ProviderStateError,
        ) as exc:
            print(json.dumps({"mode": "offline_prices", "error": type(exc).__name__}))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(bool(result["missing_prices"]))
    unknown = sorted(set(args.providers) - SOURCES.keys())
    if unknown:
        parser.error("unknown provider: " + ", ".join(unknown))
    load_dotenv(ROOT / ".env", override=False)
    providers = compat.load_providers(str(ROOT / "providers.json"))
    selected = args.providers or list(SOURCES)
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(
            pool.map(lambda name: audit_catalog(name, providers.get(name)), selected)
        )
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.exit(main())
