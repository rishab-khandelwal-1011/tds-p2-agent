"""Unified multimodal multi-provider LLM client with tool calling and optional failover."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Settings

logger = logging.getLogger(__name__)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall]
    raw_assistant_message: dict[str, Any]


def _parse_json_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            return {"raw": raw}
    return {}


def _sanitize_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Strip JSON Schema keywords rejected by Gemini's functionDeclarations schema."""
    allowed_keys = {"type", "description", "enum", "items", "properties", "required"}
    cleaned: dict[str, Any] = {}
    for k, v in schema.items():
        if k not in allowed_keys:
            continue
        if k == "properties" and isinstance(v, dict):
            cleaned[k] = {pk: _sanitize_gemini_schema(pv) for pk, pv in v.items() if isinstance(pv, dict)}
        elif k == "items" and isinstance(v, dict):
            cleaned[k] = _sanitize_gemini_schema(v)
        else:
            cleaned[k] = v
    if "type" not in cleaned and "properties" not in cleaned:
        cleaned["type"] = "string"
    return cleaned


class LLMClient:
    """Async HTTP client for tool-calling + multimodal loops with automatic failover."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.http = httpx.AsyncClient(timeout=90.0)

    async def close(self) -> None:
        await self.http.aclose()

    async def complete(
        self,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMResponse:
        try:
            return await self._call_provider(
                provider=self.settings.llm_provider,
                base_url=self.settings.llm_base_url,
                model=self.settings.llm_model,
                api_key=self.settings.llm_api_key,
                system_prompt=system_prompt,
                messages=messages,
                tools=tools,
            )
        except Exception as primary_exc:
            if (
                self.settings.fallback_llm_provider
                and self.settings.fallback_llm_base_url
                and self.settings.fallback_llm_model
                and self.settings.fallback_llm_api_key
            ):
                logger.warning(
                    "Primary LLM (%s/%s) failed (%s); failing over to %s/%s.",
                    self.settings.llm_provider,
                    self.settings.llm_model,
                    primary_exc,
                    self.settings.fallback_llm_provider,
                    self.settings.fallback_llm_model,
                )
                return await self._call_provider(
                    provider=self.settings.fallback_llm_provider,
                    base_url=self.settings.fallback_llm_base_url,
                    model=self.settings.fallback_llm_model,
                    api_key=self.settings.fallback_llm_api_key,
                    system_prompt=system_prompt,
                    messages=messages,
                    tools=tools,
                )
            raise

    async def _call_provider(
        self,
        provider: str,
        base_url: str,
        model: str,
        api_key: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMResponse:
        for attempt in range(3):
            try:
                if provider == "gemini":
                    return await self._complete_gemini(base_url, model, api_key, system_prompt, messages, tools)
                if provider == "anthropic":
                    return await self._complete_anthropic(base_url, model, api_key, system_prompt, messages, tools)
                return await self._complete_openai(base_url, model, api_key, system_prompt, messages, tools)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {429, 500, 502, 503, 504} and attempt < 2:
                    await asyncio.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(
                    f"LLM API error {exc.response.status_code}: {exc.response.text[:500]}"
                ) from exc
            except httpx.TransportError:
                if attempt < 2:
                    await asyncio.sleep(2.0 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("Unreachable LLM retry loop")

    async def _complete_openai(
        self,
        base_url: str,
        model: str,
        api_key: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMResponse:
        oai_messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for m in messages:
            role = m.get("role")
            if role == "user_image":
                oai_messages.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": m.get("caption", "Image:")},
                            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{m['image_b64']}"}},
                        ],
                    }
                )
            elif role == "tool":
                oai_messages.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": str(m["content"])})
            elif role == "assistant" and "gemini_parts" in m:
                text = " ".join(p.get("text", "") for p in m["gemini_parts"] if "text" in p).strip()
                oai_messages.append({"role": "assistant", "content": text or "(tool call)"})
            else:
                oai_messages.append(m)

        oai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for t in tools
        ]
        payload = {
            "model": model,
            "messages": oai_messages,
            "tools": oai_tools,
            "tool_choice": "auto",
            "max_tokens": self.settings.llm_max_tokens,
            "temperature": 0.2,
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        resp = await self.http.post(f"{base_url}/chat/completions", json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        msg = data["choices"][0]["message"]
        tcalls: list[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            tcalls.append(
                ToolCall(
                    id=tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                    name=fn.get("name", ""),
                    arguments=_parse_json_args(fn.get("arguments")),
                )
            )
        return LLMResponse(
            text=(msg.get("content") or "").strip(),
            tool_calls=tcalls,
            raw_assistant_message=msg,
        )

    async def _complete_gemini(
        self,
        base_url: str,
        model: str,
        api_key: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMResponse:
        contents: list[dict[str, Any]] = []
        for m in messages:
            role = m["role"]
            if role == "user":
                contents.append({"role": "user", "parts": [{"text": str(m.get("content", ""))}]})
            elif role == "user_image":
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {"text": m.get("caption", "Image:")},
                            {"inlineData": {"mimeType": "image/png", "data": m["image_b64"]}},
                        ],
                    }
                )
            elif role == "assistant":
                if "gemini_parts" in m:
                    contents.append({"role": "model", "parts": m["gemini_parts"]})
                elif m.get("tool_calls"):
                    parts = [
                        {"functionCall": {"name": tc["function"]["name"], "args": _parse_json_args(tc["function"].get("arguments"))}}
                        for tc in m["tool_calls"]
                    ]
                    contents.append({"role": "model", "parts": parts})
                else:
                    contents.append({"role": "model", "parts": [{"text": str(m.get("content", ""))}]})
            elif role == "tool":
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": m["name"],
                                    "response": {"result": m["content"]},
                                }
                            }
                        ],
                    }
                )

        payload: dict[str, Any] = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"],
                            "description": t["description"],
                            "parameters": _sanitize_gemini_schema(t["parameters"]),
                        }
                        for t in tools
                    ]
                }
            ],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": self.settings.llm_max_tokens},
        }
        url = f"{base_url}/models/{model}:generateContent"
        resp = await self.http.post(url, params={"key": api_key}, json=payload)
        resp.raise_for_status()
        data = resp.json()
        parts = data["candidates"][0]["content"].get("parts", [])
        text_parts: list[str] = []
        tcalls: list[ToolCall] = []
        for p in parts:
            if "text" in p:
                text_parts.append(p["text"])
            if "functionCall" in p:
                fc = p["functionCall"]
                tcalls.append(
                    ToolCall(
                        id=f"call_{uuid.uuid4().hex[:8]}",
                        name=fc["name"],
                        arguments=_parse_json_args(fc.get("args")),
                    )
                )
        return LLMResponse(
            text="\n".join(text_parts).strip(),
            tool_calls=tcalls,
            raw_assistant_message={"role": "assistant", "gemini_parts": parts},
        )

    async def _complete_anthropic(
        self,
        base_url: str,
        model: str,
        api_key: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMResponse:
        ant_messages: list[dict[str, Any]] = []
        for m in messages:
            role = m["role"]
            if role == "user":
                ant_messages.append({"role": "user", "content": str(m.get("content", ""))})
            elif role == "user_image":
                ant_messages.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": m.get("caption", "Image:")},
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": m["image_b64"]}},
                        ],
                    }
                )
            elif role == "assistant":
                ant_messages.append({"role": "assistant", "content": m.get("anthropic_content", m.get("content", ""))})
            elif role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": m["tool_call_id"],
                    "content": str(m["content"]),
                }
                if ant_messages and ant_messages[-1]["role"] == "user" and isinstance(ant_messages[-1]["content"], list):
                    ant_messages[-1]["content"].append(block)
                else:
                    ant_messages.append({"role": "user", "content": [block]})

        payload = {
            "model": model,
            "max_tokens": self.settings.llm_max_tokens,
            "system": system_prompt,
            "messages": ant_messages,
            "tools": [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "input_schema": t["parameters"],
                }
                for t in tools
            ],
            "temperature": 0.2,
        }
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        resp = await self.http.post(f"{base_url}/messages", json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        blocks = data.get("content", [])
        text_parts: list[str] = []
        tcalls: list[ToolCall] = []
        for b in blocks:
            if b.get("type") == "text":
                text_parts.append(b.get("text", ""))
            elif b.get("type") == "tool_use":
                tcalls.append(
                    ToolCall(
                        id=b["id"],
                        name=b["name"],
                        arguments=_parse_json_args(b.get("input")),
                    )
                )
        return LLMResponse(
            text="\n".join(text_parts).strip(),
            tool_calls=tcalls,
            raw_assistant_message={"role": "assistant", "anthropic_content": blocks},
        )
