# Changelog

## 1.3.0

发布前的加固版本，按代码审查结论逐条修。

**安全**
- shim 支持令牌鉴权（`GSVI_TOKEN` 或 `/cfg/shim_token.txt`），除 `/health` 外所有路由校验 `X-Shim-Token`；插件新增 `api_token` 配置项。
- 插件上传端加 40 MB 上限与后缀白名单（wav/mp3/m4a/flac/ogg），解码前先判长度。

**稳定**
- shim 里 `ensure_weights` + `/tts` 用同一把锁串行，修掉不同音色并发时权重互串（会串音、串 GPT/SovITS 配对）的问题。
- 合成超时改成 `connect=3` + `sock_read=timeout`：shim 不可达时 3 秒放弃，不再让每条回复干等 90 秒。
- 加 30 秒熔断：连不上就跳过，期间回复直接文字。
- `_ready_map` 用 `None` 区分「连不上」和「音色为空」，空表不会再被当成缓存未命中反复探测。
- 配置读改全部走 `_cfg_num/_cfg_bool/_cfg_str`，坏值落到默认，钩子不再因一个坏配置每消息抛异常。
- `page_config` 按白名单校验并回 `rejected`，非法值不落盘。
- `page_switch` 先校验音色存在，避免把插件指到不存在的音色。
- `_page_state` 不再因配置脏值 500。
- 状态机冲突：`/语音` 指令自己的回复不再被合成（`gsvi_voice_skip` extra）。
- `Record` 带上 `text` 兜底，避免音频文件被清理后整条消息发送失败。
- `_apply` 改为就地替换，图片/At 等组件的相对顺序保持不变。
- 合成结果与上传临时文件改用 `asyncio.to_thread` 写盘，不阻塞事件循环；上传目录也参与轮转清理。
- shim 生成音频保留最近 200 个（`KEEP_AUDIO`），不再无限增长。
- shim 注册表改为临时文件 + `os.replace` 原子写，并加锁。
- `prompt_text` 为空算作「未就绪」，页面显示「缺参考文本」；上传参考音频时允许把旧文本清空。

**其它**
- 版本号统一为 `1.3.0`（`metadata.yaml` 与 `@register` 一致）。
- `astrbot.api.web` 改为可选导入，老版本 AstrBot 只降级为命令模式，不会加载失败。
- 参考文本输入框带草稿：页面重绘不再抹掉没保存的内容。
- 新增 `sidecar/`（shim 源码 + requirements + compose + 说明）、`i18n/zh-CN.json`（页面标题「音色管理」）、`CHANGELOG.md`、`LICENSE`。

## 1.2.0

- 新增「音色管理」插件页：音色列表、切换、试听、上传参考音频、参考文本、语音策略。
- 新增 `page_meta`，参考文本可单独保存。
- 缺音色时自动顶替（`fallback_character`）。

## 1.1.0

- 修插件页桥接加载顺序（head 显式引入 bridge-sdk）。
- 首次合成遇到「还没准备好」时清缓存重挑一次。

## 1.0.0

- 首个版本：`on_decorating_result` 里把 Plain 换成 文字+语音，失败回落纯文字。
