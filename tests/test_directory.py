"""Finding businesses in directories, and what the pipeline makes of them.

No network: the Places API is stubbed with the JSON it would return, and the
two scraped sources are stubbed at the registry.
"""

from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest

from src.directory import (
    _SOURCES,
    DirectoryError,
    DirectorySpec,
    Listing,
    dedupe,
    filename_for,
    find,
    parse_sources,
)
from src.loader import inspect_table
from src.models import Lead
from src.sources import places
from src.summarizer import evidence_for
from src.validator import validate_rows

DHABA = {
    "displayName": {"text": "Sharma Dhaba"},
    "formattedAddress": "SCO 12, Phase 7, Mohali, Punjab 160055, India",
    "nationalPhoneNumber": "+91 98765 43210",
    "rating": 4.3,
    "userRatingCount": 412,
    "primaryTypeDisplayName": {"text": "Restaurant"},
    "googleMapsUri": "https://maps.google.com/?cid=1",
}
DENTIST = {
    "displayName": {"text": "Mohali Dental Care"},
    "formattedAddress": "Sector 70, Mohali, Punjab 160071, India",
    "websiteUri": "https://mohalidental.example",
    "nationalPhoneNumber": "+91 98111 22222",
    "primaryTypeDisplayName": {"text": "Dentist"},
}
SPEC = DirectorySpec(query="dentists", location="Mohali", sources=("google_maps",))


