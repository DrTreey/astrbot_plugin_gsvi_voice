"""GSVI-compatible shim in front of GPT-SoVITS api_v2 (CPU fork).

AstrBot's gsvi plugin posts to  POST {api_base}/infer_single
with {dl_url, version, model_name, prompt_text_lang, emotion, text, text_lang}
and expects {"msg": "合成成功", "audio_url": "..."} then GETs audio_url.

Character registry: /cfg/characters.json
{
  "firefly": {
    "label": "流萤（崩坏：星穹铁道）",
    "gpt_ckpt": "/characters/firefly/firefly-e15.ckpt",
    "sovits_pth": "/characters/firefly/firefly_e8_s3680.pth",
    "ref_audio": "/characters/firefly/sample_1.wav",
    "prompt_text": "参考音频里说的那句话",
    "prompt_lang": "zh",
    "text_lang": "zh",
    "speed_factor": 1.0
  }
}

Endpoints
- POST /infer_single                -> synthesize one line
- GET  /health                     -> liveness + auth flag
- GET  /characters                 -> registry with per-character ready flags
- POST /characters/{name}/ref      -> upload reference audio (JSON base64)
- POST /characters/{name}/meta     -> update prompt_text / prompt_lang / label

Security: set GSVI_TOKEN to require X-Shim-Token on every route except /health.
Concurrency: fine-tuning weights are process-global, so synthesis is serialized
behind a single lock; otherwise two voices can interleave and produce a mix.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import uuid
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

GSV_API = os.environ.get("GSV_API", "http://127.0.0.1:9880").rstrip("/")
CHAR_CFG = Path(os.environ.get("CHAR_CFG", "/cfg/characters.json"))
CHAR_DIR = Path(os.environ.get("CHAR_DIR", "/characters"))
OUT_DIR = Path(os.environ.get("OUT_DIR", "/data/out"))
DEFAULT_CHAR = os.environ.get("DEFAULT_CHAR", "default")


def _read_token() -> str:
    env = os.environ.get("GSVI_TOKEN", "").strip()
    if env:
        return env
    token_file = Path(os.environ.get("GSVI_TOKEN_FILE", "/cfg/shim_token.txt"))
    try:
        return token_file.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


TOKEN = _read_token()
KEEP_AUDIO = int(os.environ.get("KEEP_AUDIO", "200"))
MAX_REF_BYTES = int(os.environ.get("MAX_REF_BYTES", str(40 * 1024 * 1024)))

OUT_DIR.mkdir(parents=True, exist_ok=True)
CHAR_DIR.mkdir(parents=True, exist_ok=True)

LANG_MAP = {
    "中文": "zh", "汉语": "zh", "zh": "zh",
    "英文": "en", "英语": "en", "en": "en",
    "日文": "ja", "日语": "ja", "ja": "ja",
    "韩文": "ko", "韩语": "ko", "ko": "ko",
    "粤语": "yue", "yue": "yue",
    "中英混合": "zh", "多语种混合": "zh",
}

app = FastAPI(title="GSVI shim (GPT-SoVITS CPU)")
app.mount("/audio", StaticFiles(directory=str(OUT_DIR)), name="audio")

_loaded: dict[str, str | None] = {"gpt": None, "sovits": None}
_INFER_LOCK = asyncio.Lock()
_CFG_LOCK = asyncio.Lock()


@app.middleware("http")
async def require_token(request: Request, call_next):
    if TOKEN and request.url.path != "/health":
        given = request.headers.get("x-shim-token") or request.query_params.get("token") or ""
        if given != TOKEN:
            return JSONResponse({"ok": False, "msg": "令牌不对"}, status_code=401)
    return await call_next(request)


def load_chars() -> dict:
    if not CHAR_CFG.exists():
        return {}
    try:
        data = json.loads(CHAR_CFG.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_chars(chars: dict) -> None:
    CHAR_CFG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CHAR_CFG.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(chars, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CHAR_CFG)


def char_ready(char: dict) -> tuple[bool, list[str]]:
    missing: list[str] = []
    for key in ("gpt_ckpt", "sovits_pth", "ref_audio"):
        val = char.get(key)
        if not val:
            missing.append(key)
        elif not Path(val).exists():
            missing.append(f"{key}:{val}")
    if not str(char.get("prompt_text") or "").strip():
        missing.append("prompt_text")
    return (not missing), missing


def pick_char(name: str) -> tuple[str, dict] | tuple[None, None]:
    chars = load_chars()
    if not chars:
        return None, None
    if name in chars:
        return name, chars[name]
    if DEFAULT_CHAR in chars:
        return DEFAULT_CHAR, chars[DEFAULT_CHAR]
    first = next(iter(chars))
    return first, chars[first]


async def ensure_weights(client: httpx.AsyncClient, char: dict) -> None:
    gpt = char.get("gpt_ckpt")
    if gpt and _loaded["gpt"] != gpt:
        r = await client.get(f"{GSV_API}/set_gpt_weights", params={"weights_path": gpt}, timeout=300)
        if r.status_code != 200:
            raise RuntimeError(f"set_gpt_weights failed: {r.status_code} {r.text[:200]}")
        _loaded["gpt"] = gpt
    sovits = char.get("sovits_pth")
    if sovits and _loaded["sovits"] != sovits:
        r = await client.get(f"{GSV_API}/set_sovits_weights", params={"weights_path": sovits}, timeout=300)
        if r.status_code != 200:
            raise RuntimeError(f"set_sovits_weights failed: {r.status_code} {r.text[:200]}")
        _loaded["sovits"] = sovits


def trim_audio_dir() -> None:
    try:
        files = sorted(OUT_DIR.glob("*.wav"), key=lambda p: p.stat().st_mtime)
        for old in files[:-KEEP_AUDIO]:
            old.unlink(missing_ok=True)
    except Exception:
        pass


@app.get("/health")
async def health():
    chars = load_chars()
    return {
        "ok": True,
        "api_v2": GSV_API,
        "characters": list(chars),
        "default": DEFAULT_CHAR,
        "ready": bool(chars),
        "loaded": _loaded,
        "auth": bool(TOKEN),
        "hint": "" if chars else f"缺少音色配置 {CHAR_CFG}",
    }


@app.get("/characters")
async def characters():
    chars = load_chars()
    out = {}
    for name, meta in chars.items():
        ok, missing = char_ready(meta)
        item = dict(meta)
        item["ready"] = ok
        item["missing"] = missing
        out[name] = item
    return {"default": DEFAULT_CHAR, "characters": out}


@app.post("/characters/{name}/ref")
async def upload_ref(name: str, request: Request):
    """Upload reference audio as JSON (no python-multipart needed).

    body: {"filename": "ref.wav", "data_b64": "...", "prompt_text": "...", "prompt_lang": "zh"}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求体不是 JSON"}, status_code=400)

    chars = load_chars()
    if name not in chars:
        return JSONResponse({"ok": False, "msg": f"没有音色 {name}"}, status_code=404)

    suffix = Path(str(body.get("filename") or "ref.wav")).suffix.lower() or ".wav"
    if suffix not in {".wav", ".mp3", ".m4a", ".flac", ".ogg"}:
        return JSONResponse({"ok": False, "msg": f"不支持的格式 {suffix}"}, status_code=400)

    raw = str(body.get("data_b64") or "")
    if len(raw) > MAX_REF_BYTES * 4 // 3 + 1024:
        return JSONResponse({"ok": False, "msg": "文件太大"}, status_code=413)
    try:
        data = base64.b64decode(raw, validate=False)
    except Exception:
        return JSONResponse({"ok": False, "msg": "base64 解码失败"}, status_code=400)
    if len(data) < 1000:
        return JSONResponse({"ok": False, "msg": "文件太小，可能不是音频"}, status_code=400)

    target_dir = CHAR_DIR / name
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"ref{suffix}"
    target.write_bytes(data)

    async with _CFG_LOCK:
        chars = load_chars()
        if name not in chars:
            return JSONResponse({"ok": False, "msg": f"没有音色 {name}"}, status_code=404)
        chars[name]["ref_audio"] = str(target)
        if "prompt_text" in body:
            chars[name]["prompt_text"] = str(body.get("prompt_text") or "")
        elif not chars[name].get("prompt_text"):
            chars[name]["prompt_text"] = ""
        prompt_lang = str(body.get("prompt_lang") or "").strip()
        if prompt_lang:
            chars[name]["prompt_lang"] = LANG_MAP.get(prompt_lang, prompt_lang)
        save_chars(chars)
        meta = dict(chars[name])

    ok, missing = char_ready(meta)
    return {
        "ok": True,
        "msg": f"参考音频已更新（{len(data) // 1024} KB）",
        "characters": {name: {**meta, "ready": ok, "missing": missing}},
    }


