"""A "(W)" in a stream name must mean the same as a "(W)" in a lineup channel.

The region filter read the letter tags on the lineup side only. A stream named
"Disney Channel (W)" therefore counted as regionless, with two results: the
lineup channel "Disney Channel (W)" rejected the stream of its own exact name,
and the regionless "Disney Channel" took the West feed as a backup. Every West
channel in the DISH and US Combined lineups ended a run unmatched.
"""
import json
import pathlib
import re

import pytest

from Lineuparr.aliases import CHANNEL_ALIASES
from Lineuparr.fuzzy_matcher import FuzzyMatcher, _name_regions

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "Lineuparr"
LETTER_TAG = re.compile(r"\([EWP]\)")


def _tagged_channels():
    for path in sorted(PACKAGE.glob("*_lineup.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        for entries in data["categories"].values():
            for entry in entries:
                if LETTER_TAG.search(entry["name"]):
                    yield path.name, entry["name"]


TAGGED = sorted(set(_tagged_channels()))


def _matched(lineup, streams, country="US", alias_map=None):
    matcher = FuzzyMatcher(match_threshold=80)
    matcher.precompute_normalizations(streams)
    return {r[0] for r in matcher.match_all_streams(
        lineup, streams, alias_map or {}, lineup_country=country)}


def test_the_shipped_lineups_still_hold_tagged_channels():
    """Keeps the parametrized test below from passing on an empty list."""
    assert len(TAGGED) >= 20, TAGGED


@pytest.mark.parametrize("lineup_file,name", TAGGED)
def test_a_shipped_channel_matches_a_stream_of_its_own_name(lineup_file, name):
    country = lineup_file[:2]
    stream = f"{country}: {name} HD"
    assert _matched(name, [stream], country, CHANNEL_ALIASES) == {stream}


@pytest.mark.parametrize("lineup,expected", [
    ("Disney Channel (W)", {"Disney Channel (W)", "Disney Channel West",
                            "Disney Channel (P)", "Disney Channel Pacific"}),
    ("Disney Channel West", {"Disney Channel (W)", "Disney Channel West",
                             "Disney Channel (P)", "Disney Channel Pacific"}),
    ("Disney Channel (P)", {"Disney Channel (P)", "Disney Channel Pacific"}),
    ("Disney Channel (E)", {"Disney Channel", "Disney Channel (E)", "Disney Channel East"}),
    ("Disney Channel", {"Disney Channel", "Disney Channel (E)", "Disney Channel East"}),
])
def test_letters_and_words_are_filtered_alike(lineup, expected):
    streams = ["Disney Channel", "Disney Channel (E)", "Disney Channel East",
               "Disney Channel (W)", "Disney Channel West",
               "Disney Channel (P)", "Disney Channel Pacific"]
    assert _matched(lineup, streams) == expected


def test_a_regionless_channel_keeps_a_west_feed_when_it_is_the_only_one():
    """The existing escape: a wrong-coast feed is better than an empty channel."""
    assert _matched("Disney Channel", ["Disney Channel (W)"]) == {"Disney Channel (W)"}


@pytest.mark.parametrize("name,expected", [
    ("HBO", (False, False, False)),
    ("HBO (E)", (True, False, False)),
    ("HBO ( w )", (False, True, False)),
    ("HBO (P) FHD", (False, False, True)),
    ("Food Network Eastern", (True, False, False)),
    ("Grit Westerns", (False, False, False)),
    ("Western Channel (W)", (False, True, False)),
    ("W Network", (False, False, False)),
    ("E! Entertainment", (False, False, False)),
    ("HBO (PPV)", (False, False, False)),
    ("HBO (WEST)", (False, True, False)),
    ("", (False, False, False)),
    (None, (False, False, False)),
])
def test_name_regions(name, expected):
    assert _name_regions(name) == expected
