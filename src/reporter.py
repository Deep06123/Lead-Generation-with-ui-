from pathlib import Path

import pandas as pd

from src.models import Lead, ProcessedLead, ValidationResult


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
                "Email": str(item.lead.email or ""),
                "Phone": item.lead.phone,
                "Website": str(item.lead.website or ""),
                "Source": item.lead.source,
                "Summary": item.summary.summary,
                "Score": item.score.score,
                "Priority": item.score.priority.value,
                "Reason": item.score.reason,
                "Subject": item.email.subject if item.email else "",
                "Industry": item.summary.industry or "",
                "Business Focus": item.summary.business_focus or "",
                "Opportunities": "; ".join(item.summary.opportunities),
                "Already Covered": item.summary.already_covered,
                "Site Issues": _site_issues(item),
            }
        )
    pd.DataFrame(rows).to_csv(path, index=False)


def _site_issues(item: ProcessedLead) -> str:
    """The measured defects in their current site, as one sortable cell.

    Distinguishes "we checked and it is fine" from "there was nothing to
    check" — a blank cell beside a lead with no website would read as a clean
    bill of health for a business that has no site at all.
    """
    if item.signals is None:
        return "no website to check"
    return "; ".join(item.signals.faults) or "none found"


def _contact_line(lead: Lead) -> str:
    """How to reach this lead, named by channel.

    A directory lead usually has only a phone number. Printing an empty
    "Email:" line beside it reads as a missing value rather than as the
    different channel it actually is.
    """
    if lead.email:
        return f"email {lead.email}" + (f" · phone {lead.phone}" if lead.phone else "")
    if lead.phone:
        return f"phone {lead.phone} (no email address — call or message them)"
    return "no contact details"


def write_review(results: list[ProcessedLead], path: Path) -> None:
    sections = ["# Lead Review"]
    for item in results:
        if not item.summary or not item.score or not item.email:
            continue
        sections.append(
            f"""## {item.lead.company}

**Contact:** {item.lead.contact_name} — {item.lead.title}  
**Reach them by:** {_contact_line(item.lead)}  
**Website:** {item.lead.website or "none — this business has no website"}  
**Site checks:** {_site_issues(item)}  
**Industry:** {item.summary.industry or "unknown"}  
**Business focus:** {item.summary.business_focus or "unknown"}  
**Opportunities:** {", ".join(item.summary.opportunities) or "none detected"}  
**Already covered:** {item.summary.already_covered}  
**Summary:** {item.summary.summary}  
**Score:** {item.score.score} ({item.score.priority.value})  
**Reason:** {item.score.reason}  
**Subject:** {item.email.subject}

{item.email.full_text}
"""
        )
    path.write_text("\n\n".join(sections), encoding="utf-8")
