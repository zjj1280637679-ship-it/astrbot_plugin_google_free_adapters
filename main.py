from __future__ import annotations

import asyncio
import base64
import fnmatch
import inspect
import ipaddress
import json
import mimetypes
import os
import re
import socket
import stat
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from astrbot.api import AstrBotConfig, logger
from astrbot.api.provider import ProviderMetaData, ProviderType
from astrbot.api.star import Context, Star, register
from astrbot.core.provider.entities import RerankResult
from astrbot.core.provider.provider import RerankProvider, STTProvider
from astrbot.core.provider.register import provider_cls_map, provider_registry

PLUGIN_OWNER_TAG = "astrbot_plugin_google_free_adapters"
STT_ADAPTER_TYPE = "gemini_stt"
RERANK_ADAPTER_TYPE = "gemini_rerank"
DEFAULT_API_BASE = "https://generativelanguage.googleapis.com"
DEFAULT_STT_MODEL = "gemini-3.5-transcribe"
DEFAULT_RERANK_MODEL = "gemini-3.5-flash-lite"

MAX_AUDIO_BYTES = 25 * 1024 * 1024  # 25 MiB hard streaming/local cap
MAX_AUDIO_REDIRECTS = 3
RERANK_BATCH_SIZE = 20
DEFAULT_COOLDOWN_SECONDS = 30.0
MIN_COOLDOWN_SECONDS = 5.0
MAX_COOLDOWN_SECONDS = 120.0
RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})

_BLOCKED_LOCAL_AUDIO_NAMES = frozenset(
    {
        "webui.json",
        "local_auth.js",
        "local_config.js",
        ".env",
        ".git-credentials",
        "credentials.json",
        "token.json",
    }
)
_BLOCKED_LOCAL_AUDIO_PATTERNS = (
    "cmd_config*.json",
    "onebot11_*.json",
    "napcat_*.json",
    "data_v4.db*",
    ".env.*",
    "id_rsa*",
    "id_ed25519*",
)
_BLOCKED_LOCAL_AUDIO_SUFFIXES = frozenset(
    {".pem", ".key", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3", ".env"}
)


def _scrub_secrets(text: str, keys: list[str] | tuple[str, ...] = ()) -> str:
    out = str(text or "")
    for k in keys:
        ks = str(k or "").strip()
        if len(ks) >= 6:
            out = out.replace(ks, "***REDACTED***")
    out = re.sub(r"([?&]key=)[^&\s]+", r"\1***REDACTED***", out, flags=re.IGNORECASE)
    out = re.sub(r"AIza[0-9A-Za-z\-_]{16,}", "***REDACTED***", out)
    return out


def _parse_api_keys(provider_config: dict[str, Any], *field_names: str) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, (list, tuple)):
            for item in val:
                _add(item)
            return
        if isinstance(val, str):
            for part in re.split(r"[,;\n]+", val):
                s = part.strip()
                if s and s not in seen:
                    seen.add(s)
                    keys.append(s)

    for fname in field_names:
        _add(provider_config.get(fname))
    return keys


def _parse_retry_after_seconds(resp: httpx.Response) -> float:
    hdr = str(resp.headers.get("retry-after") or "").strip()
    if hdr:
        try:
            sec = float(hdr)
            return max(MIN_COOLDOWN_SECONDS, min(MAX_COOLDOWN_SECONDS, sec))
        except ValueError:
            try:
                dt = parsedate_to_datetime(hdr)
                sec = max(0.0, dt.timestamp() - time.time())
                return max(MIN_COOLDOWN_SECONDS, min(MAX_COOLDOWN_SECONDS, sec))
            except Exception:
                pass
    try:
        body = resp.json()
        details = ((body or {}).get("error") or {}).get("details") or []
        for d in details:
            if isinstance(d, dict) and d.get("retryDelay"):
                m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)s?\s*$", str(d["retryDelay"]))
                if m:
                    sec = float(m.group(1))
                    return max(MIN_COOLDOWN_SECONDS, min(MAX_COOLDOWN_SECONDS, sec))
    except Exception:
        pass
    return DEFAULT_COOLDOWN_SECONDS


