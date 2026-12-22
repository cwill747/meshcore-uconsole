"""Map markers follow moves and renames, not just the number of peers."""

from __future__ import annotations

from meshcore_console.core.models import Peer
from meshcore_console.ui_gtk.views.map import marker_state


def peer(name: str, lat: float | None, lon: float | None) -> Peer:
    return Peer(peer_id=name, display_name=name, latitude=lat, longitude=lon)


def test_state_changes_on_move_and_rename_with_the_same_count() -> None:
    base = marker_state([peer("Bergblick", 51.3, 12.4), peer("Nowhere", None, None)])
    assert marker_state([peer("Bergblick", 51.4, 12.4)]) != base  # moved
    assert marker_state([peer("Talblick", 51.3, 12.4)]) != base  # renamed
    assert marker_state([peer("Bergblick", 51.3, 12.4)]) == base  # unlocated peers ignored


def test_refresh_updates_only_changed_markers() -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from meshcore_console.ui_gtk.views.map import MapView

    moving = peer("A", 51.3, 12.4)
    still = peer("B", 52.0, 13.0)
    view = SimpleNamespace(
        _marker_state={},
        _peer_markers={},
        _marker_layer=Mock(),
        _create_peer_marker=lambda *_: Mock(),
    )
    MapView._refresh_markers(view, [moving, still])
    a, b = view._peer_markers.values()
    moving.latitude = 51.4
    MapView._refresh_markers(view, [still, moving])
    a.set_location.assert_called_once_with(51.4, 12.4)
    b.set_location.assert_not_called()
    view._marker_layer.remove_marker.assert_not_called()

    moving.display_name = "Renamed"
    MapView._refresh_markers(view, [moving, still])
    view._marker_layer.remove_marker.assert_called_once_with(a)
    assert view._peer_markers["A"] is not a

    still.longitude = None
    MapView._refresh_markers(view, [moving, still])
    assert "B" not in view._peer_markers
    assert "B" not in view._marker_state
    view._marker_layer.remove_marker.assert_called_with(b)


def test_hidden_map_coalesces_marker_updates_but_applies_tile_settings() -> None:
    from unittest.mock import Mock

    from meshcore_console.ui_gtk.views.map import MapView

    view = Mock()
    view.get_mapped.return_value = False
    for _ in range(5):
        MapView._on_events_available(view, None)
    assert view._apply_tile_setting.call_count == 5
    view._service.list_peers.assert_not_called()
    peers = [peer("A", 51.3, 12.4)]
    view._service.list_peers.return_value = peers
    MapView._on_map_visible(view, view)
    MapView._on_map_visible(view, view)
    view._service.list_peers.assert_called_once()
    view._refresh_markers.assert_called_once_with(peers)
