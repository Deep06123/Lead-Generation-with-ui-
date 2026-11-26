import threading

import httpx
from pydantic import BaseModel

from src.llm import OpenAICompatibleClient, Usage


class Answer(BaseModel):
    ok: bool


def _client(handler: object) -> OpenAICompatibleClient:
    client = OpenAICompatibleClient("k", "https://x.test/v1", "m", 5.0, json_schema=False)
    client.client = httpx.Client(
        base_url="https://x.test/v1",
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
    )
    return client


def _body(prompt: int, completion: int) -> dict[str, object]:
    return {
        "choices": [{"message": {"content": '{"ok": true}'}}],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }


def test_tokens_accumulate_across_calls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_body(100, 25))

    client = _client(handler)
    for _ in range(3):
        client.structured("p", Answer)

    assert client.usage.snapshot() == (300, 75, 3)
    assert client.usage.total_tokens == 375


def test_a_response_without_usage_does_not_crash() -> None:
    """Some OpenAI-compatible servers omit the usage block entirely."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}]})

    client = _client(handler)
    client.structured("p", Answer)

    assert client.usage.snapshot() == (0, 0, 1)


def test_usage_is_safe_under_concurrency() -> None:
    usage = Usage()
    threads = [
        threading.Thread(target=lambda: [usage.add(10, 5) for _ in range(200)])
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert usage.snapshot() == (16000, 8000, 1600)
