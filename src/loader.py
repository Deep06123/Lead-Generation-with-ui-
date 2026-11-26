from pathlib import Path
from typing import Any, cast

import pandas as pd

INTERNAL_FIELDS = ("company", "contact_name", "title", "website", "email")

CONTACTS_COLUMN_MAP: dict[str, str] = {
    "Company Name": "company",
    "Website": "website",
    "First Name": "first_name",
    "Last Name": "last_name",
    "Title": "title",
    "Email": "email",
}

ACCOUNTS_COLUMN_MAP: dict[str, str] = {
    "Company Name": "company",
    "Website": "website",
    "Industry": "industry",
    "# Employees": "employees",
    "Company Phone": "phone",
    "Keywords": "keywords",
    "Short Description": "short_description",
}


def _detect_format(frame: pd.DataFrame) -> str:
    if {"First Name", "Last Name", "Email"}.issubset(frame.columns):
        return "contacts"
    if "Company Name" in frame.columns and "Website" in frame.columns:
        return "accounts"
    raise ValueError(
        "Unrecognised Apollo export. Expected either a contacts export "
        "(Company Name, First Name, Last Name, Title, Email, Website) or an "
        "accounts export (Company Name, Website)."
    )


def _derive_email_from_website(website: str) -> str:
    host = website.replace("https://", "").replace("http://", "").split("/")[0]
    return f"contact@{host}" if host else "contact@unknown.local"


def _load_contacts(frame: pd.DataFrame) -> list[dict[str, Any]]:
    selected = frame[list(CONTACTS_COLUMN_MAP)].rename(columns=CONTACTS_COLUMN_MAP)
    records = cast(list[dict[str, Any]], selected.to_dict(orient="records"))
    normalized: list[dict[str, Any]] = []
    for record in records:
        first = str(record.get("first_name", "")).strip()
        last = str(record.get("last_name", "")).strip()
        full_name = " ".join(part for part in (first, last) if part).strip() or "Unknown Contact"
        normalized.append(
            {
                "company": record["company"],
                "contact_name": full_name,
                "title": record["title"],
                "website": record["website"],
                "email": record["email"],
            }
        )
    return normalized


def _load_accounts(frame: pd.DataFrame) -> list[dict[str, Any]]:
    available = {key: value for key, value in ACCOUNTS_COLUMN_MAP.items() if key in frame.columns}
    selected = frame[list(available)].rename(columns=available)
    records = cast(list[dict[str, Any]], selected.to_dict(orient="records"))
    normalized: list[dict[str, Any]] = []
    for record in records:
        normalized.append(
            {
                "company": record["company"],
                "contact_name": "Outreach Team",
                "title": "Decision Maker",
                "website": record["website"],
                "email": _derive_email_from_website(str(record["website"])),
            }
        )
    return normalized


def load_csv(path: Path, column_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
    frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    if column_map is not None:
        missing = [column for column in column_map if column not in frame.columns]
        if missing:
            raise ValueError(f"Missing required CSV columns: {', '.join(missing)}")
        selected = frame[list(column_map)].rename(columns=column_map)
        raw_records = cast(list[dict[str, Any]], selected.to_dict(orient="records"))
        return [
            {key: record[key] for key in INTERNAL_FIELDS if key in record}
            for record in raw_records
        ]

    fmt = _detect_format(frame)
    if fmt == "contacts":
        return _load_contacts(frame)
    return _load_accounts(frame)
