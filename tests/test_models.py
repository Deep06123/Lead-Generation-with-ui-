from src.models import CompanySummary, GeneratedEmail


def test_neutral_opportunity_keys() -> None:
    summary = CompanySummary.model_validate(
        {"summary": "x", "opportunities": ["booking flow"], "already_covered": True}
    )

    assert summary.opportunities == ["booking flow"]
    assert summary.already_covered is True


def test_legacy_ai_keys_still_accepted() -> None:
    """Prompt sets written before the rename must keep working."""
    summary = CompanySummary.model_validate(
        {"summary": "x", "ai_opportunities": ["automate QA"], "already_offers_ai": True}
    )

    assert summary.opportunities == ["automate QA"]
    assert summary.already_covered is True


def test_both_fields_are_optional() -> None:
    summary = CompanySummary.model_validate({"summary": "x"})

    assert summary.opportunities == []
    assert summary.already_covered is False


def test_email_word_count_covers_every_part() -> None:
    email = GeneratedEmail(subject="s", opening="one two", body="three four", cta="five")

    assert email.word_count == 5
    assert email.over_limit is False
