<div align="center">

<img src="logo.png" width="116" height="116" alt="Google Gemini 免费 STT & Rerank 适配器 Logo" />

# 🎙️ Google Free 适配器 (`astrbot_plugin_google_free_adapters`)

**为 AstrBot 原生补齐免费的 Google Gemini 语音转文字（STT）与知识库语义重排（Rerank）供应商适配器**

[![Version](https://img.shields.io/badge/version-v1.0.0-3b82f6?style=flat-square)](#)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.16-10b981?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![Providers](https://img.shields.io/badge/Providers-STT%20%2B%20Rerank-8b5cf6?style=flat-square)](#核心架构与工作流)
[![LLM Tools](https://img.shields.io/badge/LLM%20Tools-0%20占用-f59e0b?style=flat-square)](#工程边界与架构规范)
[![License](https://img.shields.io/badge/License-MIT-64748b?style=flat-square)](LICENSE)

</div>

---

## 为什么要装「Google Free 适配器」？

在 AstrBot 里搭一套完整的语音 + 知识库 RAG 链路，常常会卡在两个小缺口上：
1. **QQ 群语音听不懂**：群友发来 `.silk` / `.amr` 语音条，原生缺少免费的 Gemini 语音转写供应商，还得另装沉重的本地 Whisper 吃显存；
2. **知识库召回排序差口气**：向量粗排把无关段落塞进上下文，但原生又缺少直接对接免费 Gemini 轻量模型的 Rerank 供应商；
3. **热重载容易重复注册报错**：自写 Provider 插件一重载就触发 `provider_registry` 冲突。

**Google Free 适配器**以纯供应商插件形态无缝注入 AstrBot WebUI，**零本地 GPU 依赖、零 LLM 工具占用**，开箱即用补全 `gemini_stt` 与 `gemini_rerank` 两块拼图！

---

## 核心架构与工作流

```mermaid
flowchart LR
    subgraph STT["🎙️ 语音转写链路 (gemini_stt)"]
        A1["QQ 语音 (.silk / .amr)<br/>或常规音频"] --> A2["自动转码 WAV<br/>(临时文件安全清理)"]
        A2 --> A3["Google Gemini API<br/>gemini-3.5-transcribe"]
        A3 --> A4["返回精准文本供主 AI 理解"]
    end

    subgraph RERANK["📊 语义重排链路 (gemini_rerank)"]
        B1["知识库初筛候选文档"] --> B2["Google Gemini API<br/>gemini-3.5-flash-lite"]
        B2 --> B3["按相关性重排 Top-K"]
    end
```

### 传统本地部署 vs 🎙️ Google Free 适配器

| 能力 | 传统本地 Whisper / BGE Reranker | 🎙️ Google Free 适配器 |
|---|---|---|
| **硬件门槛** | 需要数 GB 显存或高 CPU 占用 | **纯云端轻量调用，零本地 GPU 占用** |
| **QQ 语音兼容** | 需手动折腾解码管线 | 内置 **`.silk` / `.amr` 自动转 WAV**，开箱听懂 QQ 语音 |
| **WebUI 接入** | 配置分散、切换繁琐 | 幂等注册进 `provider_registry`，**直接在 AstrBot 供应商管理页点选启用** |
| **热重载稳定性** | 易发生重复注册冲突 | **幂等注册 + 优雅热重载**，不污染全局注册表 |

---

## 30 秒上手指南

1. 启用本插件后，进入 AstrBot 管理后台 **服务提供商 → 语音转文字 (STT)**，新增 **`gemini_stt`**（默认模型 `gemini-3.5-transcribe`），填入你的 Gemini API Key（或复用 `google_free` 供应商源）；
2. 进入 **服务提供商 → 文本重排 (Rerank)**，新增 **`gemini_rerank`**（默认模型 `gemini-3.5-flash-lite`），在知识库设置中选中启用即可。

---

## 工程边界与架构规范

- **零 LLM 工具占用**：纯 Provider 扩展，不占用主模型工具槽位与上下文预算；
- **零凭据硬编码**：API Key 均由 AstrBot 供应商配置页统一管理，源码零硬编码密钥或本机路径；完整架构与安全约束请参阅 [TECH_SPEC.md](TECH_SPEC.md)。

## 开源许可

[MIT License](LICENSE)
