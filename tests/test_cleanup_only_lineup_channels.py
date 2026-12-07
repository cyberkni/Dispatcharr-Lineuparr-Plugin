"""The unmatched-channel cleanup deletes only channels the lineup defines.

Apply Stream Match ends by deleting channels left with no streams. It chose them
by group name alone, and Sync adopts a group that already has its name, so an
empty channel someone made by hand in such a group was deleted with the rest.
With the prefix set to none the groups are plain category names such as
"News", which may be the user's own groups.
"""
import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin

LOGGER = logging.getLogger("test-cleanup-scope")
GROUPS = {"T: News": 1, "T: Movies": 2, "News": 3, "Movies": 4, "Mine": 5, "T": 6}
LINEUP = {"package": "T", "categories": {
    "News": [{"name": "CNN", "number": 1}, {"name": "Newsmax", "number": 2}],
    "Movies": [{"name": "Starz", "number": 3}, {"name": "Newsmax", "number": 4}],
}}
SINGLE_GROUP_LINEUP = {"package": "T", "categories": {
    "All": [{"name": "CNN", "number": 1}, {"name": "Starz", "number": 3}],
}}


class _Query:
    """A queryset over channel rows that honours the lookups the stream match uses."""

    def __init__(self, table, rows):
        self.table, self.rows = table, list(rows)

    def filter(self, **kw):
        tests = {
            "channel_group_id__in": lambda r, v: r["channel_group_id"] in v,
            "name__in": lambda r, v: r["name"] in v,
            "stream_count": lambda r, v: len(self.table.attached.get(r["id"], [])) == v,
        }
        return _Query(self.table, [r for r in self.rows
                                   if all(tests[k](r, v) for k, v in kw.items())])

    def exclude(self, id__in):
        return _Query(self.table, [r for r in self.rows if r["id"] not in id__in])

    def annotate(self, **kw):
        return self

    def values(self, *fields):
        return [dict(r) for r in self.rows]

    def count(self):
        return len(self.rows)

    def delete(self):
        gone = {r["id"] for r in self.rows}
        self.table.rows = [r for r in self.table.rows if r["id"] not in gone]


class _Channels:
    """Channel.objects and ChannelStream.objects over plain lists."""

    def __init__(self):
        self.attached = {}
        self.rows = []

    def add(self, name, group):
        self.rows.append({"id": len(self.rows) + 1, "name": name, "channel_group_id": GROUPS[group]})

    def all(self):
        return _Query(self, self.rows)

    def filter(self, **kw):
        return self.all().filter(**kw)

    def left(self):
        by_id = {i: n for n, i in GROUPS.items()}
        return sorted((by_id[r["channel_group_id"]], r["name"]) for r in self.rows)


@pytest.fixture
def channels(monkeypatch):
    channels = _Channels()
    streams = SimpleNamespace(
        filter=lambda channel_id: SimpleNamespace(
            delete=lambda: channels.attached.pop(channel_id, None),
            values_list=lambda *f, **k: list(channels.attached.get(channel_id, []))),
        create=lambda channel_id, stream_id, order:
            channels.attached.setdefault(channel_id, []).append(stream_id),
    )
    groups = SimpleNamespace(
        all=lambda: SimpleNamespace(
            values=lambda *f: [{"id": i, "name": n} for n, i in GROUPS.items()]),
        filter=lambda name__in: SimpleNamespace(
            values_list=lambda *a, **k: [GROUPS[n] for n in name__in if n in GROUPS]),
    )
    monkeypatch.setattr(plugin_module, "Channel", SimpleNamespace(objects=channels))
    monkeypatch.setattr(plugin_module, "ChannelStream", SimpleNamespace(objects=streams))
    monkeypatch.setattr(plugin_module, "ChannelGroup", SimpleNamespace(objects=groups))
    monkeypatch.setitem(sys.modules, "django.db.models", MagicMock())
    return channels


def _synced(channels, lineup, prefix):
    """The channels Sync would have made: each lineup entry in its category's group."""
    plugin = Plugin()
    for category, entries in lineup["categories"].items():
        for entry in entries:
            channels.add(entry["name"], plugin._make_group_name(prefix, category))


