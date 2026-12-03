"""Swallowed exceptions must leave a trace, and a corrupt lock must not wedge the plugin.

Three groups, one file:

1. LOCK. `_acquire_one_lock` parsed the existing lock file before it reached the stale-lock
   branch. A lock file that was not JSON, or had no usable timestamp, raised there, a broad
   `except Exception` turned it into "Failed to acquire lock", and the file was never replaced,
   so every later run was refused until someone deleted it by hand.
2. ETA. Six "started" handlers each wrapped `_load_lineup` in `except Exception` and fell back to
   "ETA unknown", discarding the one place a bad lineup first shows up. They now share
   `_estimate_lineup_run`, which logs why.
3. DEBUG TRAIL. Handlers that must not raise (usage report, storage diagnostics, settings
   dropdown discovery, EPG name lookups) still do not raise, but now say what they swallowed.
"""
import json
import logging
import os
from datetime import datetime, timedelta

import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import ETA_UNKNOWN, Plugin, PluginConfig
from tests.storage_helpers import Log


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _stamp(minutes_ago):
    return json.dumps({"timestamp": (datetime.now() - timedelta(minutes=minutes_ago)).isoformat()})


def _lock_is_fresh(path):
    """True when the file now holds a valid, just-written lock."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    age = datetime.now() - datetime.fromisoformat(data["timestamp"])
    return age < timedelta(seconds=30)


# --------------------------------------------------------------------------- #
# 1. Lock
# --------------------------------------------------------------------------- #
class TestLock:
    @pytest.mark.parametrize("content", [
        "",                                      # truncated by a crash mid-write
        "{not json",                             # corrupt
        "[]",                                    # valid JSON, not an object
        "{}",                                    # no timestamp
        '{"timestamp": "yesterday-ish"}',        # not an ISO timestamp
        '{"timestamp": 12345}',                  # wrong type
        '{"timestamp": "2020-01-01T00:00:00+00:00"}',  # timezone-aware against a naive now()
    ])
    def test_an_unreadable_lock_is_overridden_not_obeyed_forever(self, tmp_path, content):
        lock = str(tmp_path / "op.lock")
        _write(lock, content)
        log = Log()

        assert Plugin()._acquire_one_lock(lock, log) is True, "a corrupt lock wedged the plugin"
        assert _lock_is_fresh(lock), "the corrupt lock file was not replaced"
        assert any("unreadable" in str(w) and lock in str(w) for w in log.warnings), \
            "overriding a corrupt lock must be visible in the log"

    def test_a_fresh_lock_still_refuses(self, tmp_path):
        lock = str(tmp_path / "op.lock")
        _write(lock, _stamp(1))
        log = Log()

        assert Plugin()._acquire_one_lock(lock, log) is False
        assert any("Operation locked" in str(w) for w in log.warnings)

    def test_a_stale_lock_is_overridden(self, tmp_path):
        lock = str(tmp_path / "op.lock")
        _write(lock, _stamp(PluginConfig.OPERATION_LOCK_TIMEOUT_MINUTES + 5))
        log = Log()

        assert Plugin()._acquire_one_lock(lock, log) is True
        assert any("Stale lock" in str(w) for w in log.warnings)
        assert _lock_is_fresh(lock)

    def test_no_lock_file_is_simply_taken(self, tmp_path):
        lock = str(tmp_path / "sub" / "op.lock")
        log = Log()

        assert Plugin()._acquire_one_lock(lock, log) is True
        assert _lock_is_fresh(lock)
        assert not log.warnings

    def test_a_real_io_error_fails_closed_and_is_logged(self, tmp_path):
        """A directory where the lock file should be is an OSError, not a corrupt lock:
        it must NOT be treated as stale (we could not read who holds it)."""
        lock = tmp_path / "op.lock"
        lock.mkdir()
        log = Log()

        assert Plugin()._acquire_one_lock(str(lock), log) is False
        assert any("Failed to acquire lock" in str(e) for e in log.errors)
        assert lock.is_dir(), "the unreadable path must be left alone"


# --------------------------------------------------------------------------- #
# 2. ETA helper
# --------------------------------------------------------------------------- #
class TestEstimateLineupRun:
    def _plugin(self, monkeypatch, lineup=None, raises=None):
        p = Plugin()

        def fake_load(settings, logger):
            if raises is not None:
                raise raises
            return lineup
        monkeypatch.setattr(p, "_load_lineup", fake_load)
        return p

    def test_counts_channels_and_categories_and_formats_the_eta(self, monkeypatch):
        p = self._plugin(monkeypatch, {"categories": {"a": [1, 2], "b": [3]}})
        # 3 channels * 10s + 2 categories * 1s = 32s
        assert p._estimate_lineup_run({}, Log(), 10, per_category_seconds=1) == (3, 2, "32s")

    def test_an_empty_lineup_is_zero_not_unknown(self, monkeypatch):
        p = self._plugin(monkeypatch, {"categories": {}})
        assert p._estimate_lineup_run({}, Log(), 10) == (0, 0, "0s")

    @pytest.mark.parametrize("exc", [
        FileNotFoundError("Lineup file not found: x_lineup.json"),
        ValueError("Lineup file path escapes plugin directory: ../x"),
        json.JSONDecodeError("Expecting value", "", 0),
        KeyError("categories"),
        TypeError("expected str, bytes or os.PathLike object, not NoneType"),
    ])
    def test_bad_lineup_input_degrades_to_unknown_and_says_why(self, monkeypatch, exc):
        log = Log()
        p = self._plugin(monkeypatch, raises=exc)

        assert p._estimate_lineup_run({}, log, 10) == (0, 0, ETA_UNKNOWN)
        assert len(log.warnings) == 1, "a swallowed lineup error must leave exactly one warning"
        assert type(exc).__name__ in str(log.warnings[0])

    def test_an_unexpected_error_is_not_swallowed(self, monkeypatch):
        """A bug in lineup handling is not "bad input": it must reach run()'s logger.exception."""
        p = self._plugin(monkeypatch, raises=RuntimeError("bug"))
        with pytest.raises(RuntimeError):
            p._estimate_lineup_run({}, Log(), 10)


