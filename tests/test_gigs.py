from pathlib import Path

import pytest

from src import gigs
from src.gigs import (
    DescriptionCache,
    GigError,
    GigSpec,
    Posting,
    duration_months,
    load_profile,
    meets_floor,
    parse_detail,
    prefilter,
    score,
)

PROFILE_PATH = Path("config/freelance-profile.yaml")


@pytest.fixture(scope="module")
def profile() -> gigs.Profile:
    return load_profile(PROFILE_PATH)


def posting(**overrides: object) -> Posting:
    base = {
        "id": "1",
        "title": "Senior Backend Engineer",
        "company": "Acme",
        "job_url": "https://www.linkedin.com/jobs/view/1",
        "detail_fetched": True,
    }
    return Posting(**{**base, **overrides})  # type: ignore[arg-type]


# --- profile loading ------------------------------------------------------


def test_shipped_profile_loads(profile: gigs.Profile) -> None:
    assert profile.search_terms
    assert profile.skill("python") is not None
    assert profile.must_match_any <= {s.key for s in profile.skills}


def test_missing_profile_says_where_to_look(tmp_path: Path) -> None:
    with pytest.raises(GigError, match="no profile at"):
        load_profile(tmp_path / "nope.yaml")


def test_profile_without_terms_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "p.yaml"
    path.write_text("skills:\n  python:\n    weight: 1\n")
    with pytest.raises(GigError, match="no search_terms"):
        load_profile(path)


def test_aliases_match_whole_words_only(profile: gigs.Profile) -> None:
    skill = profile.skill("other_languages")
    assert skill is not None
    assert skill.found_in("strong c++ background")
    assert not skill.found_in("c++11 only")
    rag = profile.skill("rag")
    assert rag is not None
    assert rag.found_in("build a RAG pipeline")
    assert not rag.found_in("we sell ragdolls")


# --- duration parsing -----------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("initial 6 months with extension", 6),
        ("6-12 months engagement", 12),  # the top of a range is what you plan around
        ("12+ months", 12),
        ("a 2 year contract", 24),
        ("six months minimum", 6),
        ("no duration here", None),
        ("founded 15 years ago", None),  # company history, not a term
        # Every posting asks for years of experience. Read naively, a senior
        # requirement becomes the best long-term evidence in the file.
        ("5+ years of experience with Python", None),
        ("minimum 8 years professional experience", None),
        ("requires 10 years hands-on expertise", None),
        ("12 month contract. 5+ years of experience required.", 12),
    ],
)
def test_duration_months(text: str, expected: int | None) -> None:
    assert duration_months(text) == expected


# --- scoring --------------------------------------------------------------


def test_long_term_contract_scores_strong(profile: gigs.Profile) -> None:
    result = score(
        posting(
            title="Freelance AI Engineer (Python, RAG)",
            employment_type="Contract",
            description=(
                "Remote, long-term engagement. Initial 12 months with possibility of "
                "extension. You will build RAG pipelines in Python with FastAPI on AWS."
            ),
        ),
        profile,
    )
    assert result.verdict == "strong"
    assert result.duration_months == 12
    assert {"python", "rag", "ai_llm"} <= set(result.matched_skills)
    assert meets_floor(result, profile)


def test_full_time_permanent_role_is_penalised(profile: gigs.Profile) -> None:
    result = score(
        posting(
            title="Senior Python Engineer",
            employment_type="Full-time",
            description="Permanent role, on-site only, Python and Django.",
        ),
        profile,
    )
    assert "listed as full-time employment" in result.penalties
    assert result.score < profile.min_score


def test_full_time_listing_with_contract_wording_is_flagged_not_killed(
    profile: gigs.Profile,
) -> None:
    """Staffing firms mislabel year-long contracts as full-time constantly."""
    result = score(
        posting(
            employment_type="Full-time",
            description="12 month contract, remote. Python, FastAPI, RAG.",
        ),
        profile,
    )
    assert result.score >= profile.min_score
    assert any("listed full-time" in p for p in result.penalties)


def test_entry_level_seniority_sinks_a_posting(profile: gigs.Profile) -> None:
    """LinkedIn's criteria box is often the only place this is stated."""
    senior = posting(
        employment_type="Contract",
        description="Remote, 12 months. Python, FastAPI, RAG, AWS.",
    )
    junior = posting(
        employment_type="Contract",
        seniority="Entry level",
        description="Remote, 12 months. Python, FastAPI, RAG, AWS.",
    )
    assert score(junior, profile).score < score(senior, profile).score
    assert any("entry level" in p for p in junior.penalties)


def test_one_month_engagement_is_not_long_term(profile: gigs.Profile) -> None:
    long_term = score(
        posting(employment_type="Contract", description="Python backend, 12 months, remote."),
        profile,
    )
    short = score(
        posting(employment_type="Contract", description="Python backend, 1 month, remote."),
        profile,
    )
    assert short.score < long_term.score
    assert any("1 month" in p for p in short.penalties)


