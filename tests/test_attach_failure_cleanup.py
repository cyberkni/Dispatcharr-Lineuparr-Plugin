"""A channel whose streams could not be attached must not be deleted as unmatched.

The streams are read once, when the run starts. An M3U refresh that deletes one
of them before its channel is reached makes the attach fail, and the attach is
all or nothing. A channel that had no streams yet was then still empty, so the
cleanup at the end of the same run deleted it, although it had matched and its
other streams were fine. The run reported it as matched, with status "ok".
"""
import contextlib
import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin

CNN, ESPN, STARZ = 1, 2, 3
LINEUP = {"package": "T", "categories": {"All TV": [
    {"name": "CNN", "number": 1}, {"name": "ESPN", "number": 2}, {"name": "Starz", "number": 3}]}}
STREAMS = {50: "CNN 4K", 51: "CNN FHD", 52: "CNN HD", 60: "ESPN HD"}


class _Database:
    """Channels, streams and links, with the foreign key and rollback that matter."""

    def __init__(self):
        self.channels = {CNN: "CNN", ESPN: "ESPN", STARZ: "Starz"}
        self.streams = set(STREAMS)
        self.links = []  # (channel id, stream id, order)
        self.broken = False
        self.creates = 0

    @contextlib.contextmanager
    def atomic(self):
        before = list(self.links)
        try:
            yield
        except Exception:
            self.links = before
            raise

    def attach(self, channel_id, stream_id, order):
        self.creates += 1
        if self.broken:
            raise RuntimeError("database gone")
        if stream_id not in self.streams:
            raise plugin_module.IntegrityError("violates foreign key constraint")
        self.links.append((channel_id, stream_id, order))

    def detach(self, channel_id):
        self.links = [link for link in self.links if link[0] != channel_id]

    def of(self, channel_id):
        return [(s, o) for c, s, o in self.links if c == channel_id]


class _ChannelQuery:
    def __init__(self, db, ids):
        self.db, self.ids = db, list(ids)

    def values(self, *fields):
        return [{"id": i, "name": self.db.channels[i], "channel_group_id": 9} for i in self.ids]

    def filter(self, **kw):
        if "stream_count" in kw:
            return _ChannelQuery(self.db, [i for i in self.ids if not self.db.of(i)])
        return self

    def annotate(self, **kw):
        return self

    def exclude(self, id__in):
        return _ChannelQuery(self.db, [i for i in self.ids if i not in id__in])

    def count(self):
        return len(self.ids)

    def delete(self):
        for i in self.ids:
            del self.db.channels[i]


@pytest.fixture
def db(monkeypatch):
    db = _Database()

    def links(channel_id):
        return SimpleNamespace(
            delete=lambda: db.detach(channel_id),
            values_list=lambda *f, **k: db.of(channel_id))

    def model(**objects):
        return SimpleNamespace(objects=SimpleNamespace(**objects))

    monkeypatch.setattr(plugin_module, "transaction", SimpleNamespace(atomic=db.atomic))
    monkeypatch.setattr(plugin_module, "ChannelStream", model(filter=links, create=db.attach))
    monkeypatch.setattr(plugin_module, "Channel", model(
        all=lambda: _ChannelQuery(db, db.channels),
        filter=lambda **kw: _ChannelQuery(db, db.channels)))
    monkeypatch.setattr(plugin_module, "Stream", model(filter=lambda id__in: SimpleNamespace(
        values_list=lambda *f, **k: [i for i in id__in if i in db.streams])))
    monkeypatch.setattr(plugin_module, "ChannelGroup", model(
        all=lambda: SimpleNamespace(values=lambda *f: [{"id": 9, "name": "T: All TV"}]),
        filter=lambda name__in: SimpleNamespace(values_list=lambda *f, **k: [9])))
    monkeypatch.setitem(sys.modules, "django.db.models", MagicMock())
    return db


