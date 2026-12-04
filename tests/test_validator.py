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


def test_listings_without_an_email_are_not_duplicates_of_each_other() -> None:
    """Map listings rarely carry an email; a blank one must not match a blank one."""
    rows = [
        {
            "company": "Dental Worlld",
            "contact_name": "Owner",
            "title": "Dental clinic",
            "phone": "098880 22104",
        },
        {
            "company": "Mangat Dental Care",
            "contact_name": "Owner",
            "title": "Dentist",
            "phone": "070879 81503",
        },
        {
            "company": "Gurukirpa Dental Care",
            "contact_name": "Owner",
            "title": "Dentist",
            "phone": "095017 27278",
        },
    ]

    result = validate_rows(rows)

    assert [lead.company for lead in result.leads] == [
        "Dental Worlld",
        "Mangat Dental Care",
        "Gurukirpa Dental Care",
    ]
    assert result.duplicates_removed == 0
    assert result.issues == []
