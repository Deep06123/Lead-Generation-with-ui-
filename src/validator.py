from pydantic import ValidationError

from src.models import Lead, ValidationIssue, ValidationResult

FIELD_LABELS = {
    "company": "company name",
    "website": "website",
    "contact_name": "contact name",
    "title": "title",
    "email": "email address",
    "phone": "phone number",
}

# The model_validator's message, which has no single field to blame.
NO_CONTACT = "no website, email address or phone number"


def describe(exc: ValidationError, row: dict[str, object]) -> str:
    """Turn a Pydantic error into something a person can act on.

    The raw dump names internal types and URLs to Pydantic's docs; what the
    reader needs is which column was wrong and what it contained.
    """
    parts: list[str] = []
    for error in exc.errors():
        field = str(error["loc"][0]) if error["loc"] else "row"
        label = FIELD_LABELS.get(field, field)
        value = str(row.get(field, "")).strip()

        if NO_CONTACT in str(error.get("msg", "")):
            parts.append("no website, email address or phone number")
        elif not value:
            parts.append(f"missing {label}")
        elif field == "website":
            parts.append(f"unusable website ({value[:60]})")
        elif field == "email":
            parts.append(f"invalid email address ({value[:60]})")
        else:
            parts.append(f"invalid {label} ({value[:40]})")

    # Same complaint on several fields reads worse than one mention of each.
    unique = list(dict.fromkeys(parts))
    return "; ".join(unique) if unique else str(exc)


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
            issues.append(ValidationIssue(row=row_number, reason=describe(exc, row)))
            continue

        company_key = lead.company.casefold()
        # Directory listings often carry no email at all. An empty key would
        # make every emailless lead a duplicate of the first one, so only
        # addresses that exist take part in the match.
        email_key = str(lead.email).casefold() if lead.email else ""
        if company_key in seen_companies or (email_key and email_key in seen_emails):
            duplicates += 1
            issues.append(ValidationIssue(row=row_number, reason="Duplicate company or email"))
            continue

        seen_companies.add(company_key)
        if email_key:
            seen_emails.add(email_key)
        leads.append(lead)

    return ValidationResult(leads=leads, issues=issues, duplicates_removed=duplicates)