class _GeminiHttpTransport:
    """Lightweight shared httpx.AsyncClient with multi-key 429 cooldown rotation & bounded retries."""

    def __init__(
        self,
        api_keys: list[str],
        *,
        timeout: float = 30.0,
        proxy: str = "",
        max_attempts: int = 3,
    ) -> None:
        self.api_keys: list[str] = list(api_keys)
        self.timeout: float = float(timeout or 30.0)
        self.proxy: str = str(proxy or "").strip()
        self.max_attempts: int = max(1, int(max_attempts))
        self._cooldown_until: list[float] = [0.0] * len(self.api_keys)
        self._rr_cursor: int = 0
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            kwargs: dict[str, Any] = {"timeout": self.timeout}
            if self.proxy:
                kwargs["proxy"] = self.proxy
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            try:
                await self._client.aclose()
            except Exception:
                pass
        self._client = None

    def _select_key_slot(self, exclude_slots: set[int] | None = None) -> int:
        if not self.api_keys:
            raise ValueError("缺少可用的 Google Gemini API Key")
        now = time.monotonic()
        n = len(self.api_keys)
        excluded = exclude_slots or set()

        # 1. Prefer next healthy (not cooling) key in round-robin order
        for offset in range(n):
            idx = (self._rr_cursor + offset) % n
            if idx not in excluded and self._cooldown_until[idx] <= now:
                self._rr_cursor = (idx + 1) % n
                return idx

        # 2. All keys cooling: pick the one whose cooldown expires earliest (never hard-refuse)
        candidates = [i for i in range(n) if i not in excluded] or list(range(n))
        best = min(candidates, key=lambda i: self._cooldown_until[i])
        self._rr_cursor = (best + 1) % n
        return best

    async def post_json(self, url: str, payload: dict[str, Any], *, label: str = "Gemini") -> dict[str, Any]:
        if not self.api_keys:
            raise ValueError(f"{label} 缺少 api_key")
        client = self._get_client()
        tried_429: set[int] = set()
        last_err: Exception | None = None
        total_attempts = max(self.max_attempts, min(len(self.api_keys), 4))

        for attempt in range(total_attempts):
            slot = self._select_key_slot(exclude_slots=tried_429 if len(tried_429) < len(self.api_keys) else None)
            api_key = self.api_keys[slot]
            headers = {
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            }
            try:
                resp = await client.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = RuntimeError(f"{label} 网络异常: {_scrub_secrets(str(exc), self.api_keys)}")
                if attempt + 1 < total_attempts:
                    await asyncio.sleep(min(4.0, 0.5 * (2**attempt)))
                    continue
                raise last_err from exc

            if resp.status_code == 200:
                return resp.json()

            safe_body = _scrub_secrets(resp.text[:300], self.api_keys)
            if resp.status_code == 429:
                cd = _parse_retry_after_seconds(resp)
                self._cooldown_until[slot] = time.monotonic() + cd
                tried_429.add(slot)
                last_err = RuntimeError(f"{label} API 限流 (HTTP 429): {safe_body}")
                if attempt + 1 < total_attempts:
                    # Immediately rotate to another healthy key without sleeping if one is available
                    has_healthy = any(
                        i not in tried_429 and self._cooldown_until[i] <= time.monotonic()
                        for i in range(len(self.api_keys))
                    )
                    if not has_healthy:
                        await asyncio.sleep(min(4.0, 0.6 * (2**attempt)))
                    continue
                raise last_err

            if resp.status_code in RETRYABLE_STATUS_CODES and attempt + 1 < total_attempts:
                last_err = RuntimeError(f"{label} API 临时错误 (HTTP {resp.status_code}): {safe_body}")
                await asyncio.sleep(min(4.0, 0.5 * (2**attempt)))
                continue

            # 400/401/403 or final failure: fail fast without blind retries
            raise RuntimeError(f"{label} API 请求失败 (HTTP {resp.status_code}): {safe_body}")

        raise last_err or RuntimeError(f"{label} API 请求失败")


