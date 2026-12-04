import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pandas as pd

INTERNAL_FIELDS = (
    "company",
    "contact_name",
    "title",
    "website",
    "email",
    "phone",
    "listing",
    "source",
)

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


# Job-board scrapes (JobSpy and friends) list one row per posting.
JOBS_REQUIRED = {"company", "title", "job_url"}

# Directory searches (src.directory) list one row per business.
DIRECTORY_REQUIRED = {"source", "company", "phone"}

# Sites that host company profile pages rather than company websites.
#
# A profile URL is not the company's own site. Treating one as a homepage is
# the worst failure this project has: the pipeline fetches the job board,
# summarises *the board* as though it were the company, and derives
# contact@<the board> as the address to write to.
#
# Matched by domain label, not by substring, so "seek" catches au.seek.com and
# seek.com.au without also catching jobseek.com. Every board in src.jobs and
# every directory in src.sources must appear here — test_profile_hosts.py
# fails if one is missing.
PROFILE_BRANDS = frozenset(
    {
        # job boards (src.jobs.ALL_BOARDS)
        "indeed",
        "linkedin",
        "ziprecruiter",
        "glassdoor",
        "bayt",
        "naukri",
        "bdjobs",
        "hellowork",
        "seek",
        "jobstreet",  # SEEK
        "jobsdb",  # SEEK
        # business directories (src.sources)
        "justdial",
        "indiamart",
        # other aggregators whose links turn up in these exports
        "monster",
        "simplyhired",
        "shine",
        "timesjobs",
        "foundit",
    }
)


def _detect_format(frame: pd.DataFrame) -> str:
    """Known shapes first, then fall back to reading the headers."""
    if {"First Name", "Last Name", "Email"}.issubset(frame.columns):
        return "contacts"
    if "Company Name" in frame.columns and "Website" in frame.columns:
        return "accounts"
    if JOBS_REQUIRED.issubset(frame.columns):
        return "jobs"
    if DIRECTORY_REQUIRED.issubset(frame.columns):
        return "directory"
    return "generic"


def _is_profile_url(url: str) -> bool:
    """Whether this URL points at a job board or directory rather than a company.

    Compares whole domain labels: "au.seek.com" is SEEK, "jobseek.com" is a
    company that happens to contain the word.
    """
    host = url.replace("https://", "").replace("http://", "").split("/")[0]
    host = host.split("@")[-1].split(":")[0].lower().strip(".")
    return any(label in PROFILE_BRANDS for label in host.split("."))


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


# --------------------------------------------------------------------------
# Generic detection — any CSV, whatever the headers are called
# --------------------------------------------------------------------------

# Header names we recognise, best match first. Compared after lowercasing and
# stripping punctuation, so "Company Name", "company_name" and "COMPANY-NAME"
# are all the same thing.
HEADER_HINTS: dict[str, tuple[str, ...]] = {
    "company": (
        "company name", "companyname", "company", "organisation", "organization",
        "account name", "account", "business name", "business", "employer",
        "firm", "org", "client",
    ),
    "website": (
        "company website", "website url", "website", "web site", "company url",
        "company domain", "homepage", "domain", "site", "web", "url", "link",
    ),
    "email": (
        "work email", "business email", "contact email", "email address",
        "email", "e mail", "emails", "mail",
    ),
    "contact_name": (
        "contact name", "full name", "contact person", "contact", "person",
        "lead name", "name",
    ),
    "first_name": ("first name", "firstname", "given name", "forename"),
    "last_name": ("last name", "lastname", "surname", "family name"),
    "title": ("job title", "title", "position", "designation", "role", "job role"),
}

_URL_RE = re.compile(r"^(https?://|www\.)|^[\w-]+\.[a-z]{2,}(/|$)", re.IGNORECASE)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.IGNORECASE)


def _normalise_header(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name).lower()).strip()


def _header_score(column: str, hints: tuple[str, ...]) -> int:
    """How well a column name matches a field. Higher is better, 0 is no match."""
    name = _normalise_header(column)
    for rank, hint in enumerate(hints):
        if name == hint:
            return 1000 - rank
    for rank, hint in enumerate(hints):
        # "Primary Email Address" should still match "email address".
        if hint in name:
            return 500 - rank
    return 0


