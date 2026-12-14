# `astrbot_plugin_google_free_adapters` Technical Specification

## 1. 预期需求与系统角色
- **定位**：为 AstrBot 补齐原生缺失的 Google 免费语音转文字（`gemini_stt`，默认 `gemini-3.5-transcribe`）与文档重排序（`gemini_rerank`，默认 `gemini-3.5-flash-lite`）供应商适配器。
- **拓扑协作**：在 AstrBot 启动及热重载时注册 `ProviderType.SPEECH_TO_TEXT` 与 `ProviderType.RERANK` 适配器并注入 WebUI 模板，供主代理语音预处理与知识库召回重排透明调用。

## 2. Non-Goals（明确不做什么）
- 不引入重型第三方 SDK（如 `google-genai` / `tenacity`），保持纯 `httpx` + 标准库零新增依赖。
- 不做跨进程音频或 STT 结果持久化缓存，不落盘用户语音/文档隐私数据。
- 不改变既有 `cmd_config.json` 与 WebUI 模板键名（`"Gemini STT"` / `"Gemini Rerank"`）。

## 3. 对外契约
- 注册供应商类型：`gemini_stt` (`GeminiSTTProvider`)、`gemini_rerank` (`GeminiRerankProvider`)。
- 兼容全部既有配置键：`api_key` / `gemini_stt_api_key` / `rerank_api_key` / `key`（支持列表或逗号分隔多 Key）、`api_base` / `rerank_api_base`、`model` / `rerank_model`、`timeout`、`proxy`、`stt_prompt`、`allow_loopback_audio`（默认 `true`）。

## 4. 核心边界条件
1. **热装载与热重载生命周期**：`pm.get_provider_by_id(pid)` 为异步协程，必须 `await`（兼容同步 mock）；热重载发现旧类实例时自动刷新，卸载时关闭共享 `httpx.AsyncClient`。
2. **多 Key 429 冷却与零密钥泄露**：
   - 使用 Google REST API `x-goog-api-key` 请求头替代 URL query `?key=`，所有错误摘要经 `_scrub_secrets` 脱敏。
   - 遇 `429` 解析 `Retry-After` / Google `RetryInfo.retryDelay`（夹紧 `[5, 120]s`，缺省 `30s`）对该 Key 冷却并立即切换健康 Key；全 Key 冷却时选最早到期者保底不误拒。
   - 仅对 `429/502/503/504` 与网络瞬断重试（最多 3 次指数退避），`400/401/403` 立即快速失败。
3. **音频加载安全与 QQ 语音消极自由补偿（`_load_audio_bytes`）**：
   - 本机路径完整保留 `.silk`/`.slk`/`.amr` 经 `tencent_silk_to_wav` 转 `.wav`，叠加普通文件校验、凭据黑名单（拒 `cmd_config*.json`/`webui.json`/`.env`/`*.pem`/`*.key`/`data_v4.db*` 等）与 `25 MiB` 上限。
   - 远程 URL 强制 `follow_redirects=False` 手动最多 3 跳，每跳 DNS 解析校验 IP：拒云元数据 `169.254.0.0/16` 与非回环私网段，**显式放行 `127.0.0.1`/`::1` 回环以兼容本机 NapCat HTTP 语音接口**，流式 `aiter_bytes` 硬限 `25 MiB` 防 OOM。
4. **Rerank 防截断静默归零**：每批上限 `20` 篇自动分批重排并按全局原索引合并，动态计算 `maxOutputTokens`，遇 `MAX_TOKENS` 或半截 JSON 时记录 `logger.warning` 并逐项正则抢救解析。

## 5. 补丁 vs 改机制 ADR（Gate 0B）
- **局部改机制（抽取 `_GeminiHttpTransport`）**：原 `GeminiSTTProvider` 与 `GeminiRerankProvider` 各自每次请求新建 `httpx.AsyncClient`、无重试、无多 Key 轮转且用 `?key=`，若分别打补丁会形成双份烂泥债；抽取 ~100 行零依赖轻量传输类高度收敛且完全可逆。
- **精准打补丁**：修复 `main.py:387` 缺 `await`、`_load_audio_bytes` SSRF/流式上限、`Rerank` 分批与截断容错。
- **刻意 NO-OP**：不引入外部 SDK、不做音频持久化缓存。

## 6. SLO 与测试隔离规范
- 量化目标：热装载死路径修复率 `100%`、私网/元数据/302 SSRF 拦截率 `100%`、本机 QQ `.silk`/回环语音放行率 `100%`、日志/异常明文 Key 泄露率 `0%`。
- `test_google_free_adapters.py` 全程 mock HTTP 与 `ProviderManager`，零外网请求、零生产文件写入，使用 AstrBot venv `python -B` 连续双跑全绿。