def _guess_audio_mime(audio_path: str, raw_bytes: bytes) -> str:
    ext = Path(urlsplit(audio_path).path if audio_path.startswith(("http://", "https://")) else audio_path).suffix.lower()
    mapping = {
        ".wav": "audio/wav",
        ".mp3": "audio/mpeg",
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
        ".flac": "audio/flac",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".amr": "audio/amr",
        ".webm": "audio/webm",
    }
    if ext in mapping:
        return mapping[ext]
    if raw_bytes.startswith(b"RIFF") and b"WAVE" in raw_bytes[:16]:
        return "audio/wav"
    if raw_bytes.startswith(b"OggS"):
        return "audio/ogg"
    if raw_bytes.startswith(b"ID3") or raw_bytes[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    guessed, _ = mimetypes.guess_type(audio_path)
    return guessed if guessed and guessed.startswith("audio/") else "audio/wav"


def _is_ip_allowed_for_audio(ip_str: str, *, allow_loopback: bool) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if ip.is_loopback:
        return allow_loopback
    if ip.is_link_local or ip.is_private or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return False
    return True


async def _validate_audio_remote_url(url: str, *, allow_loopback: bool = True) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise PermissionError(f"不支持的音频 URL 协议: {parsed.scheme}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise PermissionError("音频 URL 缺少主机名")
    if parsed.username or parsed.password:
        raise PermissionError("音频 URL 不允许包含 userinfo")

    # Direct IP literal check first
    try:
        ipaddress.ip_address(host)
        if not _is_ip_allowed_for_audio(host, allow_loopback=allow_loopback):
            raise PermissionError(f"SSRF 拦截：禁止访问音频目标地址 {host}")
        return
    except ValueError:
        pass

    if host == "localhost":
        if not allow_loopback:
            raise PermissionError("SSRF 拦截：禁止访问回环地址 localhost")
        return

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RuntimeError(f"音频 URL DNS 解析失败 ({host}): {exc}") from exc
    if not infos:
        raise RuntimeError(f"音频 URL DNS 无解析结果: {host}")
    for info in infos:
        addr = info[4][0]
        if not _is_ip_allowed_for_audio(addr, allow_loopback=allow_loopback):
            raise PermissionError(f"SSRF 拦截：域名 {host} 解析至受限地址 {addr}")


def _validate_local_audio_path(path_str: str, *, max_bytes: int) -> Path:
    if "\x00" in path_str or path_str.startswith(("\\\\", "//")):
        raise PermissionError("本地音频路径被安全策略拒绝")
    if len(path_str) > 2 and ":" in path_str[2:]:
        raise PermissionError("本地音频路径包含非法冒号或 ADS")
    p = Path(path_str).resolve(strict=True)
    st = p.stat()
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError("目标不是普通音频文件")
    name_low = p.name.lower()
    if (
        name_low in _BLOCKED_LOCAL_AUDIO_NAMES
        or p.suffix.lower() in _BLOCKED_LOCAL_AUDIO_SUFFIXES
        or any(fnmatch.fnmatch(name_low, pat) for pat in _BLOCKED_LOCAL_AUDIO_PATTERNS)
    ):
        raise PermissionError("目标文件命中敏感凭据黑名单，拒绝作为音频读取")
    if st.st_size > max_bytes:
        raise ValueError(f"本地音频文件超过大小上限 ({max_bytes // (1024 * 1024)} MiB)")
    return p


async def _load_audio_bytes(
    audio_url: str,
    timeout: float = 20.0,
    *,
    max_bytes: int = MAX_AUDIO_BYTES,
    allow_loopback: bool = True,
) -> tuple[bytes, str]:
    src = str(audio_url or "").strip()
    if not src:
        raise ValueError("audio_url 不能为空")
    if src.startswith(("http://", "https://")):
        current_url = src
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            for hop in range(MAX_AUDIO_REDIRECTS + 1):
                await _validate_audio_remote_url(current_url, allow_loopback=allow_loopback)
                async with client.stream("GET", current_url) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location") or ""
                        if not loc or hop >= MAX_AUDIO_REDIRECTS:
                            raise RuntimeError("音频 URL 重定向次数超限或缺少 Location")
                        current_url = urljoin(current_url, loc)
                        continue
                    resp.raise_for_status()
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes(65536):
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(f"远程音频流超过大小上限 ({max_bytes // (1024 * 1024)} MiB)")
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    ct = (resp.headers.get("content-type") or "").split(";")[0].strip()
                    mime = ct if ct.startswith("audio/") else _guess_audio_mime(current_url, data)
                    return data, mime
        raise RuntimeError("音频 URL 下载未完成")

    path_str = src[7:] if src.startswith("file://") else src
    if not Path(path_str).exists():
        raise FileNotFoundError(f"音频文件不存在: {path_str}")
    p = _validate_local_audio_path(path_str, max_bytes=max_bytes)

    raw = p.read_bytes()
    # QQ 语音 .silk/.amr 尝试借助 AstrBot 内置转换器或 ffmpeg 转为 wav
    if p.suffix.lower() in (".silk", ".slk") or b"#!SILK_V3" in raw[:16]:
        try:
            from astrbot.core.utils.tencent_record_helper import tencent_silk_to_wav

            wav_path = await tencent_silk_to_wav(str(p))
            if wav_path and os.path.isfile(wav_path):
                wav_p = Path(wav_path)
                if wav_p.stat().st_size <= max_bytes:
                    return wav_p.read_bytes(), "audio/wav"
        except Exception as exc:
            logger.warning(f"[gemini_stt] silk 转 wav 失败，尝试直传原音频: {exc}")

    return raw, _guess_audio_mime(str(p), raw)


class GeminiSTTProvider(STTProvider):
    """基于 Google Gemini 免费音频转写模型（默认 gemini-3.5-transcribe）的 STT 适配器。"""

    _OWNED_BY = PLUGIN_OWNER_TAG

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        super().__init__(provider_config, provider_settings)
        self.api_keys: list[str] = _parse_api_keys(
            provider_config, "api_key", "gemini_stt_api_key", "key"
        )
        self.api_key: str = self.api_keys[0] if self.api_keys else ""
        self.api_base: str = str(
            provider_config.get("api_base")
            or provider_config.get("gemini_stt_api_base")
            or DEFAULT_API_BASE
        ).strip().rstrip("/")
        self.model: str = str(
            provider_config.get("model")
            or provider_config.get("gemini_stt_model")
            or DEFAULT_STT_MODEL
        ).strip()
        self.timeout: float = float(provider_config.get("timeout", 30) or 30)
        self.proxy: str = str(provider_config.get("proxy", "") or "").strip()
        self.allow_loopback_audio: bool = bool(provider_config.get("allow_loopback_audio", True))
        self.prompt: str = str(
            provider_config.get("stt_prompt")
            or "请准确将这段语音转录为文字（保留原语言，不要添加任何解释、标点前后缀或多余说明；若完全静音或无人声请返回空字符串）。"
        ).strip()
        self._transport = _GeminiHttpTransport(
            self.api_keys, timeout=self.timeout, proxy=self.proxy
        )

    async def terminate(self) -> None:
        await self._transport.aclose()

    async def get_text(self, audio_url: str) -> str:
        if not self.api_keys:
            raise ValueError("gemini_stt 缺少 api_key")
        raw_bytes, mime = await _load_audio_bytes(
            audio_url,
            timeout=self.timeout,
            allow_loopback=self.allow_loopback_audio,
        )
        b64_data = base64.b64encode(raw_bytes).decode("ascii")
        url = f"{self.api_base}/v1beta/models/{self.model}:generateContent"
        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": self.prompt},
                        {"inlineData": {"mimeType": mime, "data": b64_data}},
                    ]
                }
            ],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 1024},
        }
        data = await self._transport.post_json(url, payload, label="Gemini STT")
        candidates = data.get("candidates") or []
        if not candidates:
            return ""
        parts = (candidates[0].get("content") or {}).get("parts") or []
        texts = [str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("text")]
        return "".join(texts).strip()


