"""What the search bars match, and in which order."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from meshcore_console.core.models import Peer
from meshcore_console.core.search import best_matches, peer_matches, text_matches


def _peer(name: str, key: str | None = None, fav: bool = False, mins_ago: int = 0) -> Peer:
    return Peer(
        peer_id=name,
        display_name=name,
        signal_quality=None,
        public_key=key,
        is_favorite=fav,
        last_advert_time=datetime.now(UTC) - timedelta(minutes=mins_ago),
    )


def test_name_part_or_key_prefix_matches() -> None:
    p = _peer("Berlin Mitte+", "13AB5C" + "00" * 29)
    assert peer_matches(p, "mitte")
    assert peer_matches(p, " MITTE ")
    assert peer_matches(p, "13ab")  # a path hop or neighbour prefix finds the node
    assert not peer_matches(p, "ab5c")  # the key only matches from its start
    assert not peer_matches(p, "kreuzberg")
    assert peer_matches(p, "")
    assert not peer_matches(_peer("NoKey"), "13")


def test_best_matches_rank_name_starts_then_favourites_then_recency() -> None:
    peers = [
        _peer("Alt-Berlin", mins_ago=1),
        _peer("Berlin Nord", mins_ago=30),
        _peer("Berlin Sued", fav=True, mins_ago=90),
        _peer("Potsdam"),
    ]
    names = [p.display_name for p in best_matches(peers, "berlin")]
    assert names == ["Berlin Sued", "Berlin Nord", "Alt-Berlin"]


def test_text_matches_any_field() -> None:
    assert text_matches("ops", "#ops", None)
    assert text_matches("ali", "dm", "Alice")
    assert not text_matches("bob", "#ops", "Alice")
    assert text_matches("", "anything")
