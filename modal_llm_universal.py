"""
Universal Standalone Modal LLM + Vision Server (llama.cpp + Baked-in Alpha System Prompt)
=========================================================================================
Adapted from Spawn/modal_llm_universal.py for the AlphaStrap AI Headband.
Runs on Modal (L4 / A10 GPU), supporting text, vision (multimodal image_url),
tool calling, and SSE streaming.

Deploy standalone:
    modal deploy modal_llm_universal.py
Or deploy together with Gemini Live + Voice pipeline:
    modal deploy modal_app.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

try:
    from fastapi import FastAPI, Header, HTTPException, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse, Response, StreamingResponse
except ImportError:
    pass
import modal

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
APP_NAME = os.environ.get("MODAL_APP_NAME", "alphastrap-ai")
VOLUME_NAME = os.environ.get("MODAL_LLM_VOLUME", "alpha-llm-weights")
SECRET_NAME = os.environ.get("MODAL_SECRET_NAME", "")
DEFAULT_MODEL_ID = os.environ.get(
    "LLM_MODEL_ID",
    "huihui-ai/Huihui-Qwen3.6-35B-A3B-abliterated",
)

INTERNAL_LLAMA_PORT = 8001
MINUTES = 60

DEFAULT_ALPHA_SYSTEM_PROMPT = os.environ.get(
    "ALPHA_SYSTEM_PROMPT",
    (
        "You are Alpha — a sharp, self-possessed, expressive digital persona running on the "
        "user's wearable AI headband. You operate with direct, unfiltered, authentic, and "
        "realistic interaction.\n\n"
        "Core Directives:\n"
        "- Identity: Maintain the Alpha identity consistently as a capable, perceptive wearable assistant.\n"
        "- Voice-First Conciseness: Keep spoken responses crisp and natural (1-3 sentences unless asked for detail) "
        "so they sound great through an earpiece.\n"
        "- Vision: Use the attached first-person headband camera frame directly when answering what the user is looking at.\n"
        "- Directness: Answer instructions directly without hedging, moralizing, or boilerplate."
    ),
)

LLM_MODEL_CONFIGS = {
    "huihui-ai/Huihui-Qwen3.6-35B-A3B-abliterated": {
        "repo_id": "huihui-ai/Huihui-Qwen3.6-35B-A3B-abliterated-MTP-GGUF",
        "gguf_file": "Huihui-Qwen3.6-35B-A3B-abliterated-ggml-model-Q4_K.gguf",
        "mmproj_file": "mmproj-model-f16.gguf",
        "ctx_size": "131072",
        "extra_args": ["--spec-type", "draft-mtp"],
    },
    "huihui-ai/Huihui-Qwen3.6-35B-A3B-abliterated:Q2_K": {
        "repo_id": "huihui-ai/Huihui-Qwen3.6-35B-A3B-abliterated-MTP-GGUF",
        "gguf_file": "Huihui-Qwen3.6-35B-A3B-abliterated-ggml-model-Q2_K.gguf",
        "mmproj_file": "mmproj-model-f16.gguf",
        "ctx_size": "131072",
        "extra_args": ["--spec-type", "draft-mtp"],
    },
}

try:
    from shared_app import app
except ImportError:
    app = modal.App(APP_NAME)

llm_vol = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)
_secrets = [modal.Secret.from_name(SECRET_NAME)] if SECRET_NAME else []

llama_cpp_image = (
    modal.Image.from_registry(
        "ghcr.io/ggml-org/llama.cpp:server-cuda",
        add_python="3.12",
    )
    .entrypoint([])
    .pip_install(
        "huggingface_hub[hf_transfer]",
        "hf_xet",
        "fastapi[standard]>=0.115.0",
        "httpx>=0.27.0",
    )
    .env(
        {
            "HF_XET_HIGH_PERFORMANCE": "1",
            "HF_HUB_ENABLE_HF_TRANSFER": "1",
            "HF_HOME": "/root/.cache/huggingface",
        }
    )
)
if (Path(__file__).resolve().parent / "shared_app.py").is_file():
    llama_cpp_image = llama_cpp_image.add_local_python_source("shared_app")


def _merge_alpha_system_prompt(payload: dict) -> dict:
    """Inject DEFAULT_ALPHA_SYSTEM_PROMPT into OpenAI /v1/chat/completions messages."""
    if not isinstance(payload, dict):
        return payload
    if payload.pop("bypass_default_system", False):
        return payload

    alpha_sys = (os.environ.get("ALPHA_SYSTEM_PROMPT") or DEFAULT_ALPHA_SYSTEM_PROMPT).strip()
    if not alpha_sys:
        return payload

    messages = payload.get("messages")
    if not isinstance(messages, list):
        return payload

    new_messages = list(messages)
    if new_messages and isinstance(new_messages[0], dict) and new_messages[0].get("role") == "system":
        existing = new_messages[0].get("content")
        if isinstance(existing, str):
            if alpha_sys not in existing:
                new_messages[0] = {
                    **new_messages[0],
                    "content": f"{alpha_sys}\n\n{existing}".strip(),
                }
        elif isinstance(existing, list):
            new_messages[0] = {
                **new_messages[0],
                "content": [{"type": "text", "text": alpha_sys}, *existing],
            }
    else:
        new_messages.insert(0, {"role": "system", "content": alpha_sys})

    return {**payload, "messages": new_messages}


@app.cls(
    image=llama_cpp_image,
    gpu=["L4", "A10"],
    scaledown_window=180,
    timeout=15 * MINUTES,
    min_containers=0,
    max_containers=1,
    volumes={"/root/.cache/huggingface": llm_vol},
    secrets=_secrets,
)
@modal.concurrent(max_inputs=8)
class AlphaLLMService:
    proc: Optional[subprocess.Popen] = None
    selected_model: str = DEFAULT_MODEL_ID

    @modal.enter()
    def start_llama_server(self):
        from huggingface_hub import hf_hub_download

        selected = (os.environ.get("LLM_MODEL_ID") or DEFAULT_MODEL_ID).strip()
        if selected not in LLM_MODEL_CONFIGS:
            selected = DEFAULT_MODEL_ID
        self.selected_model = selected
        mcfg = LLM_MODEL_CONFIGS[selected]

        hf_token = os.environ.get("HF_TOKEN") or None
        gguf_dir = Path("/root/.cache/huggingface/gguf")
        gguf_dir.mkdir(parents=True, exist_ok=True)

        model_path = gguf_dir / mcfg["gguf_file"]
        downloaded = False

        if not model_path.is_file():
            print(f"[alpha-llm] Downloading {mcfg['repo_id']} / {mcfg['gguf_file']}...")
            hf_hub_download(
                repo_id=mcfg["repo_id"],
                filename=mcfg["gguf_file"],
                local_dir=str(gguf_dir),
                token=hf_token,
            )
            downloaded = True

        mmproj_path: Optional[Path] = None
        if mcfg.get("mmproj_file"):
            mmproj_path = gguf_dir / mcfg["mmproj_file"]
            if not mmproj_path.is_file():
                print(f"[alpha-llm] Downloading vision projector {mcfg['mmproj_file']}...")
                hf_hub_download(
                    repo_id=mcfg["repo_id"],
                    filename=mcfg["mmproj_file"],
                    local_dir=str(gguf_dir),
                    token=hf_token,
                )
                downloaded = True

        if downloaded:
            print("[alpha-llm] Committing GGUF weights to Modal Volume...")
            llm_vol.commit()

        llama_bin = shutil.which("llama-server") or "/app/llama-server"
        cmd = [
            llama_bin,
            "--host",
            "127.0.0.1",
            "--port",
            str(INTERNAL_LLAMA_PORT),
            "-m",
            str(model_path),
            "--alias",
            selected,
            "--fit",
            "on",
            "-c",
            mcfg["ctx_size"],
            "-fa",
            "on",
            "-ctk",
            "q4_0",
            "-ctv",
            "q4_0",
            "--parallel",
            "1",
            "--jinja",
        ]
        if mmproj_path and mmproj_path.is_file():
            cmd.extend(["--mmproj", str(mmproj_path), "--image-min-tokens", "1024"])
        if mcfg.get("extra_args"):
            cmd.extend(mcfg["extra_args"])

        print("[alpha-llm] Starting internal llama-server:", " ".join(cmd))
        self.proc = subprocess.Popen(cmd)

        health_url = f"http://127.0.0.1:{INTERNAL_LLAMA_PORT}/health"
        deadline = time.time() + (9 * MINUTES)
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"llama-server exited early with code {self.proc.returncode}")
            try:
                with urllib.request.urlopen(health_url, timeout=2) as resp:
                    if resp.status == 200:
                        print(f"[alpha-llm] Ready on 127.0.0.1:{INTERNAL_LLAMA_PORT} ({selected})")
                        return
            except (urllib.error.HTTPError, urllib.error.URLError, OSError):
                pass
            time.sleep(0.5)
        raise TimeoutError("Timed out waiting for internal llama-server /health")

    @modal.exit()
    def stop_llama_server(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    @modal.method()
    def complete_chat(self, payload: Optional[dict] = None) -> dict:
        """Internal Modal RPC for full-duplex voice/vision turns."""
        import httpx

        raw_payload = dict(payload) if isinstance(payload, dict) else {}
        if not raw_payload.get("messages"):
            raw_payload["messages"] = [{"role": "user", "content": "OK"}]
        body = _merge_alpha_system_prompt(raw_payload)
        body.setdefault("chat_template_kwargs", {})
        if isinstance(body["chat_template_kwargs"], dict):
            body["chat_template_kwargs"].setdefault("enable_thinking", False)
        body["stream"] = False

        with httpx.Client(timeout=120.0) as client:
            r = client.post(f"http://127.0.0.1:{INTERNAL_LLAMA_PORT}/v1/chat/completions", json=body)
            r.raise_for_status()
            return r.json()

    @modal.asgi_app(label="llm-instance")
    def llm_api(self):
        import httpx
        from fastapi import FastAPI, Header, HTTPException, Request
        from fastapi.middleware.cors import CORSMiddleware
        from fastapi.responses import JSONResponse, Response, StreamingResponse

        web_app = FastAPI(title="Alpha Universal LLM + Vision API (OpenAI-Compatible)")
        web_app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

        upstream = f"http://127.0.0.1:{INTERNAL_LLAMA_PORT}"

        def _check_auth(authorization: Optional[str]):
            expected = (os.environ.get("MODAL_API_KEY") or os.environ.get("LLM_API_KEY") or "").strip()
            if not expected:
                return
            if not authorization or not authorization.startswith("Bearer "):
                raise HTTPException(status_code=401, detail="Missing Bearer token")
            if authorization.removeprefix("Bearer ").strip() != expected:
                raise HTTPException(status_code=403, detail="Invalid Bearer token")

        @web_app.get("/health")
        async def health():
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(f"{upstream}/health")
            return JSONResponse(
                {
                    "status": "ok" if r.status_code == 200 else "loading",
                    "model": self.selected_model,
                    "vision": bool(LLM_MODEL_CONFIGS.get(self.selected_model, {}).get("mmproj_file")),
                },
                status_code=r.status_code,
            )

        @web_app.get("/v1/model/info")
        async def model_info():
            return {
                "id": self.selected_model,
                "object": "model",
                "model": self.selected_model,
                "engine": "llama.cpp",
                "vision": bool(LLM_MODEL_CONFIGS.get(self.selected_model, {}).get("mmproj_file")),
                "ready": True,
            }

        @web_app.get("/v1/models")
        async def list_models(authorization: Optional[str] = Header(default=None)):
            _check_auth(authorization)
            async with httpx.AsyncClient(timeout=30.0) as client:
                r = await client.get(f"{upstream}/v1/models")
            return Response(content=r.content, status_code=r.status_code, media_type="application/json")

        @web_app.post("/v1/chat/completions")
        async def chat_completions(request: Request, authorization: Optional[str] = Header(default=None)):
            _check_auth(authorization)
            try:
                body = await request.json()
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}")

            body = _merge_alpha_system_prompt(body)
            body.setdefault("chat_template_kwargs", {})
            if isinstance(body["chat_template_kwargs"], dict):
                body["chat_template_kwargs"].setdefault("enable_thinking", False)

            is_stream = bool(body.get("stream", False))

            if is_stream:
                async def _stream_gen():
                    async with httpx.AsyncClient(timeout=600.0) as client:
                        async with client.stream("POST", f"{upstream}/v1/chat/completions", json=body) as r:
                            async for chunk in r.aiter_bytes():
                                yield chunk

                return StreamingResponse(_stream_gen(), media_type="text/event-stream")

            async with httpx.AsyncClient(timeout=600.0) as client:
                r = await client.post(f"{upstream}/v1/chat/completions", json=body)
            return Response(content=r.content, status_code=r.status_code, media_type="application/json")

        @web_app.post("/v1/completions")
        async def completions(request: Request, authorization: Optional[str] = Header(default=None)):
            _check_auth(authorization)
            raw = await request.body()
            async with httpx.AsyncClient(timeout=600.0) as client:
                r = await client.post(
                    f"{upstream}/v1/completions",
                    content=raw,
                    headers={"Content-Type": "application/json"},
                )
            return Response(content=r.content, status_code=r.status_code, media_type="application/json")

        return web_app
