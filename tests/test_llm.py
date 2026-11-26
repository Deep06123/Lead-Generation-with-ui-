import httpx
import pytest
from pydantic import BaseModel

from src.llm import (
    PROVIDERS,
    AnthropicClient,
    MiniMaxClient,
    OpenAICompatibleClient,
    create_client,
    resolve_provider,
)


class Answer(BaseModel):
    score: int
    label: str


def _openai_body(content: str) -> dict[str, object]:
    return {"choices": [{"message": {"content": content}}]}


def _client_with(handler: object, **kwargs: object) -> OpenAICompatibleClient:
    client = OpenAICompatibleClient("k", "https://example.test/v1", "m", 5.0, **kwargs)  # type: ignore[arg-type]
    client.client = httpx.Client(
        base_url="https://example.test/v1",
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
    )
    return client


def test_openai_compatible_returns_validated_model() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_openai_body('{"score": 80, "label": "High"}'))

    assert _client_with(handler).structured("p", Answer) == Answer(score=80, label="High")


def test_openai_compatible_recovers_fenced_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_openai_body('```json\n{"score":5,"label":"Low"}\n```'))

    assert _client_with(handler).structured("p", Answer).score == 5


def test_openai_compatible_falls_back_when_json_schema_rejected() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        seen.append(body["response_format"]["type"])
        if body["response_format"]["type"] == "json_schema":
            return httpx.Response(400, json={"error": "response_format not supported"})
        return httpx.Response(200, json=_openai_body('{"score": 1, "label": "Low"}'))

    client = _client_with(handler, json_schema=True)

    assert client.structured("p", Answer).score == 1
    assert seen == ["json_schema", "json_object"]
    assert client.json_schema is False  # remembered, so later calls skip the 400


def test_404_surfaces_the_providers_own_message() -> None:
    """A retired model must say so, not just report a status code."""
    google_404 = [{
        "error": {
            "code": 404,
            "message": "This model models/gemini-2.5-pro is no longer available to new "
                       "users. Please update your code to use models/gemini-3.1-pro-preview.",
            "status": "NOT_FOUND",
        }
    }]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json=google_404)

    with pytest.raises(RuntimeError) as err:
        _client_with(handler).structured("p", Answer)

    assert "no longer available" in str(err.value)
    assert "gemini-3.1-pro-preview" in str(err.value)
    assert "check LLM_MODEL" in str(err.value)


def test_401_points_at_the_api_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid API key"}})

    with pytest.raises(RuntimeError, match="check your API key"):
        _client_with(handler).structured("p", Answer)


def test_empty_message_names_the_finish_reason() -> None:
    """A reasoning model that burns the budget thinking returns no content."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}
        )

    with pytest.raises(ValueError, match="empty message.*finish_reason='length'"):
        _client_with(handler).structured("p", Answer)


def test_minimax_uses_its_own_endpoint() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json=_openai_body('{"score": 60, "label": "Medium"}'))

    client = MiniMaxClient("k", "https://api.minimax.io/v1", "m", 5.0)
    client.client = httpx.Client(
        base_url="https://api.minimax.io/v1", transport=httpx.MockTransport(handler)
    )

    assert client.structured("p", Answer).score == 60
    assert paths == ["/v1/text/chatcompletion_v2"]


# -- factory ---------------------------------------------------------------


def test_create_client_picks_the_right_implementation() -> None:
    assert isinstance(create_client("openai", "k", "", "", 5.0), OpenAICompatibleClient)
    assert isinstance(create_client("minimax", "k", "", "", 5.0), MiniMaxClient)
    assert isinstance(create_client("anthropic", "k", "", "", 5.0), AnthropicClient)


def test_create_client_applies_provider_defaults() -> None:
    client = create_client("groq", "k", "", "", 5.0)

    assert client.model == PROVIDERS["groq"].default_model
    assert str(client.client.base_url).startswith("https://api.groq.com")  # type: ignore[attr-defined]


def test_overrides_beat_provider_defaults() -> None:
    client = create_client("openai", "k", "my-model", "https://proxy.test/v1", 5.0)

    assert client.model == "my-model"
    assert str(client.client.base_url).startswith("https://proxy.test")  # type: ignore[attr-defined]


def test_local_providers_need_no_key() -> None:
    assert create_client("ollama", "", "", "", 5.0).model == "llama3.3"


def test_missing_key_is_a_clear_error() -> None:
    with pytest.raises(ValueError, match="OPENAI_API_KEY is required"):
        create_client("openai", "", "", "", 5.0)


def test_unknown_provider_lists_the_valid_ones() -> None:
    with pytest.raises(ValueError, match="Unknown LLM provider"):
        resolve_provider("not-a-provider")


def test_custom_provider_requires_base_url_and_model() -> None:
    with pytest.raises(ValueError, match="No model set"):
        create_client("custom", "k", "", "https://x.test/v1", 5.0)
    with pytest.raises(ValueError, match="No base URL"):
        create_client("custom", "k", "m", "", 5.0)
