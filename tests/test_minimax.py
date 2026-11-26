import pytest

from src.minimax import parse_json_content


def test_parses_bare_json() -> None:
    assert parse_json_content('{"score": 60}') == {"score": 60}


def test_parses_fenced_json_from_production_log() -> None:
    """The exact shape that failed 72 times in logs/pipeline.log."""
    content = (
        '```json\n'
        '{"score":60,"priority":"Medium","reason":"Blackstack Software Solutions '
        'is a strong industry fit (Software Development)."}\n'
        '```'
    )

    parsed = parse_json_content(content)

    assert parsed["score"] == 60
    assert parsed["priority"] == "Medium"


def test_parses_fence_without_language_hint() -> None:
    assert parse_json_content('```\n{"a": 1}\n```') == {"a": 1}


def test_parses_json_surrounded_by_prose() -> None:
    content = 'Here is the analysis:\n{"score": 80, "priority": "High"}\nHope that helps!'

    assert parse_json_content(content)["score"] == 80


def test_parses_nested_objects_via_outermost_span() -> None:
    content = 'Result: {"score": 1, "meta": {"nested": {"deep": true}}} done'

    assert parse_json_content(content)["meta"]["nested"]["deep"] is True


def test_raises_clear_error_when_nothing_parses() -> None:
    with pytest.raises(ValueError, match="did not return parseable JSON"):
        parse_json_content("the model refused to answer")