def test_unfetched_postings_are_capped(profile: gigs.Profile) -> None:
    """A failed fetch costs a posting its top spot, and says why."""
    result = score(
        posting(
            title="Freelance Python AI Engineer - long-term remote",
            detail_fetched=False,
        ),
        profile,
    )
    assert result.score <= 55
    assert "title only — description not fetched" in result.evidence


def test_the_title_only_cap_sits_below_the_shipped_floor(profile: gigs.Profile) -> None:
    """A consequence of raising min_score to 65, pinned so it is not a surprise.

    The cap is 55, so once the floor went above it no posting scored on its
    title alone can clear the bar — whatever the title says. In practice that
    means a board we cannot read descriptions from (LinkedIn, without a proxy)
    contributes nothing at all rather than contributing weak leads. Lower
    min_score below 55, or fix the fetch, if that is not what you want.
    """
    assert profile.min_score > 55
    best_possible = score(
        posting(
            title=(
                "Freelance Senior Python AI RAG LangChain FastAPI Engineer, "
                "long-term remote contract"
            ),
            detail_fetched=False,
        ),
        profile,
    )
    assert not meets_floor(best_possible, profile)


def test_must_match_any_blocks_an_irrelevant_high_scorer(profile: gigs.Profile) -> None:
    result = score(
        posting(
            title="Freelance Kubernetes Consultant",
            employment_type="Contract",
            description="Remote, long-term, Terraform and Docker on AWS. 12 months.",
        ),
        profile,
    )
    assert result.score >= profile.min_score
    # cloud and devops match, but none of must_match_any does.
    assert not meets_floor(result, profile)


# --- prefilter ------------------------------------------------------------


def test_prefilter_drops_blocked_titles_and_ranks_the_rest(profile: gigs.Profile) -> None:
    postings = [
        posting(id="1", title="Technical Recruiter"),
        posting(id="2", title="Senior Engineer"),
        posting(id="3", title="Freelance Python AI Engineer", location="Remote"),
    ]
    kept, dropped = prefilter(postings, profile)
    assert [p.id for p in kept] == ["3", "2"]
    assert dropped == {"recruiter": 1}


@pytest.mark.parametrize(
    "title",
    [
        "International Python Engineer",
        "Backend Engineer - Internal Developer Platform",
        "Salesforce-Adjacent Python Contractor",
    ],
)
def test_blocklist_words_do_not_match_inside_longer_words(
    profile: gigs.Profile, title: str
) -> None:
    """ "intern" inside "International" used to throw the posting away unread."""
    assert gigs.blocked_title(title, profile) is None


@pytest.mark.parametrize(
    ("title", "word"),
    [
        ("Technical Recruiter", "recruiter"),
        ("Data Engineer Internship", "internship"),
        ("Summer Intern, Backend", "intern"),
        ("QA  Tester (Contract)", "qa tester"),
    ],
)
def test_blocklist_still_catches_whole_words(profile: gigs.Profile, title: str, word: str) -> None:
    assert gigs.blocked_title(title, profile) == word


# --- cross-board dedupe ---------------------------------------------------


def test_the_same_job_on_two_boards_is_one_lead() -> None:
    """Board ids never agree, so title-plus-company is what collapses them."""
    a = posting(id="li-1", title="Senior AI Engineer", company="Acme Corp")
    b = posting(id="in-9", title="Senior AI Engineer", company="acme corp.")
    b.board = "indeed"
    assert a.key == b.key


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("RevenueBase", "RevenueBase Inc"),  # the pair this fix was written for
        ("Provn, Inc.", "Provn"),
        ("Acme Ltd", "Acme Limited"),
        ("Foo Technologies Pvt Ltd", "Foo Technologies"),
    ],
)
def test_legal_entity_suffixes_do_not_split_one_company_in_two(
    left: str, right: str
) -> None:
    a = posting(title="Backend Engineer", company=left)
    b = posting(title="Backend Engineer", company=right)
    assert a.key == b.key


def test_a_suffix_is_only_stripped_as_a_whole_word() -> None:
    """Squashing before stripping would turn "Cisco" into "cis"."""
    assert gigs._company_token("Cisco") == "cisco"
    assert gigs._company_token("Intuit Inc") == "intuit"


@pytest.mark.parametrize(
    "title",
    ["Senior Full Stack Engineer", "Senior Full-Stack Engineer", "full_stack dev"],
)
def test_a_two_word_blocklist_entry_covers_every_spelling(
    profile: gigs.Profile, title: str
) -> None:
    assert gigs.blocked_title(title, profile) == "full stack"


def test_different_companies_with_the_same_title_stay_separate() -> None:
    a = posting(id="1", title="Senior AI Engineer", company="Acme")
    b = posting(id="2", title="Senior AI Engineer", company="Globex")
    assert a.key != b.key


def test_anonymous_postings_are_not_merged_into_one() -> None:
    """With no company to anchor to, the URL has to stand in or every unnamed
    posting with a common title collapses into a single lead."""
    a = posting(title="Python Developer", company="Unknown", job_url="https://x/1")
    b = posting(title="Python Developer", company="Unknown", job_url="https://x/2")
    assert a.key != b.key


