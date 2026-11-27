"""astrbot_plugin_gsvi_voice

把 AstrBot 的文本回复转成 GPT-SoVITS（GSVI 兼容 shim）角色的语音。

设计原则：
- 地址、音色、概率、字数、范围都放在 _conf_schema.json（WebUI 可改），逻辑里不写死。
- 合成失败、超时、shim 不可达一律回落纯文字，绝不吞消息、不卡回复。
- 只在原位置把 Plain 换成文字+语音，图片、At 等组件保持原有顺序。
"""

from __future__ import annotations

import asyncio
import base64
import random
import subprocess
import time
import uuid
from pathlib import Path

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain, Record
from astrbot.api.star import Context, Star, StarTools, register

try:  # 老版本 AstrBot 没有插件网页 API，降级成「只有聊天指令」而不是加载失败
    from astrbot.api.web import request as web_request
except Exception:  # pragma: no cover
    web_request = None

PLUGIN_NAME = "astrbot_plugin_gsvi_voice"
PAGE_PREFIX = f"/{PLUGIN_NAME}/page"
KEEP_WAV_FILES = 60
KEEP_UPLOAD_FILES = 20
VOICE_KEYS = {
    "enabled", "probability", "scope", "voice_only", "min_chars", "max_chars",
    "character", "fallback_character",
}
REF_SUFFIXES = {".wav", ".mp3", ".m4a", ".flac", ".ogg"}
MAX_UPLOAD_BYTES = 40 * 1024 * 1024
MAX_PREVIEW_CHARS = 300
SKIP_EXTRA = "gsvi_voice_skip"

BOUNDS = {
    "probability": (0.0, 1.0),
    "min_chars": (1, 200),
    "max_chars": (1, 1000),
    "timeout_seconds": (5, 300),
}


