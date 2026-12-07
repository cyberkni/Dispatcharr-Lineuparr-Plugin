"""A run that loses the operation lock stops instead of carrying on beside the new owner.

Another worker takes a lock whose timestamp looks stale: after a forward step of
the clock, or when the heartbeat stopped for the length of the timeout. The old
holder's heartbeat used to find the lock gone or taken over and return without a
word, so its run kept changing channels alongside the one that took over.
"""
import json
import logging
import os
import threading
import time

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin, PluginConfig

LOGGER = logging.getLogger("test-lock-loss")
BEAT = 0.02


@pytest.fixture
def lock_file(monkeypatch, tmp_path):
    path = str(tmp_path / "lineuparr_operation.lock")
    monkeypatch.setattr(plugin_module.storage, "operation_lock_files", lambda cfg: [path])
    monkeypatch.setattr(Plugin, "OPERATION_LOCK_HEARTBEAT_SECONDS", BEAT)
    yield path
    Plugin()._release_lock(LOGGER)


def _holding():
    """A plugin running an operation that holds the lock."""
    p = Plugin()
    p._stop_event.clear()
    assert p._acquire_lock(LOGGER)
    return p


def _wait_for(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(BEAT / 2)
    return condition()


def _owner(path):
    with open(path) as f:
        return json.load(f)["owner"]


def test_a_lock_taken_over_by_another_operation_stops_this_run(lock_file, caplog):
    p = _holding()
    with caplog.at_level(logging.ERROR, logger=LOGGER.name):
        with open(lock_file, "w") as f:  # what a takeover leaves behind
            json.dump({"timestamp": "2026-12-07T00:00:00", "action": "lineuparr", "owner": "f" * 32}, f)
        assert _wait_for(p._stop_event.is_set)
    assert "Another operation has taken over the operation lock" in caplog.text
    assert _owner(lock_file) == "f" * 32, "the new owner's lock is left alone"
    p._release_lock(LOGGER)
    assert os.path.exists(lock_file)


def test_a_lock_that_disappeared_stops_this_run(lock_file):
    p = _holding()
    os.remove(lock_file)
    assert _wait_for(p._stop_event.is_set)
    p._release_lock(LOGGER)


def test_a_run_that_keeps_its_lock_is_not_stopped(lock_file):
    p = _holding()
    time.sleep(BEAT * 10)
    assert not p._stop_event.is_set()
    p._release_lock(LOGGER)


def test_releasing_the_lock_is_not_mistaken_for_losing_it(lock_file, monkeypatch):
    p = Plugin()
    p._stop_event.clear()
    in_beat, released = threading.Event(), threading.Event()
    real = p._refresh_lock_file

    def slow_refresh(path, token, logger):
        in_beat.set()
        released.wait(5)  # the run releases its lock while this beat is under way
        return real(path, token, logger)

    monkeypatch.setattr(p, "_refresh_lock_file", slow_refresh)
    assert p._acquire_lock(LOGGER)
    assert in_beat.wait(5)
    p._release_lock(LOGGER)
    released.set()
    time.sleep(BEAT * 5)
    assert not p._stop_event.is_set()


def test_refreshes_that_keep_failing_stop_the_run_before_the_lock_can_go_stale(lock_file, monkeypatch, caplog):
    monkeypatch.setattr(PluginConfig, "OPERATION_LOCK_TIMEOUT_MINUTES", 0.005)  # 0.3 s
    p = _holding()
    monkeypatch.setattr(p, "_refresh_lock_file", lambda path, token, logger: None)
    with caplog.at_level(logging.ERROR, logger=LOGGER.name):
        assert _wait_for(p._stop_event.is_set)
    assert "could not be refreshed" in caplog.text
    p._release_lock(LOGGER)


def _flaky(p):
    """Every other refresh fails, as on a briefly unavailable disk."""
    real, calls = p._refresh_lock_file, []

    def refresh(path, token, logger):
        calls.append(1)
        return None if len(calls) % 2 else real(path, token, logger)

    return refresh, calls


def test_one_failed_refresh_does_not_stop_the_run(lock_file, monkeypatch):
    monkeypatch.setattr(PluginConfig, "OPERATION_LOCK_TIMEOUT_MINUTES", 0.05)  # 3 s
    p = _holding()
    refresh, calls = _flaky(p)
    monkeypatch.setattr(p, "_refresh_lock_file", refresh)
    time.sleep(1.0)
    assert len(calls) > 10
    assert not p._stop_event.is_set()
    p._release_lock(LOGGER)


def test_a_wall_clock_step_does_not_count_as_time_without_a_refresh(lock_file, monkeypatch):
    monkeypatch.setattr(PluginConfig, "OPERATION_LOCK_TIMEOUT_MINUTES", 0.05)
    p = _holding()
    refresh, calls = _flaky(p)
    monkeypatch.setattr(p, "_refresh_lock_file", refresh)
    real_time = time.time
    monkeypatch.setattr(plugin_module.time, "time", lambda: real_time() + 3600)
    time.sleep(BEAT * 15)
    assert len(calls) > 5
    assert not p._stop_event.is_set()
    p._release_lock(LOGGER)


def test_a_heartbeat_that_raises_stops_the_run(lock_file, monkeypatch, caplog):
    p = Plugin()
    p._stop_event.clear()

    def broken(path, token, logger):
        raise RuntimeError("guard file vanished")

    monkeypatch.setattr(p, "_refresh_lock_file", broken)
    with caplog.at_level(logging.ERROR, logger=LOGGER.name):
        assert p._acquire_lock(LOGGER)
        assert _wait_for(p._stop_event.is_set)
    assert "heartbeat failed: guard file vanished" in caplog.text
    p._release_lock(LOGGER)


def test_refresh_reports_what_it_found(lock_file):
    p = _holding()
    mine = _owner(lock_file)
    assert p._refresh_lock_file(lock_file, mine, LOGGER) is True
    assert p._refresh_lock_file(lock_file, "0" * 32, LOGGER) is False
    p._release_lock(LOGGER)
    assert p._refresh_lock_file(lock_file, mine, LOGGER) is False
