from pathlib import Path

import yaml

from src.minimax import MiniMaxClient, render_prompt
from src.models import CompanySummary, Lead, LeadScore


def score_lead(
    client: MiniMaxClient,
    prompt_file: Path,
    icp_file: Path,
    lead: Lead,
    summary: CompanySummary,
) -> LeadScore:
    icp = yaml.safe_load(icp_file.read_text(encoding="utf-8"))
    prompt = render_prompt(
        prompt_file,
        lead=lead.model_dump_json(indent=2),
        summary=summary.model_dump_json(indent=2),
        icp=yaml.safe_dump(icp, sort_keys=False),
    )
    return client.structured(prompt, LeadScore)
