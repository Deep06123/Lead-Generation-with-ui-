from pathlib import Path

import pytest
import yaml

from src.gigs import load_profile
from src.resume import (
    DraftProfile,
    DraftSkill,
    ResumeError,
    build_profile,
    describe,
    read_source,
    to_yaml,
    write_profile,
)

TEMPLATE = Path("config/freelance-profile.yaml")

CV = """\
Rahul Choudhary — Senior Back-end and AI Engineer
Chandigarh, India

7+ years building high-scale distributed systems. Python, FastAPI, Django.
LangGraph and RAG systems in production. AWS, Docker, Kubernetes, Postgres.
"""


def draft(**overrides: object) -> DraftProfile:
    base = {
        "name": "Rahul Choudhary",
        "headline": "Senior Back-end and AI Engineer",
        "location": "Chandigarh, India",
        "search_terms": [
            "contract python engineer",
            "freelance ai engineer",
            "contract rag engineer",
        ],
        "skills": [
            DraftSkill(key="python", weight=10, aliases=["python", "python3"]),
            DraftSkill(key="ai_llm", weight=9, aliases=["llm", "genai"]),
            DraftSkill(key="backend", weight=8, aliases=["backend", "api"]),
        ],
        "must_match_any": ["python", "ai_llm"],
        "title_blocklist": ["recruiter", "intern"],
    }
    return DraftProfile(**{**base, **overrides})  # type: ignore[arg-type]


# --- reading the source ---------------------------------------------------


def test_reads_a_plain_text_cv(tmp_path: Path) -> None:
    path = tmp_path / "cv.txt"
    path.write_text(CV)
    assert "LangGraph" in read_source(str(path))


def test_collapses_whitespace_but_keeps_content(tmp_path: Path) -> None:
    path = tmp_path / "cv.md"
    path.write_text("Senior   Engineer\t\tPython" + " filler" * 40)
    assert "Senior Engineer Python" in read_source(str(path))


def test_missing_file_is_explained(tmp_path: Path) -> None:
    with pytest.raises(ResumeError, match="no file at"):
        read_source(str(tmp_path / "nope.pdf"))


def test_unsupported_format_lists_what_works(tmp_path: Path) -> None:
    path = tmp_path / "cv.pages"
    path.write_text(CV)
    with pytest.raises(ResumeError, match=r"\.pdf"):
        read_source(str(path))


def test_old_word_format_says_what_to_do(tmp_path: Path) -> None:
    path = tmp_path / "cv.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0binary")
    with pytest.raises(ResumeError, match="Save it as .docx"):
        read_source(str(path))


def test_an_almost_empty_source_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "cv.txt"
    path.write_text("Rahul")
    with pytest.raises(ResumeError, match="barely any text"):
        read_source(str(path))


def test_long_cvs_are_truncated(tmp_path: Path) -> None:
    path = tmp_path / "cv.txt"
    path.write_text("x" * 50_000)
    assert len(read_source(str(path))) == 24_000


def test_reads_a_real_pdf(tmp_path: Path) -> None:
    pytest.importorskip("reportlab")
    from reportlab.pdfgen import canvas  # type: ignore[import-not-found]

    path = tmp_path / "cv.pdf"
    page = canvas.Canvas(str(path))
    page.drawString(72, 720, "Rahul Choudhary - Senior Back-end and AI Engineer, Python, RAG")
    page.drawString(72, 700, "Seven years of distributed systems work across AWS and Kubernetes.")
    page.save()
    assert "Senior Back-end" in read_source(str(path))


