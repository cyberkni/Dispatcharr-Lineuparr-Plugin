"""Adversarial interleavings for the operation lock.

Taking, renewing and releasing the lock each read the lock file and then act on
what they read. If another worker can change the file between the two, a release
deletes a lock that was just taken over, or a takeover overwrites (or briefly
removes) a lock its holder just renewed. These tests force those interleavings:
each pauses one worker right after its read and runs the other worker in the gap.
"""
import itertools
import json
import logging
import multiprocessing
import os
import threading
import time
from datetime import datetime, timedelta

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin, PluginConfig
from tests._lock_contender import contend

LOGGER = logging.getLogger("test")
STALE = PluginConfig.OPERATION_LOCK_TIMEOUT_MINUTES + 1


@pytest.fixture
def lock_file(monkeypatch, tmp_path):
    path = str(tmp_path / "lineuparr_operation.lock")
    monkeypatch.setattr(plugin_module.storage, "operation_lock_files", lambda cfg: [path])
    yield path
    Plugin()._release_lock(LOGGER)


def owner(path):
    with open(path) as f:
        return json.load(f).get("owner")


def stall(path, minutes):
    """The holder's heartbeat stopped `minutes` ago: its lock now reads as stale."""
    with open(path) as f:
        data = json.load(f)
    data["timestamp"] = (datetime.now() - timedelta(minutes=minutes)).isoformat()
    with open(path, "w") as f:
        json.dump(data, f)


class Worker(threading.Thread):
    """A second worker: takes the lock on its own thread and holds it until told to stop."""

    def __init__(self):
        super().__init__(daemon=True)
        self.took = threading.Event()
        self.finish = threading.Event()
        self.got = None
        self.token = None

    def run(self):
        p = Plugin()
        self.got = p._acquire_lock(LOGGER)
        self.token = getattr(Plugin._LOCK_STATE, "token", None)
        self.took.set()
        self.finish.wait(10)
        p._release_lock(LOGGER)


def pause_after_read(monkeypatch, when, gap):
    """Run gap() right after a lock-file read for which when(result) is true, once."""
    real = Plugin._read_lock_file
    fired = []

    def read(lock_file):
        seen = real(lock_file)
        if not fired and when(seen):
            fired.append(True)
            gap()
        return seen

    monkeypatch.setattr(Plugin, "_read_lock_file", staticmethod(read))


def test_a_release_never_deletes_a_lock_taken_over_during_it(lock_file, monkeypatch):
    holder = Plugin()
    assert holder._acquire_lock(LOGGER)
    mine = owner(lock_file)
    stall(lock_file, STALE)
    other = Worker()
    me = threading.current_thread()

    def gap():  # between the release's owner check and its delete
        other.start()
        other.took.wait(0.5)

    pause_after_read(
        monkeypatch,
        lambda seen: threading.current_thread() is me and seen and seen[2] == mine,
        gap)
    holder._release_lock(LOGGER)

    assert other.took.wait(5)
    assert other.got is True
    assert os.path.exists(lock_file), "the release deleted the lock the other worker took"
    assert owner(lock_file) == other.token
    other.finish.set()
    other.join(5)
    assert not os.path.exists(lock_file)


def test_a_takeover_never_clobbers_or_drops_a_lock_renewed_during_it(lock_file, monkeypatch):
    holder = Plugin()
    assert holder._acquire_lock(LOGGER)
    mine = owner(lock_file)
    stall(lock_file, STALE)

    intruder = {"got": False}
    stop = threading.Event()

    def intrude():  # a third worker trying all along, to catch the file absent for a moment
        p = Plugin()
        while not stop.is_set():
            if p._acquire_one_lock(lock_file, "intruder", LOGGER):
                intruder["got"] = True
                return
            time.sleep(0.002)

    real_link = os.link

    def slow_link(src, dst):  # widen any window where the file is moved aside
        time.sleep(0.3)
        return real_link(src, dst)

    monkeypatch.setattr(plugin_module.os, "link", slow_link)
    renewer = threading.Thread(target=holder._refresh_lock_file, args=(lock_file, mine, LOGGER))
    taker = Worker()

    def gap():  # between the takeover's stale read and its write: the holder renews
        spy.start()
        renewer.start()
        renewer.join(0.5)

    pause_after_read(
        monkeypatch,
        lambda seen: threading.current_thread() is taker and seen and seen[1] >= STALE - 0.5,
        gap)
    spy = threading.Thread(target=intrude, daemon=True)
    taker.start()
    assert taker.took.wait(5)
    if renewer.is_alive() or renewer.ident is not None:
        renewer.join(5)
    time.sleep(0.05)
    stop.set()
    spy.join(5)

    assert intruder["got"] is False, "a third worker got the lock while another held it"
    holder_now = owner(lock_file)
    if taker.got:
        assert holder_now == taker.token, "the renewal overwrote the lock taken over before it"
    else:
        assert holder_now == mine
    assert [n for n in os.listdir(os.path.dirname(lock_file)) if ".stale." in n] == []
    taker.finish.set()
    taker.join(5)