def _apply(monkeypatch, lineup=LINEUP, **settings):
    plugin = Plugin()
    monkeypatch.setattr(plugin, "_load_lineup", lambda settings, logger: lineup)
    monkeypatch.setattr(plugin, "_get_all_streams", lambda settings, logger: [
        {"id": 50, "name": "CNN", "_stream_stats": {}, "_m3u_priority": 999}])
    for name in ("_acquire_lock", "_release_lock", "_export_csv", "_write_html_report",
                 "_save_state"):
        monkeypatch.setattr(plugin, name, lambda *a, **k: True)
    result = plugin._do_apply_stream_match({"rate_limiting": "none", **settings}, LOGGER)
    assert result["status"] == "ok", result
    return result["message"]


def test_an_empty_channel_of_your_own_in_a_lineup_group_is_kept(channels, monkeypatch, caplog):
    _synced(channels, LINEUP, "T")
    channels.add("My Local News", "T: News")
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        message = _apply(monkeypatch)
    assert channels.left() == [("T: News", "CNN"), ("T: News", "My Local News")]
    assert "Cleaned up 3 unmatched" in message
    assert "kept 1 channel(s) with no streams that this lineup does not name: My Local News" in caplog.text


def test_with_no_prefix_your_own_group_of_the_same_name_keeps_its_channels(channels, monkeypatch):
    _synced(channels, LINEUP, "")
    channels.add("My Local News", "News")
    channels.add("Classic Films", "Movies")
    message = _apply(monkeypatch, group_prefix="none")
    assert channels.left() == [("Movies", "Classic Films"), ("News", "CNN"), ("News", "My Local News")]
    assert "Cleaned up 3 unmatched" in message


def test_a_lineup_name_in_a_group_sync_does_not_put_it_in_is_kept(channels, monkeypatch):
    # Starz belongs to Movies; a Starz someone made in News is not the lineup's.
    _synced(channels, LINEUP, "T")
    channels.add("Starz", "T: News")
    _apply(monkeypatch)
    assert channels.left() == [("T: News", "CNN"), ("T: News", "Starz")]


def test_a_name_in_two_categories_is_removed_from_both_groups(channels, monkeypatch):
    _synced(channels, LINEUP, "T")
    _apply(monkeypatch)
    assert ("T: News", "Newsmax") not in channels.left()
    assert ("T: Movies", "Newsmax") not in channels.left()


def test_the_single_group_layout_keeps_your_own_channel_too(channels, monkeypatch):
    _synced(channels, SINGLE_GROUP_LINEUP, "T")
    channels.add("My Local News", "T")
    message = _apply(monkeypatch, lineup=SINGLE_GROUP_LINEUP)
    assert channels.left() == [("T", "CNN"), ("T", "My Local News")]
    assert "Cleaned up 1 unmatched" in message


def test_a_channel_of_your_own_in_another_group_is_untouched(channels, monkeypatch):
    _synced(channels, LINEUP, "T")
    channels.add("Elsewhere", "Mine")
    _apply(monkeypatch)
    assert ("Mine", "Elsewhere") in channels.left()


def test_preserve_existing_streams_still_skips_the_cleanup(channels, monkeypatch):
    _synced(channels, LINEUP, "T")
    channels.add("My Local News", "T: News")
    _apply(monkeypatch, preserve_existing_streams=True)
    assert len(channels.left()) == 5


def test_the_helper_returns_what_it_deleted_and_names_what_it_kept(channels, caplog):
    _synced(channels, LINEUP, "T")
    for i in range(22):
        channels.add(f"Own {i:02d}", "T: News")
    empty = channels.all().filter(stream_count=0)
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        deleted = Plugin()._delete_lineup_channels(empty, LINEUP, "T", LOGGER)
    assert deleted == 4
    assert [n for _, n in channels.left()] == [f"Own {i:02d}" for i in range(22)]
    assert "kept 22 channel(s)" in caplog.text
    assert "Own 19 and more" in caplog.text and "Own 20" not in caplog.text


def test_nothing_of_the_lineup_empty_deletes_nothing(channels, caplog):
    channels.add("My Local News", "T: News")
    empty = channels.all().filter(stream_count=0)
    with caplog.at_level(logging.INFO, logger=LOGGER.name):
        deleted = Plugin()._delete_lineup_channels(empty, LINEUP, "T", LOGGER)
    assert deleted == 0
    assert channels.left() == [("T: News", "My Local News")]
    assert "removed" not in caplog.text
