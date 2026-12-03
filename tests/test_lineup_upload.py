"""Uploaded lineups: naming, validation, import, resolving, deleting, and the plugin wiring."""
import json
import os

import pytest

from Lineuparr import lineup_library as ll
from Lineuparr import lineuparr_fields
from Lineuparr.plugin import Plugin

GOOD = {
    "package": "My Provider",
    "date": "2026-12-01",
    "categories": {
        "News": [{"name": "CNN", "number": 202}, {"name": "BBC News", "number": "203"}],
        "Sports": [{"name": "ESPN", "number": None, "aliases": ["ESPN HD"]}],
    },
}


def _stage(data_dir, filename, payload):
    stage = ll.staging_dir(str(data_dir))
    os.makedirs(stage, exist_ok=True)
    path = os.path.join(stage, filename)
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    with open(path, "wb") as handle:
        handle.write(raw)
    return path


# --------------------------------------------------------------------------- #
# Naming is enforced
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("name", [
    "US_MyProvider_lineup.json",
    "UK_SkyTV_ENG_full_lineup.json",
    "US_Verizon-FIOS-All-11743_lineup.json",
    "NL_KPN.v2_lineup.json",
])
def test_valid_names_are_accepted(name):
    assert ll.validate_name(name) is None


@pytest.mark.parametrize("name", [
    "USA_MyProvider_lineup.json",      # three letters: runtime would read no country
    "us_MyProvider_lineup.json",       # lower case
    "AU-NZ_Mixed_lineup.json",
    "US_My Provider_lineup.json",      # space
    "US__lineup.json",
    "US_MyProvider.json",
    "MyProvider_lineup.json",
    "US_MyProvider_lineup.JSON",
    "US_-bad_lineup.json",
    "",
    "US_" + "x" * 200 + "_lineup.json",
])
def test_invalid_names_are_refused(name):
    assert ll.validate_name(name)


def test_every_shipped_lineup_passes_the_upload_rules():
    code_dir = os.path.dirname(os.path.abspath(ll.__file__))
    names = sorted(n for n in os.listdir(code_dir) if n.endswith("_lineup.json"))
    assert names
    for name in names:
        assert ll.validate_name(name) is None, name
        with open(os.path.join(code_dir, name), encoding="utf-8") as handle:
            errors, _ = ll.validate_data(json.load(handle))
        assert errors == [], (name, errors)


# --------------------------------------------------------------------------- #
# Content validation
# --------------------------------------------------------------------------- #
def test_good_lineup_has_no_errors():
    assert ll.validate_data(GOOD) == ([], [])


@pytest.mark.parametrize("data,needle", [
    ([], "JSON object"),
    ({}, "categories"),
    ({"categories": {}}, "categories"),
    ({"categories": {"News": "CNN"}}, "must be a list"),
    ({"categories": {"News": ["CNN"]}}, "not an object"),
    ({"categories": {"News": [{"number": 1}]}}, "missing 'name'"),
    ({"categories": {"News": [{"name": "CNN"}]}}, "missing 'number'"),
    ({"categories": {"News": [{"name": "CNN", "number": 1}, {"name": "CNN", "number": 2}]}}, "duplicate"),
    ({"categories": {"News": [{"name": "CNN", "number": 1.5}]}}, "'number'"),
    ({"categories": {"News": [{"name": "CNN", "number": True}]}}, "'number'"),
    ({"categories": {"News": [{"name": 5, "number": 1}]}}, "must be text"),
    ({"categories": {"News": [{"name": "CNN", "number": 1, "aliases": [1]}]}}, "aliases"),
    ({"categories": {"News": [{"name": "x" * 201, "number": 1}]}}, "longer than"),
    ({"categories": {"News": []}}, "no channels"),
    ({"package": 3, "categories": {"News": [{"name": "CNN", "number": 1}]}}, "'package'"),
])
def test_bad_content_is_reported(data, needle):
    errors, _ = ll.validate_data(data)
    assert any(needle in e for e in errors), errors


def test_channel_limit():
    chans = [{"name": f"C{i}", "number": i} for i in range(ll.MAX_CHANNELS + 1)]
    errors, _ = ll.validate_data({"categories": {"All": chans}})
    assert any("limit" in e for e in errors)


def test_parse_bytes_strips_a_bom():
    assert ll.parse_bytes(b"\xef\xbb\xbf" + json.dumps(GOOD).encode()) == GOOD


@pytest.mark.parametrize("raw,needle", [
    (b"\xff\xfe\x00", "UTF-8"),
    (b"{not json", "valid JSON"),
    (b" " * (ll.MAX_BYTES + 1), "limit"),
])
def test_parse_bytes_refusals(raw, needle):
    with pytest.raises(ll.LineupError, match=needle):
        ll.parse_bytes(raw)


