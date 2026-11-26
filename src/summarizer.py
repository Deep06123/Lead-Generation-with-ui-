from pathlib import Path

from src.minimax import MiniMaxClient, render_prompt
from src.models import CompanySummary, HomepageContent, Lead


def summarize_company(
    client: MiniMaxClient,
    prompt_file: Path,
    lead: Lead,
    homepage: HomepageContent,
) -> CompanySummary:
    prompt = render_prompt(
        prompt_file,
        company=lead.company,
        website=str(lead.website),
        homepage_text=homepage.text,
    )
    return client.structured(prompt, CompanySummary)
