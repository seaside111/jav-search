import asyncio
import json
import sys
import unittest
from urllib.parse import parse_qs
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main
import translator
from fastapi.testclient import TestClient


class _Response:
    def __init__(self, data, status_code=200):
        self._data = data
        self.status_code = status_code
        self.text = json.dumps(data)

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            request = mock.Mock()
            raise translator.httpx.HTTPStatusError("failed", request=request, response=self)


class _Client:
    response = _Response({})
    last = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        type(self).last = (url, kwargs, self.kwargs)
        return type(self).response

    async def get(self, url, **kwargs):
        type(self).last = (url, kwargs, self.kwargs)
        return type(self).response


class TranslationAdapterTests(unittest.TestCase):
    def test_aliyun_posts_required_text_format_and_accepts_integer_success_code(self):
        real_client = translator.httpx.AsyncClient

        def upstream(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.params["Action"], "TranslateGeneral")
            self.assertTrue(request.url.params["Signature"])
            fields = parse_qs(request.content.decode())
            self.assertEqual(fields["FormatType"], ["text"])
            self.assertEqual(fields["SourceText"], ["こんにちは & さようなら"])
            return translator.httpx.Response(200, json={"Code": 200, "Data": {"Translated": "你好，再见"}})

        with mock.patch.object(translator.httpx, "AsyncClient", side_effect=lambda **options: real_client(
                transport=translator.httpx.MockTransport(upstream), **options)):
            result = asyncio.run(translator.translate("こんにちは & さようなら", "aliyun", {
                "aliyun_access_key_id": "legacy-id", "aliyun_access_key_secret": "legacy-secret"}))
        self.assertEqual(result, {"success": True, "result": "你好，再见", "provider": "aliyun"})

    def test_openrouter_replaces_retired_default_and_reports_http_200_errors(self):
        cfg = {"translate_provider_configs": {"openrouter": {
            "api_key": "secret", "base_url": "https://openrouter.ai/api/v1/chat/completions",
            "model": "google/gemini-2.5-flash",
        }}}
        with mock.patch.object(translator.httpx, "AsyncClient", _Client):
            for payload in (
                {"error": {"code": 402, "message": "Insufficient credits"}},
                {"choices": [{"error": {"code": 402, "message": "Insufficient credits"}}]},
            ):
                _Client.response = _Response(payload)
                result = asyncio.run(translator.translate("こんにちは", "openrouter", cfg))
                self.assertFalse(result["success"])
                self.assertIn("Insufficient credits", result["error"])
            _Client.response = _Response({"choices": [{"message": {"content": None}}]})
            self.assertFalse(asyncio.run(translator.translate("こんにちは", "openrouter", cfg))["success"])
        url, request, _ = _Client.last
        self.assertEqual(url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(request["json"]["model"], "google/gemini-3.5-flash-lite")
        cfg["translate_provider_configs"]["openrouter"]["base_url"] = "https://example.com/v1"
        self.assertEqual(translator.translation_provider_config(cfg, "openrouter")["model"], "google/gemini-2.5-flash")

    def test_youdao_migrates_old_official_endpoint(self):
        cfg = {"translate_provider_configs": {"youdao": {
            "base_url": "https://openapi.youdao.com/v2/api", "app_key": "id", "app_secret": "key",
        }}}
        _Client.response = _Response({"errorCode": "0", "translation": ["你好"]})
        with mock.patch.object(translator.httpx, "AsyncClient", _Client):
            result = asyncio.run(translator.translate("こんにちは", "youdao", cfg, "ja"))
        self.assertEqual(result["result"], "你好")
        self.assertEqual(_Client.last[0], "https://openapi.youdao.com/api")
        self.assertEqual(_Client.last[1]["data"]["to"], "zh-CHS")

    def test_openrouter_models_filters_and_falls_back_to_key_limit(self):
        real_client = translator.httpx.AsyncClient
        seen = set()

        def upstream(request):
            self.assertEqual(request.headers["Authorization"], "Bearer token")
            path = request.url.path
            seen.add(path)
            if path == "/api/v1/credits":
                return translator.httpx.Response(403, json={"error": {"message": "Insufficient permissions"}})
            if path == "/api/v1/key":
                return translator.httpx.Response(200, json={"data": {"limit_remaining": 0}})
            return translator.httpx.Response(200, json={"data": [
                {"id": "google/test", "name": "Test"},
                {"id": "openai/image", "architecture": {"output_modalities": ["image"]}},
            ]})

        with mock.patch.object(translator.httpx, "AsyncClient", side_effect=lambda **options: real_client(
                transport=translator.httpx.MockTransport(upstream), **options)):
            result = asyncio.run(translator.translation_models("openrouter", {
                "translate_provider_configs": {"openrouter": {"api_key": "token"}},
            }))
        self.assertEqual(seen, {"/api/v1/models/user", "/api/v1/credits", "/api/v1/key"})
        self.assertEqual(result["models"], [{"id": "google/test", "name": "Test"}])
        self.assertEqual(result["account"], [{"label": "API Key 剩余额度", "amount": 0, "currency": "USD"}])

    def test_scrape_keeps_original_when_accepted_response_repeats(self):
        source = "今日はいい天気ですね。"
        translate = mock.AsyncMock(side_effect=[
            {"success": True, "result": "话音落下，哒哒嗒，哒哒嗒，哒哒嗒，哒哒嗒。"},
            {"success": True, "result": "今天天气真好啊。"},
        ])
        with mock.patch.object(main.library, "translate", translate), mock.patch.object(main.library, "_log") as log:
            bad = asyncio.run(main.library._translate_scrape_text(source, "简介", "TEST-1", "openrouter", {}))
            good = asyncio.run(main.library._translate_scrape_text(source, "标题", "TEST-1", "openrouter", {}))
        self.assertEqual(bad, source)
        self.assertEqual(good, "今天天气真好啊。")
        self.assertEqual(translate.await_args.kwargs["from_lang"], "ja")
        self.assertIn("译文出现异常连续重复", log.call_args.args[0])

    def test_default_provider_is_selected_on_backend(self):
        expected = {"success": True, "result": "中文", "provider": "google"}
        with mock.patch.object(translator, "translate_google", mock.AsyncMock(return_value=expected)) as call:
            result = asyncio.run(translator.translate(
                "日本語", None, {"default_translate_provider": "google",
                              "translate_provider_configs": {"google": {"api_key": "key"}}}))
        self.assertEqual(result, expected)
        call.assert_awaited_once()

    def test_openai_compatible_request_uses_saved_endpoint_model_and_proxy(self):
        _Client.response = _Response({"choices": [{"message": {"content": "中文标题"}}]})
        cfg = {"api_key": "secret", "base_url": "https://gateway.example/v1", "model": "model-x",
               "_proxy": "http://proxy:7890"}
        with mock.patch.object(translator.httpx, "AsyncClient", _Client):
            result = asyncio.run(translator.translate_openai_compatible("日本語", "custom_openai", cfg, "ja", "zh", 30))
        self.assertTrue(result["success"])
        url, request, client = _Client.last
        self.assertEqual(url, "https://gateway.example/v1/chat/completions")
        self.assertEqual(request["json"]["model"], "model-x")
        self.assertEqual(request["headers"]["Authorization"], "Bearer secret")
        self.assertEqual(client["proxy"], "http://proxy:7890")

    def test_deepl_protocol_and_google_html_unescape(self):
        _Client.response = _Response({"translations": [{"text": "中文"}]})
        with mock.patch.object(translator.httpx, "AsyncClient", _Client):
            result = asyncio.run(translator.translate_deepl(
                "日本語", {"api_key": "k", "base_url": "https://api-free.deepl.com"}, "ja", "zh", 30))
        self.assertEqual(result["result"], "中文")
        self.assertEqual(_Client.last[0], "https://api-free.deepl.com/v2/translate")
        self.assertEqual(_Client.last[1]["headers"]["Authorization"], "DeepL-Auth-Key k")

        _Client.response = _Response({"data": {"translations": [{"translatedText": "A &amp; B"}]}})
        with mock.patch.object(translator.httpx, "AsyncClient", _Client):
            result = asyncio.run(translator.translate_google(
                "A and B", {"api_key": "k", "base_url": "https://translation.googleapis.com"}, "auto", "zh", 30))
        self.assertEqual(result["result"], "A & B")

    def test_all_added_provider_dispatch_paths_return_translation(self):
        providers = {
            "baidu": "translate_baidu", "aliyun": "translate_aliyun",
            "deepl": "translate_deepl", "youdao": "translate_youdao",
            "microsoft": "translate_microsoft", "google": "translate_google",
            "openai": "translate_openai_compatible",
            "deepseek": "translate_openai_compatible",
            "grok": "translate_openai_compatible",
            "openrouter": "translate_openai_compatible",
            "siliconflow": "translate_openai_compatible",
            "custom_openai": "translate_openai_compatible",
            "claude": "translate_claude", "gemini": "translate_gemini",
        }
        for provider, function_name in providers.items():
            with self.subTest(provider=provider), mock.patch.object(
                    translator, function_name,
                    mock.AsyncMock(return_value={
                        "success": True, "result": "中文", "provider": provider})) as call:
                result = asyncio.run(translator.translate(
                    "日本語", provider, {"translate_provider_configs": {provider: {}}}))
            self.assertTrue(result["success"])
            call.assert_awaited_once()


class TranslationConfigTests(unittest.TestCase):
    def test_preview_uses_unsaved_model_and_saved_secret_without_saving(self):
        saved = {"translate_provider_configs": {"openrouter": {"api_key": "saved-key", "model": "saved-model"}}}
        test_client = TestClient(main.app)
        with mock.patch.object(main, "load_config", return_value=saved), \
                mock.patch.object(main, "save_config") as save, \
                mock.patch.object(main, "translate", mock.AsyncMock(return_value={"success": True, "result": "你好"})) as translate:
            response = test_client.post("/api/translate/test", json={
                "provider": "openrouter", "settings": {"api_key": "***-key", "model": "new-model"},
            })
        self.assertTrue(response.json()["success"])
        preview = translate.await_args.args[2]["translate_provider_configs"]["openrouter"]
        self.assertEqual(preview["api_key"], "saved-key")
        self.assertEqual(preview["model"], "new-model")
        self.assertEqual(saved["translate_provider_configs"]["openrouter"]["model"], "saved-model")
        save.assert_not_called()

    def test_nested_translation_secrets_are_masked(self):
        config = {"translate_provider_configs": {
            "openai": {"api_key": "sk-12345678", "model": "m"},
            "youdao": {"app_secret": "abcdefgh"},
        }}
        with mock.patch.object(main, "load_config", return_value=config):
            response = asyncio.run(main.api_get_config())
        body = json.loads(response.body)
        self.assertEqual(body["translate_provider_configs"]["openai"]["api_key"], "***5678")
        self.assertEqual(body["translate_provider_configs"]["youdao"]["app_secret"], "***efgh")
        self.assertEqual(body["translate_provider_configs"]["openai"]["model"], "m")

    def test_masked_nested_secret_is_preserved_when_saving(self):
        original = {"translate_provider_configs": {"openai": {"api_key": "sk-original", "model": "old"}}}
        captured = {}

        def save(value):
            captured.update(value)
            return True

        request = main.ConfigUpdateRequest(translate_provider_configs={
            "openai": {"api_key": "***inal", "model": "new"}})
        with mock.patch.object(main, "load_config", return_value=original), \
                mock.patch.object(main, "save_config", side_effect=save), \
                mock.patch.object(main.library, "ensure_monitor"):
            result = asyncio.run(main.api_set_config(request))
        self.assertTrue(result["success"])
        self.assertEqual(captured["translate_provider_configs"]["openai"]["api_key"], "sk-original")
        self.assertEqual(captured["translate_provider_configs"]["openai"]["model"], "new")


if __name__ == "__main__":
    unittest.main()