@register(
    PLUGIN_NAME,
    "Tree",
    "GPT-SoVITS(GSVI) 语音：让回复用角色音色说出来",
    "1.3.0",
)
class GSVIVoicePlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.cfg = config
        self.data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.voice_dir = self.data_dir / "voice"
        self.upload_dir = self.data_dir / "upload"
        self.voice_dir.mkdir(parents=True, exist_ok=True)
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        # shim 内部是单模型串行，这里限 2 并发只为重叠网络等待
        self._sem = asyncio.Semaphore(2)
        self.stats = {"ok": 0, "fail": 0, "skip": 0}
        self._last_msg = ""
        self._last_log_ts = 0.0
        self._ready_cache: dict | None = None
        self._ready_cache_ts = 0.0
        self._last_switch_note_ts = 0.0
        self._last_used = ""
        self._down_until = 0.0
        self._session: aiohttp.ClientSession | None = None

    # ---------------- 配置（全部做类型兜底，坏值不会让钩子抛错） ----------------
    def _cfg(self, key: str, default=None):
        try:
            if self.cfg is None:
                return default
            val = self.cfg.get(key, default)
            return default if val is None else val
        except Exception:
            return default

    def _cfg_bool(self, key: str, default: bool) -> bool:
        val = self._cfg(key, default)
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on", "开")
        return default

    def _cfg_num(self, key: str, default, cast=int):
        val = self._cfg(key, default)
        try:
            num = cast(val)
        except (TypeError, ValueError):
            return default
        low, high = BOUNDS.get(key, (None, None))
        if low is not None:
            num = max(low, min(high, num))
        return num

    def _cfg_str(self, key: str, default: str = "") -> str:
        val = self._cfg(key, default)
        return default if val is None else str(val)

    @property
    def api_base(self) -> str:
        return self._cfg_str("api_base", "http://192.168.65.254:8010").rstrip("/")

    @property
    def _token(self) -> str:
        return self._cfg_str("api_token", "").strip()

    def _headers(self) -> dict:
        return {"X-Shim-Token": self._token} if self._token else {}

    # ---------------- 生命周期 ----------------
    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def initialize(self):
        base = self.api_base
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=8, connect=3)
            ) as session:
                async with session.get(f"{base}/health", headers=self._headers()) as resp:
                    data = await resp.json(content_type=None)
            chars = data.get("characters") or []
            logger.info(
                f"[gsvi_voice] shim {base} ready={data.get('ready')} auth={data.get('auth')} "
                f"音色={chars} 默认={data.get('default')} 上限概率={self._cfg('probability', 0.35)}"
            )
            if self._token and not data.get("auth"):
                logger.warning("[gsvi_voice] 插件配了 api_token，但 shim 没设 GSVI_TOKEN，令牌不会生效")
            if not chars:
                logger.info(
                    "[gsvi_voice] 还没有音色：把 .ckpt/.pth 放进 /characters 并写 /cfg/characters.json 后自动可用"
                )
        except Exception as e:
            logger.warning(f"[gsvi_voice] 连不上 shim {base}：{e}（聊天会回落纯文字）")
        self._register_pages()

    def _register_pages(self) -> None:
        """把音色管理页的后端接口挂到 WebUI（/api/plug/<plugin>/page/*）。"""
        register_api = getattr(self.context, "register_web_api", None)
        if not callable(register_api):
            logger.warning("[gsvi_voice] 当前 AstrBot 不支持插件网页接口，跳过音色页")
            return
        routes = [
            ("voices", self.page_voices, ["GET"], "音色列表与当前配置"),
            ("switch", self.page_switch, ["POST"], "切换当前音色"),
            ("preview", self.page_preview, ["POST"], "用指定音色试听一句"),
            ("ref", self.page_ref, ["POST"], "上传参考音频"),
            ("meta", self.page_meta, ["POST"], "保存参考文本等信息"),
            ("config", self.page_config, ["POST"], "修改语音开关/概率等"),
        ]
        ok = 0
        for path, handler, methods, desc in routes:
            try:
                register_api(f"{PAGE_PREFIX}/{path}", handler, methods, desc)
                ok += 1
            except Exception as e:
                logger.warning(f"[gsvi_voice] 注册 {path} 失败：{e}")
        logger.info(f"[gsvi_voice] 音色页接口已注册 {ok}/{len(routes)} 个")

    async def terminate(self):
        if self._session is not None and not self._session.closed:
            await self._session.close()
        logger.info(f"[gsvi_voice] 停止，统计 {self.stats}")

    # ---------------- 主钩子 ----------------
    @filter.on_decorating_result(priority=120)
    async def decorate_voice(self, event: AstrMessageEvent):
        try:
            if event.get_extra(SKIP_EXTRA):
                return
            if not self._cfg_bool("enabled", True):
                return
            if time.time() < self._down_until:
                self.stats["skip"] += 1
                return
            result = event.get_result()
            if result is None or not result.chain:
                return

            text = "".join(
                c.text for c in result.chain if isinstance(c, Plain) and getattr(c, "text", None)
            ).strip()
            if not text or not self._gate(event, text, result):
                return

            path = await self._synthesize(text)
            if not path:
                return
            self._apply(result, text, path)
        except Exception as e:  # 钩子绝不让回复挂掉
            logger.error(f"[gsvi_voice] 装饰结果时出错，按纯文字发送：{e}")

    def _gate(self, event: AstrMessageEvent, text: str, result) -> bool:
        try:
            if any(isinstance(c, Record) for c in result.chain):
                return self._skip()
            if text.startswith("/") or text.startswith("／"):
                return self._skip()

            min_chars = self._cfg_num("min_chars", 2)
            max_chars = self._cfg_num("max_chars", 120)
            if max_chars < min_chars:
                min_chars, max_chars = 1, max(1, max_chars)
            if len(text) < min_chars or len(text) > max_chars:
                return self._skip()

            scope = self._cfg_str("scope", "private").lower()
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            is_private = "FriendMessage" in umo or "PrivateMessage" in umo
            if scope == "private" and not is_private:
                return self._skip()
            if scope == "group" and is_private:
                return self._skip()

            prob = self._cfg_num("probability", 0.35, float)
            if prob < 1.0 and random.random() > prob:
                return self._skip()
            return True
        except Exception as e:
            logger.debug(f"[gsvi_voice] 跳过判定异常，按不发送处理：{e}")
            return False

    def _skip(self) -> bool:
        self.stats["skip"] += 1
        return False

    def _apply(self, result, text: str, path: Path) -> None:
        """就地替换：第一个 Plain 变成文字，语音插在最后一个 Plain 之后，其余组件位置不动。"""
        chain = list(result.chain)
        plain_idx = [i for i, c in enumerate(chain) if isinstance(c, Plain)]
        if not plain_idx:
            return
        voice = Record(file=str(path), url=str(path), text=text)
        first = plain_idx[0]
        if self._cfg_bool("voice_only", False):
            chain[first] = voice
            for idx in reversed(plain_idx[1:]):
                chain.pop(idx)
        else:
            chain[first] = Plain(text=text)
            insert_at = plain_idx[-1] + 1
            for idx in reversed(plain_idx[1:]):
                chain.pop(idx)
                insert_at -= 1
            chain.insert(min(insert_at, len(chain)), voice)
        result.chain = chain

    # ---------------- 合成 ----------------
    async def _synthesize(self, text: str, character: str | None = None) -> Path | None:
        base = self.api_base
        want = str(character or self._cfg_str("character", "default") or "default")
        mapping = await self._ready_map()
        if mapping is None:  # shim 连不上：直接放弃，不干等
            self._note_down(f"shim 不可达（{base}）")
            self._fail("shim 不可达")
            return None
        if not mapping:
            self._fail("没有可用音色（全部缺权重或参考音频）")
            return None
        picked = await self._pick_ready(want, mapping)
        if picked is None:
            self._fail("没有可用音色（全部缺权重或参考音频）")
            return None
        if picked != want:
            now = time.time()
            if now - self._last_switch_note_ts > 300:
                self._last_switch_note_ts = now
                logger.info(f"[gsvi_voice] 音色 {want} 未就绪，本次改用 {picked}")

        payload = {
            "dl_url": self._cfg_str("dl_url", ""),
            "version": self._cfg_str("version", "v2ProPlus"),
            "model_name": picked,
            "prompt_text_lang": self._cfg_str("prompt_text_lang", "中文"),
            "emotion": self._cfg_str("emotion", ""),
            "text": text,
            "text_lang": self._cfg_str("text_lang", "中文"),
        }
        timeout = self._cfg_num("timeout_seconds", 90)
        for attempt in range(2):
            payload["model_name"] = picked
            async with self._sem:
                try:
                    session = await self._get_session()
                    cli_timeout = aiohttp.ClientTimeout(
                        total=timeout, connect=3, sock_read=timeout
                    )
                    async with session.post(
                        f"{base}/infer_single", json=payload,
                        headers=self._headers(), timeout=cli_timeout,
                    ) as resp:
                        data = await resp.json(content_type=None)
                    if not isinstance(data, dict) or data.get("msg") != "合成成功":
                        msg = str(data)[:200]
                        if "还没准备好" in msg and attempt == 0:
                            self._ready_cache_ts = 0.0
                            await self._ready_map(refresh=True)
                            nxt = await self._pick_ready(picked, self._ready_cache or {})
                            if nxt and nxt != picked:
                                picked = nxt
                                continue
                        self._fail(f"shim 返回：{msg}")
                        return None
                    url = str(data.get("audio_url") or "")
                    if not url:
                        self._fail("shim 没给 audio_url")
                        return None
                    if url.startswith("/"):
                        url = base + url
                    async with session.get(
                        url, headers=self._headers(), timeout=cli_timeout
                    ) as audio_resp:
                        if audio_resp.status != 200:
                            self._fail(f"下载音频失败 HTTP {audio_resp.status}")
                            return None
                        audio = await audio_resp.read()

                    if not audio or len(audio) < 200:
                        self._fail("音频内容为空或过短")
                        return None
                    path = self.voice_dir / f"{int(time.time())}_{uuid.uuid4().hex[:8]}.wav"
                    await asyncio.to_thread(path.write_bytes, audio)
                    self.stats["ok"] += 1
                    self._last_used = picked
                    self._cleanup()
                    return path
                except (aiohttp.ClientConnectorError, aiohttp.ServerDisconnectedError) as e:
                    self._note_down(str(e))
                    self._fail(f"连不上 shim：{e}")
                    return None
                except asyncio.TimeoutError:
                    self._fail(f"合成超时（>{timeout:.0f}s）")
                    return None
                except Exception as e:
                    self._fail(f"{type(e).__name__}: {e}")
                    return None
        return None

    async def _ready_map(self, refresh: bool = False) -> dict | None:
        """音色就绪表，缓存 60 秒；None 表示 shim 连不上（区别于空表）。"""
        now = time.time()
        if not refresh and self._ready_cache is not None and now - self._ready_cache_ts < 60:
            return self._ready_cache
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=8, connect=3)
            ) as session:
                async with session.get(
                    f"{self.api_base}/characters", headers=self._headers()
                ) as resp:
                    data = await resp.json(content_type=None)
            chars = (data or {}).get("characters") or {}
            mapping = {
                str(name): bool((info or {}).get("ready"))
                for name, info in chars.items()
                if isinstance(info, dict)
            }
        except Exception:
            mapping = None
        self._ready_cache = mapping
        self._ready_cache_ts = now
        return mapping

    async def _pick_ready(self, want: str, mapping: dict) -> str | None:
        """要的音色没就绪时，退到 fallback_character 或第一个就绪的音色。"""
        if mapping.get(want):
            return want
        fallback = self._cfg_str("fallback_character", "").strip()
        if fallback and mapping.get(fallback):
            return fallback
        for name, ok in mapping.items():
            if ok:
                return name
        return None

    def _note_down(self, reason: str = "") -> None:
        self._down_until = time.time() + 30
        self._ready_cache = None
        self._ready_cache_ts = 0.0
        if reason:
            logger.debug(f"[gsvi_voice] 熔断 30 秒：{reason}")

    def _fail(self, msg: str) -> None:
        self.stats["fail"] += 1
        self._last_msg = msg
        now = time.time()
        if now - self._last_log_ts > 60:
            self._last_log_ts = now
            logger.warning(f"[gsvi_voice] 合成失败，回落文字：{msg}")

    def _cleanup(self) -> None:
        for folder, keep in ((self.voice_dir, KEEP_WAV_FILES), (self.upload_dir, KEEP_UPLOAD_FILES)):
            try:
                files = sorted(folder.glob("*"), key=lambda p: p.stat().st_mtime)
                for old in files[:-keep]:
                    old.unlink(missing_ok=True)
            except Exception:
                pass

    # ---------------- 音色页 API ----------------
    def _page_state(self) -> dict:
        return {
            "enabled": self._cfg_bool("enabled", True),
            "probability": self._cfg_num("probability", 0.35, float),
            "scope": self._cfg_str("scope", "private"),
            "voice_only": self._cfg_bool("voice_only", False),
            "max_chars": self._cfg_num("max_chars", 120),
            "character": self._cfg_str("character", "default"),
            "fallback_character": self._cfg_str("fallback_character", ""),
            "api_base": self.api_base,
            "auth": bool(self._token),
            "stats": dict(self.stats),
            "last_error": self._last_msg,
        }

    async def _shim_get(self, path: str, timeout: float = 10.0):
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout, connect=3)
        ) as session:
            async with session.get(
                f"{self.api_base}{path}", headers=self._headers()
            ) as resp:
                return await resp.json(content_type=None)

    async def _shim_post(self, path: str, payload: dict, timeout: float = 120.0):
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout, connect=3)
        ) as session:
            async with session.post(
                f"{self.api_base}{path}", json=payload, headers=self._headers()
            ) as resp:
                return await resp.json(content_type=None)

    async def _voices_payload(self) -> dict:
        chars = {}
        try:
            data = await self._shim_get("/characters")
            chars = (data or {}).get("characters") or {}
        except Exception as e:
            now = time.time()
            if now - self._last_log_ts > 60:
                self._last_log_ts = now
                logger.warning(f"[gsvi_voice] 读取音色失败：{e}")
        return {"characters": chars, **self._page_state()}

    async def page_voices(self):
        return {"status": "ok", "data": await self._voices_payload()}

    async def page_switch(self):
        body = await web_request.json(default={}) or {}
        name = str(body.get("name") or "").strip()
        if not name:
            return {"status": "error", "message": "缺少 name"}
        known = await self._voices_payload()
        names = set((known.get("characters") or {}).keys())
        if names and name not in names:
            return {"status": "error", "message": f"没有音色 {name}"}
        if not self._persist("character", name):
            return {"status": "error", "message": "保存配置失败"}
        self._ready_cache_ts = 0.0
        payload = await self._voices_payload()
        mapping = await self._ready_map(refresh=True) or {}
        if mapping and not mapping.get(name):
            payload["warn"] = f"{name} 还缺权重或参考文本，暂时会用别的音色顶替"
        return {"status": "ok", "data": payload}

    async def page_preview(self):
        body = await web_request.json(default={}) or {}
        text = str(body.get("text") or "").strip()[:MAX_PREVIEW_CHARS] or "你好呀，我是小鲸鱼。"
        name = str(body.get("name") or self._cfg_str("character", "default"))
        path = await self._synthesize(text, character=name)
        if not path:
            return {"status": "error", "message": self._last_msg or "合成失败"}
        audio = base64.b64encode(await asyncio.to_thread(path.read_bytes)).decode()
        return {
            "status": "ok",
            "data": {
                "audio": audio,
                "name": name,
                "used": self._last_used or name,
                "chars": len(text),
            },
        }

    # ---------------- 参考音频处理 ----------------
    @staticmethod
    def _probe_duration(path: Path) -> float | None:
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", str(path)],
                capture_output=True, text=True, timeout=60,
            )
            return float(out.stdout.strip().splitlines()[0])
        except Exception:
            return None

    @staticmethod
    def _speech_segments(path: Path) -> list[tuple[float, float]]:
        """用 silencedetect 反推有人声的区间（容器里有 ffmpeg）。"""
        try:
            out = subprocess.run(
                ["ffmpeg", "-hide_banner", "-v", "info", "-i", str(path),
                 "-af", "silencedetect=noise=-32dB:d=0.45", "-f", "null", "-"],
                capture_output=True, text=True, timeout=300,
            ).stderr
        except Exception:
            return []
        starts, ends = [], []
        for line in out.splitlines():
            if "silence_start:" in line:
                try:
                    starts.append(float(line.split("silence_start:")[1].split()[0]))
                except Exception:
                    pass
            elif "silence_end:" in line:
                try:
                    ends.append(float(line.split("silence_end:")[1].split()[0]))
                except Exception:
                    pass
        segs, cur = [], 0.0
        for st, en in zip(starts, ends):
            if st > cur:
                segs.append((cur, st))
            cur = max(cur, en)
        segs.append((cur, 1e9))
        return segs

    @classmethod
    def _best_window(cls, path: Path, dur: float, win: float) -> float:
        segs = cls._speech_segments(path)
        if not segs:
            return max(0.0, min(dur - win, dur / 2 - win / 2))
        best, best_cov = 0.0, -1.0
        t = 0.0
        while t + win <= dur:
            cov = sum(max(0.0, min(b, t + win) - max(a, t)) for a, b in segs)
            if cov > best_cov + 1e-6:
                best, best_cov = t, cov
            t += 0.5
        return best

    def _normalize_ref(self, src: Path) -> tuple[Path, str]:
        dur = self._probe_duration(src)
        if dur is None:
            raise RuntimeError("读不出时长，可能不是音频文件")
        if dur < 3.0:
            raise RuntimeError(f"参考音频只有 {dur:.1f} 秒，至少要 3 秒")
        start, length, note = 0.0, min(dur, 9.0), ""
        if dur > 10.0:
            start = self._best_window(src, dur, 8.0)
            length = 8.0
            note = f"原音频 {dur:.0f} 秒，已自动截取 {start:.0f}–{start + length:.0f} 秒"
        out = src.with_name(f"ref_{uuid.uuid4().hex[:8]}.wav")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{length:.2f}",
             "-i", str(src), "-ac", "1", "-ar", "32000", str(out)],
            capture_output=True, timeout=300, check=True,
        )
        return out, note

    async def page_ref(self):
        body = await web_request.json(default={}) or {}
        name = str(body.get("name") or "").strip()
        raw = str(body.get("data_b64") or "")
        if not name or not raw:
            return {"status": "error", "message": "缺少 name 或文件内容"}
        if len(raw) > MAX_UPLOAD_BYTES * 4 // 3 + 4096:
            return {"status": "error", "message": "文件太大（上限 40 MB）"}
        suffix = Path(str(body.get("filename") or "ref.wav")).suffix.lower() or ".wav"
        if suffix not in REF_SUFFIXES:
            return {"status": "error", "message": f"不支持的格式 {suffix}"}
        try:
            blob = base64.b64decode(raw, validate=False)
        except Exception:
            return {"status": "error", "message": "文件内容不是合法 base64"}
        if len(blob) < 1000:
            return {"status": "error", "message": "文件太小，可能不是音频"}
        if len(blob) > MAX_UPLOAD_BYTES:
            return {"status": "error", "message": "文件太大（上限 40 MB）"}

        src = self.upload_dir / f"in_{uuid.uuid4().hex[:8]}{suffix}"
        try:
            await asyncio.to_thread(src.write_bytes, blob)
            loop = asyncio.get_running_loop()
            note = ""
            try:
                norm, note = await loop.run_in_executor(None, self._normalize_ref, src)
            finally:
                src.unlink(missing_ok=True)
            out_bytes = await asyncio.to_thread(norm.read_bytes)
        except Exception as e:
            return {"status": "error", "message": f"音频处理失败：{e}"}

        payload = {
            "filename": norm.name,
            "data_b64": base64.b64encode(out_bytes).decode(),
            "prompt_lang": str(body.get("prompt_lang") or "zh"),
        }
        if "prompt_text" in body:
            payload["prompt_text"] = str(body.get("prompt_text") or "")
        try:
            data = await self._shim_post(f"/characters/{name}/ref", payload, timeout=120)
        except Exception as e:
            return {"status": "error", "message": f"上传失败：{e}"}
        finally:
            try:
                norm.unlink(missing_ok=True)
            except Exception:
                pass
        if not isinstance(data, dict) or not data.get("ok"):
            return {
                "status": "error",
                "message": str((data or {}).get("msg") or "上传被拒绝"),
            }
        self._ready_cache_ts = 0.0
        await self._ready_map(refresh=True)
        self._cleanup()
        payload_out = await self._voices_payload()
        if note:
            payload_out["note"] = note
        return {"status": "ok", "data": payload_out}

    async def page_meta(self):
        """保存参考文本等信息（不涉及音频文件）。"""
        body = await web_request.json(default={}) or {}
        name = str(body.get("name") or "").strip()
        if not name:
            return {"status": "error", "message": "缺少 name"}
        payload = {}
        for key in ("prompt_text", "prompt_lang", "label"):
            if key in body:
                payload[key] = str(body.get(key) or "")[:2000]
        if not payload:
            return {"status": "error", "message": "没有要保存的内容"}
        try:
            data = await self._shim_post(f"/characters/{name}/meta", payload, timeout=30)
        except Exception as e:
            return {"status": "error", "message": f"保存失败：{e}"}
        if not isinstance(data, dict) or not data.get("ok"):
            return {
                "status": "error",
                "message": str((data or {}).get("msg") or "保存被拒绝"),
            }
        self._ready_cache_ts = 0.0
        return {"status": "ok", "data": await self._voices_payload()}

    async def page_config(self):
        """只接受白名单键，并按类型/范围清洗后再落盘。"""
        body = await web_request.json(default={}) or {}
        known = (await self._voices_payload()).get("characters") or {}
        changed, rejected = {}, {}
        for key, value in body.items():
            if key not in VOICE_KEYS:
                rejected[key] = "未知配置项"
                continue
            if key in ("enabled", "voice_only"):
                changed[key] = value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
            elif key in ("probability", "min_chars", "max_chars"):
                cast = float if key == "probability" else int
                try:
                    num = cast(value)
                except (TypeError, ValueError):
                    rejected[key] = "不是数字"
                    continue
                low, high = BOUNDS[key]
                changed[key] = max(low, min(high, num))
            elif key == "scope":
                val = str(value).lower()
                if val not in ("private", "group", "all"):
                    rejected[key] = "只能是 private/group/all"
                    continue
                changed[key] = val
            else:  # character / fallback_character
                val = str(value or "").strip()
                if val and known and val not in known:
                    rejected[key] = f"没有音色 {val}"
                    continue
                changed[key] = val
        for key, value in changed.items():
            self._persist(key, value)
        out = await self._voices_payload()
        out["changed"] = changed
        if rejected:
            out["rejected"] = rejected
        return {"status": "ok", "data": out}

    # ---------------- 指令 ----------------
    def _status_text(self) -> str:
        return (
            "【小鲸鱼之声】\n"
            f"开关：{'开' if self._cfg_bool('enabled', True) else '关'}\n"
            f"shim：{self.api_base}{'（带令牌）' if self._token else ''}\n"
            f"音色：{self._cfg_str('character', 'default')}\n"
            f"语言：{self._cfg_str('text_lang', '中文')} / 参考 {self._cfg_str('prompt_text_lang', '中文')}\n"
            f"概率：{self._cfg_num('probability', 0.35, float)}　范围：{self._cfg_str('scope', 'private')}\n"
            f"字数：{self._cfg_num('min_chars', 2)}~{self._cfg_num('max_chars', 120)}　"
            f"{'只发语音' if self._cfg_bool('voice_only', False) else '文字+语音'}\n"
            f"统计：成功 {self.stats['ok']} / 失败 {self.stats['fail']} / 跳过 {self.stats['skip']}"
        )

    def _persist(self, key: str, value) -> bool:
        try:
            if self.cfg is None:
                return False
            self.cfg[key] = value
            saver = getattr(self.cfg, "save_config_async", None)
            if callable(saver):
                try:
                    asyncio.get_running_loop().create_task(saver())
                except RuntimeError:
                    pass
            else:
                saver = getattr(self.cfg, "save_config", None)
                if callable(saver):
                    saver()
            return True
        except Exception as e:
            logger.warning(f"[gsvi_voice] 保存配置失败：{e}")
            return False

    @filter.command("语音", alias={"voice"})
    async def voice_cmd(self, event: AstrMessageEvent):
        raw = (getattr(event, "message_str", "") or "").strip()
        parts = raw.split()
        sub = parts[1].lower() if len(parts) > 1 else ""
        # 指令自己的回复不需要再合成语音
        event.set_extra(SKIP_EXTRA, True)

        if sub in ("试听", "test"):
            text = " ".join(parts[2:]).strip()[:MAX_PREVIEW_CHARS] or "你好呀，我是小鲸鱼，今天也要开心一点。"
            path = await self._synthesize(text)
            if path:
                yield event.chain_result([Record(file=str(path), url=str(path), text=text)])
            else:
                yield event.plain_result(f"合成失败：{self._last_msg or '未知原因'}")
            return

        if sub in ("开", "on"):
            self._persist("enabled", True)
            yield event.plain_result("语音已开启。")
            return

        if sub in ("关", "off"):
            self._persist("enabled", False)
            yield event.plain_result("语音已关闭，之后只发文字。")
            return

        if sub in ("切换", "char", "音色"):
            name = parts[2] if len(parts) > 2 else ""
            if not name:
                yield event.plain_result(f"当前音色：{self._cfg_str('character', 'default')}。用法：/语音 切换 小鲸鱼")
                return
            ok = self._persist("character", name)
            yield event.plain_result(
                f"音色切到「{name}」。" if ok else "保存失败，看日志。"
            )
            return

        yield event.plain_result(self._status_text())
