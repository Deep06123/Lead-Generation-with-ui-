import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field

from src.jobs import parse_proxies
from src.llm import PROVIDERS, find_configured_provider, resolve_provider


class Settings(BaseModel):
    base_dir: Path = Field(default_factory=lambda: Path.cwd())
    output_dir: Path = Path("output")
    log_file: Path = Path("logs/pipeline.log")
    icp_file: Path = Path("config/icp.yaml")
    prompts_dir: Path = Path("config/prompts")
    request_timeout: float = 120.0
    user_agent: str = "LeadPipeline/0.1 (+internal research)"

    llm_provider: str = "minimax"
    llm_api_key: str | None = None
    llm_base_url: str = ""
    llm_model: str = ""

    quiet_terminal: bool = False

    # Proxies for job-board scrapes, used when a run does not name its own.
    # Boards block datacentre IPs, so this is usually set once and forgotten.
    scrape_proxies: list[str] = Field(default_factory=list)
    # Google Places API key, for the google_maps directory source. Read from
    # the environment by src.sources.places; mirrored here so the CLI and the
    # dashboard can say whether it is set without importing the source.
    maps_api_key: str = ""

    def resolve(self, path: Path) -> Path:
        return path if path.is_absolute() else self.base_dir / path

    def prepare_directories(self) -> None:
        self.resolve(self.output_dir).mkdir(parents=True, exist_ok=True)
        self.resolve(self.log_file).parent.mkdir(parents=True, exist_ok=True)

    @property
    def model_name(self) -> str:
        return self.llm_model or resolve_provider(self.llm_provider).default_model

    @property
    def has_api_key(self) -> bool:
        provider = resolve_provider(self.llm_provider)
        return bool(self.llm_api_key) or not provider.needs_key

    def describe_llm(self) -> str:
        return f"{self.llm_provider} / {self.model_name}"


def load_settings() -> Settings:
    """Read provider configuration from the environment.

    Resolution order for the provider:
      1. LLM_PROVIDER, if set.
      2. Whichever provider's own API key is present (so dropping
         OPENAI_API_KEY into .env is enough to switch).
      3. minimax, the original default.

    Each provider also accepts its own native key name (OPENAI_API_KEY,
    ANTHROPIC_API_KEY, ...), with LLM_API_KEY as a provider-neutral override.
    """
    load_dotenv()

    provider_name = os.getenv("LLM_PROVIDER", "").strip().lower()
    if not provider_name:
        provider_name = find_configured_provider() or "minimax"
    provider = resolve_provider(provider_name)

    api_key = os.getenv("LLM_API_KEY") or os.getenv(provider.key_env) or None
    base_url = os.getenv("LLM_BASE_URL", "").strip()
    model = os.getenv("LLM_MODEL", "").strip()

    # Honour the original MINIMAX_* variables so existing .env files keep working.
    if provider.name == "minimax":
        api_key = api_key or os.getenv("MINIMAX_API_KEY")
        base_url = base_url or os.getenv("MINIMAX_BASE_URL", "")
        model = model or os.getenv("MINIMAX_MODEL", "")

    quiet = os.getenv("LEAD_PIPELINE_QUIET", "").lower() in {"1", "true", "yes"}
    timeout = float(os.getenv("LLM_TIMEOUT", "120"))

    return Settings(
        llm_provider=provider.name,
        llm_api_key=api_key,
        llm_base_url=base_url or provider.base_url,
        llm_model=model or provider.default_model,
        request_timeout=timeout,
        quiet_terminal=quiet,
        scrape_proxies=list(parse_proxies(os.getenv("SCRAPE_PROXIES", ""))),
        maps_api_key=os.getenv("GOOGLE_MAPS_API_KEY", "").strip(),
    )


def provider_names() -> list[str]:
    return sorted(PROVIDERS)