class TestStartedMessages:
    """The six callers still answer sensibly, and still start the action, when the ETA fails."""

    @pytest.fixture
    def plugin(self, monkeypatch):
        p = Plugin()
        monkeypatch.setattr(p, "_runs_nested", lambda: False)
        monkeypatch.setattr(p, "_start_operation", lambda *a, **k: None)
        monkeypatch.setattr(plugin_module, "_EPG_AVAILABLE", True)
        monkeypatch.setattr(plugin_module, "_LOGO_AVAILABLE", True)
        return p

    @pytest.mark.parametrize("method", [
        "_apply_stream_match", "_apply_epg_match", "_apply_logo_match",
        "_sync_channels", "_preview_stream_match", "_full_sync",
    ])
    def test_a_missing_lineup_still_starts_with_an_unknown_eta_and_a_warning(
            self, plugin, monkeypatch, method):
        monkeypatch.setattr(plugin, "_load_lineup",
                            lambda s, l: (_ for _ in ()).throw(FileNotFoundError("Lineup file not found: x")))
        log = Log()

        result = getattr(plugin, method)({}, log)

        assert result["status"] == "ok" and result["background"] is True
        assert any("FileNotFoundError" in str(w) for w in log.warnings), \
            f"{method} swallowed the lineup error without a trace"
        if method == "_full_sync":
            assert "ETA" not in result["message"]
        else:
            assert f"ETA: ~{ETA_UNKNOWN}" in result["message"]
            assert " 0 " in result["message"] or "0 channels" in result["message"]

    @pytest.mark.parametrize("method", [
        "_apply_stream_match", "_apply_epg_match", "_apply_logo_match", "_sync_channels", "_full_sync",
    ])
    def test_a_good_lineup_reports_a_real_eta(self, plugin, monkeypatch, method):
        monkeypatch.setattr(plugin, "_load_lineup",
                            lambda s, l: {"categories": {"a": list(range(50)), "b": list(range(50))}})
        log = Log()

        result = getattr(plugin, method)({}, log)

        assert "ETA: ~" in result["message"] and ETA_UNKNOWN not in result["message"]
        assert "100 channels" in result["message"]
        assert not log.warnings

    def test_full_sync_eta_sums_every_step_and_the_group_cost(self, plugin, monkeypatch):
        monkeypatch.setattr(plugin, "_load_lineup", lambda s, l: {"categories": {"a": [1, 2, 3, 4]}})
        per_channel = (PluginConfig.ESTIMATED_SECONDS_PER_CHANNEL_SYNC
                       + PluginConfig.ESTIMATED_SECONDS_PER_STREAM_MATCH
                       + PluginConfig.ESTIMATED_SECONDS_PER_EPG_MATCH
                       + PluginConfig.ESTIMATED_SECONDS_PER_LOGO_MATCH)
        expected = plugin_module.ProgressTracker._format_eta_static(4 * per_channel + 1 * 0.02)

        msg = plugin._full_sync({}, Log())["message"]

        assert f"ETA: ~{expected} (1 groups, 4 channels)." in msg


