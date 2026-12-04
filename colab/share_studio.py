# -*- coding: utf-8 -*-
"""
临时安全分享中转服务 (share_studio.py)
架构：异步任务提交 + 本机排队生图暂存 + 短轮询取图 + 独立极简暗色生图页

核心优势：
1. 彻底规避 Cloudflare 125s 读超时与网络闪断：所有外网请求均为 <1s 短请求，
   本机后台线程调用 127.0.0.1:4000 生图并暂存 PNG，朋友前端每 3 秒短轮询状态，完成后直接从本机取图。
2. 彻底物理隔离 4000 网关：不透传任何 4000 管理/聊天路由，仅内置极简中文生图专属页与 /api/jobs 接口。
3. 安全防护：强制 HTTP Basic Auth（随机强密码）、恒定时间比对、IP 失败锁定、
   独立分享总配额 + 排队上限、拒绝异常定界头、服务端注入上游 Bearer（不暴露给外网）。
4. 隧道稳定性：cloudflared 强制使用 --protocol http2（TCP），避免 QUIC/UDP 丢包断联；日志落盘 share_studio.log。
"""

from __future__ import annotations

import argparse
import base64
import hmac
import http.client
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit
from urllib.request import getproxies

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

MODEL_NAME = "qwen-image-2.1"
MAX_POST_BYTES = 16 * 1024
MAX_STEPS = 50
MAX_QUEUE_PENDING = 5
MAX_CACHED_IMAGES = 30
UPSTREAM_TIMEOUT_IMAGE = 300
UPSTREAM_TIMEOUT_HEALTH = 4

AUTH_FAIL_LIMIT = 10
AUTH_LOCK_SECONDS = 300

LOG_FILE = Path(__file__).resolve().parents[1] / "logs" / "share_studio.log"
_LOG_LOCK = threading.Lock()