@app.post("/characters/{name}/meta")
async def update_meta(name: str, request: Request):
    """Update text fields (prompt_text / prompt_lang / label) without touching the audio."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "请求体不是 JSON"}, status_code=400)

    async with _CFG_LOCK:
        chars = load_chars()
        if name not in chars:
            return JSONResponse({"ok": False, "msg": f"没有音色 {name}"}, status_code=404)

        saved = {}
        for key in ("prompt_text", "prompt_lang", "label"):
            if key in body and body[key] is not None:
                value = str(body[key])
                if key == "prompt_lang":
                    value = LANG_MAP.get(value, value)
                chars[name][key] = value
                saved[key] = value
        if not saved:
            return JSONResponse({"ok": False, "msg": "没有可保存的字段"}, status_code=400)

        save_chars(chars)
        meta = dict(chars[name])

    ok, missing = char_ready(meta)
    return {
        "ok": True,
        "msg": "已保存",
        "saved": saved,
        "characters": {name: {**meta, "ready": ok, "missing": missing}},
    }


@app.post("/infer_single")
async def infer_single(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"msg": "请求体不是 JSON", "audio_url": ""})

    text = (body.get("text") or "").strip()
    if not text:
        return JSONResponse({"msg": "文本为空", "audio_url": ""})

    name = body.get("model_name") or DEFAULT_CHAR
    used, char = pick_char(name)
    if not char:
        return JSONResponse({"msg": f"没有可用音色：{CHAR_CFG} 里还没有配置", "audio_url": ""})

    ok, missing = char_ready(char)
    if not ok:
        return JSONResponse({"msg": f"音色 {used} 还没准备好：缺少 {', '.join(missing)}", "audio_url": ""})

    lang = LANG_MAP.get(str(body.get("text_lang") or char.get("text_lang") or "中文"), "zh")
    prompt_lang = char.get("prompt_lang") or LANG_MAP.get(str(body.get("prompt_text_lang") or "中文"), lang)
    payload = {
        "text": text,
        "text_lang": lang,
        "ref_audio_path": char.get("ref_audio"),
        "prompt_text": char.get("prompt_text", ""),
        "prompt_lang": prompt_lang,
        "text_split_method": char.get("text_split_method", "cut5"),
        "batch_size": 1,
        "speed_factor": float(char.get("speed_factor", 1.0)),
        "media_type": "wav",
        "streaming_mode": False,
    }

    async with _INFER_LOCK:
        try:
            async with httpx.AsyncClient(timeout=900) as client:
                await ensure_weights(client, char)
                resp = await client.post(f"{GSV_API}/tts", json=payload)
        except Exception as e:
            _loaded["gpt"] = None
            _loaded["sovits"] = None
            return JSONResponse({"msg": f"调用推理服务出错：{e}", "audio_url": ""})

    if resp.status_code != 200:
        return JSONResponse({"msg": f"合成失败 {resp.status_code}: {resp.text[:300]}", "audio_url": ""})
    if not resp.content or len(resp.content) < 200:
        return JSONResponse({"msg": "合成返回空音频", "audio_url": ""})

    filename = f"{uuid.uuid4().hex}.wav"
    (OUT_DIR / filename).write_bytes(resp.content)
    trim_audio_dir()
    base = str(body.get("dl_url") or "").rstrip("/")
    if not base:
        base = str(request.base_url).rstrip("/")
    return {"msg": "合成成功", "audio_url": f"{base}/audio/{filename}", "character": used, "chars": len(text)}


if __name__ == "__main__":
    if not TOKEN:
        print("[shim] 警告：GSVI_TOKEN 未设置，8010 端口对能访问到它的人完全开放", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("SHIM_PORT", "8000")), log_level="info")
