"""The test harness must drain workers before undoing per-test patches."""

import asyncio
import inspect
import threading

from harmonist.background import Jobs
from test import conftest

pytest_plugins = ["pytester"]


def test_workers_finish_before_fixture_teardown(pytester):
    hook = conftest.pytest_runtest_teardown
    pytester.makeconftest(
        "import asyncio\nimport threading\nimport time\nimport pytest\n_job_owners = []\n"
        + inspect.getsource(hook)
    )
    pytester.makepyfile("""
import threading
import pytest

@pytest.fixture
def running_worker(monkeypatch):
    release = threading.Event()
    finished = threading.Event()
    state = {"patched": True}
    observed = []
    def work():
        release.wait()
        observed.append(state["patched"])
        finished.set()
    thread = threading.Thread(target=work, name="harmonist-reconcile", daemon=True)
    join = thread.join
    def release_on_join(timeout=None):
        release.set()
        join(timeout)
    monkeypatch.setattr(thread, "join", release_on_join)
    thread.start()
    # Executor threads intentionally remain idle awaiting more work. They are
    # owned by their executor, not one-shot requests the hook should join.
    idle_release = threading.Event()
    idle = threading.Thread(target=idle_release.wait, name="harmonist-scan_0", daemon=True)
    idle.start()
    yield
    idle_release.set()
    idle.join(5)
    drained = finished.is_set()
    state["patched"] = False
    release.set()
    join(5)
    assert drained, "worker outlived its fixture"
    assert observed == [True], "worker saw restored globals"

def test_background_request(running_worker):
    pass
""")
    result = pytester.runpytest_subprocess("-q")
    result.assert_outcomes(passed=1)


def test_jobs_that_never_drain_fail_their_test_instead_of_hanging(pytester):
    """Six CI runs stalled here, one of them to GitHub's six-hour limit.

    A test let its event loop close under a running database call. aiosqlite's
    thread dies reporting to a closed loop, so closing that connection later
    waits for an answer nobody will send, and absorbs its cancellation too.
    """
    hook = conftest.pytest_runtest_teardown
    pytester.makeconftest(
        "import asyncio\nimport threading\nimport time\nimport pytest\n"
        "from concurrent.futures import Future, wait\n"
        "from datetime import timedelta\n"
        "_job_owners = []\n_DRAIN_LIMIT = timedelta(milliseconds=200)\n"
        "@pytest.fixture\ndef owners():\n    return _job_owners\n" + inspect.getsource(hook)
    )
    pytester.makepyfile("""
import asyncio
import pytest

released = []

class Stranded:
    _loop = None

    def stop(self):
        pass

    async def close(self):
        while True:
            try:
                await asyncio.get_running_loop().create_future()
            except asyncio.CancelledError:
                pass

@pytest.fixture
def resource():
    yield
    released.append(True)

def test_strands_its_jobs(owners, resource):
    owners.append(Stranded())

def test_next_on_the_same_worker():
    assert released == [True], "the stuck drain kept fixtures from being released"
""")
    result = pytester.runpytest_subprocess("-q", timeout=40)
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(["*Background jobs did not drain*"])


def test_cancelled_read_drains_on_its_portal_before_fixture_teardown(
    loop_jobs, monkeypatch, request
):
    """Stopping the read cancels its waiter while the file thread is still busy."""
    jobs = loop_jobs(Jobs(workers=1))
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def read():
        entered.set()
        assert release.wait(5), "shutdown never reached the file pool"
        finished.set()

    async def discover():
        await jobs.read(lambda: jobs.io.run(read))

    close = jobs.io._close

    async def close_files():
        # Keep the portal's future pending until the pool starts draining it.
        asyncio.get_running_loop().call_soon(release.set)
        await close()

    def check_drain():
        assert finished.is_set(), "the worker outlived its fixture"

    monkeypatch.setattr(jobs.io, "_close", close_files)
    assert jobs.start_async("discovery", discover)
    assert entered.wait(5), "the file read never started"
    request.addfinalizer(check_drain)