def write_log(line: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    msg = f"[{ts}] {line}"
    with _LOG_LOCK:
        print(msg, flush=True)
        try:
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(msg + "\n")
        except OSError:
            pass


class RateLimiter:
    def __init__(
        self, max_fails: int = AUTH_FAIL_LIMIT, lock_seconds: int = AUTH_LOCK_SECONDS
    ):
        self._lock = threading.Lock()
        self._fails: Dict[str, List[float]] = {}
        self._locked_until: Dict[str, float] = {}
        self.max_fails = max_fails
        self.lock_seconds = lock_seconds

    def is_locked(self, client_ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            until = self._locked_until.get(client_ip, 0.0)
            if until > now:
                return True
            if until:
                self._locked_until.pop(client_ip, None)
            return False

    def record_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            recent = [
                t for t in self._fails.get(client_ip, []) if now - t < self.lock_seconds
            ]
            recent.append(now)
            self._fails[client_ip] = recent
            if len(recent) >= self.max_fails:
                self._locked_until[client_ip] = now + self.lock_seconds
                self._fails.pop(client_ip, None)

    def record_success(self, client_ip: str) -> None:
        with self._lock:
            self._fails.pop(client_ip, None)
            self._locked_until.pop(client_ip, None)


class JobManager:
    """本机异步生图队列与 PNG 暂存管理器"""

    def __init__(
        self,
        upstream_host: str,
        upstream_port: int,
        max_images: int = 20,
        upstream_api_key: str = "",
    ):
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.max_images = max_images
        self.bearer_key = upstream_api_key.strip()

        self._lock = threading.Lock()
        self._jobs: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._images: "OrderedDict[str, bytes]" = OrderedDict()
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._used_count = 0
        self._stopped = False

        self._worker = threading.Thread(target=self._run_worker, daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._stopped = True
        try:
            self._queue.put_nowait("")
        except Exception:
            pass

    def probe_upstream_ready(self) -> Dict[str, Any]:
        conn = http.client.HTTPConnection(
            self.upstream_host, self.upstream_port, timeout=UPSTREAM_TIMEOUT_HEALTH
        )
        try:
            conn.request(
                "GET",
                "/local/colab-health",
                headers={
                    "Host": f"{self.upstream_host}:{self.upstream_port}",
                    "Origin": f"http://{self.upstream_host}:{self.upstream_port}",
                },
            )
            resp = conn.getresponse()
            raw = resp.read()
            if 200 <= resp.status < 300:
                data = json.loads(raw.decode("utf-8"))
                ready = data.get("phase") == "ready" and data.get("status") == "ok"
                return {"ready": ready, "gpu": data.get("gpu") or "NVIDIA L4"}
        except Exception:
            pass
        finally:
            conn.close()
        return {"ready": False, "gpu": None}

    def summary(self) -> Dict[str, Any]:
        up = self.probe_upstream_ready()
        with self._lock:
            pending = sum(
                1 for j in self._jobs.values() if j["status"] in ("queued", "running")
            )
            return {
                "ready": up["ready"],
                "gpu": up["gpu"],
                "used": self._used_count,
                "max_images": self.max_images,
                "pending": pending,
            }

    def submit(
        self, prompt: str, width: int, height: int, steps: int, seed: int
    ) -> Tuple[int, Dict[str, Any]]:
        with self._lock:
            active_jobs = [
                j for j in self._jobs.values() if j["status"] in ("queued", "running")
            ]
            if (
                self.max_images > 0
                and (self._used_count + len(active_jobs)) >= self.max_images
            ):
                return 429, {
                    "error": {
                        "message": f"本次分享已达到生图上限（{self.max_images} 张）。"
                    }
                }
            if len(active_jobs) >= MAX_QUEUE_PENDING:
                return 429, {
                    "error": {
                        "message": f"当前排队任务过多（上限 {MAX_QUEUE_PENDING} 个），请稍后再提交。"
                    }
                }

            job_id = secrets.token_hex(6)
            actual_seed = seed if seed >= 0 else secrets.randbelow(2**31 - 1)
            job = {
                "id": job_id,
                "prompt": prompt,
                "width": width,
                "height": height,
                "steps": steps,
                "seed": actual_seed,
                "status": "queued",
                "created_at": time.time(),
                "started_at": None,
                "finished_at": None,
                "elapsed": 0.0,
                "error": None,
            }
            self._jobs[job_id] = job
            while len(self._jobs) > MAX_CACHED_IMAGES * 2:
                old_id, _ = self._jobs.popitem(last=False)
                self._images.pop(old_id, None)
            self._queue.put(job_id)
            snap = self._format_job_locked(job_id)

        write_log(
            f"JOB_SUBMIT id={job_id} size={width}x{height} steps={steps} seed={actual_seed}"
        )
        return 202, snap

    def _format_job_locked(self, job_id: str) -> Dict[str, Any]:
        j = self._jobs[job_id]
        queued_ahead = 0
        if j["status"] == "queued":
            for other_id, other in self._jobs.items():
                if other_id == job_id:
                    break
                if other["status"] in ("queued", "running"):
                    queued_ahead += 1
        elapsed = j["elapsed"]
        if j["status"] == "running" and j["started_at"]:
            elapsed = round(max(0.0, time.time() - j["started_at"]), 1)
        return {
            "id": j["id"],
            "prompt": j["prompt"],
            "width": j["width"],
            "height": j["height"],
            "steps": j["steps"],
            "seed": j["seed"],
            "status": j["status"],
            "queued_ahead": queued_ahead,
            "elapsed": elapsed,
            "error": j["error"],
            "image_url": (
                f"/api/jobs/{j['id']}/image"
                if j["status"] == "done" and j["id"] in self._images
                else None
            ),
        }

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if job_id not in self._jobs:
                return None
            return self._format_job_locked(job_id)

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            ids = list(self._jobs.keys())[-MAX_CACHED_IMAGES:]
            return [self._format_job_locked(jid) for jid in reversed(ids)]

    def get_image(self, job_id: str) -> Optional[bytes]:
        with self._lock:
            return self._images.get(job_id)

    def _run_worker(self) -> None:
        while not self._stopped:
            try:
                job_id = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if not job_id or self._stopped:
                continue
            self._execute_job(job_id)

    def _execute_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job["status"] = "running"
            job["started_at"] = time.time()
            payload = {
                "model": MODEL_NAME,
                "prompt": job["prompt"],
                "size": f"{job['width']}x{job['height']}",
                "n": 1,
                "steps": job["steps"],
                "seed": job["seed"],
                "response_format": "b64_json",
            }

        write_log(f"JOB_START id={job_id}")
        raw_req = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Host": f"{self.upstream_host}:{self.upstream_port}",
            "Origin": f"http://{self.upstream_host}:{self.upstream_port}",
            "Content-Type": "application/json",
            "Content-Length": str(len(raw_req)),
        }
        if self.bearer_key:
            headers["Authorization"] = f"Bearer {self.bearer_key}"

        img_bytes: Optional[bytes] = None
        err_msg: Optional[str] = None
        conn = http.client.HTTPConnection(
            self.upstream_host, self.upstream_port, timeout=UPSTREAM_TIMEOUT_IMAGE
        )
        try:
            conn.request(
                "POST", "/v1/images/generations", body=raw_req, headers=headers
            )
            resp = conn.getresponse()
            resp_raw = resp.read()
            if 200 <= resp.status < 300:
                body = json.loads(resp_raw.decode("utf-8"))
                b64_str = (body.get("data") or [{}])[0].get("b64_json")
                if not b64_str:
                    err_msg = "上游未返回图片数据。"
                else:
                    img_bytes = base64.b64decode(b64_str)
            else:
                try:
                    err_body = json.loads(resp_raw.decode("utf-8"))
                    err_msg = (
                        err_body.get("error", {}).get("message")
                        or f"上游返回 HTTP {resp.status}"
                    )
                except Exception:
                    err_msg = f"上游返回 HTTP {resp.status}"
        except Exception as exc:
            err_msg = f"本机调用生图服务失败：{exc}"
        finally:
            conn.close()

        finished = time.time()
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job["finished_at"] = finished
            job["elapsed"] = round(
                max(0.0, finished - (job["started_at"] or finished)), 1
            )
            if img_bytes is not None:
                job["status"] = "done"
                self._used_count += 1
                self._images[job_id] = img_bytes
                while len(self._images) > MAX_CACHED_IMAGES:
                    self._images.popitem(last=False)
                write_log(
                    f"JOB_DONE id={job_id} elapsed={job['elapsed']}s bytes={len(img_bytes)}"
                )
            else:
                job["status"] = "error"
                job["error"] = err_msg or "生成失败"
                write_log(
                    f"JOB_ERROR id={job_id} elapsed={job['elapsed']}s err={job['error']}"
                )


SHARE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Qwen-Image 中文生图 · 临时分享</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #09090b;
    --card: #111113;
    --card-2: #18181b;
    --border: rgba(255,255,255,0.09);
    --text: #fafafa;
    --muted: #a1a1aa;
    --good: #10b981;
    --warn: #f59e0b;
    --bad: #ef4444;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg); color: var(--text);
    font: 14px/1.55 system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    min-height: 100vh; padding: 20px 16px 40px;
  }
  .wrap { max-width: 1120px; margin: 0 auto; display: grid; gap: 16px; }
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px;
    padding: 14px 18px; background: var(--card); border: 1px solid var(--border); border-radius: 12px;
  }
  .title h1 { font-size: 18px; font-weight: 600; }
  .title p { font-size: 12px; color: var(--muted); }
  .pills { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; font-variant-numeric: tabular-nums; }
  .pill {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px;
    border-radius: 999px; background: var(--card-2); border: 1px solid var(--border); font-size: 12px; color: var(--muted);
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--muted); }
  .dot.good { background: var(--good); }
  .dot.warn { background: var(--warn); }
  .dot.bad { background: var(--bad); }
  .grid { display: grid; grid-template-columns: 350px minmax(0, 1fr); gap: 16px; align-items: start; }
  @media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }
  .panel { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; display: grid; gap: 12px; }
  label { display: grid; gap: 6px; font-size: 12px; color: var(--muted); }
  textarea, input[type=number] {
    width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px; font: inherit; resize: vertical;
  }
  textarea:focus, input:focus { outline: none; border-color: rgba(255,255,255,0.3); }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip {
    background: var(--card-2); color: var(--muted); border: 1px solid var(--border);
    border-radius: 999px; padding: 4px 10px; font-size: 12px; cursor: pointer;
  }
  .chip:hover { color: var(--text); border-color: rgba(255,255,255,0.25); }
  .presets { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
  .preset {
    background: var(--bg); color: var(--muted); border: 1px solid var(--border); border-radius: 8px;
    padding: 8px 6px; cursor: pointer; text-align: center; font-size: 12px;
  }
  .preset.active { color: var(--text); border-color: #fafafa; background: var(--card-2); }
  .preset small { display: block; font-size: 11px; opacity: .75; }
  .adv { border-top: 1px solid var(--border); padding-top: 10px; display: grid; gap: 10px; }
  .row2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .btn {
    border: 1px solid var(--border); border-radius: 8px; padding: 10px 14px; font: inherit;
    font-weight: 500; cursor: pointer; background: var(--card-2); color: var(--text);
  }
  .btn.primary { background: #fafafa; color: #09090b; border-color: #fafafa; }
  .btn:disabled { opacity: .45; cursor: not-allowed; }
  .notice { padding: 10px 12px; border-radius: 8px; font-size: 12px; background: rgba(239,68,68,.12); border: 1px solid rgba(239,68,68,.35); color: #fca5a5; }
  .canvas {
    min-height: 420px; background: var(--bg); border: 1px dashed var(--border); border-radius: 10px;
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 12px; padding: 16px; text-align: center;
  }
  .canvas img { max-width: 100%; max-height: 620px; border-radius: 8px; display: block; }
  .spinner {
    width: 32px; height: 32px; border: 2px solid var(--border); border-top-color: #fafafa;
    border-radius: 50%; animation: spin 0.9s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .meta-bar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; font-size: 12px; color: var(--muted); }
  .gallery { display: grid; grid-template-columns: repeat(auto-fill, minmax(110px, 1fr)); gap: 8px; }
  .thumb {
    position: relative; border: 1px solid var(--border); border-radius: 8px; overflow: hidden;
    background: var(--bg); aspect-ratio: 1; cursor: pointer; padding: 0;
  }
  .thumb.active { border-color: #fafafa; }
  .thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .thumb span {
    position: absolute; inset: auto 0 0 0; padding: 3px 5px; font-size: 10px;
    background: rgba(0,0,0,.68); color: #fff; text-align: left; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="title">
      <h1>Qwen-Image-2.1 中文生图</h1>
      <p>本机异步中转模式 · 断网刷新不丢图</p>
    </div>
    <div class="pills">
      <span class="pill"><span id="dot" class="dot"></span><span id="status-txt">检查中…</span></span>
      <span class="pill" id="quota-txt">配额：—</span>
    </div>
  </header>

  <div class="grid">
    <form class="panel" id="form">
      <label>中文提示词
        <textarea id="prompt" rows="5" placeholder="例如：电影级光影，中式云海仙境，远山古亭，细腻写实"></textarea>
      </label>
      <div class="chips" id="chips">
        <button type="button" class="chip">电影级光影</button>
        <button type="button" class="chip">中式仙境</button>
        <button type="button" class="chip">赛博朋克</button>
        <button type="button" class="chip">二次元立绘</button>
      </div>
      <div class="presets" id="presets">
        <button type="button" class="preset active" data-w="1024" data-h="1024">1:1<small>1024×1024</small></button>
        <button type="button" class="preset" data-w="1280" data-h="768">16:9<small>1280×768</small></button>
        <button type="button" class="preset" data-w="896" data-h="1152">3:4 立绘<small>896×1152</small></button>
      </div>
      <div class="adv row2">
        <label>步数 (1-50)<input type="number" id="steps" min="1" max="50" value="30"></label>
        <label>Seed (-1 随机)<input type="number" id="seed" min="-1" value="-1"></label>
      </div>
      <button type="submit" class="btn primary" id="submit-btn">提交生图任务</button>
      <div class="notice" id="err" style="display:none"></div>
    </form>

    <div style="display:grid; gap:16px;">
      <section class="panel">
        <div class="canvas" id="canvas">
          <p style="color:var(--muted)">在左侧输入中文提示词并点击提交，结果将由主机生成并中转回传。</p>
        </div>
        <div class="meta-bar" id="meta-bar" style="display:none">
          <span id="meta-info"></span>
          <a id="download-btn" class="btn" download>下载 PNG</a>
        </div>
      </section>

      <section class="panel">
        <div class="meta-bar"><strong>本次分享历史</strong><span id="hist-count">0 张</span></div>
        <div class="gallery" id="gallery"></div>
      </section>
    </div>
  </div>
</div>
<script>
let width = 1024, height = 1024, currentJobId = null, jobs = [], lastCanvasKey = '', lastGalleryKey = '';
const $ = id => document.getElementById(id);

$('chips').addEventListener('click', e => {
  if (!e.target.classList.contains('chip')) return;
  const tag = e.target.textContent;
  const v = $('prompt').value.trim();
  if (!v.includes(tag)) $('prompt').value = v ? v + '，' + tag : tag;
});

$('presets').addEventListener('click', e => {
  const btn = e.target.closest('.preset');
  if (!btn) return;
  document.querySelectorAll('.preset').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  width = Number(btn.dataset.w); height = Number(btn.dataset.h);
});

function showErr(msg) {
  $('err').textContent = msg || '';
  $('err').style.display = msg ? 'block' : 'none';
}

function renderJob(j) {
  const box = $('canvas');
  if (!j) return;
  const key = j.status === 'done' ? ('done:' + j.id) : (j.status + ':' + j.id + ':' + j.elapsed + ':' + j.queued_ahead + ':' + (j.error || ''));
  if (key === lastCanvasKey) return;
  lastCanvasKey = key;
  $('meta-bar').style.display = 'none';
  if (j.status === 'queued') {
    box.innerHTML = '<div class="spinner"></div><div><strong>排队中</strong><p style="color:var(--muted);margin-top:4px">前方还有 ' + j.queued_ahead + ' 个任务，请稍候…</p></div>';
  } else if (j.status === 'running') {
    box.innerHTML = '<div class="spinner"></div><div><strong>主机正在渲染中… ' + j.elapsed.toFixed(1) + 's</strong><p style="color:var(--muted);margin-top:4px">通常耗时 75–120 秒，网络抖动不会丢失进度</p></div>';
  } else if (j.status === 'done' && j.image_url) {
    box.innerHTML = '<img src="' + j.image_url + '" alt="">';
    $('meta-info').textContent = j.width + '×' + j.height + ' · ' + j.steps + ' 步 · Seed ' + j.seed + ' · ' + j.elapsed.toFixed(1) + 's';
    $('download-btn').href = j.image_url + '?download=1';
    $('download-btn').download = 'qwen-' + j.id + '.png';
    $('meta-bar').style.display = 'flex';
  } else if (j.status === 'error') {
    box.innerHTML = '<p style="color:#fca5a5">生成失败：' + (j.error || '未知错误') + '</p>';
  }
}

function renderGallery() {
  const doneJobs = jobs.filter(j => j.status === 'done' && j.image_url);
  const gKey = currentJobId + '|' + doneJobs.map(j => j.id).join(',');
  if (gKey === lastGalleryKey) return;
  lastGalleryKey = gKey;
  $('hist-count').textContent = doneJobs.length + ' 张';
  $('gallery').innerHTML = doneJobs.map(j =>
    '<button type="button" class="thumb ' + (j.id === currentJobId ? 'active' : '') + '" data-id="' + j.id + '" title="' + j.prompt.replace(/"/g, '&quot;') + '">' +
    '<img src="' + j.image_url + '" loading="lazy"><span>' + j.width + '×' + j.height + '</span></button>'
  ).join('') || '<p style="color:var(--muted);font-size:12px">暂无成图</p>';
}

$('gallery').addEventListener('click', e => {
  const btn = e.target.closest('.thumb');
  if (!btn) return;
  currentJobId = btn.dataset.id;
  const j = jobs.find(x => x.id === currentJobId);
  renderJob(j); renderGallery();
});

async function refreshStatus() {
  try {
    const r = await fetch('/api/status', { cache: 'no-store' });
    if (!r.ok) return;
    const d = await r.json();
    $('dot').className = 'dot ' + (d.ready ? 'good' : 'warn');
    $('status-txt').textContent = d.ready ? ((d.gpu || 'L4') + ' 就绪') : 'GPU 未就绪';
    $('quota-txt').textContent = '已用 ' + d.used + ' / ' + (d.max_images || '∞') + ' 张';
  } catch {}
}

async function pollJobs() {
  try {
    const r = await fetch('/api/jobs', { cache: 'no-store' });
    if (!r.ok) return;
    const d = await r.json();
    jobs = d.jobs || [];
    if (!currentJobId && jobs.length) currentJobId = jobs[0].id;
    const cur = jobs.find(x => x.id === currentJobId);
    if (cur) renderJob(cur);
    renderGallery();
  } catch {}
}

$('form').addEventListener('submit', async e => {
  e.preventDefault();
  showErr('');
  const prompt = $('prompt').value.trim();
  if (!prompt) { showErr('请输入提示词'); return; }
  $('submit-btn').disabled = true;
  try {
    const r = await fetch('/api/jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        prompt,
        size: width + 'x' + height,
        steps: Number($('steps').value) || 30,
        seed: Number($('seed').value),
      }),
    });
    const d = await r.json();
    if (!r.ok) { showErr(d.error?.message || ('提交失败 HTTP ' + r.status)); return; }
    currentJobId = d.id;
    renderJob(d);
    await pollJobs();
  } catch {
    showErr('提交请求失败，请检查网络连接后重试');
  } finally {
    $('submit-btn').disabled = false;
  }
});

refreshStatus(); pollJobs();
setInterval(refreshStatus, 10000);
setInterval(pollJobs, 3000);
</script>
</body>
</html>
"""


def _parse_size(size_str: str) -> Optional[Tuple[int, int]]:
    try:
        w_s, h_s = str(size_str).lower().split("x", 1)
        w, h = int(w_s), int(h_s)
        if 256 <= w <= 2048 and 256 <= h <= 2048 and w % 8 == 0 and h % 8 == 0:
            return w, h
    except Exception:
        pass
    return None


def make_handler(
    jobs: JobManager,
    username: str,
    password: str,
    limiter: RateLimiter,
):
    expected_user = username.encode("utf-8")
    expected_pass = password.encode("utf-8")
    html_bytes = SHARE_HTML.encode("utf-8")

    class StudioShareHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            write_log(f"{self._client_ip()} - {fmt % args}")

        def _client_ip(self) -> str:
            return (
                self.headers.get("CF-Connecting-IP")
                or self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                or self.client_address[0]
            )

        def _send_bytes(
            self,
            status: int,
            raw: bytes,
            content_type: str,
            extra_headers: Optional[Dict[str, str]] = None,
            cache_control: str = "no-store",
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("X-Content-Type-Options", "nosniff")
            if status >= 400:
                self.send_header("Connection", "close")
                self.close_connection = True
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(
            self,
            status: int,
            payload: dict,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(
                status, raw, "application/json; charset=utf-8", extra_headers
            )

        def _check_auth(self) -> bool:
            ip = self._client_ip()
            if limiter.is_locked(ip):
                self._send_json(
                    429,
                    {
                        "error": {
                            "message": "Too many failed login attempts. Try again later."
                        }
                    },
                )
                return False

            auth_header = self.headers.get("Authorization", "")
            if auth_header.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                    u, p = decoded.split(":", 1)
                    if hmac.compare_digest(
                        u.encode("utf-8"), expected_user
                    ) and hmac.compare_digest(p.encode("utf-8"), expected_pass):
                        limiter.record_success(ip)
                        return True
                except Exception:
                    pass

            if auth_header:
                limiter.record_failure(ip)

            self._send_json(
                401,
                {"error": {"message": "Authentication required"}},
                extra_headers={
                    "WWW-Authenticate": 'Basic realm="Qwen-Image Studio", charset="UTF-8"'
                },
            )
            return False

        def do_GET(self) -> None:
            if not self._check_auth():
                return

            parsed = urlsplit(self.path)
            path = parsed.path

            if path in ("/", "/studio"):
                self._send_bytes(200, html_bytes, "text/html; charset=utf-8")
                return

            if path == "/api/status":
                self._send_json(200, jobs.summary())
                return

            if path == "/api/jobs":
                self._send_json(200, {"jobs": jobs.list_jobs()})
                return

            m_img = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/image", path)
            if m_img:
                job_id = m_img.group(1)
                img = jobs.get_image(job_id)
                if img is None:
                    self._send_json(404, {"error": {"message": "Image not found"}})
                    return
                qs = parse_qs(parsed.query)
                extra = (
                    {"Content-Disposition": f'attachment; filename="qwen-{job_id}.png"'}
                    if qs.get("download") == ["1"]
                    else None
                )
                self._send_bytes(
                    200,
                    img,
                    "image/png",
                    extra,
                    cache_control="private, max-age=3600, immutable",
                )
                return

            m_job = re.fullmatch(r"/api/jobs/([0-9a-f]{12})", path)
            if m_job:
                job = jobs.get_job(m_job.group(1))
                if job is None:
                    self._send_json(404, {"error": {"message": "Job not found"}})
                    return
                self._send_json(200, job)
                return

            self._send_json(
                403,
                {
                    "error": {
                        "message": "Access denied: only /studio image relay is shared."
                    }
                },
            )

        def do_POST(self) -> None:
            if not self._check_auth():
                return

            path = urlsplit(self.path).path
            if path != "/api/jobs":
                self._send_json(
                    403,
                    {
                        "error": {
                            "message": "Access denied: endpoint not allowed in shared mode."
                        }
                    },
                )
                return

            if self.headers.get("Transfer-Encoding") is not None:
                self._send_json(
                    400, {"error": {"message": "Transfer-Encoding is not supported."}}
                )
                return
            cl_headers = self.headers.get_all("Content-Length") or []
            if len(cl_headers) != 1:
                self._send_json(
                    400,
                    {
                        "error": {
                            "message": "Exactly one Content-Length header is required."
                        }
                    },
                )
                return
            try:
                content_len = int(cl_headers[0].strip())
            except ValueError:
                self._send_json(400, {"error": {"message": "Invalid Content-Length"}})
                return

            if content_len <= 0 or content_len > MAX_POST_BYTES:
                self._send_json(
                    413,
                    {
                        "error": {
                            "message": f"Payload size must be 1..{MAX_POST_BYTES} bytes."
                        }
                    },
                )
                return

            raw_body = self.rfile.read(content_len)
            try:
                payload = json.loads(raw_body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError
            except Exception:
                self._send_json(400, {"error": {"message": "Invalid JSON body"}})
                return

            prompt = str(payload.get("prompt") or "").strip()
            if not prompt or len(prompt) > 2000:
                self._send_json(
                    400, {"error": {"message": "提示词不能为空且不超过 2000 字。"}}
                )
                return

            dims = _parse_size(payload.get("size", "1024x1024"))
            if not dims:
                self._send_json(
                    400,
                    {"error": {"message": "尺寸无效，须为 256–2048 且为 8 的倍数。"}},
                )
                return

            steps = payload.get("steps", 30)
            seed = payload.get("seed", -1)
            if (
                isinstance(steps, bool)
                or not isinstance(steps, int)
                or steps < 1
                or steps > MAX_STEPS
            ):
                self._send_json(
                    400, {"error": {"message": f"步数须为 1–{MAX_STEPS} 的整数。"}}
                )
                return
            if isinstance(seed, bool) or not isinstance(seed, int) or seed < -1:
                self._send_json(
                    400, {"error": {"message": "Seed 须为 -1 或非负整数。"}}
                )
                return

            status, data = jobs.submit(prompt, dims[0], dims[1], steps, seed)
            self._send_json(status, data)

        def do_PUT(self) -> None:
            if not self._check_auth():
                return
            self._send_json(
                403, {"error": {"message": "PUT is disabled in shared mode."}}
            )

        def do_DELETE(self) -> None:
            if not self._check_auth():
                return
            self._send_json(
                403, {"error": {"message": "DELETE is disabled in shared mode."}}
            )

        def do_PATCH(self) -> None:
            if not self._check_auth():
                return
            self._send_json(
                403, {"error": {"message": "PATCH is disabled in shared mode."}}
            )

    return StudioShareHandler


def _find_cloudflared() -> Optional[str]:
    return shutil.which("cloudflared")


def _start_tunnel(port: int, proc_holder: List[subprocess.Popen]) -> Optional[str]:
    exe = _find_cloudflared()
    if not exe:
        write_log("[!] 未找到 cloudflared.exe 或全局 cloudflared，跳过隧道启动。")
        return None

    env = os.environ.copy()
    if not any(
        env.get(k) for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
    ):
        sys_proxies = getproxies()
        proxy_url = sys_proxies.get("https") or sys_proxies.get("http")
        if proxy_url:
            env["HTTPS_PROXY"] = proxy_url
            env["HTTP_PROXY"] = proxy_url
            write_log("已将系统 HTTP 代理配置传给 cloudflared。")

    proc = subprocess.Popen(
        [exe, "tunnel", "--protocol", "http2", "--url", f"http://127.0.0.1:{port}"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    proc_holder.append(proc)

    url_found: List[str] = []
    tail_lines: List[str] = []
    ready_event = threading.Event()
    pattern = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")

    def _reader() -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                s = line.strip()
                if s:
                    tail_lines.append(s)
                    if len(tail_lines) > 12:
                        tail_lines.pop(0)
                m = pattern.search(line)
                if m and not url_found:
                    url_found.append(m.group(0))
                    ready_event.set()
        finally:
            ready_event.set()

    threading.Thread(target=_reader, daemon=True).start()
    ready_event.wait(timeout=20)
    if not url_found and tail_lines:
        write_log("cloudflared 未获取到链接，最近输出: " + " | ".join(tail_lines[-4:]))
    return url_found[0] if url_found else None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="安全异步中转分享 /studio 中文生图页面"
    )
    parser.add_argument(
        "--upstream-host", default="127.0.0.1", help="上游网关地址 (默认 127.0.0.1)"
    )
    parser.add_argument(
        "--upstream-port", type=int, default=4000, help="上游网关端口 (默认 4000)"
    )
    parser.add_argument(
        "--upstream-api-key",
        default=os.environ.get("PROXY_API_KEY", ""),
        help="可选：若 4000 网关启用了 PROXY_API_KEY，由本代理服务端注入 Bearer",
    )
    parser.add_argument(
        "--port", type=int, default=4001, help="分享中转服务本地监听端口 (默认 4001)"
    )
    parser.add_argument("--user", default="studio", help="临时登录用户名 (默认 studio)")
    parser.add_argument(
        "--password", default="", help="临时登录密码（留空则自动生成随机强密码）"
    )
    parser.add_argument(
        "--max-images",
        type=int,
        default=20,
        help="本次分享最多允许生图张数，0 为不限 (默认 20)",
    )
    parser.add_argument(
        "--no-tunnel", action="store_true", help="仅启动本地服务，不拉起 cloudflared"
    )
    args = parser.parse_args()

    password = args.password.strip() or secrets.token_urlsafe(12)
    limiter = RateLimiter()
    jobs = JobManager(
        upstream_host=args.upstream_host,
        upstream_port=args.upstream_port,
        max_images=args.max_images,
        upstream_api_key=args.upstream_api_key,
    )
    handler_cls = make_handler(jobs, args.user, password, limiter)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    proc_holder: List[subprocess.Popen] = []
    try:
        public_url: Optional[str] = None
        if not args.no_tunnel:
            write_log(
                f"正在启动 Cloudflare HTTP/2 临时隧道 -> http://127.0.0.1:{args.port}"
            )
            public_url = _start_tunnel(args.port, proc_holder)

        ready_info = {
            "url": f"{public_url}/studio" if public_url else "",
            "local_url": f"http://127.0.0.1:{args.port}/studio",
            "username": args.user,
            "password": password,
            "port": args.port,
            "max_images": args.max_images,
        }
        print(
            "SHARE_READY_JSON:" + json.dumps(ready_info, ensure_ascii=False), flush=True
        )
        write_log(
            f"SHARE_READY url={ready_info['url'] or ready_info['local_url']} max_images={args.max_images}"
        )

        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        write_log("收到中断信号，正在关闭分享中转与隧道...")
    finally:
        jobs.stop()
        server.shutdown()
        server.server_close()
        for tunnel_proc in proc_holder:
            if tunnel_proc.poll() is None:
                tunnel_proc.terminate()
                try:
                    tunnel_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    tunnel_proc.kill()
        write_log("分享中转已停止，临时链接已失效。")


if __name__ == "__main__":
    main()