def _fraction_matching(values: pd.Series, pattern: re.Pattern[str]) -> float:
    filled = [v for v in (str(x).strip() for x in values) if v]
    if not filled:
        return 0.0
    return sum(bool(pattern.match(v)) for v in filled) / len(filled)


def detect_columns(frame: pd.DataFrame) -> dict[str, str]:
    """Work out which columns hold the company, website, email and so on.

    Header names decide it when they are recognisable. Where they are not,
    the values do: a column of things that look like URLs is the website even
    if it is headed "Link 2".
    """
    mapping: dict[str, str] = {}
    taken: set[str] = set()

    # 1. Header names, strongest match wins, each column used once.
    scored: list[tuple[int, str, str]] = []
    for field, hints in HEADER_HINTS.items():
        for column in frame.columns:
            score = _header_score(str(column), hints)
            if score:
                scored.append((score, field, str(column)))
    for _, field, column in sorted(scored, key=lambda item: -item[0]):
        if field not in mapping and column not in taken:
            mapping[field] = column
            taken.add(column)

    # A bare "Name" column is ambiguous. If nothing else looks like the
    # company, it is the company — a lead list always has one of those, and
    # often has no person at all.
    if "company" not in mapping and "contact_name" in mapping:
        if _normalise_header(mapping["contact_name"]) == "name":
            mapping["company"] = mapping.pop("contact_name")

    # 2. Values, for anything the headers did not name.
    sample = frame.head(50)
    if "email" not in mapping:
        best = max(
            ((_fraction_matching(sample[c], _EMAIL_RE), str(c)) for c in frame.columns),
            default=(0.0, ""),
        )
        if best[0] >= 0.5 and best[1] not in taken:
            mapping["email"] = best[1]
            taken.add(best[1])

    if "website" not in mapping:
        candidates = []
        for column in frame.columns:
            if str(column) in taken:
                continue
            share = _fraction_matching(sample[column], _URL_RE)
            if share < 0.5:
                continue
            # Prefer a column of real company sites over social or job-board links.
            own = 1 - _fraction_matching(
                sample[column].map(lambda v: "x" if _is_profile_url(str(v)) else ""),
                re.compile("x"),
            )
            candidates.append((own, share, str(column)))
        if candidates:
            mapping["website"] = max(candidates)[2]
            taken.add(mapping["website"])

    return mapping


def _first_text_column(frame: pd.DataFrame, taken: set[str]) -> str:
    """Fallback for the company name: the leftmost wordy column."""
    for column in frame.columns:
        if str(column) in taken:
            continue
        values = [str(v).strip() for v in frame[column].head(50) if str(v).strip()]
        if not values:
            continue
        looks_like_data = sum(
            bool(_URL_RE.match(v)) or bool(_EMAIL_RE.match(v)) or v.replace(".", "").isdigit()
            for v in values
        )
        if looks_like_data / len(values) < 0.3:
            return str(column)
    return ""


