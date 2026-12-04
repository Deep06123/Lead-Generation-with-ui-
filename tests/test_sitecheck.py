import pytest

from src.models import HomepageContent, Lead
from src.sitecheck import SLOW_SECONDS, SiteSignals, check, is_social_only
from src.summarizer import evidence_for

NOW = 2026


def page(body: str = "", head: str = "") -> str:
    return f"<html><head>{head}</head><body>{body}</body></html>"


RESPONSIVE = '<meta name="viewport" content="width=device-width, initial-scale=1">'


# ---------------------------------------------------------------- HTTPS


def test_https_url_is_secure():
    assert check(page(), "https://clinic.example", 1.0, now_year=NOW).secure


def test_http_url_is_not_secure():
    assert not check(page(), "http://clinic.example", 1.0, now_year=NOW).secure


# ------------------------------------------------------- mobile friendly


def test_responsive_viewport_is_mobile_ready():
    signals = check(page(head=RESPONSIVE), "https://a.example", 1.0, now_year=NOW)
    assert signals.mobile_ready


def test_missing_viewport_is_not_mobile_ready():
    assert not check(page(), "https://a.example", 1.0, now_year=NOW).mobile_ready


def test_fixed_width_viewport_is_not_mobile_ready():
    head = '<meta name="viewport" content="width=1024">'
    assert not check(page(head=head), "https://a.example", 1.0, now_year=NOW).mobile_ready


# ------------------------------------------------------------- load time


def test_fast_page_is_not_slow():
    assert not check(page(), "https://a.example", 1.2, now_year=NOW).slow


def test_page_over_the_threshold_is_slow():
    assert check(page(), "https://a.example", SLOW_SECONDS + 0.1, now_year=NOW).slow


# -------------------------------------------------------- copyright year


@pytest.mark.parametrize(
    "footer",
    [
        "© 2019 Smile Dental",
        "&copy; 2019 Smile Dental",
        "Copyright 2019 Smile Dental",
        "(c) 2019 Smile Dental",
    ],
)
def test_copyright_year_is_read_in_its_usual_forms(footer):
    signals = check(page(f"<footer>{footer}</footer>"), "https://a.example", 1.0, now_year=NOW)
    assert signals.copyright_year == 2019


def test_copyright_range_takes_the_later_year():
    body = "<footer>© 2015-2019 Smile Dental</footer>"
    assert check(page(body), "https://a.example", 1.0, now_year=NOW).copyright_year == 2019


def test_latest_year_wins_when_the_page_carries_several():
    body = "<footer>© 2012 Theme Co</footer><div>Copyright 2025 Smile Dental</div>"
    assert check(page(body), "https://a.example", 1.0, now_year=NOW).copyright_year == 2025


def test_a_bare_year_without_a_copyright_marker_is_ignored():
    body = "<p>Serving the neighbourhood since 1998</p>"
    assert check(page(body), "https://a.example", 1.0, now_year=NOW).copyright_year is None


def test_old_footer_year_is_stale():
    body = "<footer>© 2020 Smile Dental</footer>"
    assert check(page(body), "https://a.example", 1.0, now_year=NOW).stale


def test_current_footer_year_is_not_stale():
    body = f"<footer>© {NOW} Smile Dental</footer>"
    assert not check(page(body), "https://a.example", 1.0, now_year=NOW).stale


def test_staleness_needs_a_year_to_judge():
    assert not check(page(), "https://a.example", 1.0, now_year=NOW).stale


# ---------------------------------------------------------------- booking


def test_booking_link_text_counts():
    body = '<a href="/appointments">Book an appointment</a>'
    signals = check(page(body), "https://a.example", 1.0, now_year=NOW)
    assert signals.booking
    assert "Book an appointment" in signals.booking_evidence


def test_third_party_booking_link_counts():
    body = '<a href="https://calendly.com/smile-dental">Pick a slot</a>'
    signals = check(page(body), "https://a.example", 1.0, now_year=NOW)
    assert signals.booking
    assert "calendly.com" in signals.booking_evidence


def test_embedded_booking_widget_counts():
    body = '<iframe src="https://www.fresha.com/embed/123"></iframe>'
    assert check(page(body), "https://a.example", 1.0, now_year=NOW).booking


def test_booking_button_counts():
    body = "<button>Book now</button>"
    assert check(page(body), "https://a.example", 1.0, now_year=NOW).booking


def test_a_phone_number_is_not_a_booking_flow():
    body = '<a href="tel:+919000000000">Call us to book</a><p>Open 9-6</p>'
    signals = check(page(body), "https://a.example", 1.0, now_year=NOW)
    assert not signals.booking


# ------------------------------------------------------------ contact form


