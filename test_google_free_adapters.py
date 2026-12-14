from __future__ import annotations

import ast
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

PLUGIN_DIR = Path(__file__).resolve().parent
PLUGINS_PARENT = PLUGIN_DIR.parent
ASTRBOT_CORE = PLUGIN_DIR.parents[2]
for p in (str(ASTRBOT_CORE), str(PLUGINS_PARENT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from astrbot_plugin_google_free_adapters.main import (  # noqa: E402
    DEFAULT_RERANK_MODEL,
    DEFAULT_STT_MODEL,
    GeminiRerankProvider,
    GeminiSTTProvider,
    GoogleFreeAdaptersPlugin,
    RERANK_ADAPTER_TYPE,
    STT_ADAPTER_TYPE,
    _GeminiHttpTransport,
    _guess_audio_mime,
    _load_audio_bytes,
    _scrub_secrets,
)


class _FakeResponse:
    def __init__(self, status_code: int, body: dict | str = "", headers: dict | None = None):
        self.status_code = status_code
        self._body = body
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.text = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else str(body)

    def json(self):
        if isinstance(self._body, dict):
            return self._body
        return json.loads(self._body)


class _FakeStreamResp:
    def __init__(self, status_code: int, chunks: list[bytes], headers: dict | None = None):
        self.status_code = status_code
        self._chunks = chunks
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=MagicMock(), response=MagicMock(status_code=self.status_code))

    async def aiter_bytes(self, chunk_size: int = 65536):
        for c in self._chunks:
            yield c


class TestGoogleFreeAdapters(unittest.TestCase):
    def test_1_audio_mime_detection(self):
        self.assertEqual(_guess_audio_mime("voice.wav", b""), "audio/wav")
        self.assertEqual(_guess_audio_mime("voice.ogg", b""), "audio/ogg")
        self.assertEqual(_guess_audio_mime("voice.mp3", b""), "audio/mpeg")
        self.assertEqual(_guess_audio_mime("blob.bin", b"RIFF1234WAVEfmt "), "audio/wav")
        self.assertEqual(_guess_audio_mime("blob.bin", b"OggS\x00\x02"), "audio/ogg")

    def test_2_adapter_constants(self):
        self.assertEqual(STT_ADAPTER_TYPE, "gemini_stt")
        self.assertEqual(RERANK_ADAPTER_TYPE, "gemini_rerank")
        self.assertTrue(DEFAULT_STT_MODEL.startswith("gemini-"))
        self.assertTrue(DEFAULT_RERANK_MODEL.startswith("gemini-"))

    def test_3_static_astrbot_log_audit(self):
        tree = ast.parse((PLUGIN_DIR / "main.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotEqual(node.func.id, "print")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name, ("logging", "loguru"))
        self.assertTrue((PLUGIN_DIR / "metadata.yaml").exists())

    def test_4_async_hot_load_and_stale_instance_reload(self):
        """Verify main.py awaits async get_provider_by_id and reloads stale class instances."""
        loaded = []
        reloaded = []

        class _StaleClass:
            pass

        class _FakePM:
            def __init__(self):
                self.providers_config = [
                    {"id": "gemini_stt", "type": STT_ADAPTER_TYPE, "enable": True},
                    {"id": "gemini_rerank", "type": RERANK_ADAPTER_TYPE, "enable": True},
                ]
                self.inst_map = {"gemini_rerank": _StaleClass()}

            async def get_provider_by_id(self, pid: str):
                return self.inst_map.get(pid)

            async def load_provider(self, pcfg: dict):
                loaded.append(pcfg["id"])

            async def reload(self, pcfg: dict):
                reloaded.append(pcfg["id"])

        ctx = MagicMock()
        ctx.provider_manager = _FakePM()
        plugin = GoogleFreeAdaptersPlugin(ctx, {})
        asyncio.run(plugin.initialize())
        self.assertEqual(loaded, ["gemini_stt"])
        self.assertEqual(reloaded, ["gemini_rerank"])

    def test_5_multi_key_429_cooldown_header_auth_and_secret_scrub(self):
        """Verify x-goog-api-key header (no ?key=), 429 cooldown rotation, and all-cooling fallback."""
        seen_headers = []
        responses = [
            _FakeResponse(429, {"error": {"message": "quota"}}, headers={"Retry-After": "45"}),
            _FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}),
        ]

        async def _fake_post(url, headers=None, json=None):
            self.assertNotIn("key=", url)
            seen_headers.append(dict(headers or {}))
            return responses.pop(0)

        transport = _GeminiHttpTransport(["AIzaFakeKeyOne1234567890", "AIzaFakeKeyTwo1234567890"])
        fake_client = MagicMock()
        fake_client.is_closed = False
        fake_client.post = AsyncMock(side_effect=_fake_post)
        transport._client = fake_client

        res = asyncio.run(transport.post_json("https://example.test/v1beta/models/m:generateContent", {}))
        self.assertIn("candidates", res)
        self.assertEqual(seen_headers[0]["x-goog-api-key"], "AIzaFakeKeyOne1234567890")
        self.assertEqual(seen_headers[1]["x-goog-api-key"], "AIzaFakeKeyTwo1234567890")
        self.assertGreater(transport._cooldown_until[0], 0.0)

        # Secret scrubbing check
        scrubbed = _scrub_secrets("err AIzaFakeKeyOne1234567890 ?key=secret123", transport.api_keys)
        self.assertNotIn("AIzaFakeKeyOne1234567890", scrubbed)
        self.assertNotIn("secret123", scrubbed)

    def test_6_audio_loader_ssrf_streaming_and_local_guard(self):
        """Verify local .wav allowed, credential file blocked, loopback allowed, private/metadata/302 blocked, >limit rejected."""
        with tempfile.TemporaryDirectory() as td_str:
            td = Path(td_str)
            wav = td / "hello.wav"
            wav.write_bytes(b"RIFF1234WAVEfmt ")
            data, mime = asyncio.run(_load_audio_bytes(str(wav)))
            self.assertEqual(mime, "audio/wav")
            self.assertTrue(data.startswith(b"RIFF"))

            cred = td / "cmd_config.json"
            cred.write_text("{}", encoding="utf-8")
            with self.assertRaises(PermissionError):
                asyncio.run(_load_audio_bytes(str(cred)))

        # Metadata IP & private IP blocked
        for bad_url in [
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/audio.wav",
            "http://192.168.1.5/audio.wav",
        ]:
            with self.assertRaises(PermissionError):
                asyncio.run(_load_audio_bytes(bad_url))

        # Loopback NapCat audio URL allowed + 302 redirect to private IP blocked + streaming cap enforced
        class _FakeAsyncClient:
            def __init__(self, responses):
                self._resps = list(responses)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url):
                return self._resps.pop(0)

        # Loopback 200 OK
        with patch("astrbot_plugin_google_free_adapters.main.httpx.AsyncClient") as mock_cls:
            mock_cls.return_value = _FakeAsyncClient(
                [_FakeStreamResp(200, [b"RIFF1234WAVEfmt "], headers={"content-type": "audio/wav"})]
            )
            data, mime = asyncio.run(_load_audio_bytes("http://127.0.0.1:6099/audio.wav"))
            self.assertEqual(mime, "audio/wav")

        # 302 redirect from loopback -> 169.254.169.254 must be blocked
        with patch("astrbot_plugin_google_free_adapters.main.httpx.AsyncClient") as mock_cls:
            mock_cls.return_value = _FakeAsyncClient(
                [_FakeStreamResp(302, [], headers={"location": "http://169.254.169.254/secret"})]
            )
            with self.assertRaises(PermissionError):
                asyncio.run(_load_audio_bytes("http://127.0.0.1:6099/redirect"))

        # Streaming size limit enforced
        with patch("astrbot_plugin_google_free_adapters.main.httpx.AsyncClient") as mock_cls:
            mock_cls.return_value = _FakeAsyncClient(
                [_FakeStreamResp(200, [b"A" * 600, b"B" * 600], headers={"content-type": "audio/wav"})]
            )
            with self.assertRaises(ValueError):
                asyncio.run(_load_audio_bytes("http://127.0.0.1:6099/big.wav", max_bytes=1024))

    def test_7_rerank_auto_batching_and_truncated_json_salvage(self):
        """Verify 35 docs split into 2 batches (20+15) with global index preservation & truncated JSON salvage."""
        prov = GeminiRerankProvider({"rerank_api_key": "AIzaFakeKeyRerank123456"}, {})
        batch_calls = []

        async def _fake_post_json(url, payload, *, label=""):
            prompt_txt = payload["contents"][0]["parts"][0]["text"]
            batch_calls.append(payload["generationConfig"]["maxOutputTokens"])
            if len(batch_calls) == 1:
                scores = [{"index": i, "score": round(i / 100.0, 2)} for i in range(20)]
                return {"candidates": [{"content": {"parts": [{"text": json.dumps({"scores": scores})}]}}]}
            # Second batch simulates MAX_TOKENS truncated JSON
            truncated = '{"scores":[{"index":20,"score":0.99},{"index":25,"score":0.88},{"index":34,"sco'
            return {
                "candidates": [
                    {"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": truncated}]}}
                ]
            }

        prov._transport.post_json = AsyncMock(side_effect=_fake_post_json)
        docs = [f"doc {i}" for i in range(35)]
        results = asyncio.run(prov.rerank("test query", docs, top_n=5))
        self.assertEqual(len(batch_calls), 2)
        self.assertEqual(results[0].index, 20)
        self.assertAlmostEqual(results[0].relevance_score, 0.99)
        self.assertEqual(results[1].index, 25)
        self.assertAlmostEqual(results[1].relevance_score, 0.88)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestGoogleFreeAdapters)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)
