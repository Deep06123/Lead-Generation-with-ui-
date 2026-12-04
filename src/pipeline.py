"""Core lead-processing engine, shared by the CLI and the web dashboard.

Lives apart from cli.py so both front ends drive identical behaviour: the CLI
renders progress with Rich, the dashboard renders it as live cards, but the
per-lead work and failure handling happen here exactly once.
"""

import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from src.email_generator import generate_email
from src.llm import LLMClient, create_client
from src.models import Lead, ProcessedLead
from src.promptsets import PromptSet, default_set
from src.scorer import score_lead
from src.settings import Settings
from src.sitecheck import is_social_only
from src.summarizer import summarize_company
from src.website import WebsiteClient

DEFAULT_CONCURRENCY = 8
DEFAULT_FILE_TIMEOUT_MINUTES = 30
TIMEOUT_MESSAGE = "Skipped: the file's time limit ran out before this lead was processed."

# Event kinds emitted to on_event: ("fetched" | "summarised" | "scored" |
# "emailed" | "failed" | "done", lead, payload)
ProgressCallback = Callable[[str, Lead, Any], None]


def load_thresholds(icp_file: Path) -> tuple[int, int]:
    """Read the High/Medium score cutoffs from config/icp.yaml.

    Kept in config so the sales team can move the bar without a code change.
    """
    try:
        icp = yaml.safe_load(icp_file.read_text(encoding="utf-8")) or {}
        scoring = icp.get("scoring", {})
        return int(scoring.get("high", 75)), int(scoring.get("medium", 50))
    except (OSError, ValueError, TypeError):
        return 75, 50


def _process_one(
    lead: Lead,
    websites: WebsiteClient,
    llm: LLMClient,
    prompts: Path,
    icp_file: Path,
    include_score: bool,
    include_email: bool,
    on_event: ProgressCallback | None,
    deadline: float | None = None,
) -> ProcessedLead:
    item = ProcessedLead(lead=lead)

    def emit(kind: str, payload: Any = None) -> None:
        if on_event is not None:
            on_event(kind, lead, payload)

    if deadline is not None and time.monotonic() >= deadline:
        # The file's time limit ran out before this lead's turn. Mark it and
        # move on — everything already finished is still kept.
        item.error = TIMEOUT_MESSAGE
        emit("timeout", item.error)
        emit("done", item)
        return item

    try:
        homepage = None
        if lead.researchable and is_social_only(str(lead.website)):
            # Their "website" is a Facebook or Linktree page. Fetching it would
            # read a platform's chrome as though it were their own site, and
            # the gap it reveals is the pitch.
            logger.info("{} lists a social page, not a website", lead.company)
            emit("fetched", "")
        elif lead.researchable:
            logger.info("Fetching homepage for {}", lead.company)
            homepage = websites.fetch(str(lead.website))
            item.signals = homepage.signals
            emit("fetched", homepage.url)
        else:
            # Nothing to fetch, and that is the point: a business with no site
            # is the lead. summarize_company() reads its listing instead.
            logger.info("No website for {} — summarising from its listing", lead.company)
            emit("fetched", "")

        logger.info("Summarising {}", lead.company)
        item.summary = summarize_company(llm, prompts / "summary.md", lead, homepage)
        emit("summarised", item.summary)

        if include_score:
            logger.info("Scoring {}", lead.company)
            item.score = score_lead(llm, prompts / "score.md", icp_file, lead, item.summary)
            emit("scored", item.score)

        if include_email and item.score:
            logger.info("Generating email for {}", lead.company)
            item.email = generate_email(llm, prompts / "email.md", lead, item.summary, item.score)
            emit("emailed", item.email)
            logger.success("Generated email for {}", lead.company)
    except Exception as exc:
        item.error = f"{type(exc).__name__}: {exc}"
        emit("failed", item.error)
        logger.exception("Failed processing {}: {}", lead.company, exc)

    emit("usage", llm.usage.snapshot())
    emit("done", item)
    return item


def process_leads(
    leads: Iterable[Lead],
    settings: Settings,
    *,
    include_score: bool = True,
    include_email: bool = True,
    concurrency: int = DEFAULT_CONCURRENCY,
    on_event: ProgressCallback | None = None,
    prompt_set: PromptSet | None = None,
    timeout_seconds: float | None = None,
) -> list[ProcessedLead]:
    """Run every lead through fetch -> summarise -> score -> email.

    Leads are independent, so they run on a thread pool; httpx.Client is
    thread-safe and both clients are shared across workers. A failure is
    recorded on the lead and never stops the rest of the run.
    """
    lead_list = list(leads)
    if not lead_list:
        return []

    active = prompt_set or default_set(
        settings.resolve(settings.prompts_dir), settings.resolve(settings.icp_file)
    )
    prompts = active.directory
    icp_file = active.icp_file
    workers = max(1, min(concurrency, len(lead_list)))
    deadline = time.monotonic() + timeout_seconds if timeout_seconds else None

    llm = create_client(
        settings.llm_provider,
        settings.llm_api_key or "",
        settings.llm_model,
        settings.llm_base_url,
        settings.request_timeout,
    )
    logger.info("Using LLM provider {}", settings.describe_llm())

    with (
        WebsiteClient(settings.request_timeout, settings.user_agent) as websites,
        closing(llm),
        ThreadPoolExecutor(max_workers=workers) as pool,
    ):
        futures = [
            pool.submit(
                _process_one,
                lead,
                websites,
                llm,
                prompts,
                icp_file,
                include_score,
                include_email,
                on_event,
                deadline,
            )
            for lead in lead_list
        ]
        # Index order, not completion order, so reports stay stable run to run.
        return [future.result() for future in futures]
