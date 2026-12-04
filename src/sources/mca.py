"""Newly incorporated Indian companies, from the MCA register.

A company incorporated last month has no website yet, has money in the bank,
and has nobody to tell it that. That is the cleanest buying signal in this
whole project — and unlike every other source here it is free, official, and
not scraped.

It is not fetched, though. The Ministry of Corporate Affairs publishes no
API; its company search is a web form behind a captcha. What it does publish
is a monthly bulk file of new registrations, free and without login. So this
source reads a file you downloaded rather than making a request:

    https://www.mca.gov.in  ->  MCA Services  ->  Master Data
    https://data.gov.in     ->  search "Company Master Data"

Drop the .xlsx, .csv or .zip into `input/` and `find -s mca` picks it up, or
point at it with `--file`. The register's column names drift between years
and between the two portals, so headers are matched by meaning rather than
by exact spelling.

The register carries an email address for most companies and a website for
almost none — which is the point.
"""

from __future__ import annotations

import re
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
from loguru import logger

from src.directory import DirectoryError, DirectorySpec, Listing, register

READABLE = (".xlsx", ".xls", ".xlsm", ".csv", ".zip")

# Header names seen across the MCA portal and data.gov.in releases, matched
# after lowercasing and stripping punctuation. First match wins.
HEADERS: dict[str, tuple[str, ...]] = {
    "cin": ("corporate identification number", "cin"),
    "company": ("company name", "companyname", "name of company", "company"),
    "registered": (
        "date of registration",
        "company registrationdate date",
        "registration date",
        "date of incorporation",
    ),
    "email": ("email addr", "email address", "email id", "emailaddr", "email"),
    "state": ("registered state", "state", "company state"),
    "address": ("registered office address", "registered address", "address"),
    "activity": (
        "principal business activity as per cin",
        "company industrial classification",
        "principal business activity",
        "industrial class",
        "nic code",
    ),
    "company_class": ("company class", "class"),
    "category": ("company category", "category"),
    "status": ("company status", "status"),
    "paid_up": ("paidup capital", "paid up capital", "paidup capital rs"),
    "authorised": ("authorized capital", "authorised capital", "authorized cap"),
}

# Companies that are already gone, or that were never trading.
DEAD_STATUSES = {
    "strike off",
    "struck off",
    "dissolved",
    "liquidated",
    "under liquidation",
    "amalgamated",
    "converted to llp",
}


def _normalise(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name).lower()).strip()


def _columns(frame: pd.DataFrame) -> dict[str, str]:
    """Map our field names onto whatever this release called its columns."""
    found: dict[str, str] = {}
    normalised = {_normalise(c): str(c) for c in frame.columns}
    for field, options in HEADERS.items():
        for option in options:
            if option in normalised:
                found[field] = normalised[option]
                break
        else:
            # "COMPANY_NAME_1" and the like: fall back to a contains match.
            for name, original in normalised.items():
                if any(option in name for option in options) and original not in found.values():
                    found[field] = original
                    break
    return found


def header_of(path: Path) -> list[str]:
    """Just the column names, without reading the rows.

    The master file runs to hundreds of megabytes and the dashboard asks this
    of every file in input/ on each page load, so it must not parse the body.
    """
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            inner = next(
                (
                    n
                    for n in archive.namelist()
                    if n.lower().endswith((".csv", ".xlsx", ".xls")) and not n.startswith("__")
                ),
                None,
            )
            if inner is None:
                return []
            with archive.open(inner) as handle:
                if inner.lower().endswith(".csv"):
                    return [str(c) for c in pd.read_csv(handle, nrows=0).columns]
                return [str(c) for c in pd.read_excel(handle, nrows=0).columns]
    if path.suffix.lower() == ".csv":
        return [str(c) for c in pd.read_csv(path, nrows=0).columns]
    return [str(c) for c in pd.read_excel(path, nrows=0).columns]