def test_reads_a_real_docx(tmp_path: Path) -> None:
    from docx import Document

    path = tmp_path / "cv.docx"
    document = Document()
    document.add_paragraph("Rahul Choudhary - Senior Back-end and AI Engineer")
    document.add_paragraph(
        "Seven years building high-scale distributed systems for YC-backed startups "
        "and enterprise clients, with a focus on resilient self-scaling backends."
    )
    # Skills in a table, which is where half of CV templates put them.
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Skills"
    table.rows[0].cells[1].text = "Python, FastAPI, LangGraph, RAG, AWS, Kubernetes"
    document.save(str(path))

    text = read_source(str(path))
    assert "Senior Back-end" in text
    assert "LangGraph" in text  # the table was read, not just the paragraphs


# --- the drafted profile --------------------------------------------------


def test_skill_keys_are_normalised() -> None:
    assert DraftSkill(key="Data Pipelines!", weight=5, aliases=["etl"]).key == "data_pipelines"


def test_aliases_are_lowercased_and_deduped() -> None:
    skill = DraftSkill(key="python", weight=9, aliases=["Python", " python ", "Python3"])
    assert skill.aliases == ["python", "python3"]


def test_a_skill_with_no_usable_alias_is_rejected() -> None:
    with pytest.raises(ValueError, match="at least one alias"):
        DraftSkill(key="python", weight=9, aliases=["  "])


def test_invented_gate_keys_are_dropped() -> None:
    """A gate naming a skill that does not exist would reject every posting."""
    assert draft(must_match_any=["python", "quantum_computing"]).resolved_must_match() == ["python"]


def test_an_entirely_invented_gate_falls_back_to_the_heaviest_skills() -> None:
    resolved = draft(must_match_any=["nonsense"]).resolved_must_match()
    assert resolved == ["python", "ai_llm", "backend"]


def test_an_empty_gate_still_gates() -> None:
    """No gate at all would let any contract through regardless of relevance."""
    assert draft(must_match_any=[]).resolved_must_match() == ["python", "ai_llm", "backend"]


# --- rendering ------------------------------------------------------------


def test_rendered_yaml_loads_as_a_profile(tmp_path: Path) -> None:
    path = tmp_path / "out.yaml"
    built = write_profile(draft(), "cv.txt", path, TEMPLATE)
    assert built.name == "Rahul Choudhary"
    assert built.skill("python") is not None
    assert "contract python engineer" in built.search_terms


def test_signal_tables_are_inherited_not_invented(tmp_path: Path) -> None:
    """They describe freelancing, not the candidate, so they are the same for everyone."""
    path = tmp_path / "out.yaml"
    built = write_profile(draft(), "cv.txt", path, TEMPLATE)
    shipped = load_profile(TEMPLATE)
    assert built.long_term_signals == shipped.long_term_signals
    assert built.negative_signals == shipped.negative_signals


def test_a_missing_template_still_produces_a_loadable_profile(tmp_path: Path) -> None:
    built = write_profile(draft(), "cv.txt", tmp_path / "out.yaml", tmp_path / "gone.yaml")
    assert built.search_terms  # the person-specific half survives


def test_the_header_records_where_it_came_from() -> None:
    rendered = to_yaml(draft(), "https://example.com/cv", TEMPLATE)
    assert "https://example.com/cv" in rendered
    assert yaml.safe_load(rendered)["name"] == "Rahul Choudhary"


def test_describe_names_the_heaviest_skills() -> None:
    summary = describe(load_profile(TEMPLATE))
    assert "Rahul Choudhary" in summary
    assert "python" in summary


# --- the model call -------------------------------------------------------


class FakeClient:
    """Captures the prompt and returns a fixed draft."""

    model = "fake"

    def __init__(self) -> None:
        self.prompt = ""

    def structured(self, prompt: str, schema: type) -> object:
        self.prompt = prompt
        return draft()

    def close(self) -> None:
        pass


def test_build_profile_puts_the_cv_in_the_prompt() -> None:
    client = FakeClient()
    result = build_profile(client, Path("config/prompts/freelance-profile.md"), CV)  # type: ignore[arg-type]
    assert "LangGraph" in client.prompt
    assert "job advert" in client.prompt  # the translation instruction survived
    assert result.name == "Rahul Choudhary"
