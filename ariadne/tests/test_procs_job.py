"""The kill switch: a named Windows job object holds every process Ariadne starts, so `stop` can end the group even
when a parent has already gone and left a child behind. The group is this Ariadne's alone (one per state folder),
and the test uses a private one, so running the suite never stops a live worker."""
import os
import subprocess
import sys
import uuid

import pytest

from ariadne import procs


@pytest.fixture
def private_job(monkeypatch):
    monkeypatch.setattr(procs, "JOB_NAME", f"Local\\ariadne-test-{uuid.uuid4().hex[:8]}")
    monkeypatch.setattr(procs, "_job_handle", None)
    yield
    procs._job_handle = None


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_a_process_in_the_job_dies_even_if_its_parent_is_gone(private_job):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert procs.adopt(child.pid)
        assert procs.terminate_job()
        assert child.wait(timeout=10) != 0
    finally:
        if child.poll() is None:
            child.kill()


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_adopting_nothing_is_harmless(private_job):
    assert procs.adopt(0) is False


def test_each_state_folder_has_its_own_kill_switch(tmp_path, monkeypatch):
    from ariadne import paths
    names = set()
    for d in ("a", "b"):
        monkeypatch.setattr(paths, "STATE", tmp_path / d)
        names.add(procs._job_name())
    assert len(names) == 2 and all(n.startswith("Local\\ariadne-") for n in names)
