"""Remote repeater tabs: what they show from the repeater's replies."""

from __future__ import annotations

from datetime import timedelta

from meshcore_console.core.models import Peer, RepeaterLoginState
from meshcore_console.ui_gtk.views.repeater_tabs import (
    _login_key,
    favourite_prefixes,
    format_duration,
    names_by_prefix,
    prefix_label,
    sort_neighbours,
    status_rows,
)


def test_durations_read_at_a_glance() -> None:
    assert format_duration(42) == "42 s"
    assert format_duration(610) == "10 m 10 s"
    assert format_duration(5 * 3600 + 12 * 60) == "5 h 12 m"
    assert format_duration(3 * 86400 + 5 * 3600 + 7) == "3 d 5 h"
    assert format_duration(-5) == "0 s"  # clock skew on the repeater


def test_status_rows_show_airtime_as_share_of_uptime() -> None:
    rows = dict(
        status_rows(
            {"bat": 4012, "uptime": 10000, "airtime": 250, "rx_airtime": 1000, "noise_floor": -112}
        )
    )
    assert rows["Battery"] == "4.01 V"
    assert rows["TX airtime"] == "4 m 10 s (2.5 %)"
    assert rows["RX airtime"] == "16 m 40 s (10.0 %)"
    assert rows["Noise floor"] == "-112 dBm"


def test_status_rows_survive_a_fresh_boot() -> None:
    assert dict(status_rows({"uptime": 0, "airtime": 0}))["TX airtime"] == "0 s"


def test_neighbour_sort_orders() -> None:
    ns = [
        {"pubkey": "a", "secs_ago": 600, "snr": 9.0},
        {"pubkey": "b", "secs_ago": 30, "snr": -4.0},
        {"pubkey": "c", "secs_ago": 90, "snr": 2.5},
    ]
    assert [n["pubkey"] for n in sort_neighbours(ns, "heard")] == ["b", "c", "a"]
    assert [n["pubkey"] for n in sort_neighbours(ns, "signal")] == ["a", "c", "b"]


def test_a_new_login_is_another_session_even_with_the_same_rights() -> None:
    # Tab results and confirmed changes are bound to this key: a result from
    # before a logout and new login must not fill the form of the new one.
    first = RepeaterLoginState(peer_name="Bergblick", is_admin=True)
    again = RepeaterLoginState(
        peer_name="Bergblick", is_admin=True, logged_in_at=first.logged_in_at + timedelta(seconds=1)
    )
    assert _login_key(first) == _login_key(first)
    assert _login_key(again) != _login_key(first)
    assert _login_key(None) is None


def _peer(name: str, key: str | None) -> Peer:
    return Peer(peer_id=name, display_name=name, signal_quality=None, public_key=key)


def test_prefixes_are_named_from_the_known_peers() -> None:
    peers = [_peer("Hilltop+", "13AB5C7E0011" + "00" * 26), _peer("NoKey", None)]
    names = names_by_prefix(["13ab5c7e0011", "a1b2c3d4e5f6", ""], peers)
    assert names == {"13ab5c7e0011": "Hilltop+"}  # unknown and empty prefixes stay out


def test_unknown_prefixes_say_why_they_have_no_name() -> None:
    assert prefix_label("13ab5c7e0011", "Hilltop+") == ("Hilltop+", "13ab5c7e0011")
    text, tip = prefix_label("a1b2c3d4e5f6", None)
    assert text == "unknown · a1b2c3d4e5f6"
    assert "No advert" in tip


def test_favourite_neighbours_come_first() -> None:
    ns = [
        {"pubkey": "a", "secs_ago": 300, "snr": 9.0},
        {"pubkey": "b", "secs_ago": 10, "snr": -5.0},
        {"pubkey": "c", "secs_ago": 60, "snr": 2.0},
    ]
    favs = frozenset({"c"})
    assert [n["pubkey"] for n in sort_neighbours(ns, "heard", favs)] == ["c", "b", "a"]
    assert [n["pubkey"] for n in sort_neighbours(ns, "signal", favs)] == ["c", "a", "b"]


def test_favourite_prefixes_follow_the_peers() -> None:
    fav = _peer("Home+", "13ab" + "00" * 30)
    fav.is_favorite = True
    peers = [fav, _peer("Other+", "77cc" + "00" * 30)]
    assert favourite_prefixes(["13ab", "77cc", "a1b2"], peers) == {"13ab"}
