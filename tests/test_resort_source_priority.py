"""Re-sort Streams by Quality keeps the M3U source priority Apply Stream Match used.

Apply Stream Match orders a channel's streams by (quality, source priority), or
by (source priority, quality) with Order Matched Streams by Quality off. The
re-sort rebuilt each stream with priority 999, so with quality ordering off it
threw the source order away and sorted by quality alone.
"""
import json
import logging
import os
from datetime import datetime
from types import SimpleNamespace

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin

LOGGER = logging.getLogger("test")
PRIMARY, BACKUP = 11, 22  # M3U account ids; PRIMARY is listed first in M3U Sources


def stream(name, account, height=0):
    return SimpleNamespace(name=name, m3u_account_id=account,
                           stream_stats={"height": height} if height else None)


class Rows:
    """ChannelStream rows for one channel, in attach order, with their order column."""

    def __init__(self, streams):
        self.rows = [SimpleNamespace(id=100 + i, order=i, stream=s) for i, s in enumerate(streams)]

    def all(self):
        return list(reversed(self.rows))  # the prefetch order is not the attach order

    def names_in_order(self):
        return [r.stream.name for r in sorted(self.rows, key=lambda r: r.order)]


@pytest.fixture
def db(monkeypatch, tmp_path):
    lock = str(tmp_path / "op.lock")
    monkeypatch.setattr(plugin_module.storage, "operation_lock_files", lambda cfg: [lock])
    state = SimpleNamespace(channels=[], lock=lock)

    def cs_filter(id):
        row = next(r for ch in state.channels for r in ch.channelstream_set.rows if r.id == id)
        return SimpleNamespace(update=lambda order: setattr(row, "order", order))

    monkeypatch.setattr(plugin_module, "ChannelGroup", SimpleNamespace(objects=SimpleNamespace(
        filter=lambda name__in: SimpleNamespace(values_list=lambda *a, **k: [1]))))
    monkeypatch.setattr(plugin_module, "Channel", SimpleNamespace(objects=SimpleNamespace(
        filter=lambda channel_group_id__in: SimpleNamespace(
            prefetch_related=lambda *a: list(state.channels)))))
    monkeypatch.setattr(plugin_module, "ChannelStream",
                        SimpleNamespace(objects=SimpleNamespace(filter=cs_filter)))
    return state


def resort(db, prioritize_quality, sources="Primary,Backup"):
    p = Plugin()
    p._load_lineup = lambda s, l: {"categories": {"News": []}}
    p._get_group_prefix = lambda s, l: "T"
    p._resolve_m3u_sources = lambda s, l: (
        [PRIMARY, BACKUP], {PRIMARY: 0, BACKUP: 1} if sources else {}, [])
    return p._resort_streams({"prioritize_quality": prioritize_quality}, LOGGER)


def add_channel(db, streams):
    rows = Rows(streams)
    db.channels.append(SimpleNamespace(channelstream_set=rows))
    return rows


def test_source_first_order_survives_a_resort(db):
    # Apply Stream Match with quality ordering off: the primary source's HD first.
    rows = add_channel(db, [stream("ESPN HD", PRIMARY), stream("ESPN FHD", BACKUP)])
    result = resort(db, prioritize_quality=False)
    assert rows.names_in_order() == ["ESPN HD", "ESPN FHD"]
    assert result["status"] == "ok"


def test_source_breaks_a_quality_tie(db):
    rows = add_channel(db, [stream("A HD", BACKUP), stream("B HD", PRIMARY)])
    resort(db, prioritize_quality=True)
    assert rows.names_in_order() == ["B HD", "A HD"]


def test_new_probe_data_still_reorders_by_quality(db):
    rows = add_channel(db, [stream("CNN", PRIMARY, height=480), stream("CNN", BACKUP, height=2160)])
    resort(db, prioritize_quality=True)
    assert [r.stream.m3u_account_id for r in sorted(rows.rows, key=lambda r: r.order)] == [BACKUP, PRIMARY]


def test_the_current_order_is_read_from_the_order_column(db):
    rows = add_channel(db, [stream("X HD", PRIMARY), stream("Y HD", PRIMARY)])
    result = resort(db, prioritize_quality=True)
    assert rows.names_in_order() == ["X HD", "Y HD"]
    assert "already in optimal order" in result["message"]


def test_it_waits_for_another_operation(db):
    rows = add_channel(db, [stream("ESPN SD", PRIMARY), stream("ESPN 4K", PRIMARY)])
    with open(db.lock, "w") as f:
        json.dump({"timestamp": datetime.now().isoformat(), "action": "lineuparr"}, f)
    result = resort(db, prioritize_quality=True)
    assert result["status"] == "error"
    assert rows.names_in_order() == ["ESPN SD", "ESPN 4K"]


def test_the_lock_is_released_afterwards(db):
    add_channel(db, [stream("ESPN SD", PRIMARY), stream("ESPN 4K", PRIMARY)])
    resort(db, prioritize_quality=True)
    assert not os.path.exists(db.lock)
