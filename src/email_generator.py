from pathlib import Path

from src.minimax import MiniMaxClient, render_prompt
from src.models import CompanySummary, GeneratedEmail, Lead, LeadScore


def generate_email(
    client: MiniMaxClient,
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
    if len(email.full_text.split()) > 120:
        raise ValueError("Generated email exceeds 120 words")
    return email
