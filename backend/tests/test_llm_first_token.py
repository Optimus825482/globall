"""İlk jeton zaman aşımı: farklı sağlayıcı reasoning alanları ilerleme sayılmalı."""
import asyncio
import json
import time

import pytest

from app import llm_analysis


def _cfg():
    return {"provider": {"base_url": "https://llm.test/v1", "api_key_encrypted": "x"},
            "model": {"name": "reasoning-model", "temperature": 0.1}, "skills": []}


class _DelayedReasoningResponse:
    status = 200

    def __init__(self, reasoning_key, reasoning_value):
        self.reasoning_key = reasoning_key
        self.reasoning_value = reasoning_value

    def __iter__(self):
        time.sleep(0.1)
        reasoning = {"choices": [{"delta": {self.reasoning_key: self.reasoning_value}}]}
        yield ("data: " + json.dumps(reasoning, ensure_ascii=False) + "\n").encode()
        # 1 sn'lik kuyruk yoklaması + 1 sn'lik ilk-jeton sınırından sonra gelir.
        time.sleep(1.4)
        content = {"choices": [{"delta": {"content": "tamam"}}]}
        yield ("data: " + json.dumps(content) + "\n").encode()
        yield b"data: [DONE]\n"

    def read(self, n=0):
        return b""

    def close(self):
        pass


def _patch_stream(monkeypatch, response):
    async def opener(request, timeout=None):
        return response

    async def validate(url):
        return url

    monkeypatch.setattr(llm_analysis, "FIRST_TOKEN_TIMEOUT", 1.0)
    monkeypatch.setattr(llm_analysis, "safe_provider_open", opener)
    monkeypatch.setattr(llm_analysis, "validate_provider_url", validate)
    monkeypatch.setattr(llm_analysis, "decrypt_key", lambda v: "k")


async def _collect():
    return [ev async for ev in llm_analysis.stream_chat(
        {}, [{"role": "user", "content": "selam"}], system_override="s", cfg_override=_cfg())]


@pytest.mark.parametrize("key,value", [
    ("reasoning_content", "düşünüyorum"),
    ("reasoning", "düşünüyorum"),
    ("thinking", "düşünüyorum"),
    ("reasoning_details", [{"type": "reasoning.text", "text": "düşünüyorum"}]),
])
def test_stream_reasoning_fields_are_progress(monkeypatch, key, value):
    _patch_stream(monkeypatch, _DelayedReasoningResponse(key, value))
    events = asyncio.run(_collect())
    assert [e["event"] for e in events] == ["delta", "done"], events
    assert events[0]["data"]["text"] == "tamam"


def test_reasoning_helpers_accept_provider_shapes():
    assert llm_analysis._stream_reasoning_text({"reasoning": "abc"}) == "abc"
    assert llm_analysis._stream_reasoning_text({"reasoning_details": [{"summary": "x"}, {"text": "y"}]}) == "xy"
    assert llm_analysis._stream_reasoning_text({"content": "final"}, {"reasoning_content": "plan"}) == "plan"
    assert llm_analysis._message_reasoning_text({"reasoning": "  plan  "}) == "plan"
    assert llm_analysis._message_reasoning_text({"content": [{"type": "thinking", "thinking": "iç"}]}) == "iç"
    assert llm_analysis._stream_reasoning_text(
        {"content": [{"type": "thinking", "thinking": "plan"}]}) == "plan"