class GeminiRerankProvider(RerankProvider):
    """基于 Google Gemini 免费轻量模型（默认 gemini-3.5-flash-lite）的结构化重排序适配器。"""

    _OWNED_BY = PLUGIN_OWNER_TAG

    def __init__(self, provider_config: dict, provider_settings: dict) -> None:
        super().__init__(provider_config, provider_settings)
        self.api_keys: list[str] = _parse_api_keys(
            provider_config, "rerank_api_key", "api_key", "key"
        )
        self.api_key: str = self.api_keys[0] if self.api_keys else ""
        self.api_base: str = str(
            provider_config.get("rerank_api_base")
            or provider_config.get("api_base")
            or DEFAULT_API_BASE
        ).strip().rstrip("/")
        self.model: str = str(
            provider_config.get("rerank_model")
            or provider_config.get("model")
            or DEFAULT_RERANK_MODEL
        ).strip()
        self.timeout: float = float(provider_config.get("timeout", 25) or 25)
        self.proxy: str = str(provider_config.get("proxy", "") or "").strip()
        self._transport = _GeminiHttpTransport(
            self.api_keys, timeout=self.timeout, proxy=self.proxy
        )

    async def terminate(self) -> None:
        await self._transport.aclose()

    async def _rerank_batch(
        self, query: str, batch: list[tuple[int, str]]
    ) -> dict[int, float]:
        indexed_docs = [
            {"index": orig_idx, "text": str(doc or "")[:800]}
            for orig_idx, doc in batch
        ]
        valid_indices = {orig_idx for orig_idx, _ in batch}
        prompt = (
            "你是一个精准的文档相关性重排序评分器。根据用户查询(query)，为每个候选文档输出 0.0 到 1.0 的相关性分数"
            "（1.0=完全相关，0.0=完全无关）。严格只返回 JSON 对象："
            '{"scores": [{"index": 0, "score": 0.95}, ...]}，必须覆盖所有给定 index。\n\n'
            f"Query: {query}\n\n"
            f"Documents:\n{json.dumps(indexed_docs, ensure_ascii=False)}"
        )
        url = f"{self.api_base}/v1beta/models/{self.model}:generateContent"
        max_out = min(4096, max(1024, len(batch) * 48 + 256))
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "maxOutputTokens": max_out,
            },
        }
        data = await self._transport.post_json(url, payload, label="Gemini Rerank")
        candidates = data.get("candidates") or []
        finish_reason = str((candidates[0].get("finishReason") or "") if candidates else "")
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        raw_txt = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()

        if finish_reason == "MAX_TOKENS":
            logger.warning(
                f"[gemini_rerank] 响应触发 MAX_TOKENS 截断 (batch_size={len(batch)}, maxOutputTokens={max_out})，尝试容错解析"
            )

        score_map: dict[int, float] = {}
        parsed: Any = None
        try:
            parsed = json.loads(raw_txt)
        except Exception:
            m = re.search(r"\{.*\}", raw_txt, re.S)
            if m:
                try:
                    parsed = json.loads(m.group(0))
                except Exception as exc:
                    logger.warning(
                        f"[gemini_rerank] JSON 截断/格式异常，回退逐项正则提取 (finishReason={finish_reason}): {exc}"
                    )
            else:
                logger.warning(
                    f"[gemini_rerank] 响应不含完整 JSON (finishReason={finish_reason})，尝试逐项正则提取"
                )

        if isinstance(parsed, (dict, list)):
            items = parsed.get("scores", []) if isinstance(parsed, dict) else parsed
            for it in items:
                if not isinstance(it, dict):
                    continue
                try:
                    idx = int(it["index"])
                    sc = max(0.0, min(1.0, float(it.get("score", it.get("relevance_score", 0.0)))))
                    if idx in valid_indices:
                        score_map[idx] = sc
                except (KeyError, TypeError, ValueError):
                    continue
        else:
            # Salvage partial {"index": N, "score": F} objects from truncated JSON
            for m_pair in re.finditer(
                r'"index"\s*:\s*(\d+)\s*,\s*"(?:score|relevance_score)"\s*:\s*([0-9]+(?:\.[0-9]+)?)',
                raw_txt,
            ):
                idx = int(m_pair.group(1))
                sc = max(0.0, min(1.0, float(m_pair.group(2))))
                if idx in valid_indices:
                    score_map[idx] = sc

        if len(score_map) < len(batch):
            logger.warning(
                f"[gemini_rerank] 批次评分不完整 ({len(score_map)}/{len(batch)})，缺失项降级为 0.0"
            )
        return score_map

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int | None = None,
    ) -> list[RerankResult]:
        if not documents:
            return []
        if not self.api_keys:
            raise ValueError("gemini_rerank 缺少 rerank_api_key / api_key")

        score_map: dict[int, float] = {}
        indexed_all = list(enumerate(documents))
        for start in range(0, len(indexed_all), RERANK_BATCH_SIZE):
            batch = indexed_all[start : start + RERANK_BATCH_SIZE]
            batch_scores = await self._rerank_batch(query, batch)
            score_map.update(batch_scores)

        results = [
            RerankResult(index=i, relevance_score=score_map.get(i, 0.0))
            for i in range(len(documents))
        ]
        results.sort(key=lambda r: r.relevance_score, reverse=True)
        if top_n is not None and top_n > 0:
            return results[:top_n]
        return results


