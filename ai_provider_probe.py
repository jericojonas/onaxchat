"""Verify proposed provider slots using synthetic tool and vision requests."""

import ipaddress
import json
import os
import re
from urllib.parse import quote, urlsplit

import httpx

from ai_settings import MODEL_NAME
from ai_vault import endpoint_for


_PIXEL = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4"
          "//8/AAX+Av4N70a4AAAAAElFTkSuQmCC")
_SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}},
           "required": ["ok"], "additionalProperties": False}
_GOOGLE_SCHEMA = {"type": "OBJECT", "properties": {"ok": {"type": "BOOLEAN"}}, "required": ["ok"]}
_INSTRUCTION = "Ini uji sintetis. Kembalikan ok bernilai true."


class ProbeError(ValueError):
    pass


def qwen_origin():
    value = os.environ.get("CHAT_AI_QWEN_URL", "").strip()
    if not value:
        raise ProbeError("Koneksi Qwen belum dikonfigurasi.")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        parsed.port
        loopback = hostname == "localhost" or (
            hostname is not None and ipaddress.ip_address(hostname).is_loopback)
    except ValueError:
        raise ProbeError("Alamat Qwen harus menggunakan loopback.") from None
    if (parsed.scheme not in {"http", "https"} or not loopback or parsed.username or parsed.password
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise ProbeError("Alamat Qwen harus menggunakan loopback.")
    return value.rstrip("/")


def _provider_error(error, key):
    """HTTP status plus the provider's own error code/message, with the token removed."""
    detail = ""
    try:
        body = error.response.json()
    except ValueError:
        body = None
    item = body.get("error") if isinstance(body, dict) else None
    if isinstance(item, dict):
        parts = [item.get("status") or item.get("type") or item.get("code"), item.get("message")]
        detail = " ".join(str(part) for part in parts if isinstance(part, (str, int)) and str(part))
    if key:
        detail = detail.replace(key, "[token]")
    detail = re.sub(r"\s+", " ", detail).strip()[:240]
    return f"HTTP {error.response.status_code}" + (f": {detail}" if detail else "")


async def _post(client, url, headers, payload, stage, key, *, timeout=None):
    try:
        kwargs = {"timeout": timeout} if timeout is not None else {}
        response = await client.post(url, headers=headers, json=payload, **kwargs)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as error:
        raise ProbeError(f"uji {stage}: {_provider_error(error, key)}") from None
    except httpx.HTTPError as error:
        raise ProbeError(f"uji {stage}: koneksi gagal ({type(error).__name__})") from None


async def list_models(provider, key, *, endpoint="", transport=None):
    models = set()
    try:
        endpoint = endpoint_for(provider, endpoint)
        async with httpx.AsyncClient(timeout=25, trust_env=False, transport=transport) as client:
            if provider == "gemini":
                token = None
                seen = set()
                for _ in range(20):
                    params = {"pageSize": 100}
                    if token:
                        params["pageToken"] = token
                    response = await client.get((endpoint or "https://generativelanguage.googleapis.com") + "/v1beta/models",
                                                headers={"x-goog-api-key": key}, params=params)
                    response.raise_for_status()
                    data = response.json()
                    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
                        raise ValueError("Format model tidak valid")
                    for item in data["models"]:
                        # Skip incomplete provider entries instead of hiding every usable model.
                        if (isinstance(item, dict) and isinstance(item.get("name"), str)
                                and item["name"].startswith("models/")
                                and isinstance(item.get("supportedGenerationMethods"), list)
                                and "generateContent" in item["supportedGenerationMethods"]
                                and MODEL_NAME.fullmatch(item["name"].removeprefix("models/"))):
                            models.add(item["name"].removeprefix("models/"))
                    token = data.get("nextPageToken")
                    if not token:
                        break
                    if not isinstance(token, str) or len(token) > 1024 or token in seen:
                        raise ValueError("Token halaman tidak valid")
                    seen.add(token)
                else:
                    raise ValueError("Daftar model terlalu banyak halaman")
            elif provider == "openai":
                response = await client.get((endpoint or "https://api.openai.com") + "/v1/models",
                                            headers={"Authorization": f"Bearer {key}"})
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                    raise ValueError("Format model tidak valid")
                for item in data["data"]:
                    if isinstance(item, dict) and isinstance(item.get("id"), str) and MODEL_NAME.fullmatch(item["id"]):
                        models.add(item["id"])
            elif provider == "qwen":
                response = await client.get((endpoint or qwen_origin()) + "/api/tags",
                                            headers={"Authorization": f"Bearer {key}"})
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict) or not isinstance(data.get("models"), list):
                    raise ValueError("Format model tidak valid")
                for item in data["models"]:
                    if isinstance(item, dict) and isinstance(item.get("name"), str) and MODEL_NAME.fullmatch(item["name"]):
                        models.add(item["name"])
            else:
                raise ValueError("Provider tidak didukung")
    except httpx.HTTPStatusError as error:
        raise ProbeError(f"Daftar model tidak dapat dimuat: {_provider_error(error, key)}.") from None
    except (httpx.HTTPError, ValueError, TypeError) as error:
        raise ProbeError(f"Daftar model tidak dapat dimuat ({type(error).__name__}).") from None
    return sorted(models)


