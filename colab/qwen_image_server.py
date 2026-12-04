# -*- coding: utf-8 -*-
"""
Colab 端 Qwen-Image-2.1 常驻生图服务 (qwen_image_server.py)
- 启动时加载一次 QwenImage21Pipeline 并常驻内存/显存，复用 Google Drive 本地缓存映射
- 提供 OpenAI 兼容的 POST /v1/images/generations 接口与 GET /health 健康检查
- 内置单卡推理队列锁 (asyncio.Lock)，防止并发请求导致爆显存 (OOM)
- 支持可选的 Bearer Token 鉴权 (环境变量 QWEN_IMAGE_API_KEY)
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import secrets
import time
from contextlib import asynccontextmanager
from typing import Optional

import torch
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from remote_qwen_image import ensure_environment, prepare_qwen_model

DEFAULT_MODEL_ID = os.environ.get("QWEN_IMAGE_MODEL_ID", "Qwen/Qwen-Image-2.1")
API_KEY = os.environ.get("QWEN_IMAGE_API_KEY", "").strip()

_pipe = None
_infer_lock = asyncio.Lock()
_device = "cuda" if torch.cuda.is_available() else "cpu"
if os.getenv("QWEN_IMAGE_REQUIRE_CUDA") == "1" and _device != "cuda":
    raise RuntimeError("The Colab image server requires CUDA device 0.")


def _load_pipeline():
    global _pipe
    ensure_environment()
    from diffusers import QwenImage21Pipeline

    dtype = (
        torch.bfloat16
        if torch.cuda.is_available() and torch.cuda.is_bf16_supported()
        else torch.float16
    )
    load_target = prepare_qwen_model(DEFAULT_MODEL_ID)
    print(f"[*] 正在加载模型 {load_target} (dtype={dtype}, device={_device})...")
    pipe = QwenImage21Pipeline.from_pretrained(load_target, torch_dtype=dtype)
    pipe.enable_model_cpu_offload()
    _pipe = pipe
    print("[+] Qwen-Image-2.1 常驻管道加载完成！")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await asyncio.to_thread(_load_pipeline)
    yield


app = FastAPI(title="Qwen-Image-2.1 Local/Colab Service", lifespan=lifespan)


def verify_api_key(authorization: Optional[str] = Header(default=None)) -> None:
    if not API_KEY:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    token = authorization[7:].strip()
    if not secrets.compare_digest(token, API_KEY):
        raise HTTPException(status_code=401, detail="Invalid API key")


class ImageGenerationRequest(BaseModel):
    prompt: str = Field(..., min_length=1, description="图像生成提示词（支持中英文）")
    model: str = Field(default="qwen-image-2.1")
    size: str = Field(default="1024x1024", description="格式 WIDTHxHEIGHT，如 1280x768")
    n: int = Field(default=1, ge=1, le=1)
    steps: int = Field(default=30, ge=1, le=100)
    seed: int = Field(default=-1)
    response_format: str = Field(default="b64_json")


def _parse_size(size_str: str) -> tuple[int, int]:
    try:
        w_str, h_str = size_str.lower().split("x", 1)
        w, h = int(w_str), int(h_str)
        if w < 256 or h < 256 or w > 2048 or h > 2048:
            raise ValueError("Dimensions out of range [256, 2048]")
        return (w // 8) * 8, (h // 8) * 8
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid size '{size_str}': {exc}")


def _run_inference(
    prompt: str, width: int, height: int, steps: int, seed: int
) -> bytes:
    if _pipe is None:
        raise RuntimeError("Pipeline is not initialized")
    generator = torch.Generator(device=_device).manual_seed(seed) if seed >= 0 else None
    result = _pipe(
        prompt=prompt,
        width=width,
        height=height,
        num_inference_steps=steps,
        generator=generator,
    )
    buf = io.BytesIO()
    result.images[0].save(buf, format="PNG")
    return buf.getvalue()


@app.get("/health")
async def health():
    gpu_name = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu"
    return {
        "status": "ok" if _pipe is not None else "loading",
        "model": DEFAULT_MODEL_ID,
        "gpu": gpu_name,
        "auth_enabled": bool(API_KEY),
    }


@app.post("/v1/images/generations", dependencies=[Depends(verify_api_key)])
async def generate_image(req: ImageGenerationRequest):
    if _pipe is None:
        raise HTTPException(status_code=503, detail="Model is still loading")
    if req.response_format != "b64_json":
        raise HTTPException(
            status_code=400, detail="Only response_format='b64_json' is supported"
        )

    width, height = _parse_size(req.size)
    async with _infer_lock:
        t0 = time.time()
        png_bytes = await asyncio.to_thread(
            _run_inference, req.prompt, width, height, req.steps, req.seed
        )
        elapsed = round(time.time() - t0, 2)

    b64_str = base64.b64encode(png_bytes).decode("ascii")
    return {
        "created": int(time.time()),
        "elapsed_seconds": elapsed,
        "data": [{"b64_json": b64_str}],
    }


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
