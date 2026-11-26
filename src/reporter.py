from pathlib import Path

import pandas as pd

from src.models import ProcessedLead, ValidationResult


def write_clean_csv(result: ValidationResult, path: Path) -> None:
    rows = [lead.model_dump(mode="json") for lead in result.leads]
    pd.DataFrame(rows).to_csv(path, index=False)


def write_validation_report(result: ValidationResult, path: Path) -> None:
    rows = [issue.model_dump() for issue in result.issues]
    pd.DataFrame(rows, columns=["row", "reason"]).to_csv(path, index=False)


def write_scored_csv(results: list[ProcessedLead], path: Path) -> None:
    rows = []
    for item in results:
        if not item.summary or not item.score:
            continue
        rows.append(
            {
                "Company": item.lead.company,
                "Contact": item.lead.contact_name,
                "Title": item.lead.title,
                "Email": str(item.lead.email),
                "Website": str(item.lead.website),
                "Summary": item.summary.summary,
                "Score": item.score.score,
                "Priority": item.score.priority.value,
                "Reason": item.score.reason,
                "Subject": item.email.subject if item.email else "",
                "Industry": item.summary.industry or "",
                "Business Focus": item.summary.business_focus or "",
                "AI Opportunities": "; ".join(item.summary.ai_opportunities),
                "Already Offers AI": item.summary.already_offers_ai,
            }
        )
    pd.DataFrame(rows).to_csv(path, index=False)


def write_review(results: list[ProcessedLead], path: Path) -> None:
    sections = ["# Lead Review"]
    for item in results:
        if not item.summary or not item.score or not item.email:
            continue
        sections.append(
            f"""## {item.lead.company}

**Contact:** {item.lead.contact_name} — {item.lead.title}  
**Email:** {item.lead.email}  
**Website:** {item.lead.website}  
**Industry:** {item.summary.industry or "unknown"}  
**Business focus:** {item.summary.business_focus or "unknown"}  
**AI opportunities:** {", ".join(item.summary.ai_opportunities) or "none detected"}  
**Already offers AI:** {item.summary.already_offers_ai}  
**Summary:** {item.summary.summary}  
**Score:** {item.score.score} ({item.score.priority.value})  
**Reason:** {item.score.reason}  
**Subject:** {item.email.subject}

{item.email.full_text}
"""
        )
    path.write_text("\n\n".join(sections), encoding="utf-8")
