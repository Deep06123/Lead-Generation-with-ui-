from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field


class Settings(BaseModel):
    base_dir: Path = Field(default_factory=lambda: Path.cwd())
    output_dir: Path = Path("output")
    log_file: Path = Path("logs/pipeline.log")
    icp_file: Path = Path("config/icp.yaml")
    prompts_dir: Path = Path("config/prompts")
    request_timeout: float = 20.0
    user_agent: str = "LeadPipeline/0.1 (+internal research)"
    minimax_base_url: str = "https://api.minimax.io/v1"
    minimax_model: str = "MiniMax-M2.1"
    minimax_api_key: str | None = None
    quiet_terminal: bool = False

    def resolve(self, path: Path) -> Path:
        return path if path.is_absolute() else self.base_dir / path

    def prepare_directories(self) -> None:
        self.resolve(self.output_dir).mkdir(parents=True, exist_ok=True)
        self.resolve(self.log_file).parent.mkdir(parents=True, exist_ok=True)


def load_settings() -> Settings:
    import os

    load_dotenv()
    quiet = os.getenv("LEAD_PIPELINE_QUIET", "").lower() in {"1", "true", "yes"}
    return Settings(
        minimax_api_key=os.getenv("MINIMAX_API_KEY"),
        minimax_base_url=os.getenv("MINIMAX_BASE_URL", "https://api.minimax.io/v1"),
        minimax_model=os.getenv("MINIMAX_MODEL", "MiniMax-M2.1"),
        quiet_terminal=quiet,
    )
