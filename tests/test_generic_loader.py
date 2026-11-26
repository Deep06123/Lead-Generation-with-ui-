from pathlib import Path

import pandas as pd
import pytest

from src.loader import inspect_table, load_table


def _csv(tmp_path: Path, data: dict[str, list[str]], name: str = "leads.csv") -> Path:
    path = tmp_path / name
    pd.DataFrame(data).to_csv(path, index=False)
    return path


def test_differently_named_headers_are_understood(tmp_path: Path) -> None:
    path = _csv(
        tmp_path,
        {
            "Organisation": ["Acme Ltd"],
            "Web Site": ["acme.example"],
            "Work Email": ["ada@acme.example"],
            "Full Name": ["Ada Lovelace"],
            "Position": ["CTO"],
        },
    )

    [row] = load_table(path)

    assert row["company"] == "Acme Ltd"
    assert row["website"] == "https://acme.example"  # scheme added
    assert row["email"] == "ada@acme.example"
    assert row["contact_name"] == "Ada Lovelace"
    assert row["title"] == "CTO"


def test_first_and_last_name_are_joined(tmp_path: Path) -> None:
    path = _csv(
        tmp_path,
        {
            "Business": ["Globex"],
            "Domain": ["globex.example"],
            "Given Name": ["Grace"],
            "Surname": ["Hopper"],
        },
    )

    assert load_table(path)[0]["contact_name"] == "Grace Hopper"


def test_columns_are_found_by_their_values_when_headers_are_useless(
    tmp_path: Path,
) -> None:
    """Headers like 'Field 2' say nothing — the values have to decide."""
    path = _csv(
        tmp_path,
        {
            "Field 1": ["Acme Ltd", "Globex Inc", "Initech"],
            "Field 2": ["https://acme.example", "https://globex.example", "initech.example"],
            "Field 3": ["ada@acme.example", "grace@globex.example", "p@initech.example"],
        },
    )

    info = inspect_table(path)

    assert info.mapping["website"] == "Field 2"
    assert info.mapping["email"] == "Field 3"
    assert info.mapping["company"] == "Field 1"
    assert info.rows[0]["company"] == "Acme Ltd"


def test_a_social_profile_is_not_taken_as_the_website(tmp_path: Path) -> None:
    path = _csv(
        tmp_path,
        {
            "Company": ["Acme"],
            "LinkedIn": ["https://linkedin.com/company/acme"],
            "Email": ["ada@acme.example"],
        },
    )

    assert load_table(path)[0]["website"] == ""


def test_the_company_site_wins_over_a_social_link(tmp_path: Path) -> None:
    path = _csv(
        tmp_path,
        {
            "Company": ["Acme", "Globex"],
            "Linkedin Url": [
                "https://linkedin.com/company/acme",
                "https://linkedin.com/company/globex",
            ],
            "Homepage": ["https://acme.example", "https://globex.example"],
        },
    )

    info = inspect_table(path)

    assert info.mapping["website"] == "Homepage"
    assert info.rows[0]["website"] == "https://acme.example"


def test_a_company_only_list_still_works(tmp_path: Path) -> None:
    """No contact, no email — derive one from the domain, as before."""
    path = _csv(tmp_path, {"Account": ["Acme"], "URL": ["https://acme.example"]})

    [row] = load_table(path)

    assert row["email"] == "contact@acme.example"
    assert row["contact_name"] == "Outreach Team"


def test_a_multi_value_email_cell_takes_the_first(tmp_path: Path) -> None:
    path = _csv(
        tmp_path,
        {
            "Company": ["Acme"],
            "Site": ["acme.example"],
            "Emails": ["ada@acme.example; grace@acme.example"],
        },
    )

    assert load_table(path)[0]["email"] == "ada@acme.example"


def test_rows_without_a_company_are_dropped(tmp_path: Path) -> None:
    path = _csv(
        tmp_path,
        {"Company": ["Acme", ""], "Site": ["acme.example", "ghost.example"]},
    )

    assert len(load_table(path)) == 1


def test_extra_columns_are_ignored(tmp_path: Path) -> None:
    path = _csv(
        tmp_path,
        {
            "Company": ["Acme"],
            "Website": ["acme.example"],
            "Revenue": ["1000000"],
            "Notes": ["called twice"],
            "Phone": ["+91 98765 43210"],
        },
    )

    assert load_table(path)[0]["company"] == "Acme"


def test_the_detected_mapping_is_reported(tmp_path: Path) -> None:
    """The dashboard shows this so a wrong guess is visible, not silent."""
    path = _csv(
        tmp_path,
        {"Organisation": ["Acme"], "Web Site": ["acme.example"], "Mail": ["a@acme.example"]},
    )

    note = inspect_table(path).describe()

    assert "company ← Organisation" in note
    assert "website ← Web Site" in note


@pytest.mark.parametrize(
    ("data", "fmt"),
    [
        (
            {
                "Company Name": ["A"],
                "Website": ["https://a.example"],
                "First Name": ["X"],
                "Last Name": ["Y"],
                "Title": ["CTO"],
                "Email": ["x@a.example"],
            },
            "contacts",
        ),
        ({"Company Name": ["A"], "Website": ["https://a.example"]}, "accounts"),
        ({"company": ["A"], "title": ["Dev"], "job_url": ["https://j.example"]}, "jobs"),
        ({"Organisation": ["A"], "Web Site": ["a.example"]}, "generic"),
    ],
)
def test_known_shapes_still_take_priority(
    tmp_path: Path, data: dict[str, list[str]], fmt: str
) -> None:
    assert inspect_table(_csv(tmp_path, data)).fmt == fmt


def test_a_file_with_no_identifiable_columns_is_refused(tmp_path: Path) -> None:
    path = _csv(tmp_path, {"qty": ["1", "2"], "price": ["9.99", "4.50"]})

    with pytest.raises(ValueError, match="company name column plus a website or email"):
        load_table(path)


def test_excel_goes_through_the_same_detection(tmp_path: Path) -> None:
    path = tmp_path / "leads.xlsx"
    pd.DataFrame({"Firm": ["Acme"], "Homepage": ["acme.example"]}).to_excel(path, index=False)

    assert load_table(path)[0]["company"] == "Acme"


def test_a_bare_name_column_is_the_company(tmp_path: Path) -> None:
    """`name,url` is a lead list. With no person columns, name is the company."""
    path = _csv(tmp_path, {"name": ["Acme Ltd"], "url": ["acme.io"]})

    [row] = load_table(path)

    assert row["company"] == "Acme Ltd"
    assert row["contact_name"] == "Outreach Team"


def test_name_stays_the_person_when_company_is_named_separately(tmp_path: Path) -> None:
    path = _csv(
        tmp_path, {"Company": ["Acme"], "Name": ["Ada Lovelace"], "Website": ["acme.io"]}
    )

    [row] = load_table(path)

    assert row["company"] == "Acme"
    assert row["contact_name"] == "Ada Lovelace"
