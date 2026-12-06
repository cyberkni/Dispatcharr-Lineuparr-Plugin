"""A stream named exactly like a lineup channel must match it, and rank first.

Two defects broke that.

A stream whose name normalizes to one character was dropped before matching,
so the channels "5" (Channel 5 on Freeview), "W", "One" (normalized "1") and
"7TV" (normalized "7") could never match anything, not even a stream of their
own exact name. Every run then deleted them as unmatched.

A stream the alias stage had already taken on similarity skipped the exact
stage, so the stream carrying the channel's own name kept its alias score. A
different channel that resembled an alias more closely ranked above it:
"MSG Sportsnet 2" at 93 over "MSG Sportsnet" at 86, so the MSG Sportsnet
channel played the MSG Sportsnet 2 feed first.
"""
import logging
import pathlib
import re

import pytest

from Lineuparr.fuzzy_matcher import FuzzyMatcher
from Lineuparr.plugin import Plugin

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "Lineuparr"
LOGGER = logging.getLogger("test_exact_name_match")
VERIZON_ALL = "US_Verizon-FIOS-All-11743_lineup.json"


def _match(channel, streams, alias_map=None, country=None, precompute=True):
    matcher = FuzzyMatcher(match_threshold=80)
    if precompute:
        matcher.precompute_normalizations(streams)
    return matcher.match_all_streams(
        channel, streams, alias_map or {}, lineup_country=country)


def _lineup_alias_map(lineup_file):
    plugin = Plugin()
    country = lineup_file[:2]
    return plugin._build_alias_map({"lineup_file": lineup_file}, LOGGER, country=country)


class TestOneCharacterNames:
    @pytest.mark.parametrize("precompute", [True, False], ids=["cached", "uncached"])
    @pytest.mark.parametrize("channel, stream, country", [
        ("5", "UK: 5", "UK"),
        ("5", "UK: 5 HD", "UK"),
        ("5 HD", "UK| 5 FHD", "UK"),
        ("W", "UK: W", "UK"),
        ("One", "CA: ONE HD", "CA"),
        ("ONE", "NL: One", "NL"),
        ("7TV", "ES: 7TV", "ES"),
        ("W Network", "CA: W Network HD", "CA"),
    ])
    def test_channel_matches_its_own_name(self, channel, stream, country, precompute):
        results = _match(channel, [stream], country=country, precompute=precompute)
        assert results == [(stream, 100, "exact")]

    @pytest.mark.parametrize("precompute", [True, False], ids=["cached", "uncached"])
    @pytest.mark.parametrize("channel, streams", [
        # Same leading character, different channel.
        ("5", ["UK: 5USA", "UK: 5STAR", "UK: 5ACTION", "UK: 5SELECT", "UK: 55"]),
        # A time-shift channel stays separate.
        ("5", ["UK: 5 +1"]),
        # Another one-character name.
        ("5", ["UK: 4", "UK: W"]),
        ("W", ["UK: W9", "UK: WE tv", "UK: U&Dave"]),
        ("One", ["CA: Two", "CA: One Bodymindspirit"]),
    ])
    def test_matches_by_equality_only(self, channel, streams, precompute):
        country = "CA" if channel == "One" else "UK"
        assert _match(channel, streams, country=country, precompute=precompute) == []

    @pytest.mark.parametrize("precompute", [True, False], ids=["cached", "uncached"])
    def test_short_stream_does_not_reach_a_longer_channel(self, precompute):
        # The substring stage would accept "5" inside "5 usa" if it did not
        # require a length ratio of 0.75.
        assert _match("5USA", ["UK: 5"], country="UK", precompute=precompute) == []

    def test_short_name_gets_no_similarity_form_on_either_path(self):
        matcher = FuzzyMatcher(match_threshold=80)
        assert matcher._get_cached_processed("UK: 5") is None
        matcher.precompute_normalizations(["UK: 5"])
        assert matcher._get_cached_processed("UK: 5") is None
        assert matcher._get_cached_norm("UK: 5") == ("5", "5")

    def test_cached_and_uncached_results_agree(self):
        pool = ["UK: 5", "UK: 5 HD", "UK: 5USA", "UK: 5 +1", "UK: W", "UK: U&W",
                "UK: Channel 4", "UK: BBC One", "CA: ONE HD", "1"]
        for channel in ("5", "5 HD", "W", "One", "BBC One", "Channel 4"):
            assert (_match(channel, pool, country="UK", precompute=True)
                    == _match(channel, pool, country="UK", precompute=False)), channel


