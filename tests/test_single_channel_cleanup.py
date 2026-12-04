"""A run scoped by Single Channel Match may delete only the channel it looked at.

Apply Stream Match ends by deleting channels that have no streams. It used to
reload the whole lineup for that step, so a run scoped to one channel that found
no stream went on to delete every empty channel in every Lineuparr group. After
Sync Channels, which creates channels without streams, that is all of them.
"""
import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin

LOGGER = logging.getLogger("test")
GROUPS = {"T: News": 1, "T: Movies": 2}
LINEUP = {"package": "T", "categories": {
    "News": [{"name": "CNN", "number": 1}, {"name": "Newsmax", "number": 2}],
    "Movies": [{"name": "Starz", "number": 3}, {"name": "Newsmax", "number": 4}],
}}


class _Query:
    """A queryset over the channel rows that honours the filters cleanup uses."""

    def __init__(self, table, rows):
        self.table, self.rows = table, rows

    def filter(self, **kw):
        tests = {
            "channel_group_id__in": lambda r, v: r["channel_group_id"] in v,
            "name__in": lambda r, v: r["name"] in v,
            "stream_count": lambda r, v: len(self.table.attached.get(r["id"], [])) == v,
        }
        return _Query(self.table, [r for r in self.rows
                                   if all(tests[k](r, v) for k, v in kw.items())])

    def annotate(self, **kw):
        return self

    def values(self, *fields):
        return [dict(r) for r in self.rows]

    def count(self):
        return len(self.rows)

    def delete(self):
        self.table.rows = [r for r in self.table.rows if r not in self.rows]


class _Channels:
    """Channel.objects and ChannelStream.objects over plain containers."""

    def __init__(self):
        self.attached = {}
        self.rows = [
            {"id": i, "name": entry["name"], "channel_group_id": GROUPS[f"T: {category}"]}
            for i, (category, entry) in enumerate(
                ((c, e) for c, entries in LINEUP["categories"].items() for e in entries), 1)
        ]

    def all(self):
        return _Query(self, self.rows)

    def filter(self, **kw):
        return self.all().filter(**kw)

    def names(self):
        return [r["name"] for r in self.rows]


@pytest.fixture
def channels(monkeypatch):
    channels = _Channels()
    streams = SimpleNamespace(
        filter=lambda channel_id: SimpleNamespace(
            delete=lambda: channels.attached.pop(channel_id, None)),
        create=lambda channel_id, stream_id, order:
            channels.attached.setdefault(channel_id, []).append(stream_id),
    )
    groups = SimpleNamespace(
        all=lambda: SimpleNamespace(
            values=lambda *f: [{"id": i, "name": n} for n, i in GROUPS.items()]),
        filter=lambda name__in: SimpleNamespace(
            values_list=lambda *a, **k: [GROUPS[n] for n in name__in]),
    )
    monkeypatch.setattr(plugin_module, "Channel", SimpleNamespace(objects=channels))
    monkeypatch.setattr(plugin_module, "ChannelStream", SimpleNamespace(objects=streams))
    monkeypatch.setattr(plugin_module, "ChannelGroup", SimpleNamespace(objects=groups))
    monkeypatch.setitem(sys.modules, "django.db.models", MagicMock())
    return channels


def _apply(monkeypatch, **settings):
    plugin = Plugin()
    monkeypatch.setattr(plugin, "_load_lineup", lambda settings, logger: LINEUP)
    monkeypatch.setattr(plugin, "_get_all_streams", lambda settings, logger: [
        {"id": 50, "name": "CNN", "_stream_stats": {}, "_m3u_priority": 999}])
    for name in ("_acquire_lock", "_release_lock", "_export_csv", "_write_html_report",
                 "_save_state"):
        monkeypatch.setattr(plugin, name, lambda *a, **k: True)
    result = plugin._do_apply_stream_match({"rate_limiting": "none", **settings}, LOGGER)
    assert result["status"] == "ok", result
    return result["message"]


def test_a_scoped_run_deletes_only_its_own_unmatched_channel(channels, monkeypatch):
    message = _apply(monkeypatch, single_channel_name="starz")
    assert channels.names() == ["CNN", "Newsmax", "Newsmax"]
    assert "Cleaned up 1 unmatched" in message


def test_a_scoped_run_covers_the_name_in_every_category(channels, monkeypatch):
    _apply(monkeypatch, single_channel_name="Newsmax")
    assert channels.names() == ["CNN", "Starz"]


def test_a_scoped_run_that_matches_deletes_nothing(channels, monkeypatch):
    _apply(monkeypatch, single_channel_name="CNN")
    assert channels.names() == ["CNN", "Newsmax", "Starz", "Newsmax"]
    assert channels.attached == {1: [50]}


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_a_whole_lineup_run_still_removes_every_empty_channel(channels, monkeypatch, blank):
    message = _apply(monkeypatch, single_channel_name=blank)
    assert channels.names() == ["CNN"]
    assert "Cleaned up 3 unmatched" in message


def test_preserve_existing_streams_still_skips_the_cleanup(channels, monkeypatch):
    _apply(monkeypatch, single_channel_name="Starz", preserve_existing_streams=True)
    assert len(channels.names()) == 4