def test_message_form_counts_as_a_contact_form():
    body = '<form action="/contact"><textarea name="message"></textarea></form>'
    assert check(page(body), "https://a.example", 1.0, now_year=NOW).contact_form


def test_email_field_counts_as_a_contact_form():
    body = '<form action="/enquiry"><input type="email" name="from"></form>'
    assert check(page(body), "https://a.example", 1.0, now_year=NOW).contact_form


def test_search_box_is_not_a_contact_form():
    body = '<form class="search-form"><input type="email" name="q"></form>'
    assert not check(page(body), "https://a.example", 1.0, now_year=NOW).contact_form


def test_newsletter_signup_is_not_a_contact_form():
    body = '<form id="newsletter"><input type="email" name="email"></form>'
    assert not check(page(body), "https://a.example", 1.0, now_year=NOW).contact_form


# ---------------------------------------------------------------- platform


def test_generator_meta_names_the_platform():
    head = '<meta name="generator" content="WordPress 5.4">'
    assert (
        check(page(head=head), "https://a.example", 1.0, now_year=NOW).platform == "WordPress 5.4"
    )


def test_platform_falls_back_to_markup_markers():
    body = '<link href="/wp-content/themes/old/style.css">'
    assert check(page(body), "https://a.example", 1.0, now_year=NOW).platform == "WordPress"


def test_unknown_platform_is_blank():
    assert check(page("<p>Hello</p>"), "https://a.example", 1.0, now_year=NOW).platform == ""


# ------------------------------------------------------------- social only


@pytest.mark.parametrize(
    "url",
    [
        "https://www.facebook.com/smiledental",
        "https://instagram.com/smiledental",
        "https://linktr.ee/smiledental",
        "https://wa.me/919000000000",
        "https://smiledental.business.site",
    ],
)
def test_social_and_rented_pages_are_flagged(url):
    assert is_social_only(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://smiledental.com",
        "https://www.smiledental.co.in/about",
        "https://notfacebook.com",
    ],
)
def test_a_real_domain_is_not_social(url):
    assert not is_social_only(url)


def test_social_check_survives_a_url_with_no_host():
    assert not is_social_only("")


# ------------------------------------------------------------------ faults


def test_a_healthy_site_has_no_faults():
    body = '<a href="/book">Book an appointment</a><footer>© 2026 Smile</footer>'
    signals = check(page(body, head=RESPONSIVE), "https://a.example", 1.0, now_year=NOW)
    assert signals.faults == []


def test_a_neglected_site_reports_every_fault():
    body = "<footer>© 2016 Smile Dental</footer>"
    signals = check(page(body), "http://a.example", SLOW_SECONDS + 2, now_year=NOW)
    faults = " | ".join(signals.faults)
    assert "mobile" in faults
    assert "HTTP" in faults
    assert "2016" in faults
    assert "slow" in faults
    assert "booking" in faults


def test_a_contact_form_softens_the_booking_fault():
    body = '<form action="/contact"><textarea></textarea></form>'
    signals = check(page(body, head=RESPONSIVE), "https://a.example", 1.0, now_year=NOW)
    assert "only enquire" in " ".join(signals.faults)


# --------------------------------------------------- reaching the prompt


def test_signals_lead_the_evidence_given_to_the_prompt():
    lead = Lead(
        company="Smile Dental",
        website="https://smiledental.example",
        contact_name="Owner",
        title="Owner",
        phone="+919000000000",
    )
    signals = check(page(), "http://smiledental.example", 9.0, now_year=NOW)
    homepage = HomepageContent(
        url="http://smiledental.example", text="We fix teeth.", signals=signals
    )

    evidence = evidence_for(lead, homepage)

    assert evidence.startswith("Automated checks")
    assert "plain HTTP" in evidence
    assert evidence.endswith("We fix teeth.")


def test_evidence_is_unchanged_when_no_checks_were_run():
    lead = Lead(
        company="Smile Dental",
        website="https://smiledental.example",
        contact_name="Owner",
        title="Owner",
        phone="+919000000000",
    )
    homepage = HomepageContent(url="https://smiledental.example", text="We fix teeth.")
    assert evidence_for(lead, homepage) == "We fix teeth."


def test_a_social_only_lead_is_told_apart_from_one_with_no_website():
    lead = Lead(
        company="Smile Dental",
        website="https://facebook.com/smiledental",
        contact_name="Owner",
        title="Owner",
        phone="+919000000000",
        listing="Business name: Smile Dental\nCategory: Dentist",
    )
    evidence = evidence_for(lead, None)
    assert "social media or directory profile" in evidence
    assert "Category: Dentist" in evidence


def test_signals_serialise_for_the_report():
    signals = check(page(), "http://a.example", 1.0, now_year=NOW)
    restored = SiteSignals.model_validate(signals.model_dump())
    assert restored.faults == signals.faults
