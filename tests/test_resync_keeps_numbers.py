"""A repeated sync must not renumber the channels the last one created.

In the auto and specific numbering modes the assigner counts every existing
channel number as taken. That includes the numbers this plugin handed out on
the previous run, so drawing a fresh number for a channel that already exists
always moved it: a second sync with nothing changed renumbered every channel in
the lineup, and "Auto-assign after highest" climbed further on every run. The
setting describes "how each new channel gets its number".
"""
import logging
from types import SimpleNamespace

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin

LOGGER = logging.getLogger("test")
GROUP_ID = 1
SPECIFIC = {"channel_numbering": "specific", "starting_channel_number": "1000"}
KEEPING_MODES = [{"channel_numbering": "auto_next"}, {"channel_numbering": "auto_highest"}, SPECIFIC]
_mode_id = lambda s: s["channel_numbering"]


class _Rows(list):
    def values(self, *fields):
        return _Rows({f: getattr(r, f) for f in fields} for r in self)

    def first(self):
        return self[0] if self else None

    def values_list(self, field, flat):
        return [getattr(r, field) for r in self]


class _ChannelTable:
    """The part of Channel.objects that channel sync uses, over a list."""

    def __init__(self):
        self.rows = []

    def add(self, name, number, group_id=GROUP_ID):
        # Dispatcharr stores the number in a FloatField.
        row = SimpleNamespace(id=len(self.rows) + 1, name=name, channel_group_id=group_id,
                              channel_number=None if number is None else float(number))
        row.save = lambda update_fields: None
        self.rows.append(row)
        return row

    def all(self):
        return _Rows(self.rows)

    def values_list(self, field, flat):
        return self.all().values_list(field, flat)

    def filter(self, name=None, channel_group_id=None, channel_group_id__in=None):
        groups = channel_group_id__in if channel_group_id is None else [channel_group_id]
        return _Rows(r for r in self.rows
                     if r.channel_group_id in groups and name in (None, r.name))

    def get_or_create(self, name, channel_group_id, defaults):
        for row in self.rows:
            if (row.name, row.channel_group_id) == (name, channel_group_id):
                return row, False
        return self.add(name, defaults.get("channel_number"), channel_group_id), True

    def numbers(self):
        return {r.name: r.channel_number for r in self.rows}


@pytest.fixture
def table(monkeypatch):
    table = _ChannelTable()
    monkeypatch.setattr(plugin_module, "Channel", SimpleNamespace(objects=table))
    groups = _Rows([SimpleNamespace(id=GROUP_ID, name="T: News")])
    monkeypatch.setattr(plugin_module, "ChannelGroup",
                        SimpleNamespace(objects=SimpleNamespace(all=lambda: groups)))
    return table


@pytest.fixture
def plugin(monkeypatch):
    plugin = Plugin()
    plugin.lineup = [{"name": "A", "number": 101}, {"name": "B", "number": 102},
                     {"name": "C", "number": 103}]
    monkeypatch.setattr(plugin, "_load_lineup", lambda settings, logger: {
        "package": "T", "categories": {"News": plugin.lineup}})
    monkeypatch.setattr(plugin, "_record_channels_created", lambda *a, **k: None)
    monkeypatch.setattr(plugin, "_export_csv", lambda *a, **k: None)
    monkeypatch.setattr(plugin, "_write_html_report", lambda *a, **k: None)
    return plugin


def _sync(plugin, settings):
    result = plugin._do_sync_channels({"rate_limiting": "none", **settings}, LOGGER)
    assert result["status"] == "ok", result
    return result["message"]


@pytest.mark.parametrize("settings", KEEPING_MODES, ids=_mode_id)
def test_a_second_sync_moves_nothing(plugin, table, settings):
    table.add("Mine", 5, group_id=99)
    _sync(plugin, settings)
    first = table.numbers()
    assert "0 created, 0 updated, 3 unchanged" in _sync(plugin, settings)
    assert table.numbers() == first


@pytest.mark.parametrize("settings,expected", [
    (KEEPING_MODES[0], 3), (KEEPING_MODES[1], 8), (SPECIFIC, 1000),
], ids=["auto_next", "auto_highest", "specific"])
def test_only_the_new_channel_draws_a_number(plugin, table, settings, expected):
    """A lineup update inserts a channel first; the others stay where they are."""
    table.add("A", 1)
    table.add("B", 2)
    table.add("C", 7)
    plugin.lineup.insert(0, {"name": "New", "number": 100})
    _sync(plugin, settings)
    assert table.numbers() == {"A": 1, "B": 2, "C": 7, "New": expected}


@pytest.mark.parametrize("settings", KEEPING_MODES, ids=_mode_id)
def test_a_channel_without_a_number_still_gets_one(plugin, table, settings):
    table.add("A", None)
    _sync(plugin, settings)
    assert None not in table.numbers().values()


def test_a_name_listed_twice_is_one_channel_with_one_number(plugin, table):
    plugin.lineup.append({"name": "A", "number": 104})
    _sync(plugin, KEEPING_MODES[0])
    assert table.numbers() == {"A": 1, "B": 2, "C": 3}


def test_the_lineup_mode_still_follows_the_file(plugin, table):
    """The default mode is unchanged: the file decides, also for old channels."""
    table.add("A", 7)
    _sync(plugin, {"channel_numbering": "lineup"})
    assert table.numbers() == {"A": 101, "B": 102, "C": 103}


@pytest.mark.parametrize("settings", KEEPING_MODES, ids=_mode_id)
def test_preview_and_dry_run_agree_with_the_sync(plugin, table, settings):
    _sync(plugin, settings)
    assert "3 unchanged" in _sync(plugin, {**settings, "dry_run_mode": True})
    rows = plugin._preview_channels(settings, LOGGER)["data"]
    assert [r["Status"] for r in rows] == ["Exists"] * 3
    assert all(isinstance(r["Number"], int) for r in rows), rows
