# 小鲸鱼之声 (astrbot_plugin_gsvi_voice)

把 AstrBot 的文本回复送进 GPT-SoVITS（GSVI 兼容 shim）合成语音，再以语音条发出。

## 链路

```
AstrBot 回复 → 本插件 on_decorating_result(120)
            → POST {api_base}/infer_single
            → 下载 audio_url → data/plugin_data/astrbot_plugin_gsvi_voice/voice/*.wav
            → 替换文本段为 Plain + Record（voice_only 时只留 Record）
```

shim 与推理端在另一个容器 `gpt-sovits-cpu`（宿主 8010 → 容器 8000），
AstrBot 容器内用 `http://192.168.65.254:8010` 访问。

## 配置（WebUI 插件配置页可改，不要改代码）

| 键 | 说明 |
|---|---|
| `enabled` | 总开关 |
| `api_base` | shim 地址，默认 `http://192.168.65.254:8010` |
| `character` | 音色名，对应 `/cfg/characters.json` 的 key |
| `version` | GSVI 版本号，仅透传（当前基座 v2ProPlus） |
| `text_lang` / `prompt_text_lang` | 合成语言 / 参考音频语言 |
| `emotion` | 情绪参数，留空不传 |
| `probability` | 每条回复念出来的概率 |
| `voice_only` | 只发语音 |
| `scope` | private / group / all |
| `min_chars` / `max_chars` | 字数门槛，超范围跳过 |
| `timeout_seconds` | 合成超时（CPU 慢，默认 90s） |

## 指令

- `/语音` 状态
- `/语音 试听 你好呀` 合成一句
- `/语音 切换 小鲸鱼` 换音色（写入插件配置）
- `/语音 开` / `/语音 关`

## 加音色

1. 把 `.ckpt`、`.pth`、参考音频 `ref.wav` 放进宿主 `D:\gpt-sovits\characters\`（容器内映射为 `/characters`）；
2. 编辑 `D:\gpt-sovits\cfg\characters.json`：

```json
{
  "小鲸鱼": {
    "gpt_ckpt": "/characters/xxx.ckpt",
    "sovits_pth": "/characters/xxx.pth",
    "ref_audio": "/characters/ref.wav",
    "prompt_text": "参考音频里说的那句话",
    "prompt_lang": "zh",
    "text_lang": "zh",
    "speed_factor": 1.0
  }
}
```

3. 无需重启容器，shim 每次请求都会重读 `characters.json`；把插件配置里的 `character` 改成新名字即可。

## 行为约定

- 合成失败 / 超时 / shim 没就绪：回落到纯文字，日志里 60 秒最多一条 warning。
- 文字改写插件（life_engine 的 restyle，优先级 140）先跑，本插件 120 后跑，念的是改写后的最终文本。
- 表情包（meme_manager，99999）更早挂上图片，这里只动文本段，图片保留。

## 需要旁车（重要）

插件本身不带模型。它要连一个说 GSVI 协议的本地服务，源码在 `sidecar/gsvi_shim.py`，起法见 `sidecar/README.md`。
在插件配置里把 `api_base` 指向那个服务（AstrBot 在容器里时用 `http://<docker网关>:8010`），
如果旁车设了令牌，把同一个串填进 `api_token`。

旁车没起来时插件不会卡住回复：探测 3 秒不通就熔断 30 秒，期间全部回落纯文字。

## 上架前还要做的

1. `metadata.yaml` 的 `repo` 填上你的仓库地址（市场会从仓库拉 metadata）。
2. 把 `sidecar/` 一起放进仓库，或者在 `desc` 里写清楚「需要自行部署旁车」。
3. 想改页面标题，改 `i18n/zh-CN.json` 的 `views.voice.title`。
