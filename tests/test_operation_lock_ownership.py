"""The operation lock belongs to the operation that took it.

The lock used to be a timestamp written once at the start. Ten minutes later it
counted as stale, so a run longer than that (a 500-channel lineup on the High
rate limit takes about 17) could be joined by a second one. When the first run
ended it deleted the lock file whatever it held, leaving the second run
unguarded. Taking it was an exists check followed by a write, so two workers
could both take a free lock.
"""
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin, PluginConfig

LOGGER = logging.getLogger("test")


@pytest.fixture
def lock_file(monkeypatch, tmp_path):
    path = str(tmp_path / "lineuparr_operation.lock")
    monkeypatch.setattr(plugin_module.storage, "operation_lock_files", lambda cfg: [path])
    yield path
    Plugin()._release_lock(LOGGER)


def on_thread(fn):
    """Run fn on a new thread, as a second worker would, and return its result."""
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("v", fn()))
    t.start()
    t.join(10)
    return out["v"]


def read(path):
    with open(path) as f:
        return json.load(f)


def backdate(path, minutes):
    """Make the held lock look like its heartbeat stopped `minutes` ago."""
    data = read(path)
    data["timestamp"] = (datetime.now() - timedelta(minutes=minutes)).isoformat()
    with open(path, "w") as f:
        json.dump(data, f)


def test_a_run_that_lost_its_lock_does_not_delete_the_successors(lock_file):
    first = Plugin()
    assert first._acquire_lock(LOGGER)
    backdate(lock_file, PluginConfig.OPERATION_LOCK_TIMEOUT_MINUTES + 1)

    taken_by_second = threading.Event()
    first_released = threading.Event()
    seen = {}

    def second_run():
        p = Plugin()
        seen["taken"] = p._acquire_lock(LOGGER)
        seen["owner"] = read(lock_file)["owner"]
        taken_by_second.set()
        first_released.wait(10)
        p._release_lock(LOGGER)

    t = threading.Thread(target=second_run)
    t.start()
    assert taken_by_second.wait(10)
    assert seen["taken"], "a lock past the timeout is taken over"

    first._release_lock(LOGGER)
    assert os.path.exists(lock_file), "the first run must leave the second run's lock alone"
    assert read(lock_file)["owner"] == seen["owner"]

    first_released.set()
    t.join(10)
    assert not os.path.exists(lock_file), "the second run releases its own lock"


def test_a_long_run_keeps_its_lock_fresh(lock_file, monkeypatch):
    monkeypatch.setattr(Plugin, "OPERATION_LOCK_HEARTBEAT_SECONDS", 0.05)
    p = Plugin()
    assert p._acquire_lock(LOGGER)
    backdate(lock_file, PluginConfig.OPERATION_LOCK_TIMEOUT_MINUTES + 1)

    deadline = time.time() + 5
    while time.time() < deadline:
        age = datetime.now() - datetime.fromisoformat(read(lock_file)["timestamp"])
        if age < timedelta(minutes=1):
            break
        time.sleep(0.02)
    assert age < timedelta(minutes=1), "the heartbeat must refresh the timestamp"
    assert on_thread(lambda: Plugin()._acquire_lock(LOGGER)) is False

    p._release_lock(LOGGER)
    assert not os.path.exists(lock_file)


def test_two_workers_racing_for_a_free_lock_get_it_once(lock_file):
    workers = 8
    barrier = threading.Barrier(workers)
    results = []

    def worker():
        p = Plugin()
        barrier.wait()
        taken = p._acquire_lock(LOGGER)
        results.append(taken)
        if taken:
            time.sleep(0.2)
            p._release_lock(LOGGER)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results.count(True) == 1


def test_the_lock_file_keeps_the_previous_release_fields(lock_file):
    assert Plugin()._acquire_lock(LOGGER)
    data = read(lock_file)
    assert data["action"] == "lineuparr"
    datetime.fromisoformat(data["timestamp"])
    assert os.stat(lock_file).st_mode & 0o077 == 0


def test_a_lock_from_the_previous_release_is_not_released_by_this_one(lock_file):
    with open(lock_file, "w") as f:
        json.dump({"timestamp": datetime.now().isoformat(), "action": "lineuparr"}, f)

    assert Plugin()._acquire_lock(LOGGER) is False
    Plugin()._release_lock(LOGGER)
    assert os.path.exists(lock_file)


def test_an_unreadable_lock_is_aged_by_its_file_time(lock_file):
    open(lock_file, "w").close()
    assert Plugin()._acquire_lock(LOGGER) is False, "a fresh empty file may be a create in progress"

    old = time.time() - (PluginConfig.OPERATION_LOCK_TIMEOUT_MINUTES + 1) * 60
    os.utime(lock_file, (old, old))
    assert Plugin()._acquire_lock(LOGGER) is True, "an old damaged file must not block forever"


def test_a_stale_lock_renewed_during_takeover_is_put_back(lock_file, monkeypatch):
    with open(lock_file, "w") as f:
        json.dump({"timestamp": "2000-01-01T00:00:00", "action": "lineuparr", "owner": "a"}, f)
    real_rename = os.rename

    def renewed_then_rename(src, dst):
        # The holder's heartbeat lands between the stale read and the rename.
        with open(src, "w") as f:
            json.dump({"timestamp": datetime.now().isoformat(), "action": "lineuparr",
                       "owner": "a"}, f)
        real_rename(src, dst)

    monkeypatch.setattr(plugin_module.os, "rename", renewed_then_rename)
    assert Plugin()._acquire_lock(LOGGER) is False
    assert read(lock_file)["owner"] == "a"
    assert [n for n in os.listdir(os.path.dirname(lock_file)) if ".stale." in n] == []
