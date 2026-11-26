from pathlib import Path

import pandas as pd
import pytest

from src.loader import load_table

CONTACTS = {
    "Company Name": ["Acme"],
    "Website": ["https://acme.example"],
    "First Name": ["Ada"],
    "Last Name": ["Lovelace"],
    "Title": ["CTO"],
    "Email": ["ada@acme.example"],
}

ACCOUNTS = {
    "Company Name": ["Globex"],
    "Website": ["https://globex.example"],
    "Industry": ["software development"],
    "# Employees": ["42"],
}


def test_loads_contacts_csv(tmp_path: Path) -> None:
    path = tmp_path / "contacts.csv"
    pd.DataFrame(CONTACTS).to_csv(path, index=False)

    rows = load_table(path)

    assert rows[0]["contact_name"] == "Ada Lovelace"
    assert rows[0]["email"] == "ada@acme.example"


def test_loads_contacts_xlsx(tmp_path: Path) -> None:
    path = tmp_path / "contacts.xlsx"
    pd.DataFrame(CONTACTS).to_excel(path, index=False)

    rows = load_table(path)

    assert rows == load_table_csv_equivalent(tmp_path)


def load_table_csv_equivalent(tmp_path: Path) -> list[dict[str, object]]:
    path = tmp_path / "equiv.csv"
    pd.DataFrame(CONTACTS).to_csv(path, index=False)
    return load_table(path)


def test_loads_accounts_xlsx_and_derives_email(tmp_path: Path) -> None:
    path = tmp_path / "accounts.xlsx"
    pd.DataFrame(ACCOUNTS).to_excel(path, index=False)

    rows = load_table(path)

    assert rows[0]["company"] == "Globex"
    assert rows[0]["email"] == "contact@globex.example"
    assert rows[0]["contact_name"] == "Outreach Team"


def test_empty_file_raises_a_clear_error(tmp_path: Path) -> None:
    path = tmp_path / "empty.csv"
    pd.DataFrame(CONTACTS).head(0).to_csv(path, index=False)

    with pytest.raises(ValueError, match="no data rows"):
        load_table(path)


def test_unrecognised_columns_name_what_was_found(tmp_path: Path) -> None:
    path = tmp_path / "weird.csv"
    pd.DataFrame({"Foo": ["1"], "Bar": ["2"]}).to_csv(path, index=False)

    with pytest.raises(ValueError, match="Foo, Bar"):
        load_table(path)
