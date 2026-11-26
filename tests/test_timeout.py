import time
from pathlib import Path

import pytest

import src.pipeline as pipeline
from src.llm import Usage
from src.models import (
    CompanySummary,
    GeneratedEmail,
    HomepageContent,
    Lead,
    LeadScore,
)
from src.settings import Settings

SLOW = 0.25


class SlowWeb:
    def __init__(self, *a: object, **k: object) -> None: ...
    def __enter__(self) -> "SlowWeb":
        return self

    def __exit__(self, *a: object) -> None: ...

    def fetch(self, url: str) -> HomepageContent:
        time.sleep(SLOW)
        return HomepageContent(url=url, text="We build web apps.")


class FastLLM:
    def __init__(self) -> None:
        self.usage = Usage()

    def close(self) -> None: ...

    def structured(self, prompt: str, schema: type) -> object:
        if schema is CompanySummary:
            return CompanySummary(summary="x")
        if schema is LeadScore:
            return LeadScore(score=80, priority="High", reason="fit")
        return GeneratedEmail(subject="s", opening="o", body="b", cta="c")


@pytest.fixture(autouse=True)
def stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "WebsiteClient", SlowWeb)
    monkeypatch.setattr(pipeline, "create_client", lambda *a, **k: FastLLM())


def _settings() -> Settings:
    return Settings(base_dir=Path.cwd(), llm_api_key="k", llm_provider="minimax")


def _leads(count: int) -> list[Lead]:
    return [
        Lead(
            company=f"Co{i}",
            website=f"https://co{i}.example",
            contact_name="A B",
            title="CTO",
            email=f"a@co{i}.example",
        )
        for i in range(count)
    ]


def test_timeout_keeps_finished_leads_and_skips_the_rest() -> None:
    # 12 leads, 1 at a time, ~0.25s each — a 0.5s budget cannot cover them all.
    results = pipeline.process_leads(
        _leads(12), _settings(), concurrency=1, timeout_seconds=0.5
    )

    done = [r for r in results if r.error is None]
    skipped = [r for r in results if r.error == pipeline.TIMEOUT_MESSAGE]

    assert done, "work finished before the deadline must be kept"
    assert skipped, "work after the deadline must be skipped"
    assert len(done) + len(skipped) == 12
    assert all(r.email is not None for r in done)


def test_skipped_leads_say_why() -> None:
    """A lead already in flight finishes; everything after it is skipped."""
    results = pipeline.process_leads(
        _leads(6), _settings(), concurrency=1, timeout_seconds=0.01
    )

    assert [r.error for r in results[1:]] == [pipeline.TIMEOUT_MESSAGE] * 5
    assert "time limit" in pipeline.TIMEOUT_MESSAGE


def test_no_timeout_processes_everything() -> None:
    results = pipeline.process_leads(_leads(4), _settings(), concurrency=4)

    assert [r.error for r in results] == [None] * 4


def test_a_generous_timeout_does_not_interfere() -> None:
    results = pipeline.process_leads(
        _leads(4), _settings(), concurrency=4, timeout_seconds=60
    )

    assert [r.error for r in results] == [None] * 4