@pytest.fixture
def apply(db, monkeypatch):
    """Run Apply Stream Match; returns (result, CSV rows by channel, CSV summary)."""
    def run(**settings):
        plugin = Plugin()
        csv = {}
        monkeypatch.setattr(plugin, "_load_lineup", lambda settings, logger: LINEUP)
        monkeypatch.setattr(plugin, "_get_all_streams", lambda settings, logger: [
            {"id": i, "name": n, "_stream_stats": {}, "_m3u_priority": 999}
            for i, n in STREAMS.items()])
        monkeypatch.setattr(plugin, "_export_csv", lambda name, rows, *a, **k: csv.update(
            rows={r["Channel"]: r for r in rows}, summary=dict(k["summary"])))
        for name in ("_acquire_lock", "_release_lock", "_write_html_report", "_save_state"):
            monkeypatch.setattr(plugin, name, lambda *a, **k: True)
        result = plugin._do_apply_stream_match(
            {"rate_limiting": "none", **settings}, logging.getLogger("test"))
        return result, csv["rows"], csv["summary"]
    return run


@pytest.mark.parametrize("preserve", [False, True])
def test_the_streams_that_still_exist_are_attached(db, apply, preserve):
    db.streams.remove(50)
    result, rows, summary = apply(preserve_existing_streams=preserve)
    assert db.of(CNN) == [(51, 0), (52, 1)], "the rest, in quality order, without a gap"
    assert rows["CNN"]["Streams Attached"] == 2
    assert summary["Streams attached"] == 3
    assert summary["Channels whose streams could not be attached"] == 0
    assert result["status"] == "ok"


def test_preserve_mode_appends_after_the_streams_already_there(db, apply):
    db.links = [(CNN, 52, 4)]
    db.streams.remove(50)
    apply(preserve_existing_streams=True)
    assert db.of(CNN) == [(52, 4), (51, 5)]


def test_a_matched_channel_that_lost_every_stream_is_kept_and_reported(db, apply):
    db.streams -= {50, 51, 52}
    result, rows, summary = apply()
    assert set(db.channels) == {CNN, ESPN}, "CNN matched, only Starz did not"
    assert rows["CNN"]["Streams Attached"] == 0
    assert summary["Channels whose streams could not be attached"] == 1
    assert result["status"] == "warning"
    assert "Could not attach streams to 1 matched channel(s)" in result["message"]


def test_a_failure_that_is_not_a_missing_stream_is_not_retried(db, apply):
    db.links = [(ESPN, 60, 0)]
    db.broken = True
    result, _, summary = apply()
    assert db.creates == 2, "one attempt for CNN and one for ESPN"
    assert db.of(ESPN) == [(60, 0)], "the old list survives the failed replace"
    assert set(db.channels) == {CNN, ESPN}
    assert summary["Streams attached"] == 0
    assert result["status"] == "error"
    assert "Could not attach streams to 2 matched channel(s)" in result["error"]


def test_an_unrelated_failure_is_not_retried_when_a_stream_is_also_gone(db, apply, caplog):
    # The database fails for another reason while a stream has also been
    # deleted: the missing stream did not cause the failure, so it must not
    # trigger the retry or be logged as the cause.
    db.streams.remove(50)
    db.broken = True
    with caplog.at_level(logging.WARNING):
        result, _, summary = apply()
    assert db.creates == 2, "one attempt for CNN and one for ESPN, no retry"
    assert "were deleted during the run" not in caplog.text
    assert set(db.channels) == {CNN, ESPN}
    assert summary["Channels whose streams could not be attached"] == 2
    assert result["status"] == "error"


def test_the_retry_logs_the_original_error(db, apply, caplog):
    db.streams.remove(50)
    with caplog.at_level(logging.WARNING):
        apply()
    assert "attaching the other 2 (violates foreign key constraint)" in caplog.text


def test_a_clean_run_is_unchanged(db, apply):
    result, _, _ = apply()
    assert db.of(CNN) == [(50, 0), (51, 1), (52, 2)]
    assert db.of(ESPN) == [(60, 0)]
    assert set(db.channels) == {CNN, ESPN}, "an unmatched channel is still cleaned up"
    assert result == {"status": "ok", "message": (
        "Stream matching: 2 channels matched, 1 unmatched, 4 streams attached. "
        "Cleaned up 1 unmatched channels. CSV exported.")}
