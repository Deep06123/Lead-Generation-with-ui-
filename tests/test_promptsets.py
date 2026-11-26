from pathlib import Path

import pytest

from src.promptsets import (
    PromptError,
    create_set,
    delete_set,
    get_set,
    list_sets,
    save,
    slugify,
    validate,
)

SUMMARY = 'Analyze {company} at {website}.\n{homepage_text}\nReturn {{"summary":"x"}}'
SCORE = 'ICP:\n{icp}\nLead:\n{lead}\nAnalysis:\n{summary}\nReturn {{"score":0}}'
EMAIL = 'Lead {lead}\nAnalysis {summary}\nScore {score}\nReturn {{"subject":"x"}}'
ICP = "industries:\n  - SaaS\nscoring:\n  high: 75\n  medium: 50\n"


@pytest.fixture
def config(tmp_path: Path) -> tuple[Path, Path]:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "summary.md").write_text(SUMMARY)
    (prompts / "score.md").write_text(SCORE)
    (prompts / "email.md").write_text(EMAIL)
    icp = tmp_path / "icp.yaml"
    icp.write_text(ICP)
    return prompts, icp


# -- discovery -------------------------------------------------------------


def test_default_set_is_the_root_files(config: tuple[Path, Path]) -> None:
    prompts, icp = config

    sets = list_sets(prompts, icp)

    assert len(sets) == 1
    assert sets[0].slug == "default" and sets[0].is_default
    assert sets[0].directory == prompts and sets[0].icp_file == icp


def test_create_copies_all_four_files_and_its_own_icp(config: tuple[Path, Path]) -> None:
    prompts, icp = config

    created = create_set(prompts, icp, "Web Development")

    assert created.slug == "web-development"
    assert created.name == "Web Development"
    assert created.icp_file == prompts / "web-development" / "icp.yaml"
    assert created.read("summary") == SUMMARY
    assert created.read("icp") == ICP
    # The default set keeps pointing at the shared ICP.
    assert get_set(prompts, icp, "default").icp_file == icp


def test_sets_are_listed_and_resolvable(config: tuple[Path, Path]) -> None:
    prompts, icp = config
    create_set(prompts, icp, "Web Development")
    create_set(prompts, icp, "SEO Services")

    slugs = [s.slug for s in list_sets(prompts, icp)]

    assert slugs == ["default", "seo-services", "web-development"]
    assert get_set(prompts, icp, "seo-services").name == "SEO Services"


def test_editing_one_set_leaves_the_others_alone(config: tuple[Path, Path]) -> None:
    prompts, icp = config
    web = create_set(prompts, icp, "Web Development")

    save(web, "email", EMAIL + "\nPitch website builds, not AI.")

    assert "website builds" in get_set(prompts, icp, "web-development").read("email")
    assert "website builds" not in get_set(prompts, icp, "default").read("email")


def test_each_set_can_target_a_different_icp(config: tuple[Path, Path]) -> None:
    prompts, icp = config
    web = create_set(prompts, icp, "Web Development")

    save(web, "icp", "industries:\n  - retail\nscoring:\n  high: 60\n  medium: 30\n")

    assert "retail" in web.read("icp")
    assert "retail" not in get_set(prompts, icp, "default").read("icp")
    assert web.targets == "retail"


def test_unknown_slug_falls_back_to_default(config: tuple[Path, Path]) -> None:
    prompts, icp = config

    assert get_set(prompts, icp, "nope").slug == "default"


# -- validation ------------------------------------------------------------


def test_dropping_a_placeholder_is_rejected() -> None:
    with pytest.raises(PromptError, match=r"Missing placeholder\(s\): \{homepage_text\}"):
        validate("summary", "Analyze {company} at {website}.")


def test_single_brace_in_a_json_example_is_rejected() -> None:
    """The classic mistake: writing {"score":0} instead of {{"score":0}}."""
    with pytest.raises(PromptError, match="braces must be doubled"):
        validate("score", '{icp} {lead} {summary} Return {"score":0}')


def test_a_stray_word_in_braces_names_itself() -> None:
    with pytest.raises(PromptError, match=r"Unknown placeholder\(s\): \{website\}"):
        validate("score", "{icp} {lead} {summary} {website}")


def test_valid_templates_pass() -> None:
    validate("summary", SUMMARY)
    validate("score", SCORE)
    validate("email", EMAIL)
    validate("icp", ICP)


def test_empty_file_is_rejected() -> None:
    with pytest.raises(PromptError, match="cannot be empty"):
        validate("email", "   ")


def test_icp_must_be_yaml_with_thresholds() -> None:
    with pytest.raises(PromptError, match="not valid YAML|Not valid YAML"):
        validate("icp", "industries: [unclosed")
    with pytest.raises(PromptError, match="scoring"):
        validate("icp", "industries:\n  - SaaS\n")


def test_a_rejected_edit_does_not_touch_the_file(config: tuple[Path, Path]) -> None:
    prompts, icp = config
    web = create_set(prompts, icp, "Web Development")

    with pytest.raises(PromptError):
        save(web, "summary", "no placeholders here")

    assert web.read("summary") == SUMMARY


# -- lifecycle -------------------------------------------------------------


def test_duplicate_name_is_rejected(config: tuple[Path, Path]) -> None:
    prompts, icp = config
    create_set(prompts, icp, "Web Development")

    with pytest.raises(PromptError, match="already exists"):
        create_set(prompts, icp, "web development")


def test_default_cannot_be_deleted_or_shadowed(config: tuple[Path, Path]) -> None:
    prompts, icp = config

    with pytest.raises(PromptError, match="cannot be deleted"):
        delete_set(prompts, "default")
    with pytest.raises(PromptError, match="reserved"):
        create_set(prompts, icp, "Default")


def test_delete_cannot_escape_the_prompts_folder(config: tuple[Path, Path]) -> None:
    prompts, icp = config
    create_set(prompts, icp, "Web Development")

    with pytest.raises(PromptError, match="No such prompt set"):
        delete_set(prompts, "../../etc")

    assert icp.exists()
    assert (prompts / "web-development").is_dir()


def test_delete_removes_the_set(config: tuple[Path, Path]) -> None:
    prompts, icp = config
    create_set(prompts, icp, "Web Development")

    delete_set(prompts, "web-development")

    assert [s.slug for s in list_sets(prompts, icp)] == ["default"]


def test_slugify_handles_punctuation_and_case() -> None:
    assert slugify("  Web  Development / SEO!  ") == "web-development-seo"