def _google_call(payload):
    candidates = payload.get("candidates") if isinstance(payload, dict) else None
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise ProbeError("Respons fungsi Gemini tidak valid.")
    content = candidates[0].get("content", {})
    parts = content.get("parts", []) if isinstance(content, dict) else []
    if not any(isinstance(part, dict) and isinstance(part.get("functionCall"), dict)
               and part["functionCall"].get("name") == "tes"
               and isinstance(part["functionCall"].get("args"), dict)
               and set(part["functionCall"]["args"]) == {"ok"}
               and part["functionCall"]["args"]["ok"] is True for part in parts):
        raise ProbeError("Model Gemini tidak mengembalikan panggilan fungsi yang diminta.")


def _google_json(payload):
    candidates = payload.get("candidates") if isinstance(payload, dict) else None
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise ProbeError("Respons gambar Gemini tidak valid.")
    content = candidates[0].get("content", {})
    parts = content.get("parts", []) if isinstance(content, dict) else []
    texts = [part["text"] for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str)
             and not part.get("thought")]
    value = json.loads(texts[0]) if len(texts) == 1 else None
    if not isinstance(value, dict) or set(value) != {"ok"} or value["ok"] is not True:
        raise ProbeError("Model Gemini tidak mengembalikan JSON gambar yang diminta.")


def _openai_output(payload, kind):
    if not isinstance(payload, dict) or payload.get("status") != "completed" or not isinstance(payload.get("output"), list):
        raise ProbeError("Respons OpenAI belum selesai atau tidak valid.")
    if kind == "tool":
        calls = [item for item in payload["output"] if isinstance(item, dict)
                 and item.get("type") == "function_call" and item.get("name") == "tes"]
        arguments = json.loads(calls[0].get("arguments", "")) if len(calls) == 1 else None
        if not isinstance(arguments, dict) or set(arguments) != {"ok"} or arguments["ok"] is not True:
            raise ProbeError("Model OpenAI tidak mengembalikan panggilan fungsi yang diminta.")
    else:
        texts = [part["text"] for item in payload["output"] if isinstance(item, dict) and item.get("type") == "message"
                 for part in item.get("content", []) if isinstance(part, dict)
                 and part.get("type") == "output_text" and isinstance(part.get("text"), str)]
        value = json.loads(texts[0]) if len(texts) == 1 else None
        if not isinstance(value, dict) or set(value) != {"ok"} or value["ok"] is not True:
            raise ProbeError("Model OpenAI tidak mengembalikan JSON gambar yang diminta.")


async def verify(slots, *, transport=None):
    async with httpx.AsyncClient(timeout=25, trust_env=False, transport=transport) as client:
        for index, slot in enumerate(slots):
            label = f"Slot {index + 1} ({slot['provider']} {slot['model']}) gagal"
            try:
                await _verify_slot(client, slot)
            except ProbeError as error:
                message = str(error)
                raise ProbeError(f"{label} {message}" if message.startswith("uji ") else f"{label}: {message}") from None
            except (httpx.HTTPError, ValueError, TypeError, KeyError) as error:
                raise ProbeError(f"{label} uji token, model, fungsi, atau gambar ({type(error).__name__}).") from None


