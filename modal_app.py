"""
AlphaStrap Unified Modal Backend (Gemini Live + Self-Hosted AlphaLLM Full-Duplex)
===================================================================================
Deploys:
  1. AlphaLLMService (from modal_llm_universal.py) — L4/A10 GPU llama.cpp + Vision
  2. AlphaStrapVoiceWorker — Faster-Whisper STT + Edge-TTS neural speech
  3. AlphaStrapGateway — Fast-booting WebSocket + REST gateway:
       - GET  /health          (ESP32-S3 Modal ping & Android health check)
       - WS   /ws/gemini-live  (Option 1: Gemini 3.8 Live bidirectional audio+vision)
       - WS   /ws/local-live   (Option 2: Always-active VAD + Whisper + AlphaLLM + TTS)
       - POST /v1/turn         (One-shot REST vision/voice turn)

Deploy:
    modal deploy modal_app.py
Optional secrets (create in Modal dashboard or CLI):
    modal secret create alphastrap-secrets GEMINI_API_KEY=...
"""

import asyncio
import base64
import io
import json
import os
import struct
import wave
from pathlib import Path
from typing import Optional

try:
    from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
    from fastapi.middleware.cors import CORSMiddleware
    from pydantic import BaseModel

    class TurnRequest(BaseModel):
        text: Optional[str] = None
        audio_b64: Optional[str] = None
        image_b64: Optional[str] = None
        voice: str = "en-US-AriaNeural"
        return_audio: bool = True
except ImportError:
    pass
import modal

from shared_app import app
import modal_llm_universal
from modal_llm_universal import AlphaLLMService

MINUTES = 60
SECRET_NAME = os.environ.get("ALPHASTRAP_SECRET_NAME", "alphastrap-secrets")
_secrets = [modal.Secret.from_name(SECRET_NAME)] if SECRET_NAME else []

# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
gateway_image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install(
        "fastapi[standard]>=0.115.0",
        "websockets>=13.0",
        "google-genai>=2.3.0",
        "httpx>=0.27.0",
    )
)
for fname in ("shared_app.py", "modal_llm_universal.py", "memory_store.py"):
    if (Path(__file__).resolve().parent / fname).is_file():
        gateway_image = gateway_image.add_local_python_source(fname.removesuffix(".py"))

memory_vol = modal.Volume.from_name("alphastrap-memory", create_if_missing=True)

voice_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("ffmpeg")
    .pip_install(
        "faster-whisper>=1.1.0",
        "edge-tts>=6.1.19",
    )
)
for fname in ("shared_app.py", "modal_llm_universal.py", "memory_store.py"):
    if (Path(__file__).resolve().parent / fname).is_file():
        voice_image = voice_image.add_local_python_source(fname.removesuffix(".py"))


