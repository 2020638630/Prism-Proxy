"""Usage dashboard and local console entry pages."""

from html import escape as html_escape
from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, FileResponse
from gateway_http import can_manage_providers, error_response, services

stats_router = APIRouter()
pages_router = APIRouter()


def _stats_html(data: Dict[str, Any]) -> str:
    today = data.get("today") or {}
    limits = today.get("limits") or {}
    scope = data.get("scope") or {}
    scope_detail = {
        "all": "全部会话",
        "unattributed": "历史／无法归属",
        "session": "会话引用尾号 " + str(scope.get("session") or "")[-8:],
    }.get(scope.get("kind"), "全部会话")
    cache = today.get("cache_observation") or {}
    ratio = cache.get("token_hit_ratio")
    hit_label = "—" if ratio is None else "{:.1%}".format(ratio)
    cache_detail = (
        (
            "完整样本 {sampled_requests}；全部记录：命中 {hit}；明确零值 {zero}；"
            "未报告 {unreported}；未知 {unknown}；无效 {invalid}。"
            "仅完整的成功单次上游样本参与 token 命中率计算；零值不作原因归属。"
        ).format(**cache)
        if cache
        else "缓存报告完整性未知"
    )
    rows = "".join(
        "<tr><td>{d}</td><td>{r}</td><td>{t:,}</td><td>{f}</td><td>${c:.4f}</td></tr>".format(
            d=x.get("date", ""),
            r=x.get("requests", 0),
            t=int(x.get("tokens", 0)),
            f=x.get("fail", 0),
            c=float(x.get("cost") or 0),
        )
        for x in data.get("daily", [])
    )
    missing = data.get("missing_prices") or []
    note = "；".join(
        x
        for x in [
            data.get("prices_note") or "",
            ("未配置价格: " + ", ".join(missing)) if missing else "",
        ]
        if x
    )
    by_model = "".join(
        "<li>{} <b>{}</b></li>".format(html_escape(str(k)), v)
        for k, v in (today.get("by_model") or {}).items()
    )
    return (
        """<!doctype html><meta charset="utf-8"><title>Prism 用量统计</title>
<style>
 body{font-family:system-ui,"Segoe UI","Microsoft YaHei";background:#0f1115;color:#e6e8ee;margin:32px}
 h2{font-weight:600;margin:0 0 4px} .sub{color:#8b93a7;font-size:13px;margin-bottom:18px}
 table{border-collapse:collapse;font-size:14px} td,th{padding:6px 14px;border-bottom:1px solid #232838;text-align:left}
 .card{background:#161a23;border:1px solid #232838;border-radius:10px;padding:14px 18px;margin-bottom:16px}
 .k{color:#8b93a7;font-size:12px} .v{font-size:20px;font-weight:600}
 ul{margin:6px 0 0;padding-left:18px} li{margin:2px 0}
</style>
<h2>Prism</h2>
<div class="sub">统计范围：SCOPEDETAIL</div>
<div class="sub">DATE · 模式 MODE · 全局上限 RPMV 次/分 · 日请求 DREQ · 日 token DTOK · 日花费上限 $DLIM</div>
<div class="card">
  <span class="k">今日请求</span> <span class="v">REQ</span> &nbsp;&nbsp;
  <span class="k">今日 tokens</span> <span class="v">TOK</span> &nbsp;&nbsp;
  <span class="k">失败</span> <span class="v">FAIL</span> &nbsp;&nbsp;
  <span class="k">缓存命中</span> <span class="v">HIT</span> &nbsp;&nbsp;
  <span class="k">今日估算</span> <span class="v">$COST</span>
  <ul>MODELS</ul>
  <div class="k">CACHEDETAIL</div>
</div>
<table><tr><th>日期</th><th>请求</th><th>tokens</th><th>失败</th><th>估算 $</th></tr>ROWS</table>
<div class="sub" style="margin-top:14px">NOTE</div>
""".replace("HIT", hit_label)
        .replace("CACHEDETAIL", cache_detail)
        .replace("SCOPEDETAIL", html_escape(scope_detail))
        .replace("COST", "{:.4f}".format(float(today.get("cost") or 0)))
        .replace("NOTE", html_escape(note))
        .replace("MODELS", by_model or "<li style='color:#8b93a7'>暂无</li>")
        .replace("DTOK", "{:,}".format(int(limits.get("daily_tokens", 0) or 0)))
        # 注意：占位符不能含 COST —— 上面的 .replace("COST", ...) 会先把它吃掉
        .replace("DLIM", "{:g}".format(float(limits.get("daily_cost", 0) or 0)))
        .replace("DREQ", str(limits.get("daily_requests", "-")))
        .replace("DATE", str(today.get("date", "")))
        .replace("MODE", str(today.get("mode", "")))
        .replace("RPMV", str(limits.get("rpm", "-")))
        .replace("TOK", "{:,}".format(int(today.get("tokens_total", 0))))
        .replace("REQ", str(today.get("requests", 0)))
        .replace("FAIL", str(today.get("fail", 0)))
        .replace("ROWS", rows)
    )


@stats_router.get("/stats")
def stats(request: Request, days: int = 7, format: str = "json", session: str = ""):
    if not can_manage_providers(request):
        return error_response("用量统计仅限本机访问", 403)
    try:
        data = services(request).usage.stats(
            days=max(1, min(days, 90)), session=session
        )
    except ValueError as exc:
        return error_response(str(exc), 400, "invalid_request_error")
    if (format or "").lower() == "html":
        return HTMLResponse(_stats_html(data))
    return data


@pages_router.get("/chat", response_class=HTMLResponse)
@pages_router.get("/dashboard", response_class=HTMLResponse)
@pages_router.get("/model-settings", response_class=HTMLResponse)
@pages_router.get("/settings", response_class=HTMLResponse)
def console_page(request: Request):
    if not can_manage_providers(request):
        return error_response("控制台仅限本机访问", 403)
    headers = {
        "Cache-Control": "no-store",
        "Content-Security-Policy": "frame-ancestors 'none'",
    }
    index = services(request).web_root / "dist" / "index.html"
    if index.is_file():
        return FileResponse(index, media_type="text/html", headers=headers)
    if request.url.path == "/chat":
        title = "AI 对话"
        return HTMLResponse(
            f"<!doctype html><meta charset=utf-8><title>{title}</title>"
            "<p>请先在项目目录执行 npm --prefix frontend ci 和 npm run build，"
            "然后重启代理。</p>",
            status_code=503,
            headers=headers,
        )
    fallback = (
        "dashboard.html" if request.url.path == "/dashboard" else "model-settings.html"
    )
    try:
        return HTMLResponse(
            (services(request).web_root / fallback).read_text(encoding="utf-8"),
            headers=headers,
        )
    except OSError:
        return error_response("无法读取控制台页面，请先构建前端", 503)
