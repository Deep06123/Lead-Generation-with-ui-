from src.validator import validate_rows


def test_validate_rows_removes_duplicates_and_invalid_rows() -> None:
    rows = [
        {
            "company": "Acme",
            "website": "https://acme.example",
            "contact_name": "Ada",
            "title": "CEO",
            "email": "ada@acme.example",
        },
        {
            "company": "ACME",
            "website": "https://acme.example",
            "contact_name": "Grace",
            "title": "CTO",
            "email": "grace@acme.example",
        },
        {
            "company": "Bad",
            "website": "not-a-url",
            "contact_name": "Linus",
            "title": "CTO",
            "email": "invalid",
        },
    ]

    result = validate_rows(rows)

    assert len(result.leads) == 1
    assert result.duplicates_removed == 1
    assert len(result.issues) == 2