# ---------------------------------------------------------------------------
# Voice Worker (Whisper STT + Edge-TTS)
# ---------------------------------------------------------------------------
@app.cls(
    image=voice_image,
    cpu=2.0,
    memory=2048,
    scaledown_window=180,
    timeout=5 * MINUTES,
    min_containers=0,
    max_containers=1,
)
@modal.concurrent(max_inputs=4)
class AlphaStrapVoiceWorker:
    whisper_model = None

    @modal.enter()
    def load_models(self):
        from faster_whisper import WhisperModel

        self.whisper_model = WhisperModel("base.en", device="cpu", compute_type="int8")

    @modal.method()
    def transcribe(self, pcm16_bytes: bytes, sample_rate: int = 16000) -> str:
        if not pcm16_bytes:
            return ""
        import numpy as np

        audio_f32 = np.frombuffer(pcm16_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        segments, _ = self.whisper_model.transcribe(audio_f32, beam_size=1, vad_filter=True)
        return " ".join(seg.text.strip() for seg in segments).strip()

    @modal.method()
    async def synthesize(self, text: str, voice: str = "en-US-AriaNeural") -> bytes:
        import edge_tts

        clean = (text or "").strip()
        if not clean:
            return b""
        comm = edge_tts.Communicate(clean, voice=voice)
        out = io.BytesIO()
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                out.write(chunk["data"])
        return out.getvalue()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _pcm16_rms(pcm_bytes: bytes) -> float:
    count = len(pcm_bytes) // 2
    if count == 0:
        return 0.0
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    sq = sum(s * s for s in samples)
    return (sq / count) ** 0.5


@app.cls(
    image=gateway_image,
    cpu=1.0,
    memory=1024,
    scaledown_window=300,
    timeout=30 * MINUTES,
    min_containers=0,
    max_containers=1,
    volumes={"/data/memory": memory_vol},
    secrets=_secrets,
)
@modal.concurrent(max_inputs=16)
class AlphaStrapGateway:
    active_live_ws: Optional[object] = None
    active_live_tasks: list = []

    @modal.asgi_app(label="alphastrap-gateway")
    def web(self):
        api = FastAPI(title="AlphaStrap Headband AI Gateway")
        gateway_self = self

        async def _claim_active_session(new_ws: WebSocket):
            prev = gateway_self.active_live_ws
            for t in list(gateway_self.active_live_tasks):
                if not t.done():
                    t.cancel()
            gateway_self.active_live_tasks.clear()
            if prev is not None and prev is not new_ws:
                try:
                    await prev.close(code=1000, reason="Replaced by new connection")
                except Exception:
                    pass
            gateway_self.active_live_ws = new_ws
        api.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

        @api.get("/health")
        async def health():
            return {
                "status": "ok",
                "modes": ["gemini-live", "local-live"],
                "gemini_configured": bool(os.environ.get("GEMINI_API_KEY")),
            }

        @api.get("/v1/memory/summary")
        async def memory_summary():
            from memory_store import MemoryStore
            return MemoryStore().export_all()

        @api.get("/v1/memory/recall")
        async def memory_recall(q: str = ""):
            from memory_store import MemoryStore
            return MemoryStore().recall(q)

        @api.post("/v1/memory/rename")
        async def memory_rename(payload: dict):
            from memory_store import MemoryStore
            res = MemoryStore().remember_person(
                alias_or_name=str(payload.get("alias", "")),
                real_name=str(payload.get("real_name", "")),
                relation=str(payload.get("relation", "")),
                voice_profile=str(payload.get("voice_profile", "")),
                notes=str(payload.get("notes", "")),
            )
            memory_vol.commit()
            return res

        @api.post("/v1/memory/import")
        async def memory_import(payload: dict):
            from memory_store import MemoryStore
            MemoryStore().import_snapshot(payload)
            memory_vol.commit()
            return {"imported": True}

        @api.post("/v1/memory/observe")
        async def memory_observe(payload: dict):
            from memory_store import MemoryStore
            res = MemoryStore().log_observation(
                subject=str(payload.get("subject", "environment")),
                summary=str(payload.get("summary", "")),
                activity=str(payload.get("activity", "")),
                pattern_note=str(payload.get("pattern_note", "")),
            )
            memory_vol.commit()
            return res

        @api.post("/v1/memory/import")
        async def memory_import(payload: dict):
            from memory_store import MemoryStore
            MemoryStore().import_snapshot(payload)
            memory_vol.commit()
            return {"imported": True}

        @api.post("/v1/wake_check")
        async def wake_check(req: TurnRequest):
            import re as _re
            if not req.audio_b64:
                return {"wake": False, "text": ""}
            pcm = base64.b64decode(req.audio_b64)
            text = await AlphaStrapVoiceWorker().transcribe.remote.aio(pcm)
            norm = _re.sub(r"[^a-z\s]", " ", text.lower())
            norm = _re.sub(r"\s+", " ", norm).strip()
            hit = any(k in norm.split() for k in ("alpha", "alfa"))
            return {"wake": hit, "text": text}

        @api.post("/v1/turn")
        async def single_turn(req: TurnRequest):
            user_text = (req.text or "").strip()
            if not user_text and req.audio_b64:
                pcm = base64.b64decode(req.audio_b64)
                user_text = await AlphaStrapVoiceWorker().transcribe.remote.aio(pcm)
            if not user_text:
                raise HTTPException(status_code=400, detail="Provide text or audio_b64")

            content: list | str
            if req.image_b64:
                content = [
                    {"type": "text", "text": user_text},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{req.image_b64}"},
                    },
                ]
            else:
                content = user_text

            resp = await AlphaLLMService().complete_chat.remote.aio(
                {
                    "messages": [{"role": "user", "content": content}],
                    "max_tokens": 256,
                    "temperature": 0.7,
                }
            )
            reply = (
                resp.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
                .strip()
            )
            audio_b64 = ""
            if req.return_audio and reply:
                mp3 = await AlphaStrapVoiceWorker().synthesize.remote.aio(reply, req.voice)
                audio_b64 = base64.b64encode(mp3).decode("ascii")
            return {"transcript": user_text, "reply": reply, "audio_mp3_b64": audio_b64}

        # -------------------------------------------------------------------
        # Option 1: Gemini 3.8 Live Bidirectional Relay (Audio + Vision)
        # -------------------------------------------------------------------
        @api.websocket("/ws/gemini-live")
        async def ws_gemini_live(ws: WebSocket):
            await ws.accept()
            await _claim_active_session(ws)
            api_key = (
                ws.query_params.get("api_key")
                or os.environ.get("GEMINI_API_KEY")
                or ""
            ).strip()
            if not api_key:
                await ws.send_json({"type": "error", "detail": "Missing GEMINI_API_KEY"})
                await ws.close(code=1008)
                return

            model = ws.query_params.get("model") or "gemini-3.8-live"
            model_path = model if model.startswith("models/") else f"models/{model}"
            proactive_sec = int(ws.query_params.get("proactive_sec") or 45)
            base_sys = (ws.query_params.get("system") or "").strip()
            default_sys = (
                "You are Alpha, an always-active AI assistant running on the user's "
                "wearable headband. Speak concisely (1-2 natural sentences) and use "
                "the live camera frames directly when answering."
            )
            mem_directive = (
                " You have an autonomous SQLite memory: proactively call recall_memory when "
                "you see or hear people, call remember_person (pass alias_or_name='' for unknown "
                "people to auto-assign 'Person 1', 'Person 2', etc., and record BOTH visual_description "
                "and voice_profile such as tone, pitch, accent, or cadence). When you don't know someone's "
                "name yet, naturally ask the user who they are or what their name is when appropriate, "
                "then update their profile with real_name. Actively log habits and activities with "
                "log_observation and update_pattern. Use schedule_check when waiting."
            )
            sys_prompt = (base_sys or default_sys) + mem_directive

            import time as _time
            import websockets
            from memory_store import MemoryStore
            mem = MemoryStore()

            gemini_ws_url = (
                "wss://generativelanguage.googleapis.com/ws/"
                "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
                f"?key={api_key}"
            )
            setup_msg = {
                "setup": {
                    "model": model_path,
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                    },
                    "systemInstruction": {
                        "parts": [{"text": sys_prompt}],
                    },
                    "tools": [{
                        "functionDeclarations": [
                            {
                                "name": "schedule_check",
                                "description": "Schedule an automatic follow-up check after N seconds (2-120s) to inspect updated camera frames and chime back in.",
                                "behavior": "NON_BLOCKING",
                                "parameters": {
                                    "type": "OBJECT",
                                    "properties": {
                                        "seconds": {"type": "INTEGER", "description": "Delay in seconds (2 to 120)"},
                                        "reason": {"type": "STRING", "description": "What to check when timer fires"},
                                    },
                                    "required": ["seconds", "reason"],
                                },
                            },
                            {
                                "name": "remember_person",
                                "description": "Create or update a person in memory. Pass alias_or_name='' for an unknown stranger to auto-assign 'Person N', or pass existing alias like 'Person 3' with real_name once learned.",
                                "behavior": "NON_BLOCKING",
                                "parameters": {
                                    "type": "OBJECT",
                                    "properties": {
                                        "alias_or_name": {"type": "STRING", "description": "Existing alias/name or empty for auto Person N"},
                                        "visual_description": {"type": "STRING", "description": "Appearance, clothing, hair, glasses, etc."},
                                        "voice_profile": {"type": "STRING", "description": "Voice pitch, tone, accent, cadence, speech style"},
                                        "notes": {"type": "STRING", "description": "Extra info or context about this person"},
                                        "real_name": {"type": "STRING", "description": "Actual name if known"},
                                        "relation": {"type": "STRING", "description": "e.g. friend, coworker, user"},
                                        "activity": {"type": "STRING", "description": "What they are currently doing"},
                                    },
                                    "required": ["visual_description"],
                                },
                            },
                            {
                                "name": "log_observation",
                                "description": "Actively record an observation about a person or environment and optionally note a recurring pattern.",
                                "behavior": "NON_BLOCKING",
                                "parameters": {
                                    "type": "OBJECT",
                                    "properties": {
                                        "subject": {"type": "STRING", "description": "Alias, name, or 'environment'"},
                                        "summary": {"type": "STRING", "description": "Brief summary of what was observed"},
                                        "activity": {"type": "STRING", "description": "Current activity"},
                                        "pattern_note": {"type": "STRING", "description": "Optional recurring habit/pattern noticed"},
                                    },
                                    "required": ["subject", "summary"],
                                },
                            },
                            {
                                "name": "recall_memory",
                                "description": "Search memory for known people, aliases, visual descriptions, patterns, and past observations.",
                                "behavior": "NON_BLOCKING",
                                "parameters": {
                                    "type": "OBJECT",
                                    "properties": {
                                        "query": {"type": "STRING", "description": "Name, alias, appearance keyword, or empty for recent memory"},
                                    },
                                    "required": ["query"],
                                },
                            },
                            {
                                "name": "update_pattern",
                                "description": "Record or reinforce a behavioral pattern/habit for a person or the user.",
                                "behavior": "NON_BLOCKING",
                                "parameters": {
                                    "type": "OBJECT",
                                    "properties": {
                                        "subject": {"type": "STRING", "description": "Person alias/name or 'user'"},
                                        "description": {"type": "STRING", "description": "Pattern description"},
                                        "confidence_delta": {"type": "NUMBER", "description": "Confidence change (default 0.15)"},
                                    },
                                    "required": ["subject", "description"],
                                },
                            },
                        ]
                    }],
                    "inputAudioTranscription": {},
                    "outputAudioTranscription": {},
                }
            }

            try:
                async with websockets.connect(gemini_ws_url, max_size=None) as gws:
                    await gws.send(json.dumps(setup_msg))
                    first_raw = await asyncio.wait_for(gws.recv(), timeout=15.0)
                    first_msg = json.loads(first_raw)
                    if "error" in first_msg:
                        await ws.send_json({"type": "error", "detail": str(first_msg["error"])})
                        await ws.close(code=1011)
                        return

                    await ws.send_json({"type": "ready", "mode": "gemini-live", "model": model})

                    ctx_summary = mem.build_context_summary()
                    if ctx_summary:
                        await gws.send(json.dumps({
                            "clientContent": {
                                "turns": [{
                                    "role": "user",
                                    "parts": [{"text": f"[Memory & Conversation Continuity Loaded]:\n{ctx_summary}\n[Continue naturally from where we left off without repeating all of this out loud.]"}],
                                }],
                                "turnComplete": False,
                            }
                        }))

                    last_out_buf = []
                    last_in_buf = []
                    followup_task: Optional[asyncio.Task] = None
                    scheduled_tasks: list[asyncio.Task] = []
                    last_activity_ts = _time.monotonic()
                    last_wake_ts = 0.0
                    recent_in_buf = ""

                    async def _nudge_followup(delay_s: float = 2.2, prompt_txt: Optional[str] = None):
                        await asyncio.sleep(delay_s)
                        txt = prompt_txt or "[System: Fresh camera frames arrived. Follow up immediately on what you were checking, or state briefly what you see now.]"
                        try:
                            await gws.send(json.dumps({
                                "clientContent": {
                                    "turns": [{
                                        "role": "user",
                                        "parts": [{"text": txt}],
                                    }],
                                    "turnComplete": True,
                                }
                            }))
                        except Exception:
                            pass

                    async def _proactive_loop():
                        nonlocal last_activity_ts
                        if proactive_sec <= 0:
                            return
                        while True:
                            await asyncio.sleep(5)
                            if (_time.monotonic() - last_activity_ts) >= proactive_sec:
                                last_activity_ts = _time.monotonic()
                                try:
                                    await gws.send(json.dumps({
                                        "clientContent": {
                                            "turns": [{
                                                "role": "user",
                                                "parts": [{"text": "[Ambient Check-In: Look at the latest camera frame. If you notice something helpful, a hazard, or a tip for what the user is working on, chime in concisely in 1 sentence. Otherwise say nothing or give a tiny status.]"}],
                                            }],
                                            "turnComplete": True,
                                        }
                                    }))
                                except Exception:
                                    break

                    async def _upstream():
                        try:
                            while True:
                                msg = await ws.receive()
                                if msg.get("type") == "websocket.disconnect":
                                    break
                                if msg.get("bytes") is not None:
                                    b64 = base64.b64encode(msg["bytes"]).decode("ascii")
                                    await gws.send(json.dumps({
                                        "realtimeInput": {
                                            "audio": {"mimeType": "audio/pcm;rate=16000", "data": b64}
                                        }
                                    }))
                                elif msg.get("text") is not None:
                                    data = json.loads(msg["text"])
                                    mtype = data.get("type")
                                    if mtype == "audio" and data.get("data"):
                                        await gws.send(json.dumps({
                                            "realtimeInput": {
                                                "audio": {"mimeType": "audio/pcm;rate=16000", "data": data["data"]}
                                            }
                                        }))
                                    elif mtype == "video" and data.get("data"):
                                        await gws.send(json.dumps({
                                            "realtimeInput": {
                                                "video": {"mimeType": "image/jpeg", "data": data["data"]}
                                            }
                                        }))
                                    elif mtype == "text" and data.get("text"):
                                        await gws.send(json.dumps({
                                            "realtimeInput": {"text": data["text"]}
                                        }))
                                    elif mtype == "sync_memory" and isinstance(data.get("data"), dict):
                                        mem.import_snapshot(data["data"])
                                        await memory_vol.commit.aio()
                                        ctx = mem.build_context_summary()
                                        if ctx:
                                            await gws.send(json.dumps({
                                                "clientContent": {
                                                    "turns": [{
                                                        "role": "user",
                                                        "parts": [{"text": f"[Synced Headband SD Memory]:\n{ctx}"}],
                                                    }],
                                                    "turnComplete": False,
                                                }
                                            }))
                        except (WebSocketDisconnect, RuntimeError):
                            pass

                    async def _downstream():
                        nonlocal followup_task, last_activity_ts, last_wake_ts, recent_in_buf
                        import re as _re
                        async for raw in gws:
                            resp = json.loads(raw)
                            # Handle AI-scheduled timer & autonomous memory tool calls
                            tc = resp.get("toolCall") or {}
                            if tc.get("functionCalls"):
                                fn_resps = []
                                mem_dirty = False
                                for fc in tc["functionCalls"]:
                                    fname = fc.get("name")
                                    args = fc.get("args") or {}
                                    if fname == "schedule_check":
                                        sec = max(2, min(120, int(args.get("seconds", 5))))
                                        reason = str(args.get("reason", "check progress"))
                                        scheduled_tasks.append(asyncio.create_task(
                                            _nudge_followup(sec, f"[Scheduled Timer ({sec}s) Fired: {reason}. Inspect the latest camera frame and respond now.]")
                                        ))
                                        fn_resps.append({
                                            "id": fc.get("id"),
                                            "name": fname,
                                            "response": {"status": "scheduled", "seconds": sec},
                                        })
                                    elif fname == "remember_person":
                                        res = mem.remember_person(
                                            alias_or_name=str(args.get("alias_or_name", "")),
                                            visual_description=str(args.get("visual_description", "")),
                                            real_name=str(args.get("real_name", "")),
                                            relation=str(args.get("relation", "")),
                                            voice_profile=str(args.get("voice_profile", "")),
                                            notes=str(args.get("notes", "")),
                                            activity=str(args.get("activity", "")),
                                        )
                                        mem_dirty = True
                                        fn_resps.append({"id": fc.get("id"), "name": fname, "response": res})
                                    elif fname == "log_observation":
                                        res = mem.log_observation(
                                            subject=str(args.get("subject", "environment")),
                                            summary=str(args.get("summary", "")),
                                            activity=str(args.get("activity", "")),
                                            pattern_note=str(args.get("pattern_note", "")),
                                        )
                                        mem_dirty = True
                                        fn_resps.append({"id": fc.get("id"), "name": fname, "response": res})
                                    elif fname == "recall_memory":
                                        res = mem.recall(str(args.get("query", "")))
                                        fn_resps.append({"id": fc.get("id"), "name": fname, "response": res})
                                    elif fname == "update_pattern":
                                        res = mem.update_pattern(
                                            subject=str(args.get("subject", "user")),
                                            description=str(args.get("description", "")),
                                            confidence_delta=float(args.get("confidence_delta", 0.15)),
                                        )
                                        mem_dirty = True
                                        fn_resps.append({"id": fc.get("id"), "name": fname, "response": res})
                                if mem_dirty:
                                    try:
                                        await memory_vol.commit.aio()
                                    except Exception:
                                        pass
                                if fn_resps:
                                    await gws.send(json.dumps({"toolResponse": {"functionResponses": fn_resps}}))

                            sc = resp.get("serverContent") or {}
                            if sc.get("interrupted"):
                                if followup_task and not followup_task.done():
                                    followup_task.cancel()
                                last_out_buf.clear()
                                last_activity_ts = _time.monotonic()
                                await ws.send_json({"type": "interrupted"})
                            in_tr = (sc.get("inputTranscription") or {}).get("text")
                            if in_tr:
                                if followup_task and not followup_task.done():
                                    followup_task.cancel()
                                last_activity_ts = _time.monotonic()
                                last_in_buf.append(in_tr)
                                recent_in_buf = (recent_in_buf + " " + in_tr)[-120:]
                                norm_in = _re.sub(r"[^a-z\s]", " ", recent_in_buf.lower())
                                norm_in = _re.sub(r"\s+", " ", norm_in).strip()
                                words = norm_in.split()
                                if "bravo" in words and (_time.monotonic() - last_wake_ts) > 2.0:
                                    last_wake_ts = _time.monotonic()
                                    recent_in_buf = ""
                                    await ws.send_json({"type": "wake_word", "word": "bravo", "action": "stop"})
                                elif any(k in words for k in ("alpha", "alfa")) and (_time.monotonic() - last_wake_ts) > 3.0:
                                    last_wake_ts = _time.monotonic()
                                    recent_in_buf = ""
                                    await ws.send_json({"type": "wake_word", "word": "alpha", "action": "start"})
                                await ws.send_json({"type": "transcript_in", "text": in_tr})
                            out_tr = (sc.get("outputTranscription") or {}).get("text")
                            if out_tr:
                                last_activity_ts = _time.monotonic()
                                last_out_buf.append(out_tr)
                                await ws.send_json({"type": "transcript_out", "text": out_tr})
                            mt = sc.get("modelTurn") or {}
                            for part in mt.get("parts") or []:
                                inline = part.get("inlineData") or {}
                                b64_audio = inline.get("data")
                                if b64_audio:
                                    last_activity_ts = _time.monotonic()
                                    await ws.send_bytes(base64.b64decode(b64_audio))
                            if sc.get("turnComplete"):
                                last_activity_ts = _time.monotonic()
                                full_in = "".join(last_in_buf).strip()
                                last_in_buf.clear()
                                full_out_raw = "".join(last_out_buf).strip()
                                full_out = full_out_raw.lower()
                                last_out_buf.clear()
                                if full_in:
                                    mem.save_turn("user", full_in)
                                if full_out_raw:
                                    mem.save_turn("assistant", full_out_raw)
                                if full_in or full_out_raw:
                                    try:
                                        await memory_vol.commit.aio()
                                    except Exception:
                                        pass
                                stall_cues = ("let you know", "soon as", "keep watching", "one moment", "hold on", "check again", "can identify")
                                if any(c in full_out for c in stall_cues):
                                    if followup_task and not followup_task.done():
                                        followup_task.cancel()
                                    followup_task = asyncio.create_task(_nudge_followup())
                                await ws.send_json({"type": "turn_complete"})

                    up_task = asyncio.create_task(_upstream())
                    down_task = asyncio.create_task(_downstream())
                    pro_task = asyncio.create_task(_proactive_loop())
                    gateway_self.active_live_tasks = [up_task, down_task, pro_task]
                    _, pending = await asyncio.wait(
                        {up_task, down_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    if not pro_task.done():
                        pro_task.cancel()
                    for st in scheduled_tasks:
                        if not st.done():
                            st.cancel()
            except (WebSocketDisconnect, asyncio.CancelledError):
                pass
            except Exception as exc:
                try:
                    await ws.send_json({"type": "error", "detail": str(exc)})
                except Exception:
                    pass

        # -------------------------------------------------------------------
        # Option 2: Self-Hosted Full-Duplex (VAD + Whisper + AlphaLLM + TTS)
        # -------------------------------------------------------------------
        @api.websocket("/ws/local-live")
        async def ws_local_live(ws: WebSocket):
            await ws.accept()
            await _claim_active_session(ws)
            await ws.send_json({"type": "ready", "mode": "local-live"})

            latest_jpeg_b64: Optional[str] = None
            history: list[dict] = []
            speech_buf = bytearray()
            in_speech = False
            silence_chunks = 0
            rms_threshold = float(ws.query_params.get("vad_rms") or 450.0)
            active_turn_task: Optional[asyncio.Task] = None

            async def _run_turn(pcm_bytes: bytes, img_b64: Optional[str]):
                try:
                    text = await AlphaStrapVoiceWorker().transcribe.remote.aio(pcm_bytes)
                    if not text:
                        return
                    await ws.send_json({"type": "transcript_in", "text": text})

                    if img_b64:
                        user_content = [
                            {"type": "text", "text": text},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                        ]
                    else:
                        user_content = text

                    msgs = [*history[-8:], {"role": "user", "content": user_content}]
                    resp = await AlphaLLMService().complete_chat.remote.aio(
                        {"messages": msgs, "max_tokens": 220, "temperature": 0.7}
                    )
                    reply = (
                        resp.get("choices", [{}])[0]
                        .get("message", {})
                        .get("content", "")
                        .strip()
                    )
                    if not reply:
                        return
                    history.append({"role": "user", "content": text})
                    history.append({"role": "assistant", "content": reply})

                    await ws.send_json({"type": "transcript_out", "text": reply})
                    mp3 = await AlphaStrapVoiceWorker().synthesize.remote.aio(reply)
                    if mp3:
                        await ws.send_bytes(mp3)
                    await ws.send_json({"type": "turn_complete"})
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await ws.send_json({"type": "error", "detail": str(exc)})

            async def _handle_pcm(pcm: bytes):
                nonlocal in_speech, silence_chunks, active_turn_task
                rms = _pcm16_rms(pcm)
                if rms >= rms_threshold:
                    if not in_speech:
                        in_speech = True
                        if active_turn_task and not active_turn_task.done():
                            active_turn_task.cancel()
                            await ws.send_json({"type": "interrupted"})
                    silence_chunks = 0
                    speech_buf.extend(pcm)
                elif in_speech:
                    speech_buf.extend(pcm)
                    silence_chunks += 1
                    # ~0.7s silence (assuming ~100ms chunks -> 7 chunks)
                    if silence_chunks >= 7:
                        utterance = bytes(speech_buf)
                        speech_buf.clear()
                        in_speech = False
                        silence_chunks = 0
                        if len(utterance) >= 6400:  # >= 0.2s at 16kHz 16-bit
                            active_turn_task = asyncio.create_task(
                                _run_turn(utterance, latest_jpeg_b64)
                            )

            try:
                while True:
                    msg = await ws.receive()
                    if msg.get("bytes") is not None:
                        await _handle_pcm(msg["bytes"])
                    elif msg.get("text") is not None:
                        data = json.loads(msg["text"])
                        mtype = data.get("type")
                        if mtype == "video" and data.get("data"):
                            latest_jpeg_b64 = data["data"]
                        elif mtype == "audio" and data.get("data"):
                            await _handle_pcm(base64.b64decode(data["data"]))
                        elif mtype == "text" and data.get("text"):
                            if active_turn_task and not active_turn_task.done():
                                active_turn_task.cancel()
                            pcm_fake = b""
                            # Direct text turn bypassing STT
                            async def _text_turn(q: str):
                                msgs = [*history[-8:], {"role": "user", "content": q}]
                                resp = await AlphaLLMService().complete_chat.remote.aio(
                                    {"messages": msgs, "max_tokens": 220, "temperature": 0.7}
                                )
                                reply = resp.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
                                if reply:
                                    history.append({"role": "user", "content": q})
                                    history.append({"role": "assistant", "content": reply})
                                    await ws.send_json({"type": "transcript_out", "text": reply})
                                    mp3 = await AlphaStrapVoiceWorker().synthesize.remote.aio(reply)
                                    if mp3:
                                        await ws.send_bytes(mp3)
                                    await ws.send_json({"type": "turn_complete"})
                            active_turn_task = asyncio.create_task(_text_turn(data["text"]))
            except WebSocketDisconnect:
                if active_turn_task and not active_turn_task.done():
                    active_turn_task.cancel()

        return api