# --- new-since-last-run ---------------------------------------------------


def _write_run(path: Path, rows: list[tuple[str, str]]) -> Path:
    import csv

    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["company", "title", "job_url"])
        writer.writeheader()
        for company, title in rows:
            writer.writerow(
                {"company": company, "title": title, "job_url": f"https://x/{title}"}
            )
    return path


def test_seen_keys_reads_a_previous_run(tmp_path: Path) -> None:
    path = _write_run(tmp_path / "gigs-a.csv", [("Acme", "Senior AI Engineer")])
    keys, read = gigs.seen_keys([path])
    assert read == [path]
    assert posting(title="Senior AI Engineer", company="Acme").key in keys


def test_a_gig_first_seen_on_linkedin_is_recognised_from_indeed(tmp_path: Path) -> None:
    """The whole point of keying on company and title rather than board id."""
    path = _write_run(tmp_path / "gigs-a.csv", [("Acme Corp", "Senior AI Engineer")])
    keys, _ = gigs.seen_keys([path])
    from_indeed = posting(
        id="in-77", board="indeed", title="Senior AI Engineer", company="acme corp."
    )
    assert from_indeed.key in keys


def test_an_unrelated_csv_in_output_is_skipped_not_fatal(tmp_path: Path) -> None:
    junk = tmp_path / "gigs-junk.csv"
    junk.write_text("a,b\n1,2\n", encoding="utf-8")
    missing = tmp_path / "gigs-gone.csv"
    keys, read = gigs.seen_keys([junk, missing])
    assert keys == set()
    assert read == []


def test_previous_runs_excludes_the_file_being_written(tmp_path: Path) -> None:
    old = _write_run(tmp_path / "gigs-old.csv", [("Acme", "Engineer")])
    new = tmp_path / "gigs-new.csv"
    new.touch()
    assert gigs.previous_runs(tmp_path, exclude=new) == [old]


# --- detail parsing -------------------------------------------------------


def test_parse_detail_reads_body_and_criteria() -> None:
    html = """
    <div class="show-more-less-html__markup"><p>Long-term   contract.</p>
    <p>Python and RAG.</p></div>
    <ul class="description__job-criteria-list">
      <li><h3>Seniority level</h3><span>Mid-Senior level</span></li>
      <li><h3>Employment type</h3><span>Contract</span></li>
    </ul>
    """
    detail = parse_detail(html)
    assert detail["description"] == "Long-term contract. Python and RAG."
    assert detail["employment_type"] == "Contract"
    assert detail["seniority"] == "Mid-Senior level"


def test_parse_detail_survives_a_page_with_no_body() -> None:
    assert parse_detail("<html><body>signin wall</body></html>")["description"] == ""


# --- cache ----------------------------------------------------------------


def test_cache_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    cache = DescriptionCache(path)
    cache.put("42", {"description": "hello", "employment_type": "Contract", "seniority": ""})
    cache.save()

    assert DescriptionCache(path).get("42")["description"] == "hello"  # type: ignore[index]


def test_stale_entries_are_dropped_on_load(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    path.write_text('{"42": {"description": "old", "fetched": "2020-01-01T00:00:00"}}')
    assert len(DescriptionCache(path, days=14)) == 0


def test_a_corrupt_cache_is_a_cold_cache(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    path.write_text("{not json")
    assert len(DescriptionCache(path)) == 0


# --- spec -----------------------------------------------------------------


def test_searches_are_deduped() -> None:
    spec = GigSpec(terms=("a", "b", "a"), locations=("", "India", ""), boards=("linkedin",))
    assert spec.searches() == (
        ("linkedin", "a", ""),
        ("linkedin", "a", "India"),
        ("linkedin", "b", ""),
        ("linkedin", "b", "India"),
    )


def test_every_board_gets_every_term_and_location() -> None:
    spec = GigSpec(terms=("a",), locations=("", "India"), boards=("linkedin", "indeed"))
    assert len(spec.searches()) == 4
    assert ("indeed", "a", "India") in spec.searches()


def test_proxies_named_on_the_command_beat_the_configured_ones() -> None:
    spec = GigSpec(terms=("a",), proxies=("http://chosen",))
    assert spec.falling_back_to(["http://configured"]).proxies == ("http://chosen",)
    assert GigSpec(terms=("a",)).falling_back_to(["http://configured"]).proxies == (
        "http://configured",
    )


def test_describe_never_prints_proxy_credentials() -> None:
    spec = GigSpec(terms=("a",), proxies=("http://user:secret@host:8080",))
    assert "secret" not in spec.describe()


def test_posting_row_keeps_the_columns_the_loader_detects() -> None:
    row = score(posting(description="Python contract, remote, 12 months."), None_profile()).row()
    assert {"company", "title", "job_url"} <= row.keys()


def None_profile() -> gigs.Profile:
    """A profile with one skill — enough to score, small enough to reason about."""
    return gigs.Profile(
        search_terms=("x",),
        skills=(gigs.Skill("python", 10, gigs._alias_pattern(["python"])),),
    )
