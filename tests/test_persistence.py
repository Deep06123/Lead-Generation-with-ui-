import json
from pathlib import Path

from src.models import CompanySummary, GeneratedEmail, Lead, LeadScore, ProcessedLead
from src.web.runs import RunState, load_states, save_state


def _lead(name: str) -> Lead:
    return Lead(
        company=name,
        website=f"https://{name.lower()}.example",
        contact_name="A B",
        title="CTO",
        email=f"a@{name.lower()}.example",
    )


def _processed(name: str, score: int) -> ProcessedLead:
    return ProcessedLead(
        lead=_lead(name),
        summary=CompanySummary(summary="Builds sites.", opportunities=["booking flow"]),
        score=LeadScore(score=score, priority="High", reason="strong fit"),
        email=GeneratedEmail(subject="Subject", opening="Hi,", body="Body.", cta="Chat?"),
    )


def _run(tmp_path: Path) -> RunState:
    folder = tmp_path / "uploads" / "abc123456789"
    folder.mkdir(parents=True)
    (folder / "leads.csv").write_text("x")

    run = RunState(
        id="abc123456789",
        filename="leads.csv",
        upload_path=folder / "leads.csv",
        created_at="2026-11-26T18:00:00",
        prompt_set_slug="web-development",
        prompt_set_name="Web Development",
        high_threshold=60,
        medium_threshold=45,
        timeout_minutes=10,
        input_tokens=9000,
        output_tokens=2250,
        llm_calls=6,
    )
    from src.models import ValidationResult

    run.seed(ValidationResult(leads=[_lead("Alpha"), _lead("Beta")], issues=[]), total_rows=2)
    for item in (_processed("Alpha", 81), _processed("Beta", 72)):
        run.record(item.lead, item)
    run.status = "complete"
    return run


def test_a_run_survives_a_restart(tmp_path: Path) -> None:
    original = _run(tmp_path)
    save_state(original)

    [restored] = load_states(tmp_path / "uploads")

    assert restored.id == original.id
    assert restored.filename == "leads.csv"
    assert restored.status == "complete"
    assert restored.ready == original.ready == 2
    assert restored.processed == 2


def test_thresholds_and_prompt_set_survive(tmp_path: Path) -> None:
    save_state(_run(tmp_path))

    [restored] = load_states(tmp_path / "uploads")

    assert (restored.high_threshold, restored.medium_threshold) == (60, 45)
    assert restored.prompt_set_name == "Web Development"
    assert restored.timeout_minutes == 10


def test_token_usage_survives(tmp_path: Path) -> None:
    save_state(_run(tmp_path))

    [restored] = load_states(tmp_path / "uploads")

    assert (restored.input_tokens, restored.output_tokens) == (9000, 2250)
    assert restored.total_tokens == 11250
    assert restored.llm_calls == 6


def test_an_edited_email_survives_and_stays_editable(tmp_path: Path) -> None:
    run = _run(tmp_path)
    run.update_email(0, "MY EDIT", "My own wording.")
    save_state(run)

    [restored] = load_states(tmp_path / "uploads")
    row = restored.row(0)

    assert row is not None
    assert (row.subject, row.body) == ("MY EDIT", "My own wording.")
    assert row.edited is True
    # The ProcessedLead came back too, so reports can still be rewritten.
    assert restored.results[0].email is not None
    assert restored.update_email(1, "LATER", "Edited after restart.") is not None
    assert restored.results[1].email is not None
    assert restored.results[1].email.body == "Edited after restart."


def test_a_run_interrupted_mid_flight_is_marked_not_left_running(tmp_path: Path) -> None:
    run = _run(tmp_path)
    run.status = "processing"
    save_state(run)

    [restored] = load_states(tmp_path / "uploads")

    assert restored.status == "error"
    assert "Interrupted" in restored.error
    assert restored.is_running is False


def test_runs_come_back_oldest_first(tmp_path: Path) -> None:
    for index, stamp in enumerate(["2026-11-26T12:00:00", "2026-11-25T09:00:00"]):
        folder = tmp_path / "uploads" / f"run{index}00000000"
        folder.mkdir(parents=True)
        (folder / "leads.csv").write_text("x")
        run = RunState(
            id=f"run{index}00000000",
            filename="leads.csv",
            upload_path=folder / "leads.csv",
            created_at=stamp,
            status="complete",
        )
        save_state(run)

    assert [r.created_at for r in load_states(tmp_path / "uploads")] == [
        "2026-11-25T09:00:00",
        "2026-11-26T12:00:00",
    ]


def test_a_corrupt_state_file_is_skipped_not_fatal(tmp_path: Path) -> None:
    save_state(_run(tmp_path))
    broken = tmp_path / "uploads" / "broken000000"
    broken.mkdir(parents=True)
    (broken / "run.json").write_text("{not json")

    restored = load_states(tmp_path / "uploads")

    assert [r.id for r in restored] == ["abc123456789"]


def test_a_future_state_version_is_ignored(tmp_path: Path) -> None:
    run = _run(tmp_path)
    save_state(run)
    path = run.upload_path.parent / "run.json"
    data = json.loads(path.read_text())
    data["version"] = 99
    path.write_text(json.dumps(data))

    assert load_states(tmp_path / "uploads") == []


def test_no_uploads_folder_is_not_an_error(tmp_path: Path) -> None:
    assert load_states(tmp_path / "nothing-here") == []


def _listing(name: str, phone: str) -> Lead:
    """A Google Maps lead: a phone number, and no website or email at all."""
    return Lead(company=name, contact_name="Owner", title="Dentist", phone=phone)


def test_emailless_leads_each_fill_their_own_row(tmp_path: Path) -> None:
    """Directory leads share an empty address, so the row index cannot use it.

    Keying on email alone collapsed every listing onto one row: the results all
    overwrote each other there while the other cards span "working..." for ever,
    even after the run reported itself finished.
    """
    from src.models import ValidationResult

    leads = [
        _listing("Khanna Dental", "098880 22104"),
        _listing("Mangat Dental Care", "070879 81503"),
        _listing("Gurukirpa Dental Care", "095017 27278"),
    ]
    run = RunState(id="r", filename="biz.csv", upload_path=tmp_path / "biz.csv")
    run.seed(ValidationResult(leads=leads, issues=[]), total_rows=3)

    for offset, lead in enumerate(leads):
        run.record(
            lead,
            ProcessedLead(
                lead=lead,
                summary=CompanySummary(summary="A clinic."),
                score=LeadScore(score=70 + offset, priority="High", reason="fit"),
            ),
        )

    # Not one row left pending: every result found the row it belongs to.
    assert "pending" not in [row.bucket for row in run.rows]
    assert [row.company for row in run.rows] == [lead.company for lead in leads]
    assert [row.score for row in run.rows] == [70, 71, 72]
    assert run.processed == 3


def test_a_missing_email_or_website_shows_as_blank_not_the_word_none(
    tmp_path: Path,
) -> None:
    from src.models import ValidationResult

    run = RunState(id="r", filename="biz.csv", upload_path=tmp_path / "biz.csv")
    run.seed(
        ValidationResult(leads=[_listing("Khanna Dental", "098880 22104")], issues=[]),
        total_rows=1,
    )

    row = run.rows[0]
    assert row.email == ""
    assert row.website == ""
    assert row.phone == "098880 22104"
