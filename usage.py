# -*- coding: utf-8 -*-
"""
usage.py
========
用量记账与限额守卫。

* 记账：每天一个 JSONL 文件（data/usage/YYYY-MM-DD.jsonl），每请求一行，append-only
* 计数：启动时读回当天文件，重启不清零；跨天自动重置
* 限额：RPM（60s 滑动窗口）/ 日请求数 / 日 token
* 模式：LIMIT_MODE=warn 只告警（默认），=block 才真正返回 429
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections import Counter, deque
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import ValidationError

from local_settings import BudgetSettings, ModelPriceSettings, write_json_atomic
from session_admission import SessionAdmissions, SessionIdentity
from usage_stats import SESSION_REF_RE, StatsBucket, record_time, session_reference

log = logging.getLogger("usage")

DEFAULT_DIR = os.getenv("USAGE_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "usage"
)


def _int_env(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, str(default)) or default)
    except ValueError:
        return default


def _float_env(key: str, default: float) -> float:
    try:
        return float(os.getenv(key, str(default)) or default)
    except ValueError:
        return default


class BudgetExceeded(RuntimeError):
    """block 模式下超限抛出。"""

    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _today() -> str:
    return date.today().isoformat()


# --------------------------------------------------------------------------
# 价格表（用于估算费用和金额限额）
# --------------------------------------------------------------------------
def _price_path() -> str:
    return os.getenv("PRICES_FILE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "prices.json"
    )


def _read_price_file_raw() -> Dict[str, Any]:
    try:
        with open(_price_path(), encoding="utf-8") as f:
            raw = json.load(f)
            return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def cache_discount() -> float:
    """缓存命中的折扣（0.9 = 打一折）。官方隐式缓存默认 90% off。"""
    try:
        return float(_read_price_file_raw().get("_cache_discount", 0.9))
    except (TypeError, ValueError):
        return 0.9


def _fx_rates(raw: Dict[str, Any]) -> Dict[str, float]:
    """读取 _fx 汇率表，统一折算成 USD（各家官网有的用人民币报价）。"""
    rates = {"USD": 1.0}
    configured = raw.get("_fx")
    if not isinstance(configured, dict):
        return rates
    for cur, val in configured.items():
        try:
            rate = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(rate) and rate > 0 and cur.upper() != "USD":
            rates[cur.upper()] = rate
    return rates


def load_prices() -> Dict[str, Dict[str, float]]:
    raw = _read_price_file_raw()
    fx = _fx_rates(raw)
    out: Dict[str, Dict[str, float]] = {}
    for model, val in raw.items():
        if model.startswith("_") or not isinstance(val, dict):
            continue
        try:
            pin = float(val["in"])
            pout = float(val["out"])
        except (KeyError, TypeError, ValueError):
            continue
        rate = fx.get(str(val.get("currency") or "USD").upper(), 1.0) or 1.0
        entry = {"in": pin / rate, "out": pout / rate}
        # 可选：缓存命中单价。各家折扣不同（Gemini 约 1 折，DeepSeek 约 2%~3%），
        # 没配就退回 in × (1 - _cache_discount)
        try:
            if val.get("cached_in") is not None:
                entry["cached_in"] = float(val["cached_in"]) / rate
        except (TypeError, ValueError):
            pass
        out[model] = entry
    return out


def prices_note() -> str:
    return str(_read_price_file_raw().get("_note") or "")


def model_price_settings() -> dict:
    raw = _read_price_file_raw()
    prices = {}
    for model, entry in raw.items():
        if model.startswith("_") or not isinstance(entry, dict):
            continue
        try:
            settings = ModelPriceSettings(
                model=model,
                currency=str(entry.get("currency") or "USD").upper(),
                input=entry.get("in"),
                output=entry.get("out"),
                cached_input=entry.get("cached_in"),
            )
        except ValidationError:
            continue
        prices[model] = settings.model_dump(exclude={"model"})
    return {"prices": prices, "currencies": sorted(_fx_rates(raw))}


def cost_of(
    prices: Dict[str, Dict[str, float]],
    model: str,
    tin: int,
    tout: int,
    cached: int = 0,
    discount: float = 0.9,
) -> Optional[float]:
    """估算花费。cached 为命中缓存的输入 token（按 discount 打折）。"""
    if model.endswith(":free"):  # OpenRouter 的免费模型，无需在价格表里逐个登记
        return 0.0
    p = prices.get(model)
    if not p:
        return None
    cached = max(0, min(int(cached or 0), int(tin or 0)))
    uncached = max(0, int(tin or 0) - cached)
    cached_unit = p.get("cached_in", p["in"] * (1 - discount))
    return (
        uncached / 1e6 * p["in"]
        + cached / 1e6 * cached_unit
        + int(tout or 0) / 1e6 * p["out"]
    )


def billed_tokens(record: dict) -> dict:
    """Read bridge model totals, or the historical single-model ledger format."""
    observation = record.get("observation")
    if isinstance(observation, dict):
        scope = observation.get("usage_scope")
        if scope == "image_generation":
            return {}
        detail = observation.get("usage_by_model")
        if scope == "bridge_aggregate" and isinstance(detail, dict):
            return detail
    return {
        str(record.get("model") or "?"): {
            "in": int(record.get("in") or 0),
            "out": int(record.get("out") or 0),
            "cached": int(record.get("cache") or 0),
        }
    }


def estimate_cost(
    groups: dict, prices: dict, discount: float
) -> tuple[float, set[str]]:
    total = 0.0
    missing = set()
    for model, counts in groups.items():
        cost = cost_of(
            prices, model, counts["in"], counts["out"], counts["cached"], discount
        )
        if cost is None:
            missing.add(model)
        else:
            total += cost
    return total, missing


def _seconds_to_midnight() -> int:
    now = datetime.now()
    tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
    return max(1, int((tomorrow - now).total_seconds()))


_PRICE_CACHE: Dict[str, Any] = {"mtime": -1.0, "prices": {}}


def _prices_cached() -> Dict[str, Dict[str, float]]:
    """按 mtime 缓存价格表：check() 每请求都要算钱，不能每次都读盘。"""
    path = _price_path()
    try:
        mtime = os.stat(path).st_mtime_ns
    except OSError:
        mtime = None
    if (path, mtime) != (_PRICE_CACHE.get("path"), _PRICE_CACHE["mtime"]):
        _PRICE_CACHE.update(path=path, mtime=mtime, prices=load_prices())
    return _PRICE_CACHE["prices"]


class Usage:
    def __init__(
        self, data_dir: Optional[str] = None, *, budget_file: Path | None = None
    ) -> None:
        self.dir = data_dir or DEFAULT_DIR
        self.mode = (os.getenv("LIMIT_MODE") or "warn").strip().lower()
        self.rpm = _int_env("RPM_LIMIT", 30)
        self.daily_req = _int_env("DAILY_REQ_LIMIT", 500)
        self.daily_tokens = _int_env("DAILY_TOKEN_LIMIT", 10_000_000)
        # 主口径：只算「未命中缓存」的输入 token（命中部分官方打一折）
        self.daily_uncached = _int_env("DAILY_UNCACHED_LIMIT", 5_000_000)
        # 真正的硬约束：当日估算花费（美元）。0 = 关闭。
        # 比 token 数量更合理 —— 同样 45M token，deepseek 约 $6，4-argon 要 $180。
        self.daily_cost = _float_env("DAILY_COST_LIMIT", 25.0)
        # 兜底：总量超过限额这么多倍时，即使当前会话也强制拦（0 = 关闭）
        self.hard_mult = _float_env("LIMIT_HARD_MULTIPLIER", 3.0)
        self.keep_days = _int_env("USAGE_KEEP_DAYS", 14)
        self.admissions = SessionAdmissions(_int_env("SESSION_MAX_ADMISSIONS", 1024))
        self.window: deque = deque()
        self._lock = threading.RLock()
        self._loaded_day = ""
        self._last_cleanup = 0.0
        self._last_alive = 0.0
        self.budget_file = budget_file
        if budget_file is not None:
            try:
                settings = BudgetSettings.model_validate_json(
                    budget_file.read_text(encoding="utf-8")
                )
            except FileNotFoundError:
                pass
            else:
                self._apply_budget(settings)
        self._reset()

    def _apply_budget(self, settings: BudgetSettings) -> None:
        for name, value in settings.model_dump().items():
            setattr(self, name, value)

    def budget_settings(self) -> dict:
        with self._lock:
            return {name: getattr(self, name) for name in BudgetSettings.model_fields}

    def save_budget(self, settings: BudgetSettings) -> None:
        if self.budget_file is None:
            raise OSError("Budget settings file is not configured")
        with self._lock:
            write_json_atomic(self.budget_file, settings.model_dump())
            self._apply_budget(settings)

    def save_model_price(self, settings: ModelPriceSettings) -> None:
        with self._lock:
            path = Path(_price_path())
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                raw = {}
            if not isinstance(raw, dict):
                raise ValueError("Invalid price file")
            if settings.currency not in _fx_rates(raw):
                raise ValueError("Unknown currency")
            entry = raw.get(settings.model)
            entry = dict(entry) if isinstance(entry, dict) else {}
            entry.update(
                {
                    "in": settings.input,
                    "out": settings.output,
                    "currency": settings.currency,
                }
            )
            if settings.cached_input is None:
                entry.pop("cached_in", None)
            else:
                entry["cached_in"] = settings.cached_input
            raw[settings.model] = entry

            self._ensure_day()
            write_json_atomic(path, raw)
            _PRICE_CACHE["mtime"] = None
            prices, discount = _prices_cached(), cache_discount()
            self.cost, _ = estimate_cost(self._model_tokens, prices, discount)

    # ---------------------------------------------------------------- 内部
    def _reset(self) -> None:
        self.requests = 0
        self.fail = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.tokens_cached = 0
        self.cost = 0.0
        self.by_model: Counter = Counter()
        self._model_tokens: dict[str, Counter] = {}
        self.admissions.clear()

    def _path(self, day: Optional[str] = None) -> str:
        return os.path.join(self.dir, "%s.jsonl" % (day or _today()))

    def _ensure_day(self) -> None:
        day = _today()
        if day == self._loaded_day:
            return
        self._reset()
        self._loaded_day = day
        path = self._path(day)
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        self._apply(json.loads(line))
            except Exception as exc:  # 账本坏了不能影响服务
                log.warning("读取当日用量失败: %s", exc)

    def _alive_path(self, day: Optional[str] = None) -> str:
        return os.path.join(self.dir, "%s.alive" % (day or _today()))

    def touch_alive(self, force: bool = False) -> None:
        """写当日心跳文件：用于区分「代理没运行」和「运行了但 0 调用」。

        节流到每分钟一次，避免 /healthz 被打爆时频繁落盘。
        """
        now = time.time()
        if not force and now - self._last_alive < 60:
            return
        self._last_alive = now
        try:
            os.makedirs(self.dir, exist_ok=True)
            with open(self._alive_path(), "w", encoding="utf-8") as f:
                f.write(str(int(now)))
        except Exception as exc:  # 心跳失败不能影响服务
            log.warning("写心跳失败: %s", exc)

    def _apply(self, rec: Dict[str, Any]) -> set[str]:
        groups = billed_tokens(rec)
        cost, missing = estimate_cost(groups, _prices_cached(), cache_discount())
        self.requests += 1
        if not rec.get("ok", True):
            self.fail += 1
        tin, tout, cached = (int(rec.get(key) or 0) for key in ("in", "out", "cache"))
        self.tokens_in += tin
        self.tokens_out += tout
        self.tokens_cached += cached
        model = str(rec.get("model") or "?")
        self.by_model[model] += 1
        for billed_model, tokens in groups.items():
            counts = self._model_tokens.setdefault(billed_model, Counter())
            counts["in"] += max(0, tokens["in"])
            counts["out"] += tokens["out"]
            counts["cached"] += max(0, min(tokens["in"], tokens["cached"]))
        self.cost += cost
        return missing

    def _cleanup(self) -> None:
        now = time.time()
        if now - self._last_cleanup < 3600:
            return
        self._last_cleanup = now
        cutoff = date.today() - timedelta(days=max(1, self.keep_days))
        try:
            for name in os.listdir(self.dir):
                if not name.endswith(".jsonl"):
                    continue
                try:
                    d = date.fromisoformat(name[:10])
                except ValueError:
                    continue
                if d < cutoff:
                    os.remove(os.path.join(self.dir, name))
        except OSError:
            pass

    # ---------------------------------------------------------------- 对外
    def record(
        self,
        model: str,
        in_tokens: int = 0,
        out_tokens: int = 0,
        ms: int = 0,
        ok: bool = True,
        tools: int = 0,
        provider: str = "gemini",
        error: str = "",
        thoughts: int = 0,
        cached: int = 0,
        observation: Optional[Dict[str, Any]] = None,
    ) -> None:
        rec = {
            "ts": datetime.now().strftime("%H:%M:%S"),
            "model": model,
            "provider": provider,
            "in": int(in_tokens or 0),
            "out": int(out_tokens or 0),
            "th": int(thoughts or 0),
            "cache": int(cached or 0),
            "ms": int(ms or 0),
            "ok": bool(ok),
            "tools": int(tools or 0),
        }
        if error:
            rec["err"] = error[:160]
        if observation is not None:
            rec["observation"] = observation
        with self._lock:
            self._ensure_day()
            missing = self._apply(rec)
            if (
                missing
                and observation
                and observation.get("usage_scope") == "bridge_aggregate"
            ):
                rec["observation"] = {**observation, "missing_prices": sorted(missing)}
            try:
                os.makedirs(self.dir, exist_ok=True)
                with open(self._path(), "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError as exc:
                log.warning("写入用量失败: %s", exc)
        self._cleanup()

    def admit(self, identity: SessionIdentity) -> List[str]:
        """Atomically check all limits before recording session admission."""
        with self._lock:
            self._ensure_day()
            problems = self._check_locked(
                new_session=not self.admissions.contains(identity)
            )
            self.admissions.accept(identity)
            return problems

    def check(self, new_session: bool = False) -> List[str]:
        """Low-level limit check; routes use admit() to establish membership.

        This compatibility API does not create or remember a session.

        口径：主看「未命中缓存」的输入 token（命中部分官方打一折），
        另有一条总 token 兜底。

        软着陆：额度用完后**不打断当前会话**，只记预警；
        等到下一段会话开始（new_session=True）才真正返回 429。
        例外：总量超过 LIMIT_HARD_MULTIPLIER 倍时强制拦截（防死循环），
        该倍率设为 0 可完全关闭。
        """
        with self._lock:
            self._ensure_day()
            return self._check_locked(new_session)

    def check_fallback(self) -> None:
        """Recheck limits before another upstream attempt in an admitted request."""
        with self._lock:
            self._ensure_day()
            self._check_locked(new_session=False, fallback=True)

    def _check_locked(self, new_session: bool, *, fallback: bool = False) -> List[str]:
        """Caller holds the same lock used by record() and admission membership."""
        now = time.time()
        while self.window and now - self.window[0] > 60:
            self.window.popleft()
        if not fallback:
            self.window.append(now)

        problems: List[str] = []
        retry = 0
        rpm_hit = bool(self.rpm and len(self.window) > self.rpm)
        if rpm_hit:
            problems.append(
                "近 60 秒请求数 %d，超过上限 %d" % (len(self.window), self.rpm)
            )
        if self.daily_req and self.requests >= self.daily_req:
            problems.append(
                "今日请求 %d 次，超过上限 %d" % (self.requests, self.daily_req)
            )
            retry = max(retry, _seconds_to_midnight())

        total = self.tokens_in + self.tokens_out
        uncached = max(0, self.tokens_in - self.tokens_cached)
        if self.daily_uncached and uncached >= self.daily_uncached:
            problems.append(
                "今日未命中缓存的输入 %d tokens，超过上限 %d"
                % (uncached, self.daily_uncached)
            )
            retry = max(retry, _seconds_to_midnight())
        if self.daily_tokens and total >= self.daily_tokens:
            problems.append(
                "今日总用量 %d tokens，超过上限 %d" % (total, self.daily_tokens)
            )
            retry = max(retry, _seconds_to_midnight())
        if self.daily_cost and self.cost >= self.daily_cost:
            problems.append(
                "今日估算花费 $%.2f，超过上限 $%.2f" % (self.cost, self.daily_cost)
            )
            retry = max(retry, _seconds_to_midnight())

        # 硬熔断：token 或花费任一超到 N 倍，都强制拦（防 Agent 死循环烧穿）
        hard = bool(
            self.hard_mult
            and (
                (self.daily_tokens and total >= self.daily_tokens * self.hard_mult)
                or (self.daily_cost and self.cost >= self.daily_cost * self.hard_mult)
            )
        )

        if not problems:
            return []

        text = "；".join(problems)
        if self.mode != "block":
            log.warning("[额度预警] %s（LIMIT_MODE=warn，未拦截）", text)
            return problems

        # 频率超限属于即时保护，直接拦（60 秒后可重试），不参与软着陆
        if rpm_hit:
            raise BudgetExceeded(text, 60)

        if hard:
            log.warning(
                "[额度熔断] %s（已超 %.0f 倍上限，强制拦截）", text, self.hard_mult
            )
            raise BudgetExceeded(text + "；已超硬阈值，强制拦截", retry or 60)

        if fallback:
            raise BudgetExceeded(text + "；已停止自动切换", retry or 60)

        if new_session:
            log.warning("[额度拦截] %s（新会话开始，拦截）", text)
            raise BudgetExceeded(
                text + "；本会话尚未获准，请明天再试或调高限额", retry or 60
            )

        # 当前会话中途：放过，只在日志里预警，等下一段会话再拦
        log.warning("[额度预警] %s（当前会话继续放行，将在下一会话拦截）", text)
        return problems

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._ensure_day()
            return {
                "date": self._loaded_day,
                "mode": self.mode,
                "requests": self.requests,
                "fail": self.fail,
                "tokens_in": self.tokens_in,
                "tokens_out": self.tokens_out,
                "tokens_cached": self.tokens_cached,
                "tokens_uncached": max(0, self.tokens_in - self.tokens_cached),
                "tokens_total": self.tokens_in + self.tokens_out,
                "session_admission": {
                    "tracked": len(self.admissions),
                    "capacity": self.admissions.capacity,
                    "lifetime": "process_budget_day",
                },
                "cost": round(self.cost, 4),
                "by_model": dict(self.by_model),
                "limits": {
                    "rpm": self.rpm,
                    "daily_requests": self.daily_req,
                    "daily_tokens": self.daily_tokens,
                    "daily_uncached": self.daily_uncached,
                    "daily_cost": self.daily_cost,
                    "hard_multiplier": self.hard_mult,
                },
            }

    def stats(self, days: int = 7, session: str = "") -> Dict[str, Any]:
        if (
            session
            and session != "unattributed"
            and (not isinstance(session, str) or not SESSION_REF_RE.fullmatch(session))
        ):
            raise ValueError("无效的会话统计引用")
        read_errors: list[str] = []

        def read_day(day: str) -> str:
            try:
                with open(self._path(day), encoding="utf-8") as f:
                    return f.read()
            except FileNotFoundError:
                return ""
            except (OSError, UnicodeError):
                read_errors.append(day)
                return ""

        # Capture today's bytes and global budget under the writer's lock.
        # Parsing and historical reads happen outside it, without blocking I/O
        # to the model or holding a lock for the whole query window.
        with self._lock:
            prices, discount, note = load_prices(), cache_discount(), prices_note()
            global_today = self.snapshot()
            today = date.fromisoformat(global_today["date"])
            today_text = read_day(today.isoformat())
        kind = (
            "all"
            if not session
            else "unattributed" if session == "unattributed" else "session"
        )
        out: Dict[str, Any] = {
            "daily": [],
            "errors": [],
            "prices_note": note,
            "scope": {"kind": kind, "session": session if kind == "session" else None},
            "unattributed_requests": 0,
            "skipped_records": 0,
            "read_errors": read_errors,
        }
        total, global_total = StatsBucket(), StatsBucket()
        sessions: dict[str, dict] = {}
        for i in range(max(1, min(days, 90))):
            day = (today - timedelta(days=i)).isoformat()
            text = today_text if i == 0 else read_day(day)
            selected, all_records = StatsBucket(), StatsBucket()
            for line in text.splitlines():
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict):
                        raise ValueError("invalid ledger record")
                    counts = [
                        int(record.get(k) or 0) for k in ("in", "out", "cache", "tools")
                    ]
                    if min(counts) < 0:
                        raise ValueError("invalid ledger count")
                    model = str(record.get("model") or "?")
                    observation = record.get("observation")
                    cost, missing = estimate_cost(
                        billed_tokens(record), prices, discount
                    )
                except (ValueError, TypeError, OverflowError, KeyError):
                    out["skipped_records"] += 1
                    continue
                all_records.add(record, cost, missing)
                ref = session_reference(record)
                if ref is None:
                    out["unattributed_requests"] += 1
                else:
                    when = record_time(record, day)
                    group = sessions.setdefault(
                        ref[0],
                        {
                            "ref": ref[0],
                            "source": ref[1],
                            "first_seen": when,
                            "last_seen": when,
                            "requests": 0,
                            "models": set(),
                        },
                    )
                    group["requests"] += 1
                    group["models"].add(model)
                    group["first_seen"] = min(group["first_seen"], when)
                    group["last_seen"] = max(group["last_seen"], when)
                matches = (
                    not session
                    or (session == "unattributed" and ref is None)
                    or (ref is not None and session == ref[0])
                )
                if not matches:
                    continue
                selected.add(record, cost, missing)
                if not record.get("ok", True) and len(out["errors"]) < 10:
                    when = record_time(record, day)
                    status_code = (
                        observation.get("status_code")
                        if isinstance(observation, dict)
                        else None
                    )
                    out["errors"].append(
                        {
                            "date": day,
                            "ts": when[11:],
                            "model": model,
                            "err": str(record.get("err") or ""),
                            **(
                                {"status_code": status_code}
                                if type(status_code) is int
                                else {}
                            ),
                        }
                    )
            alive = os.path.exists(self._alive_path(day))
            row = {"date": day, "alive": alive, **selected.as_dict()}
            if i == 0:
                global_today["alive"] = alive
                global_today["fallback"] = all_records.fallback_summary()
                out["today"] = {
                    **row,
                    "mode": global_today["mode"],
                    "limits": global_today["limits"],
                    "session_admission": global_today["session_admission"],
                }
            total.merge(selected)
            global_total.merge(all_records)
            out["daily"].append(row)
        out["total"] = total.as_dict()
        out["global_today"] = global_today
        out["missing_prices"] = sorted(total.missing_prices)
        out["global_missing_prices"] = sorted(global_total.missing_prices)
        out["sessions"] = [
            {**group, "models": sorted(group["models"])}
            for group in sorted(
                sessions.values(),
                key=lambda g: (g["last_seen"], g["ref"]),
                reverse=True,
            )
        ]
        return out