def test_a_heartbeat_never_brings_back_a_released_lock(lock_file, monkeypatch):
    holder = Plugin()
    assert holder._acquire_lock(LOGGER)
    mine = owner(lock_file)
    beat = threading.Thread(target=holder._refresh_lock_file, args=(lock_file, mine, LOGGER))

    def gap():  # between the heartbeat's owner check and its write: the run ends
        released.start()
        released.join(0.5)

    pause_after_read(monkeypatch, lambda seen: threading.current_thread() is beat, gap)
    # _release_lock reads this thread's token; hand it to the releasing thread.
    token, heartbeat = Plugin._LOCK_STATE.token, Plugin._LOCK_STATE.heartbeat

    def release_with_token():
        Plugin._LOCK_STATE.token, Plugin._LOCK_STATE.heartbeat = token, heartbeat
        holder._release_lock(LOGGER)

    released = threading.Thread(target=release_with_token)
    beat.start()
    beat.join(5)
    released.join(5)
    Plugin._LOCK_STATE.token = Plugin._LOCK_STATE.heartbeat = None
    assert not os.path.exists(lock_file), "the heartbeat rewrote the lock after it was released"


def test_workers_in_separate_processes_never_hold_it_together(tmp_path):
    lock_path = str(tmp_path / "op.lock")
    log_path = str(tmp_path / "held.txt")
    ctx = multiprocessing.get_context("spawn")
    workers, rounds = 6, 25
    procs = [ctx.Process(target=contend, args=(lock_path, log_path, rounds, n))
             for n in range(workers)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(30)
    stuck = [proc for proc in procs if proc.is_alive()]
    for proc in stuck:
        proc.kill()
    assert [proc.exitcode for proc in procs] == [0] * workers, \
        "a worker never got the lock: a released lock was left behind"

    with open(log_path) as f:
        held = sorted(tuple(map(float, line.split())) for line in f)
    assert len(held) == workers * rounds
    for (_, prev_end), (start, _) in itertools.pairwise(held):
        assert start >= prev_end, "two processes held the lock at the same time"
    assert not os.path.exists(lock_path)


def test_the_guard_file_is_never_deleted(lock_file):
    # Unlinking a file that workers flock would let two of them lock different inodes
    # under one name. Take, renew, stale takeover and both kinds of release keep it.
    guard = lock_file + ".guard"
    holder = Plugin()
    assert holder._acquire_lock(LOGGER)
    inode = os.stat(guard).st_ino
    holder._refresh_lock_file(lock_file, owner(lock_file), LOGGER)
    stall(lock_file, STALE)
    taker = Worker()
    taker.start()
    assert taker.took.wait(5) and taker.got is True
    holder._release_lock(LOGGER)  # no longer the owner: leaves the taker's lock
    taker.finish.set()
    taker.join(5)
    assert not os.path.exists(lock_file)
    assert os.stat(guard).st_ino == inode


def test_a_guard_file_this_user_cannot_write_still_serializes(lock_file):
    # An action run as root through docker exec leaves a guard file the workers do not
    # own. The guard is never deleted, so if they could not use it every operation would
    # be refused from then on. A read-only open still takes the flock.
    guard = lock_file + ".guard"
    with open(guard, "w"):
        pass
    os.chmod(guard, 0o444)
    try:
        holder = Plugin()
        assert holder._acquire_lock(LOGGER)
        assert Plugin()._acquire_lock(LOGGER) is False
        holder._release_lock(LOGGER)
        assert not os.path.exists(lock_file)
        with Plugin._lock_guard(lock_file):
            other = Worker()
            other.start()
            assert not other.took.wait(0.3)  # held out while the guard is taken
        assert other.took.wait(5) and other.got is True
        other.finish.set()
        other.join(5)
    finally:
        os.chmod(guard, 0o644)


def test_new_lock_and_guard_files_are_readable_by_every_user(lock_file):
    holder = Plugin()
    assert holder._acquire_lock(LOGGER)
    try:
        for path in (lock_file, lock_file + ".guard"):
            assert os.stat(path).st_mode & 0o044 == 0o044, path
    finally:
        holder._release_lock(LOGGER)