# --------------------------------------------------------------------------- #
# Import
# --------------------------------------------------------------------------- #
def test_import_copies_into_the_library(tmp_path):
    src = _stage(tmp_path, "US_Mine_lineup.json", GOOD)
    result = ll.import_upload(src, str(tmp_path))
    dest = os.path.join(ll.library_dir(str(tmp_path)), "US_Mine_lineup.json")
    assert result["value"] == "user/US_Mine_lineup.json"
    assert result["path"] == dest
    assert result["replaced"] is False
    assert result["summary"]["channels"] == 3
    with open(dest, encoding="utf-8") as handle:
        assert json.load(handle) == GOOD
    # nothing left behind by the atomic write
    assert os.listdir(ll.library_dir(str(tmp_path))) == ["US_Mine_lineup.json"]


def test_import_again_replaces(tmp_path):
    src = _stage(tmp_path, "US_Mine_lineup.json", GOOD)
    ll.import_upload(src, str(tmp_path))
    changed = dict(GOOD, package="Changed")
    src = _stage(tmp_path, "US_Mine_lineup.json", changed)
    result = ll.import_upload(src, str(tmp_path))
    assert result["replaced"] is True
    with open(result["path"], encoding="utf-8") as handle:
        assert json.load(handle)["package"] == "Changed"


def test_import_refuses_a_bad_name_and_writes_nothing(tmp_path):
    src = _stage(tmp_path, "my lineup.json", GOOD)
    with pytest.raises(ll.LineupError, match="CC"):
        ll.import_upload(src, str(tmp_path))
    assert not os.path.exists(ll.library_dir(str(tmp_path)))


def test_import_refuses_bad_content_and_writes_nothing(tmp_path):
    src = _stage(tmp_path, "US_Mine_lineup.json", {"categories": {}})
    with pytest.raises(ll.LineupError, match="not imported"):
        ll.import_upload(src, str(tmp_path))
    assert not os.path.exists(ll.library_dir(str(tmp_path)))


def test_import_refuses_a_path_outside_the_staging_folder(tmp_path):
    outside = tmp_path / "US_Mine_lineup.json"
    outside.write_text(json.dumps(GOOD))
    with pytest.raises(ll.LineupError, match="upload folder"):
        ll.import_upload(str(outside), str(tmp_path))
    stage = ll.staging_dir(str(tmp_path))
    os.makedirs(stage)
    with pytest.raises(ll.LineupError, match="upload folder"):
        ll.import_upload(os.path.join(stage, "..", "..", "US_Mine_lineup.json"), str(tmp_path))


def test_import_refuses_a_symlinked_upload(tmp_path):
    real = tmp_path / "elsewhere.json"
    real.write_text(json.dumps(GOOD))
    stage = ll.staging_dir(str(tmp_path))
    os.makedirs(stage)
    link = os.path.join(stage, "US_Mine_lineup.json")
    os.symlink(real, link)
    with pytest.raises(ll.LineupError):
        ll.import_upload(link, str(tmp_path))


def test_import_refuses_a_symlinked_library(tmp_path):
    src = _stage(tmp_path, "US_Mine_lineup.json", GOOD)
    target = tmp_path / "target"
    target.mkdir()
    os.symlink(target, ll.library_dir(str(tmp_path)))
    with pytest.raises(ll.LineupError, match="symlink"):
        ll.import_upload(src, str(tmp_path))
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("src", [None, "", 5])
def test_import_without_an_upload(tmp_path, src):
    with pytest.raises(ll.LineupError, match="No file"):
        ll.import_upload(src, str(tmp_path))


def test_import_without_a_data_dir():
    with pytest.raises(ll.LineupError, match="0.34"):
        ll.import_upload("/x/US_A_lineup.json", None)


def test_import_of_a_vanished_upload(tmp_path):
    os.makedirs(ll.staging_dir(str(tmp_path)))
    with pytest.raises(ll.LineupError, match="no longer there"):
        ll.import_upload(os.path.join(ll.staging_dir(str(tmp_path)), "US_A_lineup.json"), str(tmp_path))


# --------------------------------------------------------------------------- #
# Values, resolving, listing, deleting
# --------------------------------------------------------------------------- #
def test_basename_and_values():
    assert ll.basename("user/US_A_lineup.json") == "US_A_lineup.json"
    assert ll.basename("US_A_lineup.json") == "US_A_lineup.json"
    assert ll.basename(None) == ""
    assert ll.user_value("US_A_lineup.json") == "user/US_A_lineup.json"
    assert ll.is_user_value("user/x") and not ll.is_user_value("x")


