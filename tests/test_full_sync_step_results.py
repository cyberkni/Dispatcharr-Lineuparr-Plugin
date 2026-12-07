"""Full Sync reports a failed step instead of calling the run complete.

A failed group or channel step used to make Full Sync return None, which the
0.34 inline runner turns into a green "Finished.". A failed stream match was
logged and the run went on to EPG and logos, ending "Full Sync complete".
"""
import pytest

from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin, action_result, result_text

STEPS = ["_sync_groups", "_sync_channels", "_apply_stream_match",
         "_apply_epg_match", "_apply_logo_match"]


@pytest.fixture
def plugin(monkeypatch):
    monkeypatch.setattr(plugin_module, "send_websocket_update", lambda *a, **k: None)
    monkeypatch.setattr(plugin_module, "_EPG_AVAILABLE", True)
    monkeypatch.setattr(plugin_module, "_LOGO_AVAILABLE", True)
    p = Plugin()
    p.ran = []
    p.refreshed = 0
    monkeypatch.setattr(p, "_trigger_frontend_refresh",
                        lambda logger: setattr(p, "refreshed", p.refreshed + 1))
    p.results = {name: action_result("ok", f"{name} done") for name in STEPS}

    def stub(name):
        def step(settings, logger):
            p.ran.append(name)
            return p.results[name]
        return step

    for name in STEPS:
        monkeypatch.setattr(p, name, stub(name))
    return p


def run(p):
    return p._do_full_sync({"single_channel_name": "CNN"}, plugin_module.LOGGER)


def test_every_step_ok_is_complete(plugin):
    result = run(plugin)
    assert result["status"] == "ok"
    assert "complete" in result_text(result)
    assert plugin.ran == STEPS
    assert plugin.refreshed == 1


@pytest.mark.parametrize("failed", ["_sync_groups", "_sync_channels", "_apply_stream_match"])
def test_a_failed_building_step_stops_the_run_with_an_error(plugin, failed):
    plugin.results[failed] = action_result("error", "No streams found. Check M3U sources.")
    result = run(plugin)

    assert isinstance(result, dict), "None became a green 'Finished.' in the 0.34 banner"
    assert result["status"] == "error"
    assert "No streams found" in result_text(result)
    assert plugin.ran == STEPS[:STEPS.index(failed) + 1], "later steps must not run"
    assert plugin._suppress_refresh is False


@pytest.mark.parametrize("failed", ["_apply_epg_match", "_apply_logo_match"])
def test_a_failed_epg_or_logo_step_finishes_as_a_warning(plugin, failed):
    plugin.results[failed] = action_result("error", "Another operation is in progress.")
    result = run(plugin)

    assert result["status"] == "warning"
    assert "Another operation is in progress" in result_text(result)
    assert plugin.ran == STEPS
    assert plugin.refreshed == 1


def test_a_channel_step_warning_carries_to_the_final_result(plugin):
    plugin.results["_sync_channels"] = action_result("warning", "3 created, 1 failed")
    result = run(plugin)
    assert result["status"] == "warning"
    assert "1 failed" in result_text(result)
    assert plugin.ran == STEPS


def test_a_step_that_returns_nothing_counts_as_failed(plugin):
    plugin.results["_sync_groups"] = None
    result = run(plugin)
    assert result["status"] == "error"
    assert plugin.ran == ["_sync_groups"]


def test_an_unavailable_step_is_skipped_not_failed(plugin, monkeypatch):
    monkeypatch.setattr(plugin_module, "_EPG_AVAILABLE", False)
    result = run(plugin)
    assert result["status"] == "ok"
    assert "_apply_epg_match" not in plugin.ran


def test_the_steps_get_the_whole_lineup(plugin, monkeypatch):
    seen = []
    monkeypatch.setattr(plugin, "_sync_groups",
                        lambda settings, logger: seen.append(settings) or action_result("ok", "x"))
    run(plugin)
    assert seen[0]["single_channel_name"] == ""