def register_google_free_adapters(
    api_base: str = DEFAULT_API_BASE,
    stt_model: str = DEFAULT_STT_MODEL,
    rerank_model: str = DEFAULT_RERANK_MODEL,
) -> None:
    provider_registry[:] = [
        pm
        for pm in provider_registry
        if not (
            pm.type in (STT_ADAPTER_TYPE, RERANK_ADAPTER_TYPE)
            and getattr(pm.cls_type, "_OWNED_BY", None) == PLUGIN_OWNER_TAG
        )
    ]
    provider_cls_map.pop(STT_ADAPTER_TYPE, None)
    provider_cls_map.pop(RERANK_ADAPTER_TYPE, None)

    stt_tmpl = {
        "id": "gemini_stt",
        "type": STT_ADAPTER_TYPE,
        "provider": "google",
        "provider_type": "speech_to_text",
        "enable": True,
        "api_key": "",
        "api_base": api_base,
        "model": stt_model,
        "timeout": 30,
        "proxy": "",
    }
    rerank_tmpl = {
        "id": "gemini_rerank",
        "type": RERANK_ADAPTER_TYPE,
        "provider": "google",
        "provider_type": "rerank",
        "enable": True,
        "rerank_api_key": "",
        "rerank_api_base": api_base,
        "rerank_model": rerank_model,
        "timeout": 25,
        "proxy": "",
    }

    pm_stt = ProviderMetaData(
        id="default",
        model=stt_model,
        type=STT_ADAPTER_TYPE,
        desc="Google Gemini 免费语音转文字 (gemini-3.5-transcribe) 适配器",
        provider_type=ProviderType.SPEECH_TO_TEXT,
        cls_type=GeminiSTTProvider,
        default_config_tmpl=None,
        provider_display_name="Gemini STT",
    )
    pm_rerank = ProviderMetaData(
        id="default",
        model=rerank_model,
        type=RERANK_ADAPTER_TYPE,
        desc="Google Gemini 免费重排序 (gemini-3.5-flash-lite) 适配器",
        provider_type=ProviderType.RERANK,
        cls_type=GeminiRerankProvider,
        default_config_tmpl=None,
        provider_display_name="Gemini Rerank",
    )
    provider_registry.extend([pm_stt, pm_rerank])
    provider_cls_map[STT_ADAPTER_TYPE] = pm_stt
    provider_cls_map[RERANK_ADAPTER_TYPE] = pm_rerank

    try:
        from astrbot.core.config.default import CONFIG_METADATA_2

        tmpl_map = CONFIG_METADATA_2["provider_group"]["metadata"]["provider"]["config_template"]
        tmpl_map["Gemini STT"] = stt_tmpl
        tmpl_map["Gemini Rerank"] = rerank_tmpl
    except Exception as exc:
        logger.warning(f"[google_free_adapters] 注入 WebUI 模板失败，回退 metadata: {exc}")
        pm_stt.default_config_tmpl = stt_tmpl
        pm_rerank.default_config_tmpl = rerank_tmpl

    logger.info(
        f"[google_free_adapters] 已注册免费 Google 适配器: {STT_ADAPTER_TYPE} ({stt_model}), {RERANK_ADAPTER_TYPE} ({rerank_model})"
    )