def test_resolve_keeps_the_two_roots_apart(tmp_path):
    code, data = str(tmp_path / "code"), str(tmp_path / "data")
    assert ll.resolve("US_A_lineup.json", code, data) == os.path.join(code, "US_A_lineup.json")
    assert ll.resolve("user/US_A_lineup.json", code, data) == os.path.join(
        data, "lineups", "US_A_lineup.json")


@pytest.mark.parametrize("value", [
    "../plugin.py", "user/../../plugin.py", "user/../x", "a/b.json", "user/", "user/..",
    "..", "/etc/passwd", "user//etc/passwd", "", None,
])
def test_resolve_refuses_escapes(tmp_path, value):
    with pytest.raises(ll.LineupError):
        ll.resolve(value, str(tmp_path / "code"), str(tmp_path / "data"))


def test_resolve_user_value_without_a_data_dir(tmp_path):
    with pytest.raises(ll.LineupError, match="0.34"):
        ll.resolve("user/US_A_lineup.json", str(tmp_path), None)


def test_list_user_lineups_ignores_badly_named_and_linked_files(tmp_path):
    lib = ll.library_dir(str(tmp_path))
    os.makedirs(lib)
    for name in ("US_B_lineup.json", "US_A_lineup.json", "notes.txt", ".import-x.tmp"):
        (tmp_path / "lineups" / name).write_text("{}")
    os.symlink(tmp_path / "lineups" / "US_A_lineup.json", os.path.join(lib, "US_C_lineup.json"))
    assert [n for n, _ in ll.list_user_lineups(str(tmp_path))] == ["US_A_lineup.json", "US_B_lineup.json"]
    assert ll.list_user_lineups(None) == []
    assert ll.list_user_lineups(str(tmp_path / "missing")) == []


def test_delete(tmp_path):
    src = _stage(tmp_path, "US_Mine_lineup.json", GOOD)
    result = ll.import_upload(src, str(tmp_path))
    assert ll.delete_user_lineup("user/US_Mine_lineup.json", str(tmp_path)) == result["path"]
    assert not os.path.exists(result["path"])
    with pytest.raises(ll.LineupError, match="does not exist"):
        ll.delete_user_lineup("user/US_Mine_lineup.json", str(tmp_path))


def test_delete_refuses_a_shipped_lineup(tmp_path):
    with pytest.raises(ll.LineupError, match="shipped"):
        ll.delete_user_lineup("US_DirecTV-Premier_lineup.json", str(tmp_path))


# --------------------------------------------------------------------------- #
# Plugin wiring
# --------------------------------------------------------------------------- #
@pytest.fixture
def plugin(tmp_path, monkeypatch):
    p = Plugin()
    monkeypatch.setattr(Plugin, "_lineup_data_dir", staticmethod(lambda: str(tmp_path)))
    monkeypatch.setattr(Plugin, "_acquire_lock", lambda self, logger: True)
    monkeypatch.setattr(Plugin, "_release_lock", lambda self, logger: None)
    return p


class _Log:
    def __getattr__(self, name):
        return lambda *a, **k: None


def test_parse_lineup_filename_reads_an_uploaded_value():
    assert Plugin()._parse_lineup_filename("user/US_Mine_lineup.json") == ("US", "Mine")


def test_legacy_layout_offers_no_uploads(monkeypatch):
    class Legacy:
        legacy = True
        data_dir = None
    from Lineuparr.plugin import PluginConfig
    monkeypatch.setattr(PluginConfig, "STORAGE_LAYOUT", Legacy(), raising=False)
    assert Plugin._lineup_data_dir() is None
    result = Plugin()._import_lineup({}, _Log())
    assert result["status"] == "error" and "0.34" in result["error"]


def test_import_action_then_select_then_load(plugin, tmp_path):
    src = _stage(tmp_path, "US_Mine_lineup.json", GOOD)
    result = plugin._import_lineup({"lineup_upload": src}, _Log())
    assert result["status"] == "ok", result
    assert "refresh" in result["message"]

    values = {v: origin for v, _, origin in plugin._iter_lineup_files()}
    assert values["user/US_Mine_lineup.json"] == "uploaded"
    assert values["US_DirecTV-Premier_lineup.json"] == "shipped"

    options = next(f for f in plugin.fields if f["id"] == "lineup_file")["options"]
    label = next(o["label"] for o in options if o["value"] == "user/US_Mine_lineup.json")
    assert label.endswith("· uploaded")

    lineup = plugin._load_lineup({"lineup_file": "user/US_Mine_lineup.json"}, _Log())
    assert lineup["package"] == "My Provider"


def test_import_action_reports_a_refusal(plugin, tmp_path):
    src = _stage(tmp_path, "mine.json", GOOD)
    result = plugin._import_lineup({"lineup_upload": src}, _Log())
    assert result["status"] == "error"
    assert "{CC}_{Provider}_lineup.json" in result["error"]


