"""The same node offers the same actions in every view, minus the link to itself."""

from __future__ import annotations

from meshcore_console.core.models import Peer
from meshcore_console.ui_gtk.node_actions import node_actions


def _labels(peer: Peer, here: str) -> list[str]:
    return [label for label, _cb in node_actions(object(), object(), peer, here)]  # type: ignore[arg-type]


def test_repeater_actions_link_to_the_other_views() -> None:
    rep = Peer(
        peer_id="r",
        display_name="Hill+",
        signal_quality=None,
        is_repeater=True,
        public_key="13" * 32,
        latitude=52.5,
        longitude=13.4,
    )
    assert _labels(rep, "peers") == [
        "Show on Map",
        "Manage in Admin",
        "Show its packets",
        "Add to favourites",
        "Copy public key",
    ]
    assert "Manage in Admin" not in _labels(rep, "admin")
    assert "Show its packets" not in _labels(rep, "analyzer")


def test_contact_without_position_or_key() -> None:
    c = Peer(peer_id="c", display_name="Alice", signal_quality=None, is_favorite=True)
    assert _labels(c, "analyzer") == ["Send Message", "Show in Peers", "Remove from favourites"]
