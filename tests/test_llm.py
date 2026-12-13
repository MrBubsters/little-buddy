"""OpenAI-compatible provider tests against a mocked HTTP server: classic and reasoning models, and servers that
refuse a request field.

    .venv/bin/python -m unittest tests.test_llm
"""
import asyncio
import json
import os
import sys
import tempfile
import types
import unittest

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DB_PATH", os.path.join(_tmp, "test.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

import config  # noqa: E402
from core import llm  # noqa: E402

OK = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
      "usage": {"prompt_tokens": 10, "completion_tokens": 2}}


class OpenAIProviderTest(unittest.TestCase):
    def setUp(self):
        self.saved = (config.LLM_REASONING_MODEL, config.LLM_REASONING_EFFORT, config.LLM_REASONING_TOKENS)
        config.LLM_REASONING_MODEL, config.LLM_REASONING_EFFORT, config.LLM_REASONING_TOKENS = None, "", 4096
        self.requests, self.refuse = [], {}  # refuse: field -> OpenAI-style error message

        def handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.requests.append(body)
            for name, message in self.refuse.items():
                if name in body:
                    return httpx.Response(400, json={"error": {"message": message, "param": name,
                                                               "type": "invalid_request_error"}})
            return httpx.Response(200, json=OK)
        self.provider = llm.OpenAIProvider("https://api.example.test/v1")
        self.provider.client = httpx.AsyncClient(base_url=self.provider.base_url, transport=httpx.MockTransport(handle))

    def tearDown(self):
        config.LLM_REASONING_MODEL, config.LLM_REASONING_EFFORT, config.LLM_REASONING_TOKENS = self.saved

    def chat(self, model, **over):
        kwargs = {"model": model, "temperature": 0.4, "max_tokens": 1024, "think": False, **over}
        return asyncio.run(self.provider.chat([{"role": "user", "content": "hello"}], **kwargs))

    def test_reasoning_models_are_recognised_by_name(self):
        for name in ("o1", "o3-mini", "o4-mini", "gpt-5", "gpt-5-mini", "gpt-5.1", "gpt-6-luna", "openai/gpt-5"):
            self.assertTrue(llm.is_reasoning_model(name), name)
        for name in ("gpt-4o", "gpt-4.1-mini", "gpt-3.5-turbo", "gpt-35-turbo", "qwen3:8b", "llama-3.3-70b", "olmo-2"):
            self.assertFalse(llm.is_reasoning_model(name), name)
        config.LLM_REASONING_MODEL = True
        self.assertTrue(llm.is_reasoning_model("my-deployment"))

    def test_classic_model_gets_temperature_and_max_tokens(self):
        self.assertEqual(self.chat("gpt-4o").content, "hi")
        body = self.requests[0]
        self.assertEqual((body["temperature"], body["max_tokens"]), (0.4, 1024))
        self.assertNotIn("max_completion_tokens", body)
        self.assertNotIn("reasoning_effort", body)

    def test_reasoning_model_gets_completion_tokens_with_room_to_think(self):
        self.assertEqual(self.chat("gpt-5").content, "hi")
        body = self.requests[0]
        self.assertNotIn("temperature", body)
        self.assertNotIn("max_tokens", body)
        self.assertEqual(body["max_completion_tokens"], 1024 + 4096)
        self.assertEqual(body["reasoning_effort"], "low")  # LLM_THINK=false
        self.chat("gpt-5", think=None)
        self.assertNotIn("reasoning_effort", self.requests[-1])
        config.LLM_REASONING_EFFORT = "high"
        self.chat("o3")
        self.assertEqual(self.requests[-1]["reasoning_effort"], "high")

    def test_a_refused_field_is_dropped_and_remembered(self):
        self.refuse = {"temperature": "Unsupported value: 'temperature' does not support 0.4 with this model. "
                                      "Only the default (1) value is supported."}
        self.assertEqual(self.chat("my-reasoner").content, "hi")
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn("temperature", self.requests[1])
        self.chat("my-reasoner")
        self.assertEqual(len(self.requests), 3)  # no wasted request the second time

    def test_max_tokens_becomes_max_completion_tokens_when_refused(self):
        self.refuse = {"max_tokens": "Unsupported parameter: 'max_tokens' is not supported with this model. "
                                     "Use 'max_completion_tokens' instead."}
        self.chat("some-new-model")
        self.assertEqual(self.requests[-1]["max_completion_tokens"], 1024)
        self.assertNotIn("max_tokens", self.requests[-1])

    def test_reasoning_effort_dropped_for_a_model_without_it(self):
        self.refuse = {"reasoning_effort": "Unrecognized request argument supplied: reasoning_effort"}
        self.assertEqual(self.chat("gpt-5-chat-latest").content, "hi")
        self.assertNotIn("reasoning_effort", self.requests[-1])

    def test_other_errors_are_raised_not_retried_forever(self):
        self.refuse = {"messages": "Invalid 'messages[0].content': string too long."}
        with self.assertRaises(httpx.HTTPStatusError):
            self.chat("gpt-4o")
        self.assertEqual(len(self.requests), 1)


class FakeOllamaClient:
    """Just enough of ollama.AsyncClient for status(): what is installed, and a record of preloads."""
    def __init__(self, installed: list[str]):
        self.installed, self.preloaded = installed, []

    async def list(self):
        return types.SimpleNamespace(models=[types.SimpleNamespace(model=m) for m in self.installed])

    async def generate(self, model, **kw):
        self.preloaded.append(model)

    async def ps(self):
        return types.SimpleNamespace(models=[])


class OllamaStatusTest(unittest.TestCase):
    def setUp(self):
        self.saved = (config.LLM_MODEL, config.LLM_FAST_MODEL, config.EMBED_MODEL, config.SUMMARIZER_LLM_URL, llm._side)
        config.LLM_MODEL, config.LLM_FAST_MODEL, config.EMBED_MODEL = "router", "fast", ""

    def tearDown(self):
        config.LLM_MODEL, config.LLM_FAST_MODEL, config.EMBED_MODEL, config.SUMMARIZER_LLM_URL, llm._side = self.saved

    @staticmethod
    def ollama(url: str, installed: list[str]) -> llm.OllamaProvider:
        p = llm.OllamaProvider(url)
        p.client = FakeOllamaClient(installed)
        return p

    def test_fast_model_is_checked_on_the_summarizer_server(self):
        config.SUMMARIZER_LLM_URL = "http://side:11434"
        main, llm._side = self.ollama("http://main:11434", ["router"]), self.ollama("http://side:11434", ["fast"])
        out = asyncio.run(main.status())
        self.assertNotIn("✗", out)
        self.assertNotIn("summarizer", out)
        self.assertEqual(main.client.preloaded, ["router"])

    def test_fast_model_missing_on_the_summarizer_server_is_reported_after_preloading_the_router(self):
        config.SUMMARIZER_LLM_URL = "http://side:11434"
        main, llm._side = self.ollama("http://main:11434", ["router"]), self.ollama("http://side:11434", [])
        out = asyncio.run(main.status())
        self.assertIn("summarizer model 'fast' not downloaded on http://side:11434", out)
        self.assertEqual(main.client.preloaded, ["router"])

    def test_fast_model_is_still_required_on_the_main_server_without_a_summarizer_server(self):
        config.SUMMARIZER_LLM_URL = ""
        main = self.ollama("http://main:11434", ["router"])
        self.assertIn("not downloaded: fast", asyncio.run(main.status()))


if __name__ == "__main__":
    unittest.main()