async def _verify_slot(client, slot):
    endpoint = endpoint_for(slot["provider"], slot.get("endpoint", ""))
    if slot["provider"] == "gemini":
        model = slot["model"].removeprefix("models/")
        if "/" in model:
            raise ProbeError("Nama model Gemini tidak didukung.")
        url = f"{endpoint or 'https://generativelanguage.googleapis.com'}/v1beta/models/{quote(model, safe='')}:generateContent"
        headers = {"x-goog-api-key": slot["key"]}
        tool = {"contents": [{"role": "user", "parts": [{"text": "Panggil fungsi tes dengan ok=true."}]}],
                "tools": [{"functionDeclarations": [{"name": "tes", "description": "Uji sintetis",
                                                        "parameters": _GOOGLE_SCHEMA}]}],
                "toolConfig": {"functionCallingConfig": {"mode": "ANY"}}}
        vision = {"contents": [{"role": "user", "parts": [
            {"inlineData": {"mimeType": "image/png", "data": _PIXEL}}, {"text": _INSTRUCTION}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": _GOOGLE_SCHEMA,
                                 "thinkingConfig": {"thinkingLevel": "low"}}}
        _google_call(await _post(client, url, headers, tool, "fungsi", slot["key"]))
        _google_json(await _post(client, url, headers, vision, "gambar", slot["key"]))
    elif slot["provider"] == "openai":
        url = (endpoint or "https://api.openai.com") + "/v1/responses"
        headers = {"Authorization": f"Bearer {slot['key']}"}
        base = {"model": slot["model"], "store": False, "reasoning": {"effort": "low"},
                "max_output_tokens": 1024}
        tool = {**base, "input": "Panggil fungsi tes dengan ok=true.",
                "tools": [{"type": "function", "name": "tes", "description": "Uji sintetis",
                           "parameters": _SCHEMA, "strict": True}], "tool_choice": "required"}
        vision = {**base, "instructions": _INSTRUCTION, "input": [{"role": "user", "content": [
            {"type": "input_text", "text": _INSTRUCTION},
            {"type": "input_image", "image_url": f"data:image/png;base64,{_PIXEL}"}]}],
                  "text": {"format": {"type": "json_schema", "name": "cs_response",
                                      "strict": True, "schema": _SCHEMA}}}
        _openai_output(await _post(client, url, headers, tool, "fungsi", slot["key"]), "tool")
        _openai_output(await _post(client, url, headers, vision, "gambar", slot["key"]), "image")
    elif slot["provider"] == "qwen":
        url = (endpoint or qwen_origin()) + "/api/chat"
        headers = {"Authorization": f"Bearer {slot['key']}"}
        base = {"model": slot["model"], "stream": False, "think": False, "truncate": False, "shift": False,
                "options": {"temperature": 0, "num_ctx": 65536, "num_predict": 2048}}
        function = {"name": "tes", "description": "Uji sintetis", "parameters": _SCHEMA}
        envelope = {"oneOf": [{"type": "object", "description": function["description"],
                               "properties": {"name": {"type": "string", "const": function["name"]},
                                              "arguments": function["parameters"]},
                               "required": ["name", "arguments"], "additionalProperties": False}]}
        tool = {**base, "messages": [{"role": "user", "content":
                "Pilih tepat satu fungsi dan kembalikan JSON name dan arguments sesuai schema:\n"
                + json.dumps([function], ensure_ascii=False)}], "format": envelope}
        vision = {**base, "messages": [{"role": "user", "content": _INSTRUCTION, "images": [_PIXEL]}],
                  "format": _SCHEMA}
        data = await _post(client, url, headers, tool, "fungsi", slot["key"], timeout=120)
        value = _qwen_json(data)
        if (set(value) != {"name", "arguments"} or value["name"] != "tes"
                or not isinstance(value["arguments"], dict) or set(value["arguments"]) != {"ok"}
                or value["arguments"]["ok"] is not True):
            raise ProbeError("Model Qwen tidak mengembalikan panggilan fungsi yang diminta.")
        data = await _post(client, url, headers, vision, "gambar", slot["key"], timeout=120)
        value = _qwen_json(data)
        if set(value) != {"ok"} or value["ok"] is not True:
            raise ProbeError("Model Qwen tidak mengembalikan JSON gambar yang diminta.")
    else:
        raise ProbeError("Provider tidak didukung.")


def _qwen_json(data):
    if (not isinstance(data, dict) or data.get("done") is not True or data.get("done_reason") != "stop"
            or type(data.get("prompt_eval_count")) is not int or not 0 < data["prompt_eval_count"] < 29696
            or type(data.get("eval_count")) is not int or not 0 < data["eval_count"] < 2048
            or not isinstance(data.get("message"), dict)
            or not isinstance(data["message"].get("content"), str)):
        raise ProbeError("Respons Qwen tidak lengkap atau konteks melampaui batas.")
    value = json.loads(data["message"]["content"])
    if not isinstance(value, dict):
        raise ProbeError("Respons Qwen bukan objek JSON.")
    return value