@pytest.fixture
def maps(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Stub the Places endpoint. Returns the request bodies it was sent."""
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-key")
    sent: list[dict[str, Any]] = []

    def install(*pages: dict[str, Any]) -> list[dict[str, Any]]:
        queue = list(pages)

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            sent.append(json.loads(request.content))
            return httpx.Response(200, json=queue.pop(0) if queue else {"places": []})

        _patch(monkeypatch, httpx.MockTransport(handler))
        return sent

    return install


def _patch(monkeypatch: pytest.MonkeyPatch, transport: httpx.BaseTransport) -> None:
    real = httpx.Client

    def fake(**kwargs: Any) -> httpx.Client:
        kwargs.pop("proxy", None)
        return real(transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "Client", fake)


# -- Google Maps ----------------------------------------------------------


def test_a_search_writes_the_businesses_it_found(tmp_path: Path, maps: Any) -> None:
    maps({"places": [DHABA, DENTIST]})

    result = find(SPEC, tmp_path / "biz.csv")

    assert result.found == 2
    assert result.no_website == 1
    assert result.per_source == {"google_maps": 2}


def test_the_search_reaches_the_api_as_one_text_query(tmp_path: Path, maps: Any) -> None:
    sent = maps({"places": [DHABA]})

    find(SPEC, tmp_path / "biz.csv")

    assert sent[0]["textQuery"] == "dentists in Mohali"
    assert sent[0]["pageSize"] == 20
    assert sent[0]["regionCode"] == "IN"


def test_a_permanently_closed_business_is_not_a_lead(tmp_path: Path, maps: Any) -> None:
    maps({"places": [DHABA, {**DENTIST, "businessStatus": "CLOSED_PERMANENTLY"}]})

    assert find(SPEC, tmp_path / "biz.csv").found == 1


def test_paging_stops_once_enough_businesses_are_found(tmp_path: Path, maps: Any) -> None:
    sent = maps(
        {"places": [DHABA], "nextPageToken": "more"},
        {"places": [DENTIST], "nextPageToken": "more-still"},
    )

    find(DirectorySpec(query="x", sources=("google_maps",), limit=2), tmp_path / "biz.csv")

    assert len(sent) == 2, "it must stop asking once the limit is reached"
    assert sent[1]["pageToken"] == "more"


def test_without_website_keeps_only_the_prospects(tmp_path: Path, maps: Any) -> None:
    """A business with no site is the lead; one with a site is not, here."""
    maps({"places": [DHABA, DENTIST]})

    result = find(
        DirectorySpec(query="x", sources=("google_maps",), without_website=True),
        tmp_path / "biz.csv",
    )

    assert [item.company for item in result.listings] == ["Sharma Dhaba"]
    assert "1 business(es) dropped for already having a website" in result.problems()


def test_a_missing_api_key_says_how_to_get_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)

    with pytest.raises(DirectoryError, match="GOOGLE_MAPS_API_KEY"):
        find(SPEC, tmp_path / "biz.csv")


def test_an_api_error_is_explained_not_dumped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "bad-key")
    _patch(
        monkeypatch,
        httpx.MockTransport(
            lambda _: httpx.Response(403, json={"error": {"message": "key not authorized"}})
        ),
    )

    with pytest.raises(DirectoryError, match="key not authorized"):
        find(SPEC, tmp_path / "biz.csv")


def test_the_cost_of_a_search_can_be_stated_up_front() -> None:
    """A Places search bills per request, and the caller has to be able to say so."""
    assert places.estimate_requests(20) == 1
    assert places.estimate_requests(100) == 5
    assert places.estimate_requests(10_000) == 10, "capped at the API's own page limit"
    assert places.estimate_cost(100) == pytest.approx(0.175)


# -- merging sources ------------------------------------------------------


def _listing(name: str, **kwargs: Any) -> Listing:
    return Listing(source=kwargs.pop("source", "google_maps"), company=name, **kwargs)


def test_the_same_shop_from_two_sources_is_one_lead() -> None:
    merged = dedupe(
        [
            _listing("Sharma Dhaba", phone="+91 98765 43210", city="Mohali"),
            _listing("Sharma Da Dhaba", phone="098765 43210", source="justdial", city="Mohali"),
        ]
    )

    assert len(merged) == 1, "the phone number decides, not the spelling"


def test_merging_prefers_the_source_that_knew_the_website() -> None:
    merged = dedupe(
        [
            _listing("Acme", phone="+91 98765 43210"),
            _listing("Acme", phone="+91 98765 43210", website="https://acme.example"),
        ]
    )

    assert merged[0].website == "https://acme.example"


def test_businesses_with_no_phone_fall_back_to_name_and_city() -> None:
    merged = dedupe(
        [
            _listing("Acme", city="Mohali"),
            _listing("ACME!", city="Mohali"),
            _listing("Acme", city="Chandigarh"),
        ]
    )

    assert len(merged) == 2, "same name in another town is another business"


def test_one_source_failing_does_not_sink_the_others(
    tmp_path: Path, maps: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    maps({"places": [DHABA]})
    monkeypatch.setitem(
        _SOURCES, "justdial", lambda spec: (_ for _ in ()).throw(DirectoryError("blocked"))
    )

    result = find(
        DirectorySpec(query="x", sources=("google_maps", "justdial")), tmp_path / "biz.csv"
    )

    assert result.found == 1
    assert result.errors == {"justdial": "blocked"}


def test_every_source_failing_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty file written after a block reads like 'no such businesses'."""
    for name in ("justdial", "indiamart"):
        monkeypatch.setitem(
            _SOURCES, name, lambda spec: (_ for _ in ()).throw(DirectoryError("blocked"))
        )
    target = tmp_path / "biz.csv"

    with pytest.raises(DirectoryError, match="no source answered"):
        find(DirectorySpec(query="x", sources=("justdial", "indiamart")), target)

    assert not target.exists()


def test_a_source_crashing_is_caught_not_propagated(
    tmp_path: Path, maps: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scraper breaking on changed markup must not lose the Maps results."""
    maps({"places": [DHABA]})
    monkeypatch.setitem(
        _SOURCES, "indiamart", lambda spec: (_ for _ in ()).throw(AttributeError("nope"))
    )

    result = find(
        DirectorySpec(query="x", sources=("google_maps", "indiamart")), tmp_path / "biz.csv"
    )

    assert result.found == 1
    assert "AttributeError" in result.errors["indiamart"]


def test_an_unknown_source_is_refused_before_any_request(tmp_path: Path) -> None:
    with pytest.raises(DirectoryError, match="yellowpages"):
        find(DirectorySpec(query="x", sources=("yellowpages",)), tmp_path / "biz.csv")


def test_parse_sources_names_what_it_did_not_recognise() -> None:
    assert parse_sources("google_maps,justdial") == ("google_maps", "justdial")
    with pytest.raises(ValueError, match="yelp"):
        parse_sources("yelp")


def test_the_filename_says_what_was_searched_and_when() -> None:
    name = filename_for(SPEC, datetime(2026, 11, 30, 16, 5))

    assert name == "biz-dentists-mohali-20261130-1605.csv"


# -- what the pipeline makes of them --------------------------------------


def test_the_loader_recognises_a_directory_search(tmp_path: Path, maps: Any) -> None:
    maps({"places": [DHABA, DENTIST]})
    target = tmp_path / "biz.csv"
    find(SPEC, target)

    info = inspect_table(target)

    assert info.describe() == "business directory search"
    assert [row["company"] for row in info.rows] == ["Sharma Dhaba", "Mohali Dental Care"]


def test_a_business_with_no_website_is_still_a_valid_lead(
    tmp_path: Path, maps: Any
) -> None:
    """The whole point of this source: no site, but a phone and a reason to call."""
    maps({"places": [DHABA]})
    target = tmp_path / "biz.csv"
    find(SPEC, target)

    result = validate_rows(inspect_table(target).rows)

    assert [lead.company for lead in result.leads] == ["Sharma Dhaba"]
    lead = result.leads[0]
    assert lead.website is None
    assert lead.channel == "phone"
    assert lead.researchable is False


def test_a_directory_lead_never_gets_an_invented_email(tmp_path: Path, maps: Any) -> None:
    """contact@ a business with no domain would simply bounce."""
    maps({"places": [DHABA]})
    target = tmp_path / "biz.csv"
    find(SPEC, target)

    assert validate_rows(inspect_table(target).rows).leads[0].email is None


def test_the_summariser_reads_the_listing_when_there_is_no_homepage(
    tmp_path: Path, maps: Any
) -> None:
    maps({"places": [DHABA]})
    target = tmp_path / "biz.csv"
    find(SPEC, target)
    lead = validate_rows(inspect_table(target).rows).leads[0]

    evidence = evidence_for(lead, None)

    assert "no website" in evidence.lower()
    assert "Restaurant" in evidence and "412" in evidence
    # It must be framed as a third party's listing, not the company's own
    # words, and must name which directory it came from.
    assert "directory listing on google_maps" in evidence.lower()


def test_a_lead_with_nothing_to_go_on_is_refused() -> None:
    with pytest.raises(ValueError, match="no website, email address or phone number"):
        Lead(company="Ghost", contact_name="Owner", title="Proprietor")


def test_a_phone_only_lead_is_accepted() -> None:
    lead = Lead(company="Dhaba", contact_name="Owner", title="Proprietor", phone="+91 98765")

    assert lead.channel == "phone"


def test_a_website_only_lead_is_accepted() -> None:
    """A job-ad lead with a site but no published address is still workable."""
    lead = Lead(
        company="Acme", contact_name="Hiring Team", title="Dev", website="https://acme.example"
    )

    assert lead.channel == "none"
    assert lead.researchable is True


def test_blank_cells_mean_missing_not_invalid() -> None:
    lead = Lead(
        company="Dhaba", contact_name="Owner", title="Proprietor", website="", email="",
        phone="+91 98765",
    )

    assert lead.website is None and lead.email is None


def test_the_written_csv_keeps_every_column_a_source_can_fill(
    tmp_path: Path, maps: Any
) -> None:
    maps({"places": [DHABA]})
    target = tmp_path / "biz.csv"

    find(SPEC, target)

    written = pd.read_csv(target, dtype=str, keep_default_na=False)
    assert list(written.columns)[:5] == ["source", "company", "website", "email", "phone"]
    assert written.loc[0, "rating"] == "4.3"


# -- through the dashboard ------------------------------------------------


def test_the_dashboard_can_run_a_search(tmp_path: Path, maps: Any) -> None:
    """The form queues a run whose file does not exist until the search runs."""
    import json
    import time

    from fastapi.testclient import TestClient

    from src.settings import Settings
    from src.web.app import create_app

    maps({"places": [DHABA, DENTIST]})
    for folder in ("input", "output", "logs", "uploads", "config/prompts"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    (tmp_path / "config/icp.yaml").write_text("scoring:\n  high: 60\n  medium: 45\n")

    client = TestClient(create_app(Settings(base_dir=tmp_path, maps_api_key="test-key")))
    response = client.post(
        "/find",
        data={
            "query": "dentists",
            "location": "Mohali",
            "sources": ["google_maps"],
            "without_website": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    run_id = response.headers["location"].split("/")[-1]

    state_file = tmp_path / "uploads" / run_id / "run.json"
    for _ in range(100):
        if state_file.exists() and json.loads(state_file.read_text())["status"] in {
            "complete",
            "error",
        }:
            break
        time.sleep(0.05)

    state = json.loads(state_file.read_text())
    assert state["valid"] == 1, "the one business without a website"
    assert "without a website only" in state["scrape_note"]
    # Kept in input/ too, so it can be re-scored without paying for the search again.
    assert [f.name for f in (tmp_path / "input").iterdir()][0].startswith("biz-dentists-mohali")


def test_the_dashboard_refuses_a_maps_search_with_no_key(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from src.settings import Settings
    from src.web.app import create_app

    for folder in ("input", "output", "logs", "uploads", "config/prompts"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    (tmp_path / "config/icp.yaml").write_text("scoring:\n  high: 60\n  medium: 45\n")

    client = TestClient(create_app(Settings(base_dir=tmp_path)))
    response = client.post(
        "/find", data={"query": "dentists", "sources": ["google_maps"]}, follow_redirects=False
    )

    assert response.status_code == 303
    assert "GOOGLE_MAPS_API_KEY" in response.headers["location"]
    assert not list((tmp_path / "uploads").iterdir()), "nothing should have been queued"


# -- the MCA register -----------------------------------------------------

from datetime import date, timedelta  # noqa: E402

from src.sources import mca  # noqa: E402

RECENT = date.today() - timedelta(days=20)
OLD = date.today() - timedelta(days=900)

# Column names as the data.gov.in release spells them.
REGISTER = {
    "CORPORATE_IDENTIFICATION_NUMBER": [
        "U72900PB2026PTC001",
        "U55101PB2011PTC002",
        "U12345HR2026PTC003",
    ],
    "COMPANY_NAME": [
        "Byteflow Labs Private Limited",
        "Old Hotel Private Limited",
        "Gurgaon Foods Private Limited",
    ],
    "COMPANY_STATUS": ["Active", "Active", "Active"],
    "COMPANY_CLASS": ["Private", "Private", "Private"],
    "COMPANY_CATEGORY": ["Company limited by Shares"] * 3,
    "DATE_OF_REGISTRATION": [
        RECENT.strftime("%d-%m-%Y"),
        OLD.strftime("%d-%m-%Y"),
        RECENT.strftime("%d-%m-%Y"),
    ],
    "REGISTERED_STATE": ["Punjab", "Punjab", "Haryana"],
    "PRINCIPAL_BUSINESS_ACTIVITY_AS_PER_CIN": [
        "Computer programming, consultancy",
        "Hotels and restaurants",
        "Food processing",
    ],
    "REGISTERED_OFFICE_ADDRESS": ["Phase 8, Mohali", "Amritsar", "Sector 44, Gurgaon"],
    "EMAIL_ADDR": ["hello@byteflow.example", "", "contact@gurgaonfoods.example"],
    "PAIDUP_CAPITAL": ["100000", "5000000", "2500000"],
}


def _register(tmp_path: Path, data: dict[str, Any] | None = None, name: str = "mca.csv") -> Path:
    path = tmp_path / name
    pd.DataFrame(data or REGISTER).to_csv(path, index=False)
    return path


def _spec(tmp_path: Path, **kwargs: Any) -> DirectorySpec:
    # Not setdefault(): its default is evaluated eagerly, so it would write
    # the stock register over a file the caller had just customised.
    if "path" not in kwargs:
        kwargs["path"] = str(_register(tmp_path))
    return DirectorySpec(query="", sources=("mca",), **kwargs)


def test_the_register_yields_recently_registered_companies(tmp_path: Path) -> None:
    result = find(_spec(tmp_path), tmp_path / "out.csv")

    assert [item.company for item in result.listings] == [
        "Byteflow Labs Private Limited",
        "Gurgaon Foods Private Limited",
    ], "the company registered in 2011 is not a new-business lead"


def test_a_company_registered_years_ago_is_kept_when_asked(tmp_path: Path) -> None:
    result = find(_spec(tmp_path, since_days=None), tmp_path / "out.csv")

    assert len(result.listings) == 3


def test_the_register_supplies_a_real_email_address(tmp_path: Path) -> None:
    """The one source here that publishes one. It must not be re-derived."""
    find(_spec(tmp_path), tmp_path / "out.csv")

    leads = validate_rows(inspect_table(tmp_path / "out.csv").rows).leads
    assert leads[0].email is not None
    assert str(leads[0].email) == "hello@byteflow.example"
    assert leads[0].channel == "email"


def test_a_new_company_has_no_website_which_is_the_point(tmp_path: Path) -> None:
    result = find(_spec(tmp_path), tmp_path / "out.csv")

    assert result.no_website == len(result.listings)
    assert "no website on the register" in result.listings[0].note


def test_the_note_carries_what_makes_it_a_lead(tmp_path: Path) -> None:
    note = find(_spec(tmp_path), tmp_path / "out.csv").listings[0].note

    assert "incorporated" in note and "days ago" in note
    assert "paid-up capital Rs 1.00 lakh" in note
    assert "Private" in note


def test_a_state_filter_uses_the_location(tmp_path: Path) -> None:
    result = find(_spec(tmp_path, location="Punjab"), tmp_path / "out.csv")

    assert [item.company for item in result.listings] == ["Byteflow Labs Private Limited"]


def test_a_query_filters_on_the_business_activity(tmp_path: Path) -> None:
    spec = DirectorySpec(
        query="computer programming", sources=("mca",), path=str(_register(tmp_path))
    )

    result = find(spec, tmp_path / "out.csv")

    assert [item.company for item in result.listings] == ["Byteflow Labs Private Limited"]


def test_struck_off_companies_are_not_leads(tmp_path: Path) -> None:
    data = {k: list(v) for k, v in REGISTER.items()}
    data["COMPANY_STATUS"][0] = "Strike Off"

    result = find(_spec(tmp_path, path=str(_register(tmp_path, data))), tmp_path / "out.csv")

    assert "Byteflow Labs Private Limited" not in [i.company for i in result.listings]


def test_the_columns_are_matched_by_meaning_not_spelling(tmp_path: Path) -> None:
    """The MCA portal and data.gov.in spell the same columns differently."""
    data = {
        "CIN": ["U72900PB2026PTC001"],
        "CompanyName": ["Byteflow Labs Private Limited"],
        "Company Registrationdate Date": [RECENT.strftime("%d/%m/%Y")],
        "Registered State": ["Punjab"],
        "Email Id": ["hello@byteflow.example"],
    }

    spec = _spec(tmp_path, path=str(_register(tmp_path, data, "alt.csv")))
    result = find(spec, tmp_path / "o.csv")

    assert result.listings[0].company == "Byteflow Labs Private Limited"
    assert result.listings[0].email == "hello@byteflow.example"


def test_a_missing_file_says_where_to_get_one(tmp_path: Path) -> None:
    spec = DirectorySpec(query="", sources=("mca",), path=str(tmp_path / "nope.csv"))

    with pytest.raises(DirectoryError, match="is not a file"):
        find(spec, tmp_path / "out.csv")


def test_a_register_is_recognised_by_its_cin_column() -> None:
    assert mca.looks_like_register(["CORPORATE_IDENTIFICATION_NUMBER", "COMPANY_NAME"])
    assert mca.looks_like_register(["CIN", "CompanyName"])
    assert not mca.looks_like_register(["company", "title", "job_url"])


def test_capital_is_written_the_way_an_indian_reader_expects() -> None:
    assert mca._rupees("2500000") == "Rs 25.00 lakh"
    assert mca._rupees("50000000") == "Rs 5.00 crore"
    assert mca._rupees("") == ""


def test_the_register_is_found_in_the_folder_the_caller_names(tmp_path: Path) -> None:
    """Not relative to the working directory — the dashboard runs elsewhere."""
    elsewhere = tmp_path / "somewhere"
    elsewhere.mkdir()
    _register(elsewhere, name="MCA_new_companies.csv")
    spec = DirectorySpec(query="", sources=("mca",), folder=str(elsewhere))

    result = find(spec, tmp_path / "out.csv")

    assert len(result.listings) == 2


def test_no_register_anywhere_says_where_to_download_one(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()

    with pytest.raises(DirectoryError, match="mca.gov.in"):
        find(DirectorySpec(query="", sources=("mca",), folder=str(empty)), tmp_path / "o.csv")


def test_a_lead_list_in_the_folder_is_not_mistaken_for_a_register(tmp_path: Path) -> None:
    folder = tmp_path / "input"
    folder.mkdir()
    pd.DataFrame({"company": ["Acme"], "title": ["Dev"], "job_url": ["https://x/1"]}).to_csv(
        folder / "jobs.csv", index=False
    )

    with pytest.raises(DirectoryError, match="no MCA register file found"):
        find(DirectorySpec(query="", sources=("mca",), folder=str(folder)), tmp_path / "o.csv")


def test_the_register_needs_no_search_term(tmp_path: Path) -> None:
    """'Every new company in Punjab' is a complete search; the others need words."""
    from src.directory import needs_query

    assert needs_query(["mca"]) == []
    assert needs_query(["google_maps", "mca"]) == ["google_maps"]


def test_only_the_header_is_read_to_identify_a_register(tmp_path: Path) -> None:
    """The master file is hundreds of megabytes and the index page checks it."""
    path = _register(tmp_path, name="big.csv")

    assert mca.header_of(path) == list(REGISTER)
    assert mca.is_register_file(path)
    assert not mca.is_register_file(tmp_path / "missing.csv")


# -- sources that are closed to automation --------------------------------


def _stub_http(monkeypatch: pytest.MonkeyPatch, body: str, status: int = 200) -> None:
    _patch(monkeypatch, httpx.MockTransport(lambda _: httpx.Response(status, text=body)))


def test_indiamarts_truncated_shell_is_named_for_what_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exactly 30,000 bytes is the server withholding results, not a thin page."""
    _stub_http(monkeypatch, "x" * 30000)

    with pytest.raises(DirectoryError, match="truncated shell"):
        find(DirectorySpec(query="dentists", sources=("indiamart",)), tmp_path / "o.csv")


def test_indiamart_placeholder_cards_are_never_read_as_leads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shell pads itself with t-shirt suppliers whatever you searched for.

    Reading those would invent leads that look entirely plausible and are
    wholly unrelated to the search — the worst failure this project can have.
    """
    shell = """
      <div class="card staticListingWidget">
        <div class="companyname"><a href="https://x">Verified cotton t-shirts supplier</a></div>
        <span class="highlight">Noida</span>
      </div>
    """
    _stub_http(monkeypatch, shell)

    with pytest.raises(DirectoryError, match="no readable listings"):
        find(DirectorySpec(query="dentists", location="Mohali", sources=("indiamart",)),
             tmp_path / "o.csv")


def test_a_real_indiamart_card_would_still_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The placeholder guard must not reject genuine results if they return."""
    page = """
      <div class="card">
        <div class="companyname"><a href="https://www.indiamart.com/acme">Acme Dental</a></div>
        <span class="highlight">Mohali</span>
        <a href="tel:+919876543210">call</a>
      </div>
    """
    _stub_http(monkeypatch, page)

    result = find(
        DirectorySpec(query="dentists", location="Mohali", sources=("indiamart",)),
        tmp_path / "o.csv",
    )

    assert result.listings[0].company == "Acme Dental"
    assert result.listings[0].phone == "+919876543210"
    assert result.listings[0].website == "", "an IndiaMART page is not a company site"


def test_justdials_empty_shell_reports_its_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_http(monkeypatch, "<html></html>")

    with pytest.raises(DirectoryError, match="no listings in them"):
        find(DirectorySpec(query="dentists", location="Mohali", sources=("justdial",)),
             tmp_path / "o.csv")


def test_several_failing_sources_are_listed_not_run_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run page shows one line per source; a paragraph of them is unreadable."""
    for name in ("indiamart", "justdial"):
        monkeypatch.setitem(
            _SOURCES, name, lambda spec: (_ for _ in ()).throw(DirectoryError("blocked"))
        )

    with pytest.raises(DirectoryError) as caught:
        find(DirectorySpec(query="x", sources=("indiamart", "justdial")), tmp_path / "o.csv")

    assert caught.value.reasons == ["indiamart: blocked", "justdial: blocked"]
    assert str(caught.value) == "no source answered (2 tried)"


def test_a_single_failing_source_keeps_its_own_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        _SOURCES, "justdial", lambda spec: (_ for _ in ()).throw(DirectoryError("blocked"))
    )

    with pytest.raises(DirectoryError, match="justdial: blocked"):
        find(DirectorySpec(query="x", sources=("justdial",)), tmp_path / "o.csv")
