import threading
import time
from pathlib import Path

from src.jobs import ScrapeSpec
from src.promptsets import PromptSet
from src.web.app import RunQueue
from src.web.runs import RunState


def _run(name: str) -> RunState:
    return RunState(id=name, filename=f"{name}.csv", upload_path=Path(name))


def _set() -> PromptSet:
    return PromptSet("default", "Default", Path("."), Path("icp.yaml"), is_default=True)


def test_files_run_one_at_a_time() -> None:
    """Several files must not multiply concurrency and trip rate limits."""
    live = 0
    peak = 0
    lock = threading.Lock()
    done = threading.Event()
    finished: list[str] = []

    def worker(run: RunState, _: PromptSet, __: ScrapeSpec | None = None) -> None:
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        time.sleep(0.05)
        with lock:
            live -= 1
            finished.append(run.id)
            if len(finished) == 4:
                done.set()

    queue = RunQueue()
    queue.bind(worker)
    for name in ("a", "b", "c", "d"):
        queue.submit(_run(name), _set())

    assert done.wait(timeout=10), "queue did not drain"
    assert peak == 1, f"{peak} files ran at once; the queue must be serial"
    assert finished == ["a", "b", "c", "d"], "files must run in submission order"


def test_queue_positions_are_reported_then_cleared() -> None:
    release = threading.Event()
    seen: dict[str, int] = {}
    started = threading.Event()

    def worker(run: RunState, _: PromptSet, __: ScrapeSpec | None = None) -> None:
        started.set()
        release.wait(timeout=5)

    queue = RunQueue()
    queue.bind(worker)

    first, second, third = _run("first"), _run("second"), _run("third")
    queue.submit(first, _set())
    assert started.wait(timeout=5)

    queue.submit(second, _set())
    queue.submit(third, _set())
    seen["second"] = second.queue_position
    seen["third"] = third.queue_position

    assert seen == {"second": 1, "third": 2}, "waiting files report their place in line"
    assert first.queue_position == 0, "the running file is not queued"
    release.set()


def test_an_erroring_file_does_not_stall_the_queue() -> None:
    processed: list[str] = []
    done = threading.Event()

    def worker(run: RunState, _: PromptSet, __: ScrapeSpec | None = None) -> None:
        processed.append(run.id)
        if run.id == "bad":
            raise RuntimeError("boom")
        if len(processed) == 3:
            done.set()

    queue = RunQueue()
    queue.bind(worker)
    for name in ("good", "bad", "also-good"):
        queue.submit(_run(name), _set())

    assert done.wait(timeout=10), "a failing file must not block the ones behind it"
    assert processed == ["good", "bad", "also-good"]


def test_a_scrape_spec_reaches_the_worker() -> None:
    """A scrape waits in the same line as a file, carrying its search with it."""
    seen: list[ScrapeSpec | None] = []
    done = threading.Event()

    def worker(run: RunState, _: PromptSet, spec: ScrapeSpec | None = None) -> None:
        seen.append(spec)
        if len(seen) == 2:
            done.set()

    queue = RunQueue()
    queue.bind(worker)
    queue.submit(_run("uploaded"), _set())
    queue.submit(_run("scraped"), _set(), ScrapeSpec(search_term="react developer"))

    assert done.wait(timeout=10)
    assert seen[0] is None, "an upload carries no search"
    assert seen[1] is not None and seen[1].search_term == "react developer"
