"""可配置多协议 LLM 客户端与路由器单元测试（全离线 Mock）。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import numpy as np
import pytest

from weaver.clients.llm import (
    ImagePart,
    LLMCapabilityError,
    LLMMessage,
    LLMNotConfiguredError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMRouter,
    TextPart,
    ToolCall,
    ToolSpec,
)
from weaver.config import (
    LLMCapabilities,
    LLMConfig,
    LLMModelConfig,
    LLMProviderConfig,
    LLMRoutingConfig,
    load_config,
)
from weaver.storage.store import StateStore
from weaver.vision.popup import close_button


def _mock_http(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_openai_compatible_text_json_and_extra_body(monkeypatch):
    monkeypatch.setenv("TEST_ARK_KEY", "secret-demo-token")
    seen = {}

    def handle(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"action": "sweep"}'}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
            },
        )

    cfg = LLMConfig(
        providers={
            "ark": LLMProviderConfig(
                protocol="openai_compatible",
                base_url="https://example.invalid/api/v3",
                api_key_env="TEST_ARK_KEY",
                extra_body={"thinking": {"type": "disabled"}},
            )
        },
        models={
            "fast": LLMModelConfig(
                provider="ark",
                model="demo-lite",
                capabilities=LLMCapabilities(vision=True, tools=True, structured_output="json_object"),
            )
        },
        routing=LLMRoutingConfig(router=["fast"], planner=["fast"], vision=["fast"]),
    )
    async with _mock_http(handle) as http:
        router = LLMRouter(cfg, http)
        desc = router.describe()
        assert desc["configured"] is True
        assert "secret-demo-token" not in json.dumps(desc)
        resp = await router.complete(
            "router",
            LLMRequest(
                messages=[LLMMessage(role="user", content="check rack")],
                response_schema={"type": "object", "properties": {"action": {"type": "string"}}},
            ),
        )
    assert seen["url"] == "https://example.invalid/api/v3/chat/completions"
    assert seen["auth"] == "Bearer secret-demo-token"
    assert seen["body"]["thinking"] == {"type": "disabled"}
    assert seen["body"]["response_format"] == {"type": "json_object"}
    assert resp.parsed_json == {"action": "sweep"}
    assert resp.usage.total_tokens == 17


async def test_tools_false_falls_back_to_prompt_json():
    seen = {}

    def handle(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"tool_calls":[{"name":"mount_cloth","arguments":{"slot_id":"phone_01"}}]}'
                        }
                    }
                ],
                "usage": {"total_tokens": 30},
            },
        )

    cfg = LLMConfig(
        providers={"local": LLMProviderConfig(protocol="openai_compatible", base_url="http://127.0.0.1:9999/v1")},
        models={
            "vlm": LLMModelConfig(
                provider="local",
                model="qwen2.5-vl-3b",
                capabilities=LLMCapabilities(vision=True, tools=False, structured_output="prompt"),
            )
        },
        routing=LLMRoutingConfig(planner=["vlm"]),
    )
    async with _mock_http(handle) as http:
        resp = await LLMRouter(cfg, http).complete(
            "planner",
            LLMRequest(
                messages=[LLMMessage(role="user", content="mount")],
                tools=[ToolSpec(name="mount_cloth", description="mount cloth")],
            ),
        )
    assert "tools" not in seen["body"]
    assert "TOOLS=" in seen["body"]["messages"][0]["content"]
    assert resp.tool_calls == [
        ToolCall(id="prompt_call_0", name="mount_cloth", arguments={"slot_id": "phone_01"})
    ]


async def test_anthropic_adapter_text_image_and_tool_use(monkeypatch):
    monkeypatch.setenv("TEST_CLAUDE_KEY", "sk-ant-test")
    seen = {}

    def handle(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-api-key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "text", "text": "ok"},
                    {"type": "tool_use", "id": "tu_1", "name": "sweep", "input": {"rack": "r1"}},
                ],
                "usage": {"input_tokens": 10, "output_tokens": 8},
            },
        )

    cfg = LLMConfig(
        providers={
            "claude": LLMProviderConfig(
                protocol="anthropic",
                base_url="https://anthropic.invalid",
                api_key_env="TEST_CLAUDE_KEY",
            )
        },
        models={
            "sonnet": LLMModelConfig(
                provider="claude",
                model="claude-sonnet",
                capabilities=LLMCapabilities(vision=True, tools=True, structured_output="prompt"),
            )
        },
        routing=LLMRoutingConfig(vision=["sonnet"]),
    )
    img = ImagePart.from_bgr(np.zeros((32, 32, 3), np.uint8), fmt=".png")
    async with _mock_http(handle) as http:
        resp = await LLMRouter(cfg, http).complete(
            "vision",
            LLMRequest(
                messages=[
                    LLMMessage(role="system", content="ops"),
                    LLMMessage(role="user", content=[TextPart(text="look"), img]),
                ],
                tools=[ToolSpec(name="sweep", description="sweep")],
            ),
        )
    assert seen["url"] == "https://anthropic.invalid/v1/messages"
    assert seen["key"] == "sk-ant-test"
    assert seen["body"]["system"] == "ops"
    assert seen["body"]["messages"][0]["content"][1]["type"] == "image"
    assert resp.tool_calls == [ToolCall(id="tu_1", name="sweep", arguments={"rack": "r1"})]
    assert resp.usage.total_tokens == 18


async def test_gemini_adapter_function_call_and_vision(monkeypatch):
    monkeypatch.setenv("TEST_GEM_KEY", "gem-key")
    seen = {}

    def handle(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "done"},
                                {"functionCall": {"name": "pause_slot", "args": {"slot_id": "phone_02"}}},
                            ]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 4, "totalTokenCount": 13},
            },
        )

    cfg = LLMConfig(
        providers={
            "gem": LLMProviderConfig(
                protocol="gemini",
                base_url="https://gem.invalid",
                api_key_env="TEST_GEM_KEY",
            )
        },
        models={
            "flash": LLMModelConfig(
                provider="gem",
                model="gemini-flash",
                capabilities=LLMCapabilities(vision=True, tools=True, structured_output="json_object"),
            )
        },
        routing=LLMRoutingConfig(vision=["flash"]),
    )
    img = ImagePart.from_bgr(np.zeros((24, 24, 3), np.uint8))
    async with _mock_http(handle) as http:
        resp = await LLMRouter(cfg, http).complete(
            "vision",
            LLMRequest(
                messages=[
                    LLMMessage(role="system", content="sys"),
                    LLMMessage(role="user", content=[TextPart(text="check"), img]),
                ],
                tools=[ToolSpec(name="pause_slot", description="pause")],
            ),
        )
    assert seen["url"] == "https://gem.invalid/v1beta/models/gemini-flash:generateContent"
    assert seen["key"] == "gem-key"
    assert seen["body"]["systemInstruction"]["parts"][0]["text"] == "sys"
    assert "inlineData" in seen["body"]["contents"][0]["parts"][1]
    assert resp.tool_calls[0].name == "pause_slot"
    assert resp.usage.total_tokens == 13


async def test_role_fallback_vision_guard_and_usage_store(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MISSING_LLM_KEY", raising=False)
    calls: list[str] = []

    def mock_handler(alias: str, model: LLMModelConfig, request: LLMRequest) -> LLMResponse:
        calls.append(alias)
        if alias == "primary":
            raise LLMRateLimitError("429")
        return LLMResponse(text="fallback ok", parsed_json={"ok": True})

    cfg = LLMConfig(
        providers={
            "mock": LLMProviderConfig(protocol="mock"),
            "missing": LLMProviderConfig(
                protocol="openai_compatible",
                base_url="https://missing.invalid/v1",
                api_key_env="MISSING_LLM_KEY",
            ),
        },
        models={
            "unconfigured": LLMModelConfig(
                provider="missing", model="x", capabilities=LLMCapabilities(vision=True)
            ),
            "text_only": LLMModelConfig(
                provider="mock", model="t", capabilities=LLMCapabilities(vision=False)
            ),
            "primary": LLMModelConfig(
                provider="mock", model="p", capabilities=LLMCapabilities(vision=False)
            ),
            "backup": LLMModelConfig(
                provider="mock", model="b", capabilities=LLMCapabilities(vision=False)
            ),
        },
        routing=LLMRoutingConfig(
            router=["unconfigured", "primary", "backup"],
            vision=["text_only"],
            planner=["unconfigured"],
        ),
    )
    store = StateStore(tmp_path / "usage.db")
    await store.open()
    try:
        router = LLMRouter(cfg, store=store, rack_id="rack_01", mock_handler=mock_handler, backoff_s=0)
        resp = await router.complete("router", LLMRequest(messages=[LLMMessage(role="user", content="hi")]))
        assert resp.alias == "backup"
        assert calls == ["primary", "primary", "backup"]
        summary = await store.llm_usage_summary("rack_01")
        assert summary["calls"] == 3 and summary["ok_calls"] == 1

        img = ImagePart.from_bgr(np.zeros((16, 16, 3), np.uint8))
        with pytest.raises(LLMCapabilityError):
            await router.complete(
                "vision",
                LLMRequest(messages=[LLMMessage(role="user", content=[TextPart(text="see"), img])]),
            )
        with pytest.raises(LLMNotConfiguredError):
            await router.complete("planner", LLMRequest(messages=[LLMMessage(role="user", content="hi")]))
    finally:
        await store.close()


def test_env_quickstart_llm_config(monkeypatch):
    monkeypatch.setenv("WEAVER_LLM_BASE_URL", "https://ark.invalid/api/v3/")
    monkeypatch.setenv("WEAVER_LLM_MODEL", "demo-model")
    monkeypatch.setenv("WEAVER_LLM_VISION", "1")
    monkeypatch.setenv("WEAVER_LLM_TOOLS", "0")
    cfg = load_config(preset="virtual")
    assert cfg.llm.providers["default"].base_url == "https://ark.invalid/api/v3"
    assert cfg.llm.models["default"].model == "demo-model"
    assert cfg.llm.models["default"].capabilities.vision is True
    assert cfg.llm.models["default"].capabilities.tools is False
    assert cfg.llm.routing.vision == ["default"]


def test_close_button_moved_to_vision_popup():
    blank = np.full((300, 300, 3), 255, np.uint8)
    assert close_button(blank) is None