def read_register(path: Path) -> pd.DataFrame:
    """Read an MCA bulk file, whatever container it arrived in."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            inner = [
                n
                for n in archive.namelist()
                if n.lower().endswith((".csv", ".xlsx", ".xls")) and not n.startswith("__")
            ]
            if not inner:
                raise DirectoryError(f"{path.name} holds no CSV or Excel file")
            with archive.open(inner[0]) as handle:
                if inner[0].lower().endswith(".csv"):
                    return pd.read_csv(handle, dtype=str, keep_default_na=False)
                return pd.read_excel(handle, dtype=str).fillna("")
    if path.suffix.lower() == ".csv":
        return pd.read_csv(path, dtype=str, keep_default_na=False, on_bad_lines="skip")
    return pd.read_excel(path, dtype=str).fillna("")


def looks_like_register(columns: list[str]) -> bool:
    """Whether a table is an MCA register extract.

    A CIN column plus a company name is conclusive: nothing else in this
    project's world carries a Corporate Identification Number.
    """
    found = _columns(pd.DataFrame(columns=columns))
    return "cin" in found and "company" in found


def _parse_date(value: str) -> date | None:
    text = str(value).strip()
    if not text:
        return None
    for shape in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d-%b-%Y", "%d %b %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, shape).date()
        except ValueError:
            continue
    try:
        parsed = pd.to_datetime(text, errors="coerce", dayfirst=True)
    except (ValueError, TypeError):
        return None
    return None if pd.isna(parsed) else parsed.date()


def _rupees(value: str) -> str:
    """Capital as a readable figure, for the prompt to judge seriousness by."""
    digits = re.sub(r"[^\d.]", "", str(value))
    try:
        amount = float(digits)
    except ValueError:
        return ""
    if amount >= 1e7:
        return f"Rs {amount / 1e7:.2f} crore"
    if amount >= 1e5:
        return f"Rs {amount / 1e5:.2f} lakh"
    return f"Rs {amount:,.0f}" if amount else ""


def locate(spec: DirectorySpec) -> Path:
    """The register file to read: the one named, or the newest in spec.folder."""
    if spec.path:
        named = Path(spec.path).expanduser()
        if not named.is_file():
            raise DirectoryError(f"{named} is not a file")
        return named

    input_dir = Path(spec.folder or "input")
    candidates = [
        p
        for p in sorted(input_dir.glob("*"))
        if p.is_file() and p.suffix.lower() in READABLE and is_register_file(p)
    ]
    if not candidates:
        raise DirectoryError(
            "no MCA register file found. Download the monthly list of newly "
            "registered companies from mca.gov.in (Master Data) or data.gov.in "
            f"('Company Master Data'), put it in {input_dir}/, and run this again. "
            "Or point at it with --file."
        )
    newest = max(candidates, key=lambda p: p.stat().st_mtime)
    logger.info("Reading the MCA register from {}", newest)
    return newest


def is_register_file(path: Path) -> bool:
    """Whether this file on disk is an MCA register extract. Never raises."""
    try:
        return looks_like_register(header_of(path))
    except Exception:
        return False


@register(
    "mca",
    "Newly registered Indian companies, from a free MCA bulk file you download. "
    "Not fetched — see --file.",
    needs_query=False,
)
def search(spec: DirectorySpec) -> list[Listing]:
    path = locate(spec)
    try:
        frame = read_register(path)
    except DirectoryError:
        raise
    except Exception as exc:
        raise DirectoryError(f"could not read {path.name}: {exc}") from None

    column = _columns(frame)
    if "company" not in column:
        raise DirectoryError(
            f"{path.name} has no company-name column. Columns found: "
            + ", ".join(str(c) for c in list(frame.columns)[:10])
        )

    def value(record: dict[str, object], field: str) -> str:
        name = column.get(field)
        return str(record.get(name, "")).strip() if name else ""

    cutoff = _cutoff(spec)
    wanted_state = _normalise(spec.location)
    wanted_activity = _normalise(spec.query)

    found: list[Listing] = []
    skipped_old = 0
    for record in frame.to_dict(orient="records"):
        name = value(record, "company")
        if not name:
            continue
        if _normalise(value(record, "status")) in DEAD_STATUSES:
            continue

        registered = _parse_date(value(record, "registered"))
        if cutoff and registered and registered < cutoff:
            skipped_old += 1
            continue

        state = value(record, "state")
        if wanted_state and wanted_state not in _normalise(f"{state} {value(record, 'address')}"):
            continue

        activity = value(record, "activity")
        if wanted_activity and wanted_activity not in _normalise(f"{activity} {name}"):
            continue

        found.append(
            Listing(
                source="mca",
                company=name,
                # The register records no website. That is the opportunity.
                website="",
                email=value(record, "email"),
                category=activity,
                address=value(record, "address"),
                city=state,
                listing_url=_mca_url(value(record, "cin")),
                note=_note({key: value(record, key) for key in HEADERS}, registered),
            )
        )

    logger.info(
        "mca: {} companies from {} ({} older than the cutoff)",
        len(found),
        path.name,
        skipped_old,
    )
    if not found:
        raise DirectoryError(
            f"no companies in {path.name} matched. "
            + (f"Nothing registered since {cutoff}. " if cutoff else "")
            + "Try a wider --location, or drop the search term."
        )
    return found[: spec.limit]


def _cutoff(spec: DirectorySpec) -> date | None:
    """Registrations older than this are not news. None keeps them all."""
    return date.today() - timedelta(days=spec.since_days) if spec.since_days else None


def _mca_url(cin: str) -> str:
    return f"https://www.mca.gov.in/mcafoportal/companyLLPMasterData.do?cin={cin}" if cin else ""


def _note(fields: dict[str, str], registered: date | None) -> str:
    """The facts that separate a real new company from a dormant shell."""
    parts = []
    if registered:
        age = (date.today() - registered).days
        parts.append(f"incorporated {registered:%d %b %Y} ({age} days ago)")
    parts += [text for key in ("company_class", "category") if (text := fields.get(key))]
    capital = _rupees(fields.get("paid_up", "")) or _rupees(fields.get("authorised", ""))
    if capital:
        parts.append(f"paid-up capital {capital}")
    parts.append("no website on the register")
    return "; ".join(parts)
