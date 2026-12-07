"""Which tv-logos folder Assign Logos reads for each lineup's country.

The country code comes from the lineup file name (UK_Freeview_lineup.json gives
UK), and COUNTRY_DIR_MAP turns it into a folder of the tv-logos repository on
GitHub. The map had GB but not UK, and no NL, so all five UK lineups and both
Dutch ones skipped the tv-logos step, although tv-logos has 742 UK logos
(*-uk.png) and 155 Dutch ones (*-nl.png).
"""
import glob
import logging
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from Lineuparr import logo_matcher
from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin, PluginConfig

LOGGER = logging.getLogger("test_logo_country_map")

# Folders of github.com/tv-logo/tv-logos/countries, checked 2026-12-07, for the
# country of every lineup this plugin ships. None: tv-logos has no such folder.
TV_LOGOS_FOLDERS = {
    "US": "united-states", "CA": "canada", "AU": "australia", "FR": "france",
    "ES": "spain", "UK": "united-kingdom", "NL": "netherlands",
    "DO": None, "PE": None, "QA": None, "TZ": None,
}


def _shipped_countries():
    folder = os.path.dirname(plugin_module.__file__)
    codes = set()
    for path in glob.glob(os.path.join(folder, "*_lineup.json")):
        cc, _ = Plugin.__new__(Plugin)._parse_lineup_filename(os.path.basename(path))
        if cc:
            codes.add(cc)
    return codes


def test_every_shipped_lineup_country_has_a_known_tv_logos_answer():
    # A new lineup country must be looked up in tv-logos and added above.
    assert _shipped_countries() <= set(TV_LOGOS_FOLDERS)


@pytest.mark.parametrize("cc", sorted(TV_LOGOS_FOLDERS))
def test_each_shipped_country_maps_to_its_tv_logos_folder(cc):
    assert PluginConfig.COUNTRY_DIR_MAP.get(cc) == TV_LOGOS_FOLDERS[cc]


def test_gb_still_maps_for_lineups_named_that_way():
    assert PluginConfig.COUNTRY_DIR_MAP["GB"] == "united-kingdom"


def _run_logo_match(monkeypatch, lineup_file, channel_name, files):
    """Run the real Assign Logos with the database and GitHub replaced."""
    fetched = []

    def fake_fetch(repo, branch, country_dir):
        fetched.append(country_dir)
        return files

    monkeypatch.setattr(logo_matcher, "fetch_tv_logos_filelist", fake_fetch)
    group = {"id": 7, "name": "LT News"}
    channel = SimpleNamespace(name=channel_name, channel_group_id=7, logo_id=None,
                              epg_data=None, logo=None)
    created = []

    def create_logo(name, url):
        logo = SimpleNamespace(name=name, url=url)
        created.append(logo)
        return logo

    channel_model = MagicMock()
    channel_model.objects.select_related.return_value.filter.return_value = [channel]
    group_model = MagicMock()
    group_model.objects.all.return_value.values.return_value = [group]
    logo_model = MagicMock()
    logo_model.objects.all.return_value = []
    logo_model.objects.create.side_effect = create_logo
    monkeypatch.setattr(plugin_module, "Channel", channel_model)
    monkeypatch.setattr(plugin_module, "ChannelGroup", group_model)
    monkeypatch.setattr(plugin_module, "Logo", logo_model)
    monkeypatch.setattr(plugin_module, "ProgressTracker", MagicMock())

    p = Plugin.__new__(Plugin)
    p.__init__()
    monkeypatch.setattr(p, "_acquire_lock", lambda logger: True)
    monkeypatch.setattr(p, "_release_lock", lambda logger: None)
    monkeypatch.setattr(p, "_trigger_frontend_refresh", lambda logger: None)
    monkeypatch.setattr(p, "_load_filtered_lineup",
                        lambda settings, logger: {"categories": {"News": [{"name": channel_name}]}})
    monkeypatch.setattr(p, "_get_group_prefix", lambda settings, lineup: "LT")
    monkeypatch.setattr(p, "_make_group_name", lambda prefix, category: f"{prefix} {category}")
    result = p._do_apply_logo_match({"lineup_file": lineup_file}, LOGGER)
    return result, fetched, channel, created


@pytest.mark.parametrize("lineup_file,channel_name,folder,filename", [
    ("UK_Freeview_lineup.json", "BBC One", "united-kingdom", "bbc-one-uk.png"),
    ("NL_KPN_lineup.json", "NPO Politiek en Nieuws", "netherlands", "npo-politiek-en-nieuws-nl.png"),
    ("US_Optimum_lineup.json", "CNN", "united-states", "cnn-us.png"),
])
def test_assign_logos_reads_the_lineups_tv_logos_folder(monkeypatch, lineup_file, channel_name,
                                                        folder, filename):
    result, fetched, channel, _created = _run_logo_match(
        monkeypatch, lineup_file, channel_name, [filename, "unrelated-channel-xx.png"])
    assert result["status"] == "ok"
    assert fetched == [folder]
    assert channel.logo is not None
    assert channel.logo.url.endswith(f"/countries/{folder}/{filename}")
    assert "tv-logos: 1" in result["message"]


def test_a_country_tv_logos_lacks_skips_the_fetch_and_still_finishes(monkeypatch):
    result, fetched, channel, created = _run_logo_match(
        monkeypatch, "TZ_Azam-TV_lineup.json", "Azam One", ["azam-one-tz.png"])
    assert result["status"] == "ok"
    assert fetched == []
    assert channel.logo is None
    assert created == []
