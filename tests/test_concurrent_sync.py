"""Two syncs running at once must not create every channel twice.

Dispatcharr 0.34 runs plugin actions in a pool of worker processes, so a second
Sync Channels (or Sync Channels during a Full Sync) runs beside the first, and
the busy guard in each process cannot see the other. Nothing in the database
stops two channels with the same name in the same group, so both runs missed in
get_or_create and both created the channel. Every later sync then failed on
those channels with "get() returned more than one Channel".

The fake table below keeps the gap a real get_or_create has between its lookup
and its insert, and the fake database gives the advisory lock and the
transaction the semantics PostgreSQL gives them.
"""
import logging
import sys
import threading
import time
import types
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin

LOGGER = logging.getLogger("test")
GROUPS = {"T: News": 1, "T: Sports": 2}
LINEUP = {"News": [{"name": "CNN", "number": 101}, {"name": "BBC News", "number": 102}],
          "Sports": [{"name": "ESPN", "number": 201}, {"name": "FS1", "number": 202}]}
NAMES = [e["name"] for entries in LINEUP.values() for e in entries]
LOOKUP_TO_INSERT_SECONDS = 0.05


class _Rows(list):
    def values(self, *fields):
        return _Rows({f: getattr(r, f) if not isinstance(r, dict) else r[f] for f in fields}
                     for r in self)

    def first(self):
        return self[0] if self else None


class _ChannelTable:
    """Channel.objects with get_or_create's real lookup-then-insert gap."""

    def __init__(self):
        self.rows = []
        self._mutex = threading.Lock()

    def get_or_create(self, name, channel_group_id, defaults):
        with self._mutex:
            found = [r for r in self.rows if (r.name, r.channel_group_id) == (name, channel_group_id)]
        if len(found) > 1:
            raise RuntimeError(f"get() returned more than one Channel -- it returned {len(found)}!")
        if found:
            return found[0], False
        time.sleep(LOOKUP_TO_INSERT_SECONDS)
        with self._mutex:
            row = SimpleNamespace(id=len(self.rows) + 1, name=name, channel_group_id=channel_group_id,
                                  channel_number=defaults.get("channel_number"))
            row.save = lambda update_fields: None
            self.rows.append(row)
        return row, True

    def filter(self, **kwargs):
        return _Rows()

    def copies(self):
        return Counter((r.name, r.channel_group_id) for r in self.rows)


class _Database:
    """PostgreSQL's advisory transaction lock and transaction scope, per thread."""

    def __init__(self, vendor="postgresql"):
        self.vendor = vendor
        self.events = []
        self._locks = {}
        self._mutex = threading.Lock()
        self._local = threading.local()

    def _held(self):
        if not hasattr(self._local, "held"):
            self._local.held, self._local.depth = [], 0
        return self._local.held

    @contextmanager
    def atomic(self):
        self._held()
        self._local.depth += 1
        self.events.append(("begin", threading.get_ident()))
        try:
            yield
        finally:
            self._local.depth -= 1
            if self._local.depth == 0:
                self.events.append(("commit", threading.get_ident()))
                while self._local.held:
                    self._local.held.pop().release()

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql, params):
        assert self._held() is not None and self._local.depth > 0, "advisory lock taken outside a transaction"
        assert sql == "SELECT pg_advisory_xact_lock(%s, %s)", sql
        self.events.append(("lock", tuple(params)))
        with self._mutex:
            lock = self._locks.setdefault(tuple(params), threading.Lock())
        lock.acquire()
        self._local.held.append(lock)


@pytest.fixture
def table(monkeypatch):
    table = _ChannelTable()
    monkeypatch.setattr(plugin_module, "Channel", SimpleNamespace(objects=table))
    groups = _Rows({"id": i, "name": n} for n, i in GROUPS.items())
    monkeypatch.setattr(plugin_module, "ChannelGroup",
                        SimpleNamespace(objects=SimpleNamespace(all=lambda: groups)))
    return table


