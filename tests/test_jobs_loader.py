from pathlib import Path

import pandas as pd
import pytest

from src.loader import load_table
from src.validator import validate_rows

JOBS = {
    "id": ["1", "2", "3", "4"],
    "site": ["indeed"] * 4,
    "job_url": [f"https://in.indeed.com/viewjob?jk={i}" for i in range(4)],
    "title": [
        "Full Stack Developer",
        "React Js Developer",
        "PHP Developer",
        "Senior Full Stack Developer",
    ],
    "company": ["Hans InfoTech", "Vivtaa", "Hans InfoTech", "Byteflow"],
    "company_url": [
        "https://in.indeed.com/cmp/Hans-Infotech",
        "",
        "https://in.indeed.com/cmp/Hans-Infotech",
        "https://in.indeed.com/cmp/Byteflow",
    ],
    "company_url_direct": ["https://www.hansinfotech.in", "", "https://www.hansinfotech.in", ""],
    "emails": ["", "", "hr@hansinfotech.in", ""],
}


def _write(tmp_path: Path, data: dict[str, list[str]]) -> Path:
    path = tmp_path / "jobs.csv"
    pd.DataFrame(data).to_csv(path, index=False)
    return path


def test_job_board_export_is_recognised(tmp_path: Path) -> None:
    rows = load_table(_write(tmp_path, JOBS))

    assert [r["company"] for r in rows] == ["Hans InfoTech", "Vivtaa", "Byteflow"]


def test_the_advertised_role_is_kept_as_the_title(tmp_path: Path) -> None:
    rows = load_table(_write(tmp_path, JOBS))

    assert rows[0]["title"] == "Full Stack Developer"
    assert rows[0]["contact_name"] == "Hiring Team"


def test_one_company_posting_twice_becomes_one_lead(tmp_path: Path) -> None:
    rows = load_table(_write(tmp_path, JOBS))

    assert sum(r["company"] == "Hans InfoTech" for r in rows) == 1


def test_the_company_website_is_used_not_the_job_board(tmp_path: Path) -> None:
    rows = load_table(_write(tmp_path, JOBS))
    hans = rows[0]

    assert hans["website"] == "https://www.hansinfotech.in"
    assert "indeed.com" not in hans["website"]


def test_a_job_board_profile_page_is_not_treated_as_a_website(tmp_path: Path) -> None:
    """Byteflow has only an Indeed profile URL — that is not their site."""
    rows = load_table(_write(tmp_path, JOBS))
    byteflow = next(r for r in rows if r["company"] == "Byteflow")

    assert byteflow["website"] == ""
    assert byteflow["email"] == ""


def test_unusable_rows_are_skipped_with_a_readable_reason(tmp_path: Path) -> None:
    result = validate_rows(load_table(_write(tmp_path, JOBS)))

    assert [lead.company for lead in result.leads] == ["Hans InfoTech"]
    reasons = " | ".join(issue.reason for issue in result.issues)
    # One reason, not two: a lead needs a website, an email address or a
    # phone number, and these rows carry none of the three.
    assert "no website, email address or phone number" in reasons
    assert "pydantic" not in reasons.lower() and "url_parsing" not in reasons


def test_an_email_in_the_posting_beats_a_derived_one(tmp_path: Path) -> None:
    data = {k: [v[0]] for k, v in JOBS.items()}
    data["emails"] = ["careers@hansinfotech.in"]

    rows = load_table(_write(tmp_path, data))

    assert rows[0]["email"] == "careers@hansinfotech.in"


def test_derived_email_only_from_a_real_company_domain(tmp_path: Path) -> None:
    data = {k: [v[0]] for k, v in JOBS.items()}

    rows = load_table(_write(tmp_path, data))

    assert rows[0]["email"] == "contact@www.hansinfotech.in"
    assert "indeed" not in rows[0]["email"]


@pytest.mark.parametrize(
    "host",
    ["linkedin.com", "www.glassdoor.co.in", "naukri.com", "ziprecruiter.com"],
)
def test_other_job_boards_are_rejected_as_websites(tmp_path: Path, host: str) -> None:
    data = {k: [v[0]] for k, v in JOBS.items()}
    data["company_url_direct"] = [""]
    data["company_url"] = [f"https://{host}/company/acme"]

    assert load_table(_write(tmp_path, data))[0]["website"] == ""


def test_apollo_exports_still_load(tmp_path: Path) -> None:
    path = tmp_path / "apollo.csv"
    pd.DataFrame(
        {
            "Company Name": ["Acme"],
            "Website": ["https://acme.example"],
            "First Name": ["Ada"],
            "Last Name": ["L"],
            "Title": ["CTO"],
            "Email": ["ada@acme.example"],
        }
    ).to_csv(path, index=False)

    assert load_table(path)[0]["contact_name"] == "Ada L"


def test_a_file_with_nothing_usable_says_what_is_needed(tmp_path: Path) -> None:
    path = tmp_path / "weird.csv"
    pd.DataFrame({"foo": ["1"], "bar": ["2"]}).to_csv(path, index=False)

    with pytest.raises(ValueError, match="company name column plus a website or email"):
        load_table(path)


# -- what the advert tells the summariser ---------------------------------


def test_the_advert_travels_with_the_lead(tmp_path: Path) -> None:
    """A company with no website would otherwise be judged on its name alone.

    Measured on a real Mohali scrape: 6 of 26 leads had a real email address
    from the ad and no company site. Without the advert the summariser saw
    "Beta Soft Solutions" and nothing else.
    """
    rows = load_table(_write(tmp_path, JOBS))
    hans = next(r for r in rows if r["company"] == "Hans InfoTech")

    assert "Job advert on indeed" in hans["listing"]
    assert "Full Stack Developer" in hans["listing"]
    assert hans["source"] == "indeed"


def test_several_roles_from_one_company_are_all_named(tmp_path: Path) -> None:
    """A firm hiring three developers at once is a stronger signal than one."""
    rows = load_table(_write(tmp_path, JOBS))
    hans = next(r for r in rows if r["company"] == "Hans InfoTech")

    assert "Advertising 2 roles" in hans["listing"]
    assert "Full Stack Developer" in hans["listing"]
    assert "PHP Developer" in hans["listing"]


def test_one_role_is_described_in_the_singular(tmp_path: Path) -> None:
    rows = load_table(_write(tmp_path, JOBS))
    vivtaa = next(r for r in rows if r["company"] == "Vivtaa")

    assert "Advertising 1 role:" in vivtaa["listing"]


def test_an_address_in_any_of_a_companys_adverts_is_found(tmp_path: Path) -> None:
    """Hans InfoTech's address is in its second posting, not its first."""
    rows = load_table(_write(tmp_path, JOBS))

    assert rows[0]["email"] == "hr@hansinfotech.in"


def test_a_long_advert_is_trimmed_not_dropped(tmp_path: Path) -> None:
    data = {k: [v[0]] for k, v in JOBS.items()}
    data["description"] = ["word " * 2000]

    rows = load_table(_write(tmp_path, data))

    listing = rows[0]["listing"]
    assert "From the advert:" in listing
    assert len(listing) < 2000, "a whole job spec would crowd out the prompt"
    assert listing.endswith("...")


def test_a_posting_with_no_description_still_carries_its_facts(tmp_path: Path) -> None:
    rows = load_table(_write(tmp_path, JOBS))

    listing = rows[0]["listing"]
    assert "From the advert:" not in listing
    assert "Advertising" in listing
