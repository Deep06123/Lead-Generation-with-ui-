from datetime import datetime, timedelta
from pathlib import Path

from src.web.runs import RunState, delete_run_folder, load_states, prunable, save_state


def _make(tmp_path: Path, run_id: str, days_ago: int, status: str = "complete") -> RunState:
    folder = tmp_path / "uploads" / run_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "leads.csv").write_text("payload")
    run = RunState(
        id=run_id,
        filename=f"{run_id}.csv",
        upload_path=folder / "leads.csv",
        created_at=(datetime.now() - timedelta(days=days_ago)).isoformat(timespec="seconds"),
        status=status,
    )
    save_state(run)
    return run


def test_older_than_selects_only_old_runs(tmp_path: Path) -> None:
    runs = [_make(tmp_path, "old000000001", 40), _make(tmp_path, "new000000001", 2)]

    doomed = prunable(runs, older_than_days=30)

    assert [r.id for r in doomed] == ["old000000001"]


def test_keep_last_selects_everything_but_the_newest(tmp_path: Path) -> None:
    runs = [_make(tmp_path, f"run00000000{i}", 10 - i) for i in range(4)]

    doomed = prunable(runs, keep_last=2)

    assert [r.id for r in doomed] == ["run000000000", "run000000001"]


def test_both_rules_combine(tmp_path: Path) -> None:
    runs = [
        _make(tmp_path, "ancient00001", 90),
        _make(tmp_path, "middle000001", 5),
        _make(tmp_path, "recent000001", 1),
    ]

    doomed = {r.id for r in prunable(runs, older_than_days=30, keep_last=1)}

    assert doomed == {"ancient00001", "middle000001"}


def test_a_running_file_is_never_selected(tmp_path: Path) -> None:
    runs = [
        _make(tmp_path, "running00001", 99, status="processing"),
        _make(tmp_path, "queued000001", 99, status="queued"),
        _make(tmp_path, "done00000001", 99, status="complete"),
    ]

    assert [r.id for r in prunable(runs, older_than_days=1)] == ["done00000001"]


def test_an_undated_run_is_never_auto_removed(tmp_path: Path) -> None:
    run = _make(tmp_path, "undated00001", 0)
    run.created_at = ""

    assert prunable([run], older_than_days=1) == []


def test_no_rules_selects_nothing(tmp_path: Path) -> None:
    runs = [_make(tmp_path, "run000000001", 500)]

    assert prunable(runs) == []


def test_delete_removes_the_folder_and_its_contents(tmp_path: Path) -> None:
    run = _make(tmp_path, "doomed000001", 1)
    uploads = tmp_path / "uploads"

    assert delete_run_folder(uploads, run.id) is True
    assert not (uploads / "doomed000001").exists()
    assert load_states(uploads) == []


def test_delete_cannot_escape_the_uploads_folder(tmp_path: Path) -> None:
    _make(tmp_path, "keepme000001", 1)
    uploads = tmp_path / "uploads"
    outsider = tmp_path / "precious"
    outsider.mkdir()
    (outsider / "data.csv").write_text("do not delete me")

    assert delete_run_folder(uploads, "../precious") is False
    assert delete_run_folder(uploads, "../../etc") is False
    assert delete_run_folder(uploads, "") is False

    assert (outsider / "data.csv").read_text() == "do not delete me"
    assert (uploads / "keepme000001").is_dir()


def test_deleting_an_unknown_run_is_a_no_op(tmp_path: Path) -> None:
    (tmp_path / "uploads").mkdir()

    assert delete_run_folder(tmp_path / "uploads", "nosuchrun000") is False


def test_orphan_folders_are_found(tmp_path: Path) -> None:
    """Folders predating state saving are invisible to the dashboard."""
    from src.web.runs import orphan_folders

    _make(tmp_path, "tracked00001", 1)
    orphan = tmp_path / "uploads" / "orphan000001"
    orphan.mkdir(parents=True)
    (orphan / "leads.csv").write_text("prospect data")

    found = orphan_folders(tmp_path / "uploads")

    assert [p.name for p in found] == ["orphan000001"]


def test_orphans_respect_the_age_filter(tmp_path: Path) -> None:
    import os
    import time

    from src.web.runs import orphan_folders

    old = tmp_path / "uploads" / "oldorphan001"
    old.mkdir(parents=True)
    (old / "leads.csv").write_text("x")
    long_ago = time.time() - 60 * 60 * 24 * 90
    os.utime(old, (long_ago, long_ago))

    fresh = tmp_path / "uploads" / "neworphan001"
    fresh.mkdir(parents=True)
    (fresh / "leads.csv").write_text("x")

    assert [p.name for p in orphan_folders(tmp_path / "uploads", older_than_days=30)] == [
        "oldorphan001"
    ]