def test_import_action_respects_the_operation_lock(plugin, tmp_path, monkeypatch):
    monkeypatch.setattr(Plugin, "_acquire_lock", lambda self, logger: False)
    src = _stage(tmp_path, "US_Mine_lineup.json", GOOD)
    result = plugin._import_lineup({"lineup_upload": src}, _Log())
    assert result["status"] == "error" and "running" in result["error"]
    assert not os.path.exists(ll.library_dir(str(tmp_path)))


def test_reimport_is_not_served_from_cache(plugin, tmp_path):
    settings = {"lineup_file": "user/US_Mine_lineup.json"}
    plugin._import_lineup({"lineup_upload": _stage(tmp_path, "US_Mine_lineup.json", GOOD)}, _Log())
    assert plugin._load_lineup(settings, _Log())["package"] == "My Provider"
    plugin._import_lineup({"lineup_upload": _stage(
        tmp_path, "US_Mine_lineup.json", dict(GOOD, package="Second"))}, _Log())
    path = os.path.join(ll.library_dir(str(tmp_path)), "US_Mine_lineup.json")
    os.utime(path, (1, 1))  # a different mtime even on a coarse clock
    assert plugin._load_lineup(settings, _Log())["package"] == "Second"


def test_load_lineup_refuses_traversal(plugin):
    with pytest.raises(ValueError):
        plugin._load_lineup({"lineup_file": "user/../../etc/passwd"}, _Log())
    with pytest.raises(ValueError):
        plugin._load_lineup({"lineup_file": "../plugin.py"}, _Log())


def test_shipped_lineup_still_loads(plugin):
    lineup = plugin._load_lineup({"lineup_file": "US_DirecTV-Premier_lineup.json"}, _Log())
    assert lineup["categories"]


def test_delete_action(plugin, tmp_path):
    plugin._import_lineup({"lineup_upload": _stage(tmp_path, "US_Mine_lineup.json", GOOD)}, _Log())
    result = plugin._delete_uploaded_lineup({"lineup_file": "user/US_Mine_lineup.json"}, _Log())
    assert result["status"] == "ok", result
    assert not any(o == "uploaded" for _, _, o in plugin._iter_lineup_files())
    result = plugin._delete_uploaded_lineup({"lineup_file": "US_DirecTV-Premier_lineup.json"}, _Log())
    assert result["status"] == "error" and "shipped" in result["error"]


def test_validate_settings_names_the_origin(plugin, tmp_path):
    plugin._import_lineup({"lineup_upload": _stage(tmp_path, "US_Mine_lineup.json", GOOD)}, _Log())
    result = plugin._validate_settings({"lineup_file": "user/US_Mine_lineup.json"}, _Log())
    row = next(r for r in result["data"] if r["Setting"] == "Lineup File")
    assert row["Status"].startswith("OK (uploaded")


def test_scan_lineups_lists_both(plugin, tmp_path):
    plugin._import_lineup({"lineup_upload": _stage(tmp_path, "US_Mine_lineup.json", GOOD)}, _Log())
    rows = plugin._scan_lineups({}, _Log())["data"]
    assert {"File": "user/US_Mine_lineup.json", "Origin": "uploaded"}.items() <= next(
        r for r in rows if r["File"] == "user/US_Mine_lineup.json").items()
    assert any(r["Origin"] == "shipped" for r in rows)


# --------------------------------------------------------------------------- #
# Settings forms
# --------------------------------------------------------------------------- #
def test_flat_form_has_no_file_field():
    assert all(f.get("type") != "file" for f in Plugin().fields)


def test_034_form_puts_the_upload_after_the_lineup_select(plugin):
    fields = plugin.get_fields({"settings": {}})
    ids = [f["id"] for f in fields]
    assert ids[ids.index("lineup_file") + 1] == "lineup_upload"
    upload = fields[ids.index("lineup_upload")]
    assert upload["type"] == "file" and upload["accept"] == ".json"
    assert upload["section"] == fields[ids.index("lineup_file")]["section"]
    assert lineuparr_fields.UPLOAD_ID == ll.UPLOAD_FIELD_ID


def test_034_form_without_a_data_dir_has_no_upload(monkeypatch):
    monkeypatch.setattr(Plugin, "_lineup_data_dir", staticmethod(lambda: None))
    fields = Plugin().get_fields({"settings": {}})
    assert "lineup_upload" not in [f["id"] for f in fields]


def test_manifest_requires_0_34():
    path = os.path.join(os.path.dirname(os.path.abspath(ll.__file__)), "plugin.json")
    with open(path, encoding="utf-8") as handle:
        assert json.load(handle)["min_dispatcharr_version"] == "v0.34.0"
