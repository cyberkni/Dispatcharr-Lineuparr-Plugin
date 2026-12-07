"""Disabling the plugin stops an operation running in another process.

Dispatcharr 0.34 calls Plugin.stop() in its web process when the plugin is
disabled, but runs the plugin's actions inside a Celery worker. The stop flag
was a threading.Event, which lives in one process, so the running loop never saw
it: on a live 0.34.1, an Apply Stream Match ran on for 8 seconds after the
plugin was disabled and then deleted the channels it had not matched.
"""
import logging
import multiprocessing
import os
import random
import threading
import time

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin, PluginConfig
from tests._stop_worker import run_until_stopped

LOGGER = logging.getLogger("test_stop_reaches_running_operation")


@pytest.fixture
def lock_file(tmp_path, monkeypatch):
    path = str(tmp_path / "lineuparr.operation.lock")
    monkeypatch.setattr(PluginConfig, "OPERATION_LOCK_FILE", path)
    return path


def _running():
    """A plugin instance with an operation under way, as in the worker process."""
    p = Plugin()
    p._stop_event.clear()
    return p


@pytest.mark.parametrize("reason", ["disable", "delete"])
def test_turning_the_plugin_off_stops_an_operation_in_another_instance(lock_file, reason):
    worker = _running()
    Plugin().stop({"reason": reason, "logger": LOGGER})
    assert worker._stop_event.is_set()


@pytest.mark.parametrize("context", [{"reason": "reload"}, {"reason": "capability_update_denied"}, {}])
def test_a_reload_or_other_stop_leaves_other_processes_running(lock_file, context):
    worker = _running()
    web = Plugin()
    web.stop({**context, "logger": LOGGER})
    assert web._stop_event.is_set()  # this instance still stops, as before
    assert not worker._stop_event.is_set()
    assert not os.path.exists(lock_file + ".stop")


def test_a_stop_before_an_operation_starts_does_not_cancel_it(lock_file):
    Plugin().stop({"reason": "disable", "logger": LOGGER})
    later = _running()
    assert not later._stop_event.is_set()


def _clock_stepped(monkeypatch, seconds):
    """Step the system clock as an NTP correction or a resumed VM would."""
    real = time.time_ns
    monkeypatch.setattr(plugin_module.time, "time_ns", lambda: real() + seconds * 10**9)
    monkeypatch.setattr(plugin_module.time, "time", lambda: real() / 1e9 + seconds)


@pytest.mark.parametrize("step", [-3600, 3600])
def test_a_clock_step_after_a_stop_does_not_cancel_later_operations(lock_file, monkeypatch, step):
    Plugin().stop({"reason": "disable", "logger": LOGGER})
    _clock_stepped(monkeypatch, step)
    later = _running()
    assert not later._stop_event.is_set()


@pytest.mark.parametrize("step", [-3600, 3600])
def test_a_stop_after_a_clock_step_still_reaches_a_running_operation(lock_file, monkeypatch, step):
    worker = _running()
    _clock_stepped(monkeypatch, step)
    Plugin().stop({"reason": "disable", "logger": LOGGER})
    assert worker._stop_event.is_set()


def test_the_file_timestamp_plays_no_part(lock_file):
    Plugin().stop({"reason": "disable", "logger": LOGGER})
    later = _running()
    os.utime(lock_file + ".stop", (4_000_000_000, 4_000_000_000))  # stamped far in the future
    assert not later._stop_event.is_set()
    worker = _running()
    Plugin().stop({"reason": "disable", "logger": LOGGER})
    os.utime(lock_file + ".stop", (1, 1))  # stamped long before the operation
    assert worker._stop_event.is_set()


def test_two_stops_at_once_each_reach_the_running_operation(lock_file):
    worker = _running()
    barrier = threading.Barrier(2)

    def stop():
        barrier.wait()
        Plugin().stop({"reason": "disable", "logger": LOGGER})

    threads = [threading.Thread(target=stop) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert worker._stop_event.is_set()
    leftovers = [n for n in os.listdir(os.path.dirname(lock_file)) if n.startswith(".stop.")]
    assert leftovers == []


def test_every_request_gets_a_new_id_even_from_identical_random_states(lock_file):
    # Forked workers share the random module's state; the ids must not.
    ids = set()
    for _ in range(3):
        random.seed(7)
        Plugin().stop({"reason": "disable", "logger": LOGGER})
        with open(lock_file + ".stop") as f:
            ids.add(f.read())
    assert len(ids) == 3


def test_a_request_seen_at_the_start_and_then_unreadable_stops_nothing(lock_file):
    Plugin().stop({"reason": "disable", "logger": LOGGER})
    worker = _running()
    os.remove(lock_file + ".stop")
    assert not worker._stop_event.is_set()
    Plugin().stop({"reason": "disable", "logger": LOGGER})
    assert worker._stop_event.is_set()


def test_the_request_is_readable_by_workers_running_as_another_user(lock_file):
    old = os.umask(0o077)
    try:
        Plugin().stop({"reason": "disable", "logger": LOGGER})
    finally:
        os.umask(old)
    assert os.stat(lock_file + ".stop").st_mode & 0o777 == 0o644
    leftovers = [n for n in os.listdir(os.path.dirname(lock_file)) if n.startswith(".stop.")]
    assert leftovers == []


def test_stop_never_raises_when_the_request_cannot_be_written(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(PluginConfig, "OPERATION_LOCK_FILE", str(tmp_path / "missing" / "x.lock"))
    p = Plugin()
    with caplog.at_level(logging.WARNING):
        p.stop({"reason": "disable", "logger": LOGGER})
    assert p._stop_event.is_set()
    assert "Could not ask a running operation in another process to stop" in caplog.text


@pytest.mark.parametrize("content", ["", "not a number", "12abc", "1765084800000000000", "G" * 32])
def test_an_unreadable_request_stops_nothing(lock_file, content):
    worker = _running()
    with open(lock_file + ".stop", "w") as f:
        f.write(content)
    assert not worker._stop_event.is_set()


def test_an_inline_action_sees_a_stop_requested_while_it_runs(lock_file):
    # _run_inline is the 0.34 path: it clears the flag as the action starts.
    worker = Plugin()
    started = threading.Event()

    def action():
        started.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if worker._stop_event.is_set():
                return {"status": "ok", "message": "cancelled"}
            time.sleep(0.01)
        return {"status": "ok", "message": "ran to the end"}

    results = []
    t = threading.Thread(target=lambda: results.append(worker._run_inline(action, ())))
    t.start()
    assert started.wait(5)
    Plugin().stop({"reason": "disable", "logger": LOGGER})
    t.join(10)
    assert results and results[0]["message"] == "cancelled"


@pytest.mark.parametrize("reason,exit_code", [("disable", 0), ("reload", 2)])
def test_a_stop_reaches_an_operation_in_a_separate_process(lock_file, tmp_path, reason, exit_code):
    ready = tmp_path / "ready"
    ctx = multiprocessing.get_context("spawn")
    proc = ctx.Process(target=run_until_stopped, args=(lock_file, str(ready), 3))
    proc.start()
    deadline = time.monotonic() + 20
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready.exists(), "the worker process never started its operation"
    Plugin().stop({"reason": reason, "logger": LOGGER})
    proc.join(20)
    if proc.is_alive():
        proc.kill()
        proc.join()
    assert proc.exitcode == exit_code
