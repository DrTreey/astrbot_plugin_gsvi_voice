# gsvi-shim —— 给「小鲸鱼之声」插件用的 GPT-SoVITS 旁车

插件本身不带模型，它需要一个能说 GSVI 协议的本地服务。这个目录就是那个服务。

## 它做什么

`GET /characters` 列音色（含 ready/missing）、`POST /infer_single` 合成一句、`POST /characters/{name}/ref` 上传参考音频、`POST /characters/{name}/meta` 存参考文本。音色注册表在 `cfg/characters.json`，模型的 ckpt/pth 放 `characters/<名字>/`。

## 起法

```bash
# 1. 装依赖（或在镜像里装）
pip install -r requirements.txt

# 2. 准备目录
mkdir -p cfg characters out
echo "换成你自己的随机串" > cfg/shim_token.txt

# 3. 起（需要机器上已经跑着 GPT-SoVITS 的 api_v2，默认 127.0.0.1:9880）
GSV_API=http://127.0.0.1:9880 python gsvi_shim.py
```

或者用 `docker-compose.yml`，把 `127.0.0.1:8010` 留给本机的 AstrBot。

## 安全提醒

- 不设 `GSVI_TOKEN`（或 `cfg/shim_token.txt` 为空）时，任何能访问 8010 的人都能改你的参考音频、读生成过的音频。
- 端口只绑 `127.0.0.1`；AstrBot 跑在容器里时，用 `host.docker.internal:8010` 或 Docker 网关地址访问。
- 插件配置里的 `api_token` 要跟这里的令牌一致，否则所有请求 401（表现为「回落纯文字」）。

## characters.json 示例

```json
{
  "firefly": {
    "label": "流萤",
    "gpt_ckpt": "/characters/firefly/firefly-e15.ckpt",
    "sovits_pth": "/characters/firefly/firefly_e8_s3680.pth",
    "ref_audio": "/characters/firefly/sample_1.wav",
    "prompt_text": "参考音频里说的那句话",
    "prompt_lang": "zh",
    "text_lang": "zh"
  }
}
```

`prompt_text` 是必填的就绪条件之一：参考音频没有对应文本时，韵律会明显跑偏，页面会显示「缺参考文本」。