def unregister_google_free_adapters() -> None:
    provider_registry[:] = [
        pm
        for pm in provider_registry
        if not (
            pm.type in (STT_ADAPTER_TYPE, RERANK_ADAPTER_TYPE)
            and getattr(pm.cls_type, "_OWNED_BY", None) == PLUGIN_OWNER_TAG
        )
    ]
    provider_cls_map.pop(STT_ADAPTER_TYPE, None)
    provider_cls_map.pop(RERANK_ADAPTER_TYPE, None)


# 模块导入时即刻注册，确保启动时 ProviderManager.initialize() 立即可见
register_google_free_adapters()


@register(
    "astrbot_plugin_google_free_adapters",
    "zjj1280637679-ship-it",
    "Google Gemini 免费 STT (gemini-3.5-transcribe) & Rerank (gemini-3.5-flash-lite) 原生供应商适配器",
    "1.1.0",
    "",
)
class GoogleFreeAdaptersPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        register_google_free_adapters(
            api_base=str(self.config.get("default_api_base") or DEFAULT_API_BASE).strip(),
            stt_model=str(self.config.get("default_stt_model") or DEFAULT_STT_MODEL).strip(),
            rerank_model=str(self.config.get("default_rerank_model") or DEFAULT_RERANK_MODEL).strip(),
        )

    async def initialize(self) -> None:
        pm = getattr(self.context, "provider_manager", None)
        if pm is None:
            return
        for pcfg in list(getattr(pm, "providers_config", []) or []):
            if not isinstance(pcfg, dict) or not pcfg.get("enable", False):
                continue
            ptype = pcfg.get("type")
            pid = pcfg.get("id")
            if ptype in (STT_ADAPTER_TYPE, RERANK_ADAPTER_TYPE) and pid:
                try:
                    raw_existing = pm.get_provider_by_id(pid)
                    existing = await raw_existing if inspect.isawaitable(raw_existing) else raw_existing
                    if existing is None:
                        await pm.load_provider(pcfg)
                        logger.info(f"[google_free_adapters] 已热装载供应商: {pid} ({ptype})")
                    elif not isinstance(existing, (GeminiSTTProvider, GeminiRerankProvider)):
                        if hasattr(pm, "reload"):
                            await pm.reload(pcfg)
                        else:
                            if hasattr(pm, "terminate_provider"):
                                await pm.terminate_provider(pid)
                            await pm.load_provider(pcfg)
                        logger.info(f"[google_free_adapters] 已热刷新旧类供应商实例: {pid} ({ptype})")
                except Exception as exc:
                    logger.warning(f"[google_free_adapters] 热装载 {pid} 失败: {exc}")

    async def terminate(self) -> None:
        pm = getattr(self.context, "provider_manager", None)
        if pm is not None:
            for inst in list((getattr(pm, "inst_map", None) or {}).values()):
                if getattr(inst, "_OWNED_BY", None) == PLUGIN_OWNER_TAG and hasattr(inst, "terminate"):
                    try:
                        res = inst.terminate()
                        if inspect.isawaitable(res):
                            await res
                    except Exception:
                        pass
        unregister_google_free_adapters()
