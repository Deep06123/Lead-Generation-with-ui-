import pytest

from src.settings import load_settings

ALL_KEYS = [
    "LLM_PROVIDER", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "LLM_TIMEOUT",
    "MINIMAX_API_KEY", "MINIMAX_BASE_URL", "MINIMAX_MODEL",
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY",
    "DEEPSEEK_API_KEY", "MISTRAL_API_KEY", "XAI_API_KEY", "OPENROUTER_API_KEY",
    "TOGETHER_API_KEY", "FIREWORKS_API_KEY",
    "SCRAPE_PROXIES",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ALL_KEYS:
        monkeypatch.delenv(key, raising=False)
    # load_dotenv() must not pull in a real .env during tests.
    monkeypatch.setattr("src.settings.load_dotenv", lambda *a, **k: False)


def test_explicit_provider_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")

    settings = load_settings()

    assert settings.llm_provider == "anthropic"
    assert settings.llm_api_key == "sk-ant"
    assert settings.llm_model == "claude-opus-5"


def test_provider_inferred_from_whichever_key_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "gsk-x")

    settings = load_settings()

    assert settings.llm_provider == "groq"
    assert settings.has_api_key


def test_defaults_to_minimax_with_nothing_configured() -> None:
    settings = load_settings()

    assert settings.llm_provider == "minimax"
    assert settings.has_api_key is False


def test_legacy_minimax_variables_still_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINIMAX_API_KEY", "mk-1")
    monkeypatch.setenv("MINIMAX_MODEL", "MiniMax-M2.1")

    settings = load_settings()

    assert settings.llm_provider == "minimax"
    assert settings.llm_api_key == "mk-1"
    assert settings.describe_llm() == "minimax / MiniMax-M2.1"


def test_neutral_key_overrides_provider_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "from-openai-var")
    monkeypatch.setenv("LLM_API_KEY", "from-neutral-var")

    assert load_settings().llm_api_key == "from-neutral-var"


def test_keyless_local_provider_counts_as_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "ollama")

    settings = load_settings()

    assert settings.has_api_key
    assert settings.llm_base_url == "http://localhost:11434/v1"


def test_scrape_proxies_are_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCRAPE_PROXIES", "http://a:1, http://b:2")

    assert load_settings().scrape_proxies == ["http://a:1", "http://b:2"]


def test_no_scrape_proxies_is_an_empty_list() -> None:
    assert load_settings().scrape_proxies == []