class TestExactNameOutranksAliasSimilarity:
    def test_msg_sportsnet_ranks_its_own_stream_first(self):
        alias_map = _lineup_alias_map(VERIZON_ALL)
        results = _match("MSG Sportsnet", ["US: MSG Sportsnet 2", "US: MSG Sportsnet"],
                         alias_map, country="US")
        assert results[0] == ("US: MSG Sportsnet", 100, "exact")
        assert [r[0] for r in results].index("US: MSG Sportsnet 2") > 0

    def test_own_name_beats_an_alias_spelling(self):
        # Before the fix the accented stream scored 90 on the alias and the
        # unaccented alias spelling took first place at 100.
        alias_map = {"Galavisión": ["Galavision"]}
        results = _match("Galavisión", ["US: Galavision", "US: Galavisión"],
                         alias_map, country="US")
        assert results[0] == ("US: Galavisión", 100, "exact")
        assert ("US: Galavision", 100, "alias") in results

    def test_only_the_exact_stage_raises_an_alias_score(self):
        # "PBS/Thirteen (WNET)" is taken by the alias callsign at 95. The fuzzy
        # stage would score it 100, which would tie it with the channel's own
        # stream; the alias score must stand.
        alias_map = _lineup_alias_map(VERIZON_ALL)
        results = _match("Thirteen PBS", ["US: PBS/Thirteen (WNET)", "US: Thirteen PBS"],
                         alias_map, country="US")
        assert results[0] == ("US: Thirteen PBS", 100, "exact")
        assert ("US: PBS/Thirteen (WNET)", 95, "alias-callsign") in results

    def test_a_lower_exact_stage_score_does_not_replace_the_alias_score(self):
        # The exact stage accepts near-identical names from 97. Here the alias
        # is one edit from the stream (98) and the channel two edits (97), so
        # the higher alias score must stand.
        stream = "Canal Internacional de Noticias la Teleradio America Dominicana Santo Domingo"
        channel = stream.replace(" de ", " da ").replace(" la ", " le ")
        alias = stream.replace(" la ", " le ")
        assert _match(channel, [stream], {channel: [alias]}) == [(stream, 98, "alias")]

    def test_exact_alias_match_is_unchanged(self):
        results = _match("W", ["UK: U&W"], {"W": ["U&W"]}, country="UK")
        assert results == [("UK: U&W", 100, "alias")]

    def test_ranking_does_not_depend_on_stream_order(self):
        alias_map = _lineup_alias_map(VERIZON_ALL)
        streams = ["US: MSG Sportsnet 2", "US: MSG Sportsnet"]
        first = _match("MSG Sportsnet", streams, alias_map, country="US")
        second = _match("MSG Sportsnet", streams[::-1], alias_map, country="US")
        assert first[0] == second[0] == ("US: MSG Sportsnet", 100, "exact")


class TestOwnNameWinsATieAt100:
    """An alias stream that also scores 100 must not rank above the channel's own.

    Before the last sort keys, a full tie fell to insertion order: alias
    matches went in first, so the alias stream won, and where the alias stage
    took both streams the order of the stream list decided.
    """

    @pytest.mark.parametrize("reverse", [False, True], ids=["alias-first", "own-first"])
    @pytest.mark.parametrize("channel, alias, streams, own", [
        # The alias holds every word of the channel's name, so the word
        # overlap ties and the exact stage scores the own stream 100.
        ("Galavision", "Galavision Latino",
         ["US: Galavision Latino", "US: Galavision"], "US: Galavision"),
        # The alias stage takes both streams at 100.
        ("MSG", "MSG Network", ["US: MSG Network", "US: MSG"], "US: MSG"),
    ])
    def test_own_stream_ranks_first_in_either_order(self, channel, alias, streams, own, reverse):
        order = streams[::-1] if reverse else streams
        results = _match(channel, order, {channel: [alias]}, country="US")
        assert [r[1] for r in results] == [100, 100]
        assert results[0][0] == own

    def test_remaining_tie_does_not_depend_on_stream_order(self):
        # Neither stream is the channel's own name: equal on every key, they
        # must come out in the same order whatever order they went in.
        alias_map = {"MSG": ["MSG Network", "MSG Net"]}
        streams = ["US: MSG Network", "US: MSG Net"]
        first = _match("MSG", streams, alias_map, country="US")
        second = _match("MSG", streams[::-1], alias_map, country="US")
        assert first == second


# Channels that still miss for reasons outside this fix, each with the cause.
# A region letter tag in the name ("Disney Channel (W)") is read on the lineup
# side only by the region filter. The rest come from normalize_name in the
# shared matching core, which is vendored and changed upstream only.
REGION_LETTER_TAG = re.compile(r"\([EWP]\)")
KNOWN_MISSES = {
    # "De" at the start of the channel name is stripped as the German country
    # code; after the stream's own "PE: " prefix is removed, the stream keeps it.
    "De Película", "De Película HD", "De Pelicula HD", "De Película Plus HD",
    # "West" is stripped from the stream only, after its country prefix goes,
    # leaving the stream "" and the channel "TV".
    "TV West",
}
LINEUPS = sorted(p.name for p in PACKAGE.glob("*_lineup.json"))


@pytest.mark.parametrize("lineup_file", LINEUPS)
def test_every_shipped_channel_matches_and_ranks_its_own_stream(lineup_file):
    """Give every channel a stream of its own exact name, as a provider would.

    Each channel must match that stream at 100, and nothing may score above it.
    Other streams may tie (an "HD" twin of the same channel, for instance).
    """
    plugin = Plugin()
    settings = {"lineup_file": lineup_file}
    lineup = plugin._load_lineup(settings, LOGGER)
    lineup_cc = lineup_file[:2]
    entries = [e for chans in lineup["categories"].values() for e in chans]
    countries = {e["name"]: e.get("_country") or lineup_cc for e in entries}
    stream_of = {name: f"{cc}: {name}" for name, cc in countries.items()}
    pool = list(stream_of.values())

    matcher = plugin._init_fuzzy_matcher(settings, LOGGER)
    matcher.precompute_normalizations(pool)
    alias_maps = {}

    failures = []
    for name, cc in countries.items():
        if name in KNOWN_MISSES or REGION_LETTER_TAG.search(name):
            continue
        if cc not in alias_maps:
            alias_maps[cc] = plugin._build_alias_map(settings, LOGGER, country=cc)
        results = matcher.match_all_streams(name, pool, alias_maps[cc], lineup_country=cc)
        scores = {stream: score for stream, score, _ in results}
        own = scores.get(stream_of[name])
        if own != 100 or results[0][1] != 100:
            failures.append((name, own, results[:2]))
    assert failures == []
