"""Offline Groq HTTP API for tests and offline benchmarks (no network, no key, no cost).

Drives the REAL groq SDK through an httpx.MockTransport, so request construction, error parsing and
retries behave as in production. Script items, consumed one per HTTP request:
  (tool_name, args)                 -> HTTP 200 with that tool call
  ("HTTP", status, body, headers)   -> that HTTP response (e.g. 400 tool_use_failed, 429)
  callable(request_body) -> item    -> decided from the request (e.g. read the last tool result)
Every request body is kept in .requests for inspection.
"""
from __future__ import annotations

import json

import groq
import httpx


class MockProvider:
    def __init__(self, items, api_key: str = "mock-offline-key"):
        self.items, self.requests = list(items), []
        self.sdk = groq.Groq(api_key=api_key, max_retries=0,
                             http_client=httpx.Client(transport=httpx.MockTransport(self.handle)))

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if not self.items:
            raise AssertionError("mock provider script exhausted")
        item = self.items.pop(0)
        if callable(item):
            item = item(body)
        if item[0] == "HTTP":
            _, status, payload, headers = item
            return httpx.Response(status, json=payload, headers=headers or {})
        name, args = item
        n = len(self.requests)
        return httpx.Response(200, json={
            "id": f"chatcmpl-{n}", "object": "chat.completion", "created": 0, "model": "openai/gpt-oss-120b",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": f"call_{n}", "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)}}]}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}})


def http(status, body, headers=None):
    return ("HTTP", status, body, headers)


def last_tool(body: dict) -> dict:
    """The most recent tool result in a request, parsed."""
    return json.loads(next(m["content"] for m in reversed(body["messages"]) if m["role"] == "tool"))


def request_chars(body: dict) -> int:
    """Exact size of what the model is sent: messages + tool schemas (JSON characters)."""
    return len(json.dumps(body["messages"], ensure_ascii=False)) + len(json.dumps(body.get("tools", []),
                                                                                  ensure_ascii=False))
