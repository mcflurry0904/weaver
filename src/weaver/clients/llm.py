"""厂商无关、按通讯协议与能力自适应的 LLM 客户端与角色路由器。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from collections.abc import Awaitable, Callable
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote

import cv2
import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..config import LLMConfig, LLMModelConfig, LLMProviderConfig, LLMRole
from ..models import Image

if TYPE_CHECKING:
    from ..storage.store import StateStore


class LLMError(RuntimeError):
    """统一的 LLM 错误基类。"""


class LLMAuthError(LLMError):
    pass


class LLMRateLimitError(LLMError):
    pass


class LLMContextError(LLMError):
    pass


class LLMTransientError(LLMError):
    pass


class LLMInvalidOutputError(LLMError):
    pass


class LLMCapabilityError(LLMError):
    pass


class LLMNotConfiguredError(LLMError):
    pass


class TextPart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["text"] = "text"
    text: str


class ImagePart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["image"] = "image"
    data_b64: str
    media_type: Literal["image/png", "image/jpeg"] = "image/jpeg"

    @classmethod
    def from_bgr(cls, image: Image, *, fmt: Literal[".jpg", ".png"] = ".jpg") -> ImagePart:
        ok, encoded = cv2.imencode(fmt, image)
        if not ok:
            raise ValueError("图像编码失败")
        media: Literal["image/png", "image/jpeg"] = "image/png" if fmt == ".png" else "image/jpeg"
        return cls(data_b64=base64.b64encode(encoded.tobytes()).decode("ascii"), media_type=media)


ContentPart = TextPart | ImagePart


class ToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = ""
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class LLMMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[ContentPart] = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None

    def parts(self) -> list[ContentPart]:
        if isinstance(self.content, str):
            return [TextPart(text=self.content)] if self.content else []
        return self.content

    def text_only(self) -> str:
        return "\n".join(p.text for p in self.parts() if isinstance(p, TextPart))


class LLMRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[LLMMessage]
    tools: list[ToolSpec] = Field(default_factory=list)
    response_schema: dict[str, Any] | None = None
    max_tokens: int | None = None
    temperature: float | None = None

    def has_images(self) -> bool:
        return any(
            isinstance(part, ImagePart) for msg in self.messages for part in msg.parts()
        )


class LLMUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class LLMResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    parsed_json: dict[str, Any] | None = None
    usage: LLMUsage = Field(default_factory=LLMUsage)
    latency_ms: float = 0.0
    provider: str = ""
    model: str = ""
    alias: str = ""


MockHandler = Callable[[str, LLMModelConfig, LLMRequest], LLMResponse | Awaitable[LLMResponse]]


def _resolve_api_key(provider: LLMProviderConfig) -> str | None:
    if provider.protocol == "mock" or provider.api_key_env is None:
        return None
    value = os.getenv(provider.api_key_env, "").strip()
    if value:
        return value
    # 仅在走默认通用变量名时，兼容回退到常见环境变量。
    if provider.api_key_env == "WEAVER_LLM_API_KEY":
        for fallback in ("VOLCENGINE_API_KEY", "OPENAI_API_KEY"):
            alt = os.getenv(fallback, "").strip()
            if alt:
                return alt
    return None


def _key_configured(provider: LLMProviderConfig) -> bool:
    if provider.protocol == "mock" or provider.api_key_env is None:
        return True
    return _resolve_api_key(provider) is not None


def _extract_json(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*|\s*```$", "", stripped, flags=re.IGNORECASE).strip()
    try:
        loaded = json.loads(stripped)
        return loaded if isinstance(loaded, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", stripped, flags=re.DOTALL)
        if not match:
            return None
        try:
            loaded = json.loads(match.group(0))
            return loaded if isinstance(loaded, dict) else None
        except json.JSONDecodeError:
            return None


def _prompt_tools_instruction(tools: list[ToolSpec]) -> str:
    specs = [
        {"name": t.name, "description": t.description, "parameters": t.parameters} for t in tools
    ]
    return (
        "可用工具列表（JSON）。如需调用工具，请只返回严格 JSON："
        '{"tool_calls":[{"name":"工具名","arguments":{...}}]}。\n'
        "若不需要调用工具，请按要求直接返回 JSON 或文本。\n"
        f"TOOLS={json.dumps(specs, ensure_ascii=False)}"
    )


def _prompt_schema_instruction(schema: dict[str, Any]) -> str:
    return (
        "请只返回一个符合以下 JSON Schema 的 JSON 对象，不要附加解释或代码块：\n"
        f"{json.dumps(schema, ensure_ascii=False)}"
    )


def _parse_prompt_tool_calls(parsed: dict[str, Any] | None) -> list[ToolCall]:
    if not parsed:
        return []
    raw_calls = parsed.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    calls: list[ToolCall] = []
    for idx, item in enumerate(raw_calls):
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            args = item.get("arguments", {})
            calls.append(
                ToolCall(
                    id=str(item.get("id") or f"prompt_call_{idx}"),
                    name=item["name"],
                    arguments=args if isinstance(args, dict) else {},
                )
            )
    return calls


def _raise_for_status(status: int, detail: str = "") -> None:
    msg = f"HTTP {status}" + (f": {detail[:200]}" if detail else "")
    if status in (401, 403):
        raise LLMAuthError(msg)
    if status == 429:
        raise LLMRateLimitError(msg)
    if status == 400 and ("context" in detail.lower() or "token" in detail.lower()):
        raise LLMContextError(msg)
    if status >= 500 or status == 408:
        raise LLMTransientError(msg)
    if 400 <= status < 500:
        raise LLMInvalidOutputError(msg)


def _effective_messages(model: LLMModelConfig, request: LLMRequest) -> tuple[list[LLMMessage], bool]:
    """按模型能力注入提示词级工具定义或 JSON Schema。返回 (messages, prompt_tool_mode)。"""
    msgs = list(request.messages)
    prompt_tools = bool(request.tools and not model.capabilities.tools)
    additions: list[str] = []
    if prompt_tools:
        additions.append(_prompt_tools_instruction(request.tools))
    if request.response_schema and model.capabilities.structured_output == "prompt":
        additions.append(_prompt_schema_instruction(request.response_schema))
    if additions:
        prefix = "\n\n".join(additions)
        if msgs and msgs[0].role == "system":
            msgs[0] = msgs[0].model_copy(
                update={"content": f"{msgs[0].text_only()}\n\n{prefix}".strip()}
            )
        else:
            msgs.insert(0, LLMMessage(role="system", content=prefix))
    return msgs, prompt_tools


def _merge_extra(
    body: dict[str, Any], provider: LLMProviderConfig, model: LLMModelConfig
) -> dict[str, Any]:
    merged = dict(body)
    merged.update(provider.extra_body)
    merged.update(model.extra_body)
    return merged


async def _call_openai_compatible(
    http: httpx.AsyncClient,
    provider: LLMProviderConfig,
    model: LLMModelConfig,
    request: LLMRequest,
    api_key: str | None,
) -> LLMResponse:
    msgs, prompt_tools = _effective_messages(model, request)
    wire_msgs: list[dict[str, Any]] = []
    for msg in msgs:
        if msg.role == "tool":
            wire_msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id or "",
                    "content": msg.text_only(),
                }
            )
            continue
        if msg.role == "assistant" and msg.tool_calls:
            wire_msgs.append(
                {
                    "role": "assistant",
                    "content": msg.text_only() or None,
                    "tool_calls": [
                        {
                            "id": tc.id or f"call_{i}",
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                            },
                        }
                        for i, tc in enumerate(msg.tool_calls)
                    ],
                }
            )
            continue
        parts = msg.parts()
        if any(isinstance(p, ImagePart) for p in parts):
            content_list: list[dict[str, Any]] = []
            for part in parts:
                if isinstance(part, TextPart):
                    content_list.append({"type": "text", "text": part.text})
                else:
                    content_list.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{part.media_type};base64,{part.data_b64}"},
                        }
                    )
            wire_msgs.append({"role": msg.role, "content": content_list})
        else:
            wire_msgs.append({"role": msg.role, "content": msg.text_only()})

    body: dict[str, Any] = {
        "model": model.model,
        "messages": wire_msgs,
        "max_tokens": request.max_tokens or model.max_tokens,
    }
    temp = request.temperature if request.temperature is not None else model.temperature
    if temp is not None:
        body["temperature"] = temp
    if request.tools and not prompt_tools:
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in request.tools
        ]
    if request.response_schema and not request.tools:
        mode = model.capabilities.structured_output
        if mode == "json_schema":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "schema": request.response_schema},
            }
        elif mode == "json_object":
            body["response_format"] = {"type": "json_object"}
    elif request.response_schema and prompt_tools and model.capabilities.structured_output == "json_object":
        body["response_format"] = {"type": "json_object"}

    body = _merge_extra(body, provider, model)
    headers = {"Content-Type": "application/json", **provider.headers}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    url = f"{provider.base_url.rstrip('/')}/chat/completions"
    async with asyncio.timeout(provider.timeout_s):
        resp = await http.post(url, headers=headers, json=body)
    if resp.status_code >= 400:
        _raise_for_status(resp.status_code, resp.text)
    data = resp.json()
    try:
        choice = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMInvalidOutputError("openai_compatible 响应缺少 choices[0].message") from exc

    raw_content = choice.get("content") or ""
    if isinstance(raw_content, list):
        text = "\n".join(str(item.get("text", "")) for item in raw_content if isinstance(item, dict))
    else:
        text = str(raw_content)

    tool_calls: list[ToolCall] = []
    for raw_tc in choice.get("tool_calls") or []:
        if not isinstance(raw_tc, dict):
            continue
        fn = raw_tc.get("function") or {}
        raw_args = fn.get("arguments", "{}")
        if isinstance(raw_args, str):
            args_obj = _extract_json(raw_args)
            args = args_obj if args_obj is not None else {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            args = {}
        if isinstance(fn.get("name"), str):
            tool_calls.append(
                ToolCall(id=str(raw_tc.get("id") or ""), name=fn["name"], arguments=args)
            )

    parsed = _extract_json(text) if (request.response_schema or prompt_tools) else None
    if prompt_tools and not tool_calls:
        tool_calls = _parse_prompt_tool_calls(parsed)
    usage_raw = data.get("usage") or {}
    pt = int(usage_raw.get("prompt_tokens") or 0)
    ct = int(usage_raw.get("completion_tokens") or 0)
    tt = int(usage_raw.get("total_tokens") or (pt + ct))
    return LLMResponse(
        text=text,
        tool_calls=tool_calls,
        parsed_json=parsed,
        usage=LLMUsage(prompt_tokens=pt, completion_tokens=ct, total_tokens=tt),
    )


async def _call_anthropic(
    http: httpx.AsyncClient,
    provider: LLMProviderConfig,
    model: LLMModelConfig,
    request: LLMRequest,
    api_key: str | None,
) -> LLMResponse:
    msgs, prompt_tools = _effective_messages(model, request)
    system_parts: list[str] = []
    wire_msgs: list[dict[str, Any]] = []
    for msg in msgs:
        if msg.role == "system":
            if txt := msg.text_only():
                system_parts.append(txt)
            continue
        if msg.role == "tool":
            wire_msgs.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": msg.tool_call_id or "",
                            "content": msg.text_only(),
                        }
                    ],
                }
            )
            continue
        content: list[dict[str, Any]] = []
        for part in msg.parts():
            if isinstance(part, TextPart):
                content.append({"type": "text", "text": part.text})
            else:
                content.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": part.media_type,
                            "data": part.data_b64,
                        },
                    }
                )
        for tc in msg.tool_calls:
            content.append(
                {
                    "type": "tool_use",
                    "id": tc.id or tc.name,
                    "name": tc.name,
                    "input": tc.arguments,
                }
            )
        wire_msgs.append({"role": msg.role, "content": content or [{"type": "text", "text": ""}]})

    body: dict[str, Any] = {
        "model": model.model,
        "messages": wire_msgs,
        "max_tokens": request.max_tokens or model.max_tokens,
    }
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    temp = request.temperature if request.temperature is not None else model.temperature
    if temp is not None:
        body["temperature"] = temp
    if request.tools and not prompt_tools:
        body["tools"] = [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters,
            }
            for t in request.tools
        ]
    body = _merge_extra(body, provider, model)
    headers = {
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
        **provider.headers,
    }
    if api_key:
        headers["x-api-key"] = api_key

    url = f"{provider.base_url.rstrip('/')}/v1/messages"
    async with asyncio.timeout(provider.timeout_s):
        resp = await http.post(url, headers=headers, json=body)
    if resp.status_code >= 400:
        _raise_for_status(resp.status_code, resp.text)
    data = resp.json()
    text_chunks: list[str] = []
    tool_calls: list[ToolCall] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text_chunks.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use" and isinstance(block.get("name"), str):
            inp = block.get("input")
            tool_calls.append(
                ToolCall(
                    id=str(block.get("id") or ""),
                    name=block["name"],
                    arguments=inp if isinstance(inp, dict) else {},
                )
            )
    text = "\n".join(text_chunks)
    parsed = _extract_json(text) if (request.response_schema or prompt_tools) else None
    if prompt_tools and not tool_calls:
        tool_calls = _parse_prompt_tool_calls(parsed)
    usage_raw = data.get("usage") or {}
    pt = int(usage_raw.get("input_tokens") or 0)
    ct = int(usage_raw.get("output_tokens") or 0)
    return LLMResponse(
        text=text,
        tool_calls=tool_calls,
        parsed_json=parsed,
        usage=LLMUsage(prompt_tokens=pt, completion_tokens=ct, total_tokens=pt + ct),
    )


async def _call_gemini(
    http: httpx.AsyncClient,
    provider: LLMProviderConfig,
    model: LLMModelConfig,
    request: LLMRequest,
    api_key: str | None,
) -> LLMResponse:
    msgs, prompt_tools = _effective_messages(model, request)
    system_parts: list[str] = []
    contents: list[dict[str, Any]] = []
    for msg in msgs:
        if msg.role == "system":
            if txt := msg.text_only():
                system_parts.append(txt)
            continue
        if msg.role == "tool":
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "name": msg.name or msg.tool_call_id or "tool",
                                "response": {"output": msg.text_only()},
                            }
                        }
                    ],
                }
            )
            continue
        parts: list[dict[str, Any]] = []
        for part in msg.parts():
            if isinstance(part, TextPart):
                parts.append({"text": part.text})
            else:
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": part.media_type,
                            "data": part.data_b64,
                        }
                    }
                )
        for tc in msg.tool_calls:
            parts.append({"functionCall": {"name": tc.name, "args": tc.arguments}})
        role = "model" if msg.role == "assistant" else "user"
        contents.append({"role": role, "parts": parts or [{"text": ""}]})

    gen_cfg: dict[str, Any] = {"maxOutputTokens": request.max_tokens or model.max_tokens}
    temp = request.temperature if request.temperature is not None else model.temperature
    if temp is not None:
        gen_cfg["temperature"] = temp
    if request.response_schema and not request.tools:
        gen_cfg["responseMimeType"] = "application/json"

    body: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
    if system_parts:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
    if request.tools and not prompt_tools:
        body["tools"] = [
            {
                "functionDeclarations": [
                    {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    }
                    for t in request.tools
                ]
            }
        ]
    body = _merge_extra(body, provider, model)
    headers = {"Content-Type": "application/json", **provider.headers}
    if api_key:
        headers["x-goog-api-key"] = api_key

    url = (
        f"{provider.base_url.rstrip('/')}/v1beta/models/"
        f"{quote(model.model, safe='')}:generateContent"
    )
    async with asyncio.timeout(provider.timeout_s):
        resp = await http.post(url, headers=headers, json=body)
    if resp.status_code >= 400:
        _raise_for_status(resp.status_code, resp.text)
    data = resp.json()
    try:
        resp_parts = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMInvalidOutputError("gemini 响应缺少 candidates[0].content.parts") from exc

    text_chunks: list[str] = []
    tool_calls: list[ToolCall] = []
    for idx, part in enumerate(resp_parts):
        if not isinstance(part, dict):
            continue
        if "text" in part:
            text_chunks.append(str(part["text"]))
        if isinstance(fc := part.get("functionCall"), dict) and isinstance(fc.get("name"), str):
            args = fc.get("args")
            tool_calls.append(
                ToolCall(
                    id=f"gemini_call_{idx}",
                    name=fc["name"],
                    arguments=args if isinstance(args, dict) else {},
                )
            )
    text = "\n".join(text_chunks)
    parsed = _extract_json(text) if (request.response_schema or prompt_tools) else None
    if prompt_tools and not tool_calls:
        tool_calls = _parse_prompt_tool_calls(parsed)
    usage_raw = data.get("usageMetadata") or {}
    pt = int(usage_raw.get("promptTokenCount") or 0)
    ct = int(usage_raw.get("candidatesTokenCount") or 0)
    tt = int(usage_raw.get("totalTokenCount") or (pt + ct))
    return LLMResponse(
        text=text,
        tool_calls=tool_calls,
        parsed_json=parsed,
        usage=LLMUsage(prompt_tokens=pt, completion_tokens=ct, total_tokens=tt),
    )


class LLMRouter:
    """按角色和能力路由多协议 LLM，支持有界重试、故障回退与用量落库。"""

    def __init__(
        self,
        config: LLMConfig,
        http: httpx.AsyncClient | None = None,
        store: StateStore | None = None,
        rack_id: str | None = None,
        *,
        mock_handler: MockHandler | None = None,
        max_retries: int = 1,
        backoff_s: float = 0.25,
    ):
        self.config = config
        self._http = http
        self.store = store
        self.rack_id = rack_id or "rack_01"
        self.mock_handler = mock_handler
        self.max_retries = max_retries
        self.backoff_s = backoff_s

    def describe(self) -> dict[str, Any]:
        """返回安全脱敏的模型清单、能力及路由，不包含任何 API Key。"""
        models: dict[str, Any] = {}
        for alias, model in self.config.models.items():
            provider = self.config.providers[model.provider]
            models[alias] = {
                "provider": model.provider,
                "protocol": provider.protocol,
                "model": model.model,
                "configured": _key_configured(provider),
                "capabilities": model.capabilities.model_dump(),
            }
        return {
            "configured": any(m["configured"] for m in models.values()),
            "models": models,
            "routing": self.config.routing.model_dump(),
        }

    async def _log(
        self,
        role: LLMRole,
        alias: str,
        provider_name: str,
        model_id: str,
        usage: LLMUsage,
        latency_ms: float,
        ok: bool,
        error: str | None = None,
    ) -> None:
        if self.store is None or self.store.db is None:
            return
        try:
            await self.store.record_llm_usage(
                self.rack_id,
                role,
                alias,
                provider_name,
                model_id,
                usage.prompt_tokens,
                usage.completion_tokens,
                usage.total_tokens,
                latency_ms,
                ok,
                error,
            )
        except Exception:
            pass

    async def _dispatch_once(
        self,
        alias: str,
        provider: LLMProviderConfig,
        model: LLMModelConfig,
        request: LLMRequest,
    ) -> LLMResponse:
        if provider.protocol == "mock":
            if self.mock_handler is None:
                return LLMResponse(text='{"ok": true}', parsed_json={"ok": True})
            res = self.mock_handler(alias, model, request)
            return await res if asyncio.iscoroutine(res) else res  # type: ignore[return-value]

        api_key = _resolve_api_key(provider)
        if provider.api_key_env is not None and api_key is None:
            raise LLMNotConfiguredError(f"环境变量 {provider.api_key_env} 未设置")

        owned = self._http is None
        client = self._http or httpx.AsyncClient(timeout=provider.timeout_s, trust_env=False)
        try:
            if provider.protocol == "openai_compatible":
                return await _call_openai_compatible(client, provider, model, request, api_key)
            if provider.protocol == "anthropic":
                return await _call_anthropic(client, provider, model, request, api_key)
            if provider.protocol == "gemini":
                return await _call_gemini(client, provider, model, request, api_key)
            raise LLMError(f"不支持的协议: {provider.protocol}")
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise LLMTransientError(str(exc) or "请求超时") from exc
        except httpx.HTTPError as exc:
            raise LLMTransientError(str(exc) or "网络异常") from exc
        finally:
            if owned:
                await client.aclose()

    async def complete(self, role: LLMRole, request: LLMRequest) -> LLMResponse:
        chain: list[str] = getattr(self.config.routing, role)
        if not chain:
            raise LLMNotConfiguredError(f"角色 {role} 未配置模型路由")
        needs_vision = request.has_images()
        last_error: LLMError | None = None
        eligible = 0
        for alias in chain:
            model = self.config.models[alias]
            provider = self.config.providers[model.provider]
            if needs_vision and not model.capabilities.vision:
                continue
            if not _key_configured(provider):
                continue
            eligible += 1
            for attempt in range(self.max_retries + 1):
                start = perf_counter()
                try:
                    response = await self._dispatch_once(alias, provider, model, request)
                    elapsed_ms = (perf_counter() - start) * 1000.0
                    response = response.model_copy(
                        update={
                            "latency_ms": round(elapsed_ms, 2),
                            "provider": model.provider,
                            "model": model.model,
                            "alias": alias,
                        }
                    )
                    await self._log(
                        role, alias, model.provider, model.model, response.usage, elapsed_ms, True
                    )
                    return response
                except (LLMRateLimitError, LLMTransientError) as exc:
                    elapsed_ms = (perf_counter() - start) * 1000.0
                    last_error = exc
                    await self._log(
                        role,
                        alias,
                        model.provider,
                        model.model,
                        LLMUsage(),
                        elapsed_ms,
                        False,
                        str(exc),
                    )
                    if attempt < self.max_retries:
                        await asyncio.sleep(self.backoff_s * (2**attempt))
                        continue
                    break
                except LLMError as exc:
                    elapsed_ms = (perf_counter() - start) * 1000.0
                    last_error = exc
                    await self._log(
                        role,
                        alias,
                        model.provider,
                        model.model,
                        LLMUsage(),
                        elapsed_ms,
                        False,
                        str(exc),
                    )
                    break
        if eligible == 0:
            if needs_vision:
                raise LLMCapabilityError(f"角色 {role} 没有可用且支持视觉的模型")
            raise LLMNotConfiguredError(f"角色 {role} 没有可用且已配置密钥的模型")
        assert last_error is not None
        raise last_error
