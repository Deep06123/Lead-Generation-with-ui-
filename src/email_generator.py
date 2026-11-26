from pathlib import Path

from loguru import logger

from src.llm import LLMClient, render_prompt
from src.models import WORD_LIMIT, CompanySummary, GeneratedEmail, Lead, LeadScore


def generate_email(
    client: LLMClient,
    prompt_file: Path,
    lead: Lead,
    summary: CompanySummary,
    score: LeadScore,
) -> GeneratedEmail:
    prompt = render_prompt(
        prompt_file,
        lead=lead.model_dump_json(indent=2),
        summary=summary.model_dump_json(indent=2),
        score=score.model_dump_json(indent=2),
    )
    email = client.structured(prompt, GeneratedEmail)
    if email.over_limit:
        # Flag rather than raise: an 130-word draft is still worth a human's
        # 30 seconds, and discarding it loses the whole lead.
        logger.warning(
            "Email for {} is {} words, over the {}-word limit",
            lead.company,
            email.word_count,
            WORD_LIMIT,
        )
    return email
