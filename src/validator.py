from pydantic import ValidationError

from src.models import Lead, ValidationIssue, ValidationResult


def validate_rows(rows: list[dict[str, object]]) -> ValidationResult:
    leads: list[Lead] = []
    issues: list[ValidationIssue] = []
    seen_companies: set[str] = set()
    seen_emails: set[str] = set()
    duplicates = 0

    for row_number, row in enumerate(rows, start=2):
        try:
            lead = Lead.model_validate(row)
        except ValidationError as exc:
            issues.append(ValidationIssue(row=row_number, reason=str(exc)))
            continue

        company_key = lead.company.casefold()
        email_key = str(lead.email).casefold()
        if company_key in seen_companies or email_key in seen_emails:
            duplicates += 1
            issues.append(ValidationIssue(row=row_number, reason="Duplicate company or email"))
            continue

        seen_companies.add(company_key)
        seen_emails.add(email_key)
        leads.append(lead)

    return ValidationResult(leads=leads, issues=issues, duplicates_removed=duplicates)