# --------------------------------------------------------------------------- #
# 3. Debug trail for handlers that must not raise
# --------------------------------------------------------------------------- #
class TestDebugTrail:
    def test_report_usage_never_raises_but_says_why(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("usage backend down")
        monkeypatch.setattr(plugin_module.USAGE, "report", boom)
        log = Log()

        Plugin()._report_usage({}, log)

        assert any("RuntimeError" in str(d) and "usage backend down" in str(d) for d in log.debugs)

    def test_run_survives_a_failing_storage_check_and_logs_it(self, monkeypatch):
        def boom(*a, **k):
            raise OSError("disk gone")
        monkeypatch.setattr(plugin_module.storage, "check_context", boom)
        log = Log()
        log.exception = log.error  # run()'s outer net, not reached here
        p = Plugin()

        result = p.run("no_such_action", {}, {"logger": log, "settings": {}})

        assert result["status"] == "error" and "Unknown action" in result["error"], \
            "a failing diagnostic must not change the action's outcome"
        assert any("OSError" in str(d) and "disk gone" in str(d) for d in log.debugs)

    def test_refresh_epg_source_names_failure_is_logged(self, monkeypatch):
        monkeypatch.setattr(plugin_module, "_EPG_AVAILABLE", True)
        monkeypatch.setattr(plugin_module.EPGSource.objects, "filter",
                            lambda **k: (_ for _ in ()).throw(RuntimeError("db down")))
        monkeypatch.setitem(__import__("sys").modules, "apps.epg.tasks",
                            type("M", (), {"refresh_epg_data": type("T", (), {"delay": staticmethod(lambda sid: None)})})())
        log = Log()

        assert Plugin()._refresh_epg_sources([1], log) == 1, "names are cosmetic: the refresh must still run"
        assert any("RuntimeError" in str(d) and "db down" in str(d) for d in log.debugs)

    def test_describe_epg_sources_failure_is_logged_and_falls_back(self, monkeypatch, caplog):
        monkeypatch.setattr(plugin_module, "_EPG_AVAILABLE", True)
        monkeypatch.setattr(plugin_module.EPGSource.objects, "all",
                            lambda: (_ for _ in ()).throw(RuntimeError("db down")))
        p = Plugin()
        monkeypatch.setattr(p, "_parse_source_filter", lambda v: ([], True))

        with caplog.at_level(logging.DEBUG, logger="plugins.lineuparr"):
            text = p._describe_epg_sources({"epg_sources": ""})

        assert text == "(all sources)"
        assert any("RuntimeError" in r.getMessage() and "db down" in r.getMessage() for r in caplog.records)

    def test_settings_dropdown_discovery_failure_is_logged(self, monkeypatch, caplog):
        monkeypatch.setattr(plugin_module.M3UAccount.objects, "filter",
                            lambda **k: (_ for _ in ()).throw(RuntimeError("m3u table missing")))
        monkeypatch.setattr(plugin_module.ChannelProfile.objects, "all",
                            lambda: (_ for _ in ()).throw(RuntimeError("profile table missing")))

        with caplog.at_level(logging.DEBUG, logger="plugins.lineuparr"):
            fields = Plugin().fields

        assert fields, "the form must still render"
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "m3u table missing" in text and "profile table missing" in text
