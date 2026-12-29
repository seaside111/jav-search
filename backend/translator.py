"""统一翻译入口：传统翻译 API、原生大模型 API 与 OpenAI 兼容网关。"""
import asyncio
import base64
import hashlib
import hmac
import html
import random
import re
import time
import urllib.parse
import uuid
from datetime import datetime, timezone

import httpx

BAIDU_TRANSLATE_URL = "https://fanyi-api.baidu.com/api/trans/vip/translate"
ALIYUN_TRANSLATE_URL = "https://mt.cn-hangzhou.aliyuncs.com/"

# 地址和模型均可在设置页覆盖。
PROVIDER_DEFAULTS = {
    "deepl": {"base_url": ""},
    "youdao": {"base_url": "https://openapi.youdao.com/api"},
    "microsoft": {"base_url": "https://api.cognitive.microsofttranslator.com"},
    "google": {"base_url": "https://translation.googleapis.com"},
    "openai": {"base_url": "https://api.openai.com/v1", "model": "gpt-6-luna"},
    "deepseek": {"base_url": "https://api.deepseek.com", "model": "deepseek-flash"},
    "grok": {"base_url": "https://api.x.ai/v1", "model": "grok-4.5"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1", "model": "google/gemini-3.5-flash-lite"},
    "siliconflow": {"base_url": "https://api.siliconflow.cn/v1", "model": "deepseek-ai/DeepSeek-V3.2"},
    "custom_openai": {"base_url": "", "model": ""},
    "claude": {"base_url": "https://api.anthropic.com", "model": "claude-sonnet-4-6"},
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta", "model": "gemini-3.5-flash-lite"},
}
OPENAI_COMPATIBLE = {"openai", "deepseek", "grok", "openrouter", "siliconflow", "custom_openai"}
LEGACY_MODELS = {
    "openai": {"gpt-4.1-mini", "gpt-4.1-mini-2025-04-14"},
    "deepseek": {"deepseek-v4-flash"},
    "openrouter": {"google/gemini-2.5-flash"},
    "claude": {"claude-sonnet-4-5", "claude-sonnet-4-5-20250929"},
    "gemini": {"gemini-2.5-flash"},
}
TRANSLATION_SECRET_FIELDS = {"api_key", "secret_key", "app_secret", "access_key_secret", "subscription_key"}


def translation_provider_config(config: dict, provider: str) -> dict:
    defaults = PROVIDER_DEFAULTS.get(provider, {})
    result = dict(defaults)
    nested = config.get("translate_provider_configs") or {}
    if isinstance(nested.get(provider), dict):
        result.update(nested[provider])
    # 兼容旧版百度、阿里顶层配置，升级后无需重新填写。
    if provider == "baidu":
        result.setdefault("app_id", config.get("baidu_app_id", ""))
        result.setdefault("secret_key", config.get("baidu_secret_key", ""))
    elif provider == "aliyun":
        result.setdefault("access_key_id", config.get("aliyun_access_key_id", ""))
        result.setdefault("access_key_secret", config.get("aliyun_access_key_secret", ""))
    if provider != "baidu":
        result = {key: value.strip() if isinstance(value, str) else "" for key, value in result.items()}
        for key in defaults:
            result[key] = result[key] or defaults[key]
        if provider == "youdao" and result["base_url"].rstrip("/") == "https://openapi.youdao.com/v2/api":
            result["base_url"] = defaults["base_url"]
        if provider == "openrouter":
            result["base_url"] = _compatible_base_url(provider, result["base_url"])
        if (provider in LEGACY_MODELS and result["model"] in LEGACY_MODELS[provider]
                and (result["base_url"] + "/").startswith(defaults["base_url"] + "/")):
            result["model"] = defaults["model"]
    return result


def _timeout(config: dict) -> float:
    try:
        return max(5.0, min(120.0, float(config.get("translate_timeout_seconds", 30))))
    except (TypeError, ValueError):
        return 30.0


def _failure(provider: str, reason: str) -> dict:
    return {"success": False, "error": f"{provider}：{reason}"}


def _error(provider: str, exc: Exception) -> dict:
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            body = exc.response.json()
        except ValueError:
            body = None
        reason = _service_error(body)
        return _failure(provider, f"HTTP {exc.response.status_code}" + (f"（{reason}）" if reason else ""))
    if isinstance(exc, httpx.TimeoutException):
        return _failure(provider, "请求超时")
    if isinstance(exc, httpx.ProxyError):
        return _failure(provider, "代理连接失败")
    if isinstance(exc, httpx.RequestError):
        return _failure(provider, f"无法完成网络请求（{type(exc).__name__}）")
    if isinstance(exc, httpx.InvalidURL):
        return _failure(provider, "API 地址无效")
    return _failure(provider, "无法读取服务响应，请检查 API 地址和接口类型")


def _service_error(body) -> str:
    if not isinstance(body, dict):
        return ""
    error = body.get("error") or body
    if isinstance(error, str):
        return error[:300]
    if not isinstance(error, dict):
        return ""
    message = error.get("message") or error.get("Message") or ""
    code = error.get("code") or error.get("Code") or error.get("status")
    return f"{f'[{code}] ' if code else ''}{message}".strip()[:300]


def _endpoint(base_url: str, path: str, version: str = "") -> str:
    base_url = base_url.rstrip("/")
    if base_url.endswith(path):
        return base_url
    if version and not base_url.endswith(version):
        base_url += version
    return base_url + path


def _clean_llm_text(value: str) -> str:
    value = (value or "").strip()
    if value.startswith("```") and value.endswith("```"):
        lines = value.splitlines()[1:-1]
        value = "\n".join(lines).strip()
    return value


def _llm_result(provider: str, content: str) -> dict:
    result = _clean_llm_text(content)
    if not result:
        return _failure(provider, "模型未返回译文，请检查模型和服务商限制")
    return {"success": True, "result": result, "provider": provider}


def _language_name(code: str) -> str:
    return {"auto": "automatically detected source language", "ja": "Japanese", "zh": "Simplified Chinese",
            "zh-cn": "Simplified Chinese", "zh-tw": "Traditional Chinese", "en": "English",
            "ko": "Korean", "fr": "French", "de": "German", "es": "Spanish"}.get((code or "").lower(), code)


def _llm_messages(text: str, from_lang: str, to_lang: str) -> list[dict]:
    return [
        {"role": "system", "content":
            f"You are a professional translator. Translate from {_language_name(from_lang)} to {_language_name(to_lang)}. "
            "Preserve paragraph breaks, names, identifiers and formatting. Repeat words or phrases only where the "
            "source repeats them. Return only the translation; "
            "do not explain, label, quote, censor, or summarize it."},
        {"role": "user", "content": text},
    ]


async def translate_baidu(text, cfg, from_lang, to_lang, timeout):
    app_id, secret = cfg.get("app_id", ""), cfg.get("secret_key", "")
    if not app_id or not secret:
        return {"success": False, "error": "未配置百度翻译 APP ID / Secret Key"}
    salt = str(random.randint(32768, 65536))
    params = {"q": text, "from": from_lang, "to": to_lang, "appid": app_id, "salt": salt,
              "sign": hashlib.md5((app_id + text + salt + secret).encode()).hexdigest()}
    try:
        async with httpx.AsyncClient(timeout=timeout, proxy=cfg.get("_proxy") or None) as client:
            data = (await client.get(BAIDU_TRANSLATE_URL, params=params)).json()
        if "trans_result" in data:
            return {"success": True, "result": "\n".join(x["dst"] for x in data["trans_result"]), "provider": "baidu"}
        return {"success": False, "error": f"百度翻译错误码: {data.get('error_code', 'unknown')} {data.get('error_msg', '')}"}
    except Exception as exc:
        return _error("百度翻译", exc)


async def translate_aliyun(text, cfg, from_lang, to_lang, timeout):
    key_id, secret = cfg.get("access_key_id", ""), cfg.get("access_key_secret", "")
    if not key_id or not secret:
        return {"success": False, "error": "未配置阿里云 Access Key"}
    params = {"Action": "TranslateGeneral", "Version": "2018-10-12", "AccessKeyId": key_id,
              "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "Format": "JSON",
              "SignatureMethod": "HMAC-SHA1", "SignatureVersion": "1.0", "SignatureNonce": str(uuid.uuid4())}
    body = {"SourceLanguage": "zh" if from_lang == "zh-cn" else from_lang,
              "TargetLanguage": "zh" if to_lang == "zh-cn" else to_lang,
              "SourceText": text, "FormatType": "text", "Scene": "general"}
    query = urllib.parse.urlencode(sorted({**params, **body}.items()), quote_via=urllib.parse.quote)
    sign_text = f"POST&%2F&{urllib.parse.quote(query, safe='')}"
    params["Signature"] = base64.b64encode(hmac.new((secret + "&").encode(), sign_text.encode(), hashlib.sha1).digest()).decode()
    try:
        async with httpx.AsyncClient(timeout=timeout, proxy=cfg.get("_proxy") or None) as client:
            resp = await client.post(ALIYUN_TRANSLATE_URL, params=params, data=body)
            resp.raise_for_status()
            data = resp.json()
        if str(data.get("Code")) == "200" and data.get("Data"):
            return {"success": True, "result": data["Data"]["Translated"], "provider": "aliyun"}
        return {"success": False, "error": f"阿里云翻译错误: [{data.get('Code', 'unknown')}] {data.get('Message', '')}"}
    except Exception as exc:
        return _error("阿里云翻译", exc)


async def translate_deepl(text, cfg, from_lang, to_lang, timeout):
    key = cfg.get("api_key", "")
    if not key:
        return {"success": False, "error": "未配置 DeepL API Key"}
    target = {"zh": "ZH-HANS", "zh-cn": "ZH-HANS", "zh-tw": "ZH-HANT"}.get(to_lang, to_lang.upper())
    body = {"text": [text], "target_lang": target}
    if from_lang != "auto":
        body["source_lang"] = "ZH" if from_lang in {"zh-cn", "zh-tw"} else from_lang.upper()
    base_url = cfg.get("base_url") or ("https://api-free.deepl.com" if key.endswith(":fx") else "https://api.deepl.com")
    url = _endpoint(base_url, "/translate", "/v2")
    try:
        async with httpx.AsyncClient(timeout=timeout, proxy=cfg.get("_proxy") or None) as client:
            resp = await client.post(url, headers={"Authorization": f"DeepL-Auth-Key {key}"}, json=body)
            resp.raise_for_status(); data = resp.json()
        return {"success": True, "result": "\n".join(x["text"] for x in data["translations"]), "provider": "deepl"}
    except Exception as exc:
        return _error("DeepL", exc)


def _youdao_truncate(text: str) -> str:
    return text if len(text) <= 20 else text[:10] + str(len(text)) + text[-10:]


async def translate_youdao(text, cfg, from_lang, to_lang, timeout):
    app_key, secret = cfg.get("app_key", ""), cfg.get("app_secret", "")
    if not app_key or not secret:
        return {"success": False, "error": "未配置有道智云应用 ID / 应用密钥"}
    salt, curtime = str(uuid.uuid4()), str(int(time.time()))
    chinese = {"zh": "zh-CHS", "zh-cn": "zh-CHS", "zh-tw": "zh-CHT"}
    params = {"q": text, "from": chinese.get(from_lang, from_lang), "to": chinese.get(to_lang, to_lang),
              "appKey": app_key, "salt": salt, "signType": "v3", "curtime": curtime}
    params["sign"] = hashlib.sha256((app_key + _youdao_truncate(text) + salt + curtime + secret).encode()).hexdigest()
    try:
        async with httpx.AsyncClient(timeout=timeout, proxy=cfg.get("_proxy") or None) as client:
            resp = await client.post(cfg.get("base_url", PROVIDER_DEFAULTS["youdao"]["base_url"]), data=params)
            resp.raise_for_status()
            data = resp.json()
        if str(data.get("errorCode")) == "0" and data.get("translation"):
            return {"success": True, "result": "\n".join(data["translation"]), "provider": "youdao"}
        return {"success": False, "error": f"有道翻译错误码: {data.get('errorCode', 'unknown')}"}
    except Exception as exc:
        return _error("有道翻译", exc)


async def translate_microsoft(text, cfg, from_lang, to_lang, timeout):
    key = cfg.get("subscription_key", "")
    if not key:
        return {"success": False, "error": "未配置 Microsoft Translator 订阅密钥"}
    chinese = {"zh": "zh-Hans", "zh-cn": "zh-Hans", "zh-tw": "zh-Hant"}
    params = {"api-version": "3.0", "to": chinese.get(to_lang, to_lang)}
    if from_lang != "auto": params["from"] = chinese.get(from_lang, from_lang)
    headers = {"Ocp-Apim-Subscription-Key": key, "Content-Type": "application/json"}
    if cfg.get("region"): headers["Ocp-Apim-Subscription-Region"] = cfg["region"]
    base_url = cfg.get("base_url", PROVIDER_DEFAULTS["microsoft"]["base_url"])
    try:
        version = "/translator/text/v3.0" if httpx.URL(base_url).host.endswith(".cognitiveservices.azure.com") else ""
        url = _endpoint(base_url, "/translate", version)
        async with httpx.AsyncClient(timeout=timeout, proxy=cfg.get("_proxy") or None) as client:
            resp = await client.post(url, params=params, headers=headers, json=[{"Text": text}])
            resp.raise_for_status(); data = resp.json()
        return {"success": True, "result": data[0]["translations"][0]["text"], "provider": "microsoft"}
    except Exception as exc:
        return _error("Microsoft Translator", exc)


async def translate_google(text, cfg, from_lang, to_lang, timeout):
    key = cfg.get("api_key", "")
    if not key:
        return {"success": False, "error": "未配置 Google Cloud Translation API Key"}
    body = {"q": text, "target": "zh-CN" if to_lang in {"zh", "zh-cn"} else to_lang, "format": "text"}
    if from_lang != "auto":
        body["source"] = {"zh-cn": "zh-CN", "zh-tw": "zh-TW"}.get(from_lang, from_lang)
    url = _endpoint(cfg.get("base_url", PROVIDER_DEFAULTS["google"]["base_url"]), "/language/translate/v2")
    try:
        async with httpx.AsyncClient(timeout=timeout, proxy=cfg.get("_proxy") or None) as client:
            resp = await client.post(url, headers={"x-goog-api-key": key}, json=body)
            resp.raise_for_status(); data = resp.json()
        return {"success": True, "result": "\n".join(html.unescape(x["translatedText"]) for x in data["data"]["translations"]), "provider": "google"}
    except Exception as exc:
        return _error("Google 翻译", exc)


async def translate_openai_compatible(text, provider, cfg, from_lang, to_lang, timeout):
    key = cfg.get("api_key", "")
    base_url = _compatible_base_url(provider, cfg.get("base_url", ""))
    model = cfg.get("model", "")
    if not key or not base_url or not model:
        return {"success": False, "error": f"未完整配置 {provider} 的 API Key、API 地址和模型"}
    try:
        request_body = {"model": model, "messages": _llm_messages(text, from_lang, to_lang)}
        if provider == "deepseek": request_body["thinking"] = {"type": "disabled"}
        if provider == "siliconflow": request_body["enable_thinking"] = False
        async with httpx.AsyncClient(timeout=timeout, proxy=cfg.get("_proxy") or None) as client:
            resp = await client.post(_endpoint(base_url, "/chat/completions"), headers={"Authorization": f"Bearer {key}"},
                json=request_body)
            resp.raise_for_status(); data = resp.json()
        if data.get("error") or (not data.get("choices") and data.get("message")):
            return _failure(provider, _service_error(data) or "服务返回错误")
        choices = data.get("choices") or []
        choice = choices[0] if choices else {}
        if choice.get("error"):
            return _failure(provider, _service_error(choice) or "模型生成失败")
        if choice.get("finish_reason") in {"length", "content_filter", "error"}:
            return _failure(provider, f"模型生成中断（{choice['finish_reason']}）")
        message = choice.get("message") or {}
        if message.get("refusal"):
            return _failure(provider, "模型拒绝翻译")
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(x.get("text") or "" for x in content if isinstance(x, dict) and x.get("type", "text") == "text")
        return _llm_result(provider, content)
    except Exception as exc:
        return _error(provider, exc)


async def translate_claude(text, cfg, from_lang, to_lang, timeout):
    key, base_url, model = cfg.get("api_key", ""), cfg.get("base_url", "").rstrip("/"), cfg.get("model", "")
    if not key or not base_url or not model:
        return {"success": False, "error": "未完整配置 Claude 的 API Key、API 地址和模型"}
    messages = _llm_messages(text, from_lang, to_lang)
    try:
        async with httpx.AsyncClient(timeout=timeout, proxy=cfg.get("_proxy") or None) as client:
            resp = await client.post(_endpoint(base_url, "/messages", "/v1"), headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                json={"model": model, "max_tokens": 4096,
                      "system": messages[0]["content"], "messages": messages[1:]})
            resp.raise_for_status(); data = resp.json()
        if data.get("stop_reason") in {"max_tokens", "refusal", "model_context_window_exceeded"}:
            return _failure("Claude", f"模型生成中断（{data['stop_reason']}）")
        content = "".join(x.get("text", "") for x in data.get("content", []) if x.get("type") == "text")
        return _llm_result("claude", content)
    except Exception as exc:
        return _error("Claude", exc)


async def translate_gemini(text, cfg, from_lang, to_lang, timeout):
    key, base_url, model = cfg.get("api_key", ""), cfg.get("base_url", "").rstrip("/"), cfg.get("model", "")
    if not key or not base_url or not model:
        return {"success": False, "error": "未完整配置 Gemini 的 API Key、API 地址和模型"}
    system = _llm_messages(text, from_lang, to_lang)[0]["content"]
    model = urllib.parse.quote(model.removeprefix("models/"), safe="-_.")
    if base_url.endswith(":generateContent"):
        base_url = base_url.rsplit("/models/", 1)[0]
    if base_url == "https://generativelanguage.googleapis.com":
        base_url = PROVIDER_DEFAULTS["gemini"]["base_url"]
    url = f"{base_url}/models/{model}:generateContent"
    try:
        async with httpx.AsyncClient(timeout=timeout, proxy=cfg.get("_proxy") or None) as client:
            resp = await client.post(url, headers={"x-goog-api-key": key}, json={
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": text}]}]})
            resp.raise_for_status(); data = resp.json()
        blocked = (data.get("promptFeedback") or {}).get("blockReason")
        candidates = data.get("candidates") or []
        candidate = candidates[0] if candidates else {}
        reason = blocked or candidate.get("finishReason")
        if reason and reason not in {"STOP", "FINISH_REASON_UNSPECIFIED"}:
            return _failure("Gemini", f"模型生成中断（{reason}）")
        parts = (candidate.get("content") or {}).get("parts") or []
        return _llm_result("gemini", "".join(x.get("text", "") for x in parts if not x.get("thought")))
    except Exception as exc:
        return _error("Gemini", exc)


async def _get_json(client, url, **kwargs):
    response = await client.get(url, **kwargs)
    response.raise_for_status()
    return response.json()


async def _model_account_summary(client, base_url, provider):
    try:
        if provider == "openrouter":
            try:
                credits = (await _get_json(client, base_url + "/credits", timeout=5))["data"]
                remaining = float(credits["total_credits"]) - float(credits["total_usage"])
                return [{"label": "账户余额", "amount": f"{remaining:.4f}", "currency": "USD"}]
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {401, 403}:
                    return []
            key_info = (await _get_json(client, base_url + "/key", timeout=5))["data"]
            if key_info.get("limit_remaining") is not None:
                return [{"label": "API Key 剩余额度", "amount": key_info["limit_remaining"], "currency": "USD"}]
        elif provider == "deepseek":
            balance = await _get_json(client, PROVIDER_DEFAULTS["deepseek"]["base_url"] + "/user/balance", timeout=5)
            return [{"label": "充值余额", "amount": item["topped_up_balance"], "currency": item["currency"]}
                    for item in balance["balance_infos"]]
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        pass
    return []


def _compatible_base_url(provider: str, base_url: str) -> str:
    base_url = base_url.rstrip("/").removesuffix("/chat/completions")
    if provider == "openrouter" and base_url.rstrip("/") in {"https://openrouter.ai", "https://openrouter.ai/api"}:
        return PROVIDER_DEFAULTS[provider]["base_url"]
    return base_url


async def translation_models(provider: str, config: dict) -> dict:
    if provider not in OPENAI_COMPATIBLE:
        return _failure(provider, "此渠道不支持从设置页获取模型列表")
    cfg = translation_provider_config(config, provider)
    base_url = _compatible_base_url(provider, cfg["base_url"])
    key = cfg.get("api_key")
    if not key or not base_url:
        return _failure(provider, "请填写 API Key 和 API 地址")
    official = base_url.removesuffix("/v1") == PROVIDER_DEFAULTS[provider]["base_url"].removesuffix("/v1")
    path = "/models/user" if provider == "openrouter" and official else "/models"
    params = {"type": "chat"} if provider == "siliconflow" and official else None
    try:
        async with httpx.AsyncClient(timeout=_timeout(config), proxy=(config.get("proxy") or None),
                                     headers={"Authorization": f"Bearer {key}"}) as client:
            models_call = _get_json(client, base_url + path, params=params)
            if official and provider in {"openrouter", "deepseek"}:
                data, account = await asyncio.gather(
                    models_call, _model_account_summary(client, base_url, provider), return_exceptions=True)
                if isinstance(data, Exception):
                    raise data
                if isinstance(account, Exception):
                    account = []
            else:
                data, account = await models_call, []
        if data.get("error") or ("data" not in data and data.get("message")):
            return _failure(provider, _service_error(data) or "获取模型列表失败")
        models = {}
        for item in data["data"]:
            model_id = item.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue
            outputs = (item.get("architecture") or {}).get("output_modalities")
            if outputs and "text" not in outputs:
                continue
            name = item.get("name") or item.get("display_name")
            models[model_id] = {"id": model_id, "name": name if isinstance(name, str) else model_id}
        return {"success": True, "models": sorted(models.values(), key=lambda item: item["id"].lower()), "account": account}
    except Exception as exc:
        return _error(provider, exc)


def has_repeated_translation(source: str, translation: str) -> bool:
    """Detect long consecutive loops while allowing repetition already in the source."""
    original = re.sub(r"[\W_]+", "", source).casefold()
    result = re.sub(r"[\W_]+", "", translation).casefold()
    loops = re.finditer(r"(.)(?:\1){11,}|(..)(?:\2){5,}|(.{3,64}?)(?:\3){3,}", result)
    return any(match[0] not in original for match in loops)


async def translate(text: str, provider: str, config: dict, from_lang: str = "auto", to_lang: str = "zh") -> dict:
    """统一翻译入口；provider 为空时使用已保存的默认渠道。"""
    if not text or not text.strip(): return {"success": False, "error": "翻译内容为空"}
    provider = (provider or config.get("default_translate_provider") or "baidu").strip().lower()
    cfg, timeout = translation_provider_config(config, provider), _timeout(config)
    cfg["_proxy"] = config.get("proxy", "")
    if provider == "baidu": return await translate_baidu(text, cfg, from_lang, to_lang, timeout)
    if provider == "aliyun": return await translate_aliyun(text, cfg, from_lang, to_lang, timeout)
    if provider == "deepl": return await translate_deepl(text, cfg, from_lang, to_lang, timeout)
    if provider == "youdao": return await translate_youdao(text, cfg, from_lang, to_lang, timeout)
    if provider == "microsoft": return await translate_microsoft(text, cfg, from_lang, to_lang, timeout)
    if provider == "google": return await translate_google(text, cfg, from_lang, to_lang, timeout)
    if provider in OPENAI_COMPATIBLE: return await translate_openai_compatible(text, provider, cfg, from_lang, to_lang, timeout)
    if provider == "claude": return await translate_claude(text, cfg, from_lang, to_lang, timeout)
    if provider == "gemini": return await translate_gemini(text, cfg, from_lang, to_lang, timeout)
    return {"success": False, "error": f"不支持的翻译服务: {provider}"}
