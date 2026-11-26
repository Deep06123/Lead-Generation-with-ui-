"""Provider-agnostic LLM layer.

The pipeline only ever asks for "a validated Pydantic object from this prompt",
so that is the whole interface. Everything provider-specific — endpoint shape,
auth header, how JSON mode is requested — lives behind it.

Three client kinds cover the field:

- ``openai``    OpenAI-compatible /chat/completions. Most providers speak this,
                including Gemini, Groq, DeepSeek, Mistral, xAI, OpenRouter,
                Together, Fireworks, and local Ollama / LM Studio.
- ``anthropic`` Claude's Messages API, via the official ``anthropic`` SDK.
                ``messages.parse()`` validates into our Pydantic model for us.
- ``minimax``   MiniMax's own /text/chatcompletion_v2 endpoint.
"""

import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeVar

import httpx
from pydantic import BaseModel
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

T = TypeVar("T", bound=BaseModel)

_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?\s*\n(.*?)\n?\s*```\s*$", re.DOTALL)
_RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}

# Reasoning models spend part of this budget thinking before any text is
# produced, so leave headroom. Override with LLM_MAX_TOKENS.
MAX_OUTPUT_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "8192"))


# --------------------------------------------------------------------------
# JSON recovery
# --------------------------------------------------------------------------


def parse_json_content(content: str) -> Any:
    """Parse JSON out of an LLM response.

    Models routinely wrap JSON in a ```json fence and occasionally add a
    sentence either side of it. A bare json.loads() on that raises
    JSONDecodeError and loses the lead, so peel the wrapping off first.
    """
    candidates = [content]

    fenced = _FENCE_RE.match(content)
    if fenced:
        candidates.append(fenced.group(1))

    start = content.find("{")
    end = content.rfind("}")
    if start != -1 and end > start:
        candidates.append(content[start : end + 1])

    for candidate in candidates:
        text = candidate.strip()
        if not text:
            continue
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            continue

    raise ValueError(f"Model did not return parseable JSON. Got: {content[:200]!r}")


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TimeoutException | httpx.NetworkError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS
    return False


def describe_http_error(exc: httpx.HTTPStatusError) -> str:
    """Pull the provider's own explanation out of an error response.

    Providers say useful things here — "this model is no longer available,
    use X instead" — and a bare status code throws that away.
    """
    status = exc.response.status_code
    detail = ""
    try:
        payload = exc.response.json()
        if isinstance(payload, list) and payload:
            payload = payload[0]
        if isinstance(payload, dict):
            error = payload.get("error", payload)
            if isinstance(error, dict):
                detail = str(error.get("message") or error.get("detail") or "")
            elif isinstance(error, str):
                detail = error
    except ValueError:
        pass
    if not detail:
        detail = exc.response.text[:300].strip()

    hint = ""
    if status == 404:
        hint = " (check LLM_MODEL — the model may be retired or unavailable to your key)"
    elif status in (401, 403):
        hint = " (check your API key)"
    return f"HTTP {status} from provider{hint}: {detail or 'no detail returned'}"


# --------------------------------------------------------------------------
# Provider registry
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Provider:
    name: str
    kind: str  # openai | anthropic | minimax
    base_url: str
    default_model: str
    key_env: str
    json_schema: bool = True  # supports strict json_schema, not just json_object
    needs_key: bool = True


PROVIDERS: dict[str, Provider] = {
    "minimax": Provider(
        "minimax", "minimax", "https://api.minimax.io/v1", "MiniMax-M2.1", "MINIMAX_API_KEY",
        json_schema=False,
    ),
    "anthropic": Provider(
        "anthropic", "anthropic", "https://api.anthropic.com", "claude-opus-5",
        "ANTHROPIC_API_KEY",
    ),
    "openai": Provider(
        "openai", "openai", "https://api.openai.com/v1", "gpt-4.1", "OPENAI_API_KEY",
    ),
    "gemini": Provider(
        # "-latest" aliases track Google's current release. Pinned Gemini
        # versions get retired for new keys and then 404.
        "gemini", "openai", "https://generativelanguage.googleapis.com/v1beta/openai",
        "gemini-flash-latest", "GEMINI_API_KEY",
    ),
    "groq": Provider(
        "groq", "openai", "https://api.groq.com/openai/v1",
        "llama-3.3-70b-versatile", "GROQ_API_KEY",
    ),
    "deepseek": Provider(
        "deepseek", "openai", "https://api.deepseek.com/v1", "deepseek-chat",
        "DEEPSEEK_API_KEY", json_schema=False,
    ),
    "mistral": Provider(
        "mistral", "openai", "https://api.mistral.ai/v1", "mistral-large-latest",
        "MISTRAL_API_KEY",
    ),
    "xai": Provider(
        "xai", "openai", "https://api.x.ai/v1", "grok-4", "XAI_API_KEY",
    ),
    "openrouter": Provider(
        "openrouter", "openai", "https://openrouter.ai/api/v1",
        "anthropic/claude-opus-5", "OPENROUTER_API_KEY",
    ),
    "together": Provider(
        "together", "openai", "https://api.together.xyz/v1",
        "meta-llama/Llama-3.3-70B-Instruct-Turbo", "TOGETHER_API_KEY",
    ),
    "fireworks": Provider(
        "fireworks", "openai", "https://api.fireworks.ai/inference/v1",
        "accounts/fireworks/models/llama-v3p3-70b-instruct", "FIREWORKS_API_KEY",
    ),
    "ollama": Provider(
        "ollama", "openai", "http://localhost:11434/v1", "llama3.3",
        "OLLAMA_API_KEY", json_schema=False, needs_key=False,
    ),
    "lmstudio": Provider(
        "lmstudio", "openai", "http://localhost:1234/v1", "local-model",
        "LMSTUDIO_API_KEY", json_schema=False, needs_key=False,
    ),
    # Any other OpenAI-compatible endpoint: set LLM_BASE_URL and LLM_MODEL.
    "custom": Provider(
        "custom", "openai", "", "", "LLM_API_KEY", json_schema=False,
    ),
}


def resolve_provider(name: str) -> Provider:
    provider = PROVIDERS.get(name.strip().lower())
    if provider is None:
        raise ValueError(
            f"Unknown LLM provider '{name}'. Choose one of: {', '.join(sorted(PROVIDERS))}"
        )
    return provider


def find_configured_provider() -> str | None:
    """Pick a provider from whichever API key happens to be in the environment."""
    for name, provider in PROVIDERS.items():
        if name == "custom":
            continue
        if provider.needs_key and os.getenv(provider.key_env):
            return name
    return None


# --------------------------------------------------------------------------
# Clients
# --------------------------------------------------------------------------


@dataclass
class Usage:
    """Running token total for one client. Shared across worker threads."""

    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def add(self, input_tokens: int, output_tokens: int) -> None:
        with self._lock:
            self.input_tokens += max(0, input_tokens)
            self.output_tokens += max(0, output_tokens)
            self.calls += 1

    def snapshot(self) -> tuple[int, int, int]:
        with self._lock:
            return self.input_tokens, self.output_tokens, self.calls


def _usage_from_openai(payload: dict[str, Any]) -> tuple[int, int]:
    usage = payload.get("usage") or {}
    return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


class LLMClient(Protocol):
    """What the pipeline needs from a model: typed JSON, and a way to close."""

    model: str
    usage: Usage

    def structured(self, prompt: str, schema: type[T]) -> T: ...

    def close(self) -> None: ...


class _HTTPClientBase:
    model: str

    def __init__(self) -> None:
        self.client: httpx.Client
        self.usage = Usage()

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "_HTTPClientBase":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class OpenAICompatibleClient(_HTTPClientBase):
    """Covers every provider that speaks POST /chat/completions."""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        timeout: float,
        json_schema: bool = True,
    ) -> None:
        self.model = model
        self.json_schema = json_schema
        self.usage = Usage()
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self.client = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, headers=headers)

    def _response_format(self, schema: type[BaseModel]) -> dict[str, Any]:
        if not self.json_schema:
            return {"type": "json_object"}
        return {
            "type": "json_schema",
            "json_schema": {
                "name": schema.__name__,
                "strict": False,
                "schema": schema.model_json_schema(),
            },
        }

    @retry(
        retry=retry_if_exception(_is_retryable),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        reraise=True,
    )
    def _post(self, body: dict[str, Any]) -> str:
        response = self.client.post("/chat/completions", json=body)
        response.raise_for_status()
        payload = response.json()
        self.usage.add(*_usage_from_openai(payload))
        choice = payload["choices"][0]
        content = choice["message"].get("content") or ""
        if not content.strip():
            # Usually a reasoning model that spent the whole budget thinking.
            raise ValueError(
                f"{self.model} returned an empty message "
                f"(finish_reason={choice.get('finish_reason')!r}). "
                "Try a larger LLM_MAX_TOKENS."
            )
        return str(content)

    def structured(self, prompt: str, schema: type[T]) -> T:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "response_format": self._response_format(schema),
        }
        try:
            content = self._post(body)
        except httpx.HTTPStatusError as exc:
            # Not every OpenAI-compatible server implements strict json_schema.
            # Fall back once to plain JSON mode rather than losing the lead.
            if exc.response.status_code == 400 and self.json_schema:
                self.json_schema = False
                body["response_format"] = {"type": "json_object"}
                try:
                    content = self._post(body)
                except httpx.HTTPStatusError as retry_exc:
                    raise RuntimeError(describe_http_error(retry_exc)) from retry_exc
            else:
                raise RuntimeError(describe_http_error(exc)) from exc
        return schema.model_validate(parse_json_content(content))


class MiniMaxClient(_HTTPClientBase):
    """MiniMax's own endpoint — same JSON body, different path."""

    def __init__(self, api_key: str, base_url: str, model: str, timeout: float) -> None:
        self.model = model
        self.usage = Usage()
        self.client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    @retry(
        retry=retry_if_exception(_is_retryable),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        reraise=True,
    )
    def structured(self, prompt: str, schema: type[T]) -> T:
        response = self.client.post(
            "/text/chatcompletion_v2",
            json={
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
            },
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(describe_http_error(exc)) from exc
        payload = response.json()
        self.usage.add(*_usage_from_openai(payload))
        content = payload["choices"][0]["message"]["content"]
        return schema.model_validate(parse_json_content(content))


class AnthropicClient:
    """Claude, via the official SDK.

    `messages.parse()` constrains the response to the Pydantic schema and
    returns a validated instance, so there is no JSON string to rescue here.
    """

    def __init__(self, api_key: str, base_url: str, model: str, timeout: float) -> None:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "The anthropic package is required for LLM_PROVIDER=anthropic. "
                "Install it with: uv add anthropic"
            ) from exc

        self.model = model
        self.usage = Usage()
        kwargs: dict[str, Any] = {"api_key": api_key, "timeout": timeout, "max_retries": 3}
        if base_url and base_url != PROVIDERS["anthropic"].base_url:
            kwargs["base_url"] = base_url
        self.client = anthropic.Anthropic(**kwargs)

    def structured(self, prompt: str, schema: type[T]) -> T:
        response = self.client.messages.parse(
            model=self.model,
            max_tokens=MAX_OUTPUT_TOKENS,
            messages=[{"role": "user", "content": prompt}],
            output_format=schema,
        )
        self.usage.add(
            getattr(response.usage, "input_tokens", 0) or 0,
            getattr(response.usage, "output_tokens", 0) or 0,
        )
        parsed = response.parsed_output
        if parsed is None:
            raise ValueError(f"Claude returned no parseable output (stop: {response.stop_reason})")
        return parsed

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "AnthropicClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


# --------------------------------------------------------------------------
# Factory
# --------------------------------------------------------------------------


def create_client(
    provider_name: str,
    api_key: str,
    model: str,
    base_url: str,
    timeout: float,
) -> LLMClient:
    """Build the right client for a provider. Caller owns closing it."""
    provider = resolve_provider(provider_name)
    model = model or provider.default_model
    base_url = base_url or provider.base_url

    if not model:
        raise ValueError(f"No model set for provider '{provider.name}'. Set LLM_MODEL in .env")
    if not base_url:
        raise ValueError(f"No base URL for provider '{provider.name}'. Set LLM_BASE_URL in .env")
    if provider.needs_key and not api_key:
        raise ValueError(f"{provider.key_env} is required for provider '{provider.name}'")

    if provider.kind == "anthropic":
        return AnthropicClient(api_key, base_url, model, timeout)
    if provider.kind == "minimax":
        return MiniMaxClient(api_key, base_url, model, timeout)
    return OpenAICompatibleClient(api_key, base_url, model, timeout, provider.json_schema)


def render_prompt(path: Path, **values: object) -> str:
    template = path.read_text(encoding="utf-8")
    return template.format(**values)