def _load_generic(frame: pd.DataFrame, mapping: dict[str, str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in cast(list[dict[str, Any]], frame.to_dict(orient="records")):

        def value(field: str, rec: dict[str, Any] = record) -> str:
            column = mapping.get(field)
            return str(rec.get(column, "")).strip() if column else ""

        company = value("company")
        if not company:
            continue

        name = value("contact_name") or " ".join(
            part for part in (value("first_name"), value("last_name")) if part
        )

        website = value("website")
        if website and _is_profile_url(website):
            website = ""  # a LinkedIn page is not the company's site
        if website and not website.lower().startswith(("http://", "https://")):
            website = f"https://{website}"

        email = value("email")
        if "," in email or ";" in email:
            email = next(
                (p.strip() for p in re.split(r"[,;]", email) if "@" in p), ""
            )

        rows.append(
            {
                "company": company,
                "contact_name": name or "Outreach Team",
                "title": value("title") or "Decision Maker",
                "website": website,
                "email": email or (_derive_email_from_website(website) if website else ""),
            }
        )
    return rows


EXCEL_SUFFIXES = {".xlsx", ".xls", ".xlsm"}


def read_table(path: Path) -> pd.DataFrame:
    """Read a lead table from CSV or Excel into a string-typed DataFrame."""
    if path.suffix.lower() in EXCEL_SUFFIXES:
        frame = pd.read_excel(path, dtype=str)
        frame = frame.fillna("")
    else:
        frame = pd.read_csv(path, dtype=str, keep_default_na=False)

    frame.columns = [str(column).strip() for column in frame.columns]
    if frame.empty:
        raise ValueError(f"{path.name} contains no data rows.")
    return frame


DESCRIPTION_LIMIT = 1200


def _posting_evidence(records: list[dict[str, Any]]) -> str:
    """What the adverts say about a company, for a prompt to read.

    Needed because a company can be a lead with no website at all — an advert
    carrying an email address but no company site. Without this the summariser
    would be handed nothing but the company's name and would have to invent
    the rest. The advert is also the better evidence either way: it says what
    they are building right now, which a homepage rarely does.

    Several roles from one company are kept together, because a firm hiring
    three developers at once is a stronger signal than one hiring a single one.
    """
    first = records[0]
    roles = list(
        dict.fromkeys(
            role for r in records if (role := str(r.get("title", "")).strip())
        )
    )

    lines = [f"Job advert on {str(first.get('site', '')).strip() or 'a job board'}."]
    if roles:
        word = "role" if len(roles) == 1 else "roles"
        lines.append(f"Advertising {len(roles)} {word}: {', '.join(roles)}")
    for field, label in (
        ("location", "Location"),
        ("job_type", "Employment type"),
        ("company_industry", "Industry"),
        ("company_num_employees", "Company size"),
        ("date_posted", "Posted"),
    ):
        if value := str(first.get(field, "")).strip():
            lines.append(f"{label}: {value}")

    description = str(first.get("description", "")).strip()
    if description:
        trimmed = description[:DESCRIPTION_LIMIT]
        if len(description) > DESCRIPTION_LIMIT:
            trimmed = trimmed.rsplit(" ", 1)[0] + "..."
        lines.append(f"\nFrom the advert:\n{trimmed}")
    return "\n".join(lines)


def _load_jobs(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """One lead per hiring company, from a job-board scrape.

    Three rules keep the output honest:
    - the website must be the company's own, never the job board's profile page
    - the same company posting several roles becomes one lead, not several
    - what the adverts said travels with the lead, so a company with no website
      is still judged on evidence rather than on its name alone
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in cast(list[dict[str, Any]], frame.to_dict(orient="records")):
        company = str(record.get("company", "")).strip()
        if company:
            grouped.setdefault(company.casefold(), []).append(record)

    normalized: list[dict[str, Any]] = []
    for records in grouped.values():
        first = records[0]
        company = str(first.get("company", "")).strip()

        direct = str(first.get("company_url_direct", "")).strip()
        listed = str(first.get("company_url", "")).strip()
        website = direct or ("" if _is_profile_url(listed) else listed)

        # An address printed in any of this company's adverts, not only the first.
        email = ""
        for record in records:
            for candidate in str(record.get("emails", "")).replace(";", ",").split(","):
                candidate = candidate.strip()
                if "@" in candidate:
                    email = candidate
                    break
            if email:
                break

        normalized.append(
            {
                "company": company,
                # The CSV's `title` is the advertised role, not a person's job
                # title. Recording it keeps the hiring signal in the prompt.
                "contact_name": "Hiring Team",
                "title": str(first.get("title", "")).strip() or "Hiring Manager",
                "website": website,
                "email": email or (_derive_email_from_website(website) if website else ""),
                "listing": _posting_evidence(records),
                "source": str(first.get("site", "")).strip(),
            }
        )
    return normalized


def _load_directory(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """One lead per business, from a directory search.

    Unlike every other format, a row here may legitimately have no website —
    that is the whole point of the source. What it carries instead is the
    listing itself, which the summariser reads in the homepage's place, and a
    phone number to reach them on.
    """
    from src.directory import COLUMNS  # local: src.directory imports loader

    normalized: list[dict[str, Any]] = []
    for record in cast(list[dict[str, Any]], frame.to_dict(orient="records")):
        company = str(record.get("company", "")).strip()
        if not company:
            continue

        website = str(record.get("website", "")).strip()
        if website and _is_profile_url(website):
            website = ""  # a directory's own page is not the company's site
        if website and not website.lower().startswith(("http://", "https://")):
            website = f"https://{website}"

        # The first line says what this evidence is. summarizer.LISTING_HEADER
        # is deliberately source-neutral and relies on it.
        source = str(record.get("source", "")).strip() or "a business directory"
        facts = "\n".join(
            [f"Directory listing on {source}."]
            + [
                f"{name.replace('_', ' ').capitalize()}: {value}"
                for name in COLUMNS
                if name not in ("company", "source")
                and (value := str(record.get(name, "")).strip())
            ]
        )
        normalized.append(
            {
                "company": company,
                "contact_name": "Owner",
                "title": str(record.get("category", "")).strip() or "Proprietor",
                "website": website,
                # A published address if the source had one (the MCA register
                # does). Otherwise derived from the website, and never invented
                # out of nothing: contact@ a business with no domain bounces.
                "email": str(record.get("email", "")).strip()
                or (_derive_email_from_website(website) if website else ""),
                "phone": str(record.get("phone", "")).strip(),
                "listing": facts,
                "source": str(record.get("source", "")).strip(),
            }
        )
    return normalized


def load_table(path: Path, column_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Load leads from a CSV or Excel export. Format is auto-detected."""
    frame = read_table(path)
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

    return inspect_table(path).rows


@dataclass
class TableInfo:
    """What we made of a file: the rows, and how we read it."""

    fmt: str
    mapping: dict[str, str]
    rows: list[dict[str, Any]]
    columns: list[str]

    def describe(self) -> str:
        if self.fmt != "generic":
            return {
                "contacts": "Apollo contacts export",
                "accounts": "Apollo accounts export",
                "jobs": "job-board export",
                "directory": "business directory search",
            }.get(self.fmt, self.fmt)
        pairs = ", ".join(
            f"{field} ← {column}"
            for field, column in self.mapping.items()
            if field in ("company", "website", "email", "contact_name", "title")
        )
        return f"columns detected automatically ({pairs})" if pairs else "unrecognised columns"


def inspect_table(path: Path, column_map: dict[str, str] | None = None) -> TableInfo:
    """Load a file and report how its columns were interpreted."""
    frame = read_table(path)
    columns = [str(c) for c in frame.columns]

    if column_map is not None:
        return TableInfo("explicit", column_map, load_table(path, column_map), columns)

    fmt = _detect_format(frame)
    if fmt == "contacts":
        return TableInfo(fmt, CONTACTS_COLUMN_MAP, _load_contacts(frame), columns)
    if fmt == "accounts":
        return TableInfo(fmt, ACCOUNTS_COLUMN_MAP, _load_accounts(frame), columns)
    if fmt == "jobs":
        return TableInfo(fmt, {"company": "company", "title": "title"}, _load_jobs(frame), columns)
    if fmt == "directory":
        return TableInfo(
            fmt,
            {"company": "company", "website": "website", "phone": "phone"},
            _load_directory(frame),
            columns,
        )

    mapping = detect_columns(frame)
    if "company" not in mapping:
        fallback = _first_text_column(frame, set(mapping.values()))
        if fallback:
            mapping["company"] = fallback

    if "company" not in mapping or not ({"website", "email"} & mapping.keys()):
        raise ValueError(
            "Could not work out which columns hold the leads. A file needs a company "
            "name column plus a website or email column. "
            f"Found columns: {', '.join(columns[:12])}"
            + (f" (+{len(columns) - 12} more)" if len(columns) > 12 else "")
        )

    return TableInfo(fmt, mapping, _load_generic(frame, mapping), columns)


def load_csv(path: Path, column_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Backwards-compatible alias for load_table()."""
    return load_table(path, column_map)
