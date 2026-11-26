import json
from pathlib import Path
from typing import TypeVar

import httpx
from pydantic import BaseModel
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

T = TypeVar("T", bound=BaseModel)


class MiniMaxClient:
    def __init__(self, api_key: str, base_url: str, model: str, timeout: float) -> None:
        self.model = model
        self.client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    def close(self) -> None:
        self.client.close()

    @retry(
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.NetworkError)),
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
        response.raise_for_status()
        payload = response.json()
        content = payload["choices"][0]["message"]["content"]
        return schema.model_validate(json.loads(content))

    def __enter__(self) -> "MiniMaxClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def render_prompt(path: Path, **values: object) -> str:
    template = path.read_text(encoding="utf-8")
    return template.format(**values)