@pytest.fixture
def database(monkeypatch):
    def install(vendor="postgresql"):
        db = _Database(vendor)
        monkeypatch.setattr(plugin_module, "transaction", SimpleNamespace(atomic=db.atomic))
        # The plugin imports connection when it needs it, from whatever module
        # is registered as django.db. Swap the whole module for the test, so
        # pytest puts the shared stand-in back exactly as it was.
        module = types.ModuleType("django.db")
        module.connection = db
        module.transaction = SimpleNamespace(atomic=db.atomic)
        monkeypatch.setitem(sys.modules, "django.db", module)
        return db
    return install


def _plugin(monkeypatch, start=None):
    plugin = Plugin()

    def load(settings, logger):
        if start is not None:
            start.wait(timeout=5)
        return {"package": "T", "categories": LINEUP}

    monkeypatch.setattr(plugin, "_load_lineup", load)
    monkeypatch.setattr(plugin, "_record_channels_created", lambda *a, **k: None)
    monkeypatch.setattr(plugin, "_enable_channels_in_profiles", lambda *a, **k: None)
    monkeypatch.setattr(plugin, "_trigger_frontend_refresh", lambda *a, **k: None)
    return plugin


def _sync(plugin, settings=None):
    return plugin._do_sync_channels({"rate_limiting": "none", **(settings or {})}, LOGGER)


def _two_syncs_at_once(monkeypatch):
    """Run two syncs the way two worker processes run them: two plugin instances, one start."""
    start = threading.Barrier(2)
    results = [None, None]

    def run(i):
        results[i] = _sync(_plugin(monkeypatch, start))

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "a sync never finished"
    return results


def _created(result):
    return int(result["message"].split(": ", 1)[1].split(" created")[0])


def test_two_syncs_at_once_create_each_channel_once(table, database, monkeypatch):
    database()
    first, second = _two_syncs_at_once(monkeypatch)

    duplicated = {key: n for key, n in table.copies().items() if n > 1}
    assert not duplicated, f"channels created more than once: {duplicated}"
    assert len(table.rows) == len(NAMES)
    assert _created(first) + _created(second) == len(NAMES)
    assert first["status"] == second["status"] == "ok"


def test_the_sync_after_them_finds_every_channel(table, database, monkeypatch):
    database()
    _two_syncs_at_once(monkeypatch)

    result = _sync(_plugin(monkeypatch))

    assert result["status"] == "ok", result
    assert "0 created" in result["message"] and "failed" not in result["message"]


def test_the_lock_is_taken_in_the_transaction_before_the_lookup(table, database, monkeypatch):
    db = database()
    _sync(_plugin(monkeypatch))

    kinds = [e[0] for e in db.events]
    assert kinds == ["begin", "lock", "commit"] * len(NAMES)
    locked = [e[1] for e in db.events if e[0] == "lock"]
    assert locked == [(Plugin.CHANNEL_CREATE_LOCK_KEY, GROUPS["T: News"])] * 2 + \
                     [(Plugin.CHANNEL_CREATE_LOCK_KEY, GROUPS["T: Sports"])] * 2


def test_the_lock_key_fits_postgresqls_integer_arguments():
    assert 0 < Plugin.CHANNEL_CREATE_LOCK_KEY < 2 ** 31


def test_without_postgresql_no_lock_is_asked_for(table, database, monkeypatch):
    db = database(vendor="sqlite")
    result = _sync(_plugin(monkeypatch))

    assert result["status"] == "ok", result
    assert len(table.rows) == len(NAMES)
    assert not [e for e in db.events if e[0] == "lock"]


def test_a_dry_run_takes_no_lock(table, database, monkeypatch):
    db = database()
    result = _sync(_plugin(monkeypatch), {"dry_run_mode": True})

    assert result["status"] == "ok", result
    assert not table.rows
    assert not db.events
