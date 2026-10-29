"""Map view showing peer locations on saved Protomaps areas."""

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, GLib, Gtk, Pango

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

try:
    gi.require_version("Shumate", "1.0")
    from gi.repository import Shumate

    SHUMATE_AVAILABLE = True
except (ValueError, ImportError):
    SHUMATE_AVAILABLE = False
    print("[MapView] libshumate not available", file=sys.stderr)

from meshcore_console.core.map_view import DEVICE_ZOOM, MAX_ZOOM, gps_status_label, initial_view
from meshcore_console.core.models import Peer
from meshcore_console.core.radio import format_rssi, format_snr
from meshcore_console.core.search import best_matches
from meshcore_console.core.services import MeshcoreService
from meshcore_console.ui_gtk.helpers import clear_children, navigate
from meshcore_console.ui_gtk.layout import Layout
from meshcore_console.ui_gtk.state import UiEventStore
from meshcore_console.core.time import to_local
from meshcore_console.platform.offline_area import ArchiveCollection, tiles_directory
from meshcore_console.ui_gtk.widgets import DetailRow, EmptyState, ListSearch, StatusPill
from meshcore_console.ui_gtk.compat import new_toast


# search results shown over the map; zoom level a found node is shown at
MAX_RESULTS = 8
PEER_ZOOM = 14


def _result_row(peer: Peer | None) -> Gtk.ListBoxRow:
    """A search result; None is the "no match" row."""
    row = Gtk.ListBoxRow.new()
    row.peer = peer  # type: ignore[attr-defined]
    if peer is None:
        text, note = "No match", ""
    else:
        text = ("\u2605 " if peer.is_favorite else "") + peer.display_name
        note = "" if peer.latitude is not None and peer.longitude is not None else "no position"
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    box.set_margin_start(8)
    box.set_margin_end(8)
    box.set_margin_top(4)
    box.set_margin_bottom(4)
    name = Gtk.Label(label=text)
    name.set_halign(Gtk.Align.START)
    name.set_hexpand(True)
    name.set_ellipsize(Pango.EllipsizeMode.END)
    box.append(name)
    if note or peer is None:
        name.add_css_class("panel-muted")
        row.set_activatable(False)
        row.set_selectable(False)
    if note:
        hint = Gtk.Label(label=note)
        hint.add_css_class("panel-muted")
        box.append(hint)
    row.set_child(box)
    return row


def marker_state(peers: list[Peer]) -> tuple:
    """What the peer markers show: name, position, repeater flag."""
    return tuple(
        sorted(
            (p.display_name, p.latitude, p.longitude, p.is_repeater)
            for p in peers
            if p.latitude is not None and p.longitude is not None
        )
    )


if SHUMATE_AVAILABLE:
    from meshcore_console.ui_gtk.views.saved_areas import SavedAreasView
    from meshcore_console.platform.browsed_tiles import RenderedTiles
    from meshcore_console.platform.saved_maps import saved_areas
    from meshcore_console.platform.protomaps import HostedTiles, ProtomapsReader
    from meshcore_console.ui_gtk.tile_source import TileSource
    from meshcore_console.ui_gtk.area_download import select_area


class MapView(Gtk.Box):
    """Map view with peer markers and details panel."""

    def __init__(self, service: MeshcoreService, event_store: UiEventStore, layout: Layout) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self._service = service
        self._event_store = event_store
        self._layout = layout
        self._selected_peer: Peer | None = None
        self._area_picker_focus: Gtk.Widget | None = None
        self._peer_markers: dict[str, object] = {}  # peer_id -> marker
        self._device_marker: object | None = None
        self._marker_state: tuple = ()
        self._marker_looks: dict[str, tuple] = {}
        self._shown_gps_errors: set[str] = set()  # Track shown errors to avoid repeats
        self._following = False  # Whether map follows device location
        self._programmatic_move = False  # Suppress follow-disable during go_to
        self._await_fix = False  # centre on the first GPS fix, until the user moves the map
        self._save_view_id = 0  # pending save of the view, after it stops moving

        if not SHUMATE_AVAILABLE:
            self._build_fallback_ui()
            return

        self._build_map_ui()
        self._event_store.connect("events-available", self._on_events_available)
        GLib.timeout_add(2000, self._poll_gps)

        # In mock mode, auto-cycle GPS position every 5 seconds
        if self._service.is_mock_mode():
            GLib.timeout_add(5000, self._cycle_mock_gps)

    def _build_fallback_ui(self) -> None:
        """Build fallback UI when Shumate is not available."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_hexpand(True)
        box.set_vexpand(True)

        title = Gtk.Label(label="Map unavailable")
        title.add_css_class("panel-title")
        title.set_halign(Gtk.Align.CENTER)
        title.set_valign(Gtk.Align.END)
        title.set_vexpand(True)
        box.append(title)

        hint = EmptyState("Install gir1.2-shumate-1.0 to enable the map view.")
        hint.set_vexpand(True)
        hint.set_valign(Gtk.Align.START)
        box.append(hint)

        self.append(box)

    def _build_map_ui(self) -> None:
        """Build the map UI with Shumate."""
        # Main horizontal split: map | details panel
        # Map takes remaining space, details panel is fixed width

        # Use overlay as the main container to avoid re-parenting
        overlay = Gtk.Overlay.new()
        overlay.set_hexpand(True)
        overlay.set_vexpand(True)
        self._pages = Gtk.Stack(hexpand=True, vexpand=True)
        self.append(self._pages)
        main = Gtk.Box()
        self._pages.add_named(main, "map")
        main.append(overlay)

        # Create Shumate map
        self._map = Shumate.SimpleMap.new()
        self._map.set_hexpand(True)
        self._map.set_vexpand(True)

        # Hide built-in controls - we'll add our own styled ones
        self._map.set_show_zoom_buttons(False)
        self._map.get_scale().set_visible(False)
        self._map.get_compass().set_visible(False)

        # Get the map widget and viewport
        map_widget = self._map.get_map()
        self._viewport = map_widget.get_viewport()
        # The canvas is the map's keyboard target (SimpleMap is only its frame)
        self._map_widget = map_widget
        map_widget.set_focusable(True)
        map_widget.set_focus_on_click(True)
        map_widget.update_property([Gtk.AccessibleProperty.LABEL], ["Map"])

        self._archive = self._load_archives()
        settings = self._service.get_settings()
        RenderedTiles.configure(settings.render_cache_mib)
        self._online_tiles = settings.online_map_tiles
        self._tiles = TileSource(self._archive)
        self._hosted = None
        self._api_key = self._configured_key()
        self._selected_area = None
        self._install_renderer()

        # Open where the user left the map; on a first start at this device,
        # else around the known peers (it used to open on the middle of the US)
        device = self._service.get_device_location()
        (lat, lon, zoom), source = initial_view(
            gps_fix=device if self._service.has_gps_fix() else None,
            saved=self._service.get_map_view(),
            device=device,
            peers=[
                (p.latitude, p.longitude)
                for p in self._service.list_peers()
                if p.latitude is not None
                and p.longitude is not None
                and (p.latitude, p.longitude) != (0.0, 0.0)
            ],
        )
        self._viewport.set_zoom_level(zoom)
        self._viewport.set_location(lat, lon)
        self._await_fix = source != "gps"

        # Detect user panning to disable follow mode
        self._viewport.connect("notify::latitude", self._on_viewport_moved)
        self._viewport.connect("notify::longitude", self._on_viewport_moved)
        self._viewport.connect("notify::zoom-level", lambda *_a: self._schedule_view_save())

        # Create marker layer
        self._marker_layer = Shumate.MarkerLayer.new(self._viewport)
        map_widget.add_layer(self._marker_layer)

        # Add map as the base child of overlay
        overlay.set_child(self._map)

        # Add control overlays
        self._add_map_controls(overlay)

        # Handle zoom before Shumate can activate its own zoom binding.
        zoom_keys = Gtk.EventControllerKey.new()
        zoom_keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        zoom_keys.connect("key-pressed", self._on_zoom_key)
        main.add_controller(zoom_keys)

        # Details panel (initially hidden)
        self._details_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._details_panel.add_css_class("panel-card")
        self._details_panel.add_css_class("map-details-panel")
        self._details_panel.set_size_request(self._layout.map_details_width, -1)
        self._details_panel.set_visible(False)
        main.append(self._details_panel)

        self._details_title = Gtk.Label(label="")
        self._details_title.add_css_class("panel-title")
        self._details_title.set_halign(Gtk.Align.START)
        self._details_panel.append(self._details_title)

        self._details_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._details_panel.append(self._details_content)

        # Initial marker load
        self._refresh_markers()

    def _install_renderer(self):
        self._map.set_map_source(self._make_renderer(self._tiles))

    @staticmethod
    def _make_renderer(tiles):
        return Shumate.RasterRenderer.new_full(
            "meshcore-tiles",
            "Map tiles",
            "Protomaps · © OpenStreetMap contributors",
            "https://www.openstreetmap.org/copyright",
            0,
            int(MAX_ZOOM),
            256,
            Shumate.MapProjection.MERCATOR,
            tiles,
        )

    def _on_zoom_key(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if state & (
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK
        ):
            return False
        if keyval in (Gdk.KEY_equal, Gdk.KEY_plus, Gdk.KEY_KP_Add):
            self._zoom(1)
        elif keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self._zoom(-1)
        else:
            return False
        return True

    def _add_map_controls(self, overlay: Gtk.Overlay) -> None:
        """Add zoom and location controls as overlay."""
        # Zoom controls in bottom-right
        zoom_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        zoom_box.set_halign(Gtk.Align.END)
        zoom_box.set_valign(Gtk.Align.END)
        zoom_box.set_margin_end(12)
        zoom_box.set_margin_bottom(12)

        for icon, label, shortcut, step in (
            ("zoom-in-symbolic", "Zoom in", "= or +", 1),
            ("zoom-out-symbolic", "Zoom out", "−", -1),
        ):
            button = Gtk.Button.new_from_icon_name(icon)
            button.add_css_class("map-control-button")
            button.set_halign(Gtk.Align.END)
            button.set_focusable(False)
            button.set_tooltip_text(f"{label} ({shortcut})")
            button.update_property([Gtk.AccessibleProperty.LABEL], [label])
            button.connect("clicked", self._on_zoom_button_clicked, step)
            zoom_box.append(button)

        self._map_hint = Gtk.Label(halign=Gtk.Align.CENTER, valign=Gtk.Align.START)
        self._map_hint.set_margin_top(12)
        self._map_hint.add_css_class("card")
        overlay.add_overlay(self._map_hint)
        self._online_btn = Gtk.ToggleButton(label="Online map")
        self._online_btn.add_css_class("map-control-button")
        self._online_btn.set_sensitive(self._online_tiles)
        self._online_btn.connect("toggled", self._toggle_online)
        zoom_box.append(self._online_btn)
        self._update_hint()

        self._area_btn = Gtk.Button(label="Download area")
        self._area_btn.add_css_class("map-control-button")
        self._area_btn.set_sensitive(self._online_tiles)

        def begin_selection(_button):
            self._area_btn.set_sensitive(False)
            select_area(self, overlay)

        self._area_btn.connect("clicked", begin_selection)
        zoom_box.append(self._area_btn)
        self._saved_btn = Gtk.Button(label="Saved areas")
        self._saved_btn.add_css_class("map-control-button")
        zoom_box.append(self._saved_btn)
        self._saved_btn.connect("clicked", self._open_saved_areas)

        overlay.add_overlay(zoom_box)

        # Center on device button in bottom-left
        center_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        center_box.set_halign(Gtk.Align.START)
        center_box.set_valign(Gtk.Align.END)
        center_box.set_margin_start(12)
        center_box.set_margin_bottom(12)

        self._center_btn = Gtk.Button.new_from_icon_name("find-location-symbolic")
        self._center_btn.add_css_class("map-control-button")
        self._center_btn.set_tooltip_text("My Location: center on this device and follow it")
        self._center_btn.update_property([Gtk.AccessibleProperty.LABEL], ["My Location"])
        self._center_btn.connect("clicked", self._on_center_device)
        center_box.append(self._center_btn)

        search_btn = Gtk.Button.new_from_icon_name("system-search-symbolic")
        search_btn.add_css_class("map-control-button")
        search_btn.set_tooltip_text("Find a node (Ctrl+F, or just type)")
        search_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Find a node"])
        search_btn.connect("clicked", lambda _b: self.start_search())
        center_box.append(search_btn)

        # In mock mode, add a "simulate movement" button
        if self._service.is_mock_mode():
            move_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
            move_btn.add_css_class("map-control-button")
            move_btn.set_tooltip_text("Simulate GPS movement")
            move_btn.connect("clicked", self._on_simulate_movement)
            center_box.append(move_btn)

        # GPS status beside My Location: text only, not a Tab stop
        self._gps_status = StatusPill("", state="offline")
        self._gps_status.add_css_class("map-gps-status")
        self._gps_status.set_valign(Gtk.Align.CENTER)
        center_box.append(self._gps_status)
        self._update_gps_status()

        overlay.add_overlay(center_box)

        # Find a node: typing on the map opens the search; Enter or a click on
        # a result centres the map on that node and opens its details.
        search_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        search_box.set_halign(Gtk.Align.CENTER)
        search_box.set_valign(Gtk.Align.START)
        search_box.set_margin_top(12)
        search_box.set_size_request(320, -1)
        self._search = ListSearch(
            self,
            "Find a node by name or key",
            self._on_search_changed,
            on_activate=lambda _q: self._go_to_first_result(),
            on_down=self._focus_first_result,
        )
        search_box.append(self._search)
        self._results = Gtk.ListBox.new()
        self._results.add_css_class("panel-card")
        self._results.connect("row-activated", self._on_result_activated)
        self._results.set_visible(False)
        search_box.append(self._results)
        overlay.add_overlay(search_box)

        # Mock mode indicator in top-left
        if self._service.is_mock_mode():
            mock_label = Gtk.Label(label="MOCK MODE")
            mock_label.add_css_class("status-pill")
            mock_label.add_css_class("warn")
            mock_label.set_halign(Gtk.Align.START)
            mock_label.set_valign(Gtk.Align.START)
            mock_label.set_margin_start(12)
            mock_label.set_margin_top(12)
            overlay.add_overlay(mock_label)

    def _on_zoom_button_clicked(self, _button: Gtk.Button, step: int) -> None:
        self._zoom(step)

    # -- Search ----------------------------------------------------------------

    def start_search(self) -> None:
        if hasattr(self, "_search"):
            self._search.start()

    def _on_search_changed(self, query: str) -> None:
        clear_children(self._results)
        if not query:
            self._results.set_visible(False)
            return
        matches = best_matches(self._service.list_peers(), query)
        for peer in matches[:MAX_RESULTS]:
            self._results.append(_result_row(peer))
        if not matches:
            self._results.append(_result_row(None))
        self._results.set_visible(True)

    def _first_result(self) -> Gtk.ListBoxRow | None:
        row = self._results.get_row_at_index(0)
        return row if row is not None and row.get_activatable() else None

    def _focus_first_result(self) -> None:
        row = self._first_result()
        if row is not None:
            row.grab_focus()

    def _go_to_first_result(self) -> None:
        row = self._first_result()
        if row is not None:
            self._go_to_peer(row.peer)  # type: ignore[attr-defined]

    def _on_result_activated(self, _list: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        peer = getattr(row, "peer", None)
        if peer is not None:
            self._go_to_peer(peer)

    def show_peer(self, peer_name: str) -> None:
        """Centre the map on ``peer_name`` and open its details (for navigate())."""
        peer = next((p for p in self._service.list_peers() if p.display_name == peer_name), None)
        if peer is not None and hasattr(self, "_viewport"):
            self._go_to_peer(peer)

    def _go_to_peer(self, peer: Peer) -> None:
        if peer.latitude is None or peer.longitude is None:
            return
        self._search.set_search_mode(False)
        self._await_fix = False
        self._set_following(False)
        self._programmatic_move = True
        self._viewport.set_zoom_level(max(self._viewport.get_zoom_level(), PEER_ZOOM))
        self._viewport.set_location(peer.latitude, peer.longitude)
        self._programmatic_move = False
        self._selected_peer = peer
        self._show_peer_details(peer)

    def _zoom(self, step: int) -> None:
        self._await_fix = False
        current = self._viewport.get_zoom_level()
        self._programmatic_move = True
        self._viewport.set_zoom_level(max(0, min(current + step, MAX_ZOOM)))
        self._programmatic_move = False

    def _on_center_device(self, _button: Gtk.Button) -> None:
        """Center the map on the device location and enable follow mode."""
        logger.debug("UI: center on device clicked")
        location = self._service.get_device_location()
        if location:
            lat, lon = location
            self._await_fix = False
            self._set_following(True)
            self._programmatic_move = True
            self._viewport.set_zoom_level(12)
            self._viewport.set_location(lat, lon)
            self._programmatic_move = False
        else:
            # No fix yet - show feedback
            if self._service.has_gps_fix():
                self._show_toast("GPS location unavailable")
            else:
                self._show_toast("GPS acquiring satellites...")

    def _on_viewport_moved(self, viewport: object, pspec: object) -> None:
        """Disable follow mode when user pans the map."""
        self._schedule_view_save()
        if self._programmatic_move:
            return
        self._await_fix = False
        if self._following:
            self._set_following(False)

    def _schedule_view_save(self) -> None:
        """Save the view once it has stopped moving (one write per pan, not per frame)."""
        if self._save_view_id:
            GLib.source_remove(self._save_view_id)
        self._save_view_id = GLib.timeout_add_seconds(3, self._save_view_timeout)

    def _save_view_timeout(self) -> bool:
        self._save_view_id = 0
        self.remember_view()
        return False

    def remember_view(self) -> None:
        """Store the current view; the map opens there next time."""
        if not SHUMATE_AVAILABLE:
            return
        try:
            self._service.save_map_view(
                self._viewport.get_latitude(),
                self._viewport.get_longitude(),
                self._viewport.get_zoom_level(),
            )
        except Exception:  # noqa: BLE001
            logger.exception("Could not save the map view")

    def _set_following(self, active: bool) -> None:
        """Toggle follow mode and update button visual."""
        self._following = active
        if active:
            self._center_btn.add_css_class("map-control-active")
        else:
            self._center_btn.remove_css_class("map-control-active")

    def _on_simulate_movement(self, _button: Gtk.Button) -> None:
        """Manually trigger GPS position cycle in mock mode."""
        logger.debug("UI: simulate GPS movement clicked")
        self._service.cycle_mock_gps()
        self._update_device_marker()

    def _cycle_mock_gps(self) -> bool:
        """Auto-cycle mock GPS position. GLib timeout callback."""
        if not self._service.is_mock_mode():
            return False
        self._service.cycle_mock_gps()
        return True  # Continue timeout

    def _load_archives(self):
        try:
            readers = saved_areas(tiles_directory())
        except Exception:
            logger.warning("Could not open saved map database", exc_info=True)
            readers = []
        shared_names = {reader.path.stem for reader in readers}
        for path in sorted(tiles_directory().glob("*.pmtiles")):
            if path.stem in shared_names:
                continue
            try:
                readers.append(ProtomapsReader(path))
            except Exception:
                logger.warning("Could not open PMTiles archive %s", path, exc_info=True)
        return ArchiveCollection(readers) if readers else None

    def _open_saved_areas(self, *_):
        page = SavedAreasView(self)
        self._pages.add_named(page, "areas")
        self._pages.set_visible_child(page)

    def _close_saved_areas(self, page):
        self._pages.set_visible_child_name("map")
        self._pages.remove(page)

    def _area_deleted(self):
        selected = self._selected_area
        self._archive = self._load_archives()
        readers = self._archive.readers if self._archive else []
        self._selected_area = next(
            (r for r in readers if selected and r.path == selected.path), None
        )
        self._set_tile_readers()

    def _update_hint(self):
        self._map_hint.set_label(
            "No saved maps. Choose Online map or Download area."
            if self._online_tiles
            else "No saved maps. Enable Downloads in Settings."
        )
        self._map_hint.set_visible(not self._archive and not self._hosted)

    def _set_tile_readers(self):
        readers = list(self._archive.readers) if self._archive else []
        if self._selected_area in readers:
            readers.remove(self._selected_area)
            readers.insert(0, self._selected_area)
        if self._hosted:
            readers.append(self._hosted)
        self._tiles.reader = ArchiveCollection(
            readers, offline_preview=bool(self._selected_area and not self._hosted)
        )
        self._install_renderer()
        self._update_hint()

    def _online_error(self, source, message):
        if self._hosted is source:
            self._online_btn.set_active(False)
            self._show_toast(message + " Online map switched off.")
        return False

    def _configured_key(self):
        return (
            self._service.get_settings().protomaps_api_key
            or os.getenv("MESHCORE_PROTOMAPS_API_KEY", "").strip()
        )

    def _toggle_online(self, button):
        if not button.get_active():
            if self._hosted:
                self._hosted.stop()
            self._hosted = None
        elif self._configured_key():
            self._api_key = self._configured_key()
            self._hosted = HostedTiles(
                self._api_key, lambda src, msg: GLib.idle_add(self._online_error, src, msg)
            )
        else:
            button.set_active(False)
            self._show_toast("Save your Protomaps API key in Settings, then choose Online map.")
            return
        self._set_tile_readers()

    def _visit_area(self, reader, center, zoom):
        # Overlapping archives can contain different imagery for the same tile.
        self._selected_area = reader
        self._set_tile_readers()
        self._viewport.set_location(center[1], center[0])
        self._viewport.set_zoom_level(zoom)

    def _area_saved(self, path, center, zoom):
        self._archive = self._load_archives()
        reader = (
            next((r for r in self._archive.readers if r.path == path), None)
            if self._archive
            else None
        )
        if reader is None:
            self._show_toast("Area saved but could not be opened")
            return
        self._visit_area(reader, center, zoom)
        page = self._pages.get_child_by_name("areas")
        if page is not None:
            page.reload_selection(reader)
        self._show_toast(f"Saved {path.stem}")

    def _apply_tile_setting(self) -> None:
        settings = self._service.get_settings()
        online = settings.online_map_tiles
        key = self._configured_key()
        if self._api_key != key:
            self._api_key = key
            if self._hosted:
                self._hosted.stop()
                if key and online:
                    self._toggle_online(self._online_btn)
                else:
                    self._online_btn.set_active(False)
        if online == self._online_tiles:
            return
        self._online_tiles = online
        self._area_btn.set_sensitive(online)
        self._online_btn.set_sensitive(online)
        if not online:
            self._online_btn.set_active(False)
        self._update_hint()
        page = self._pages.get_child_by_name("areas")
        if page is not None:
            page.update_refresh_button()

    def _on_events_available(self, _store: object) -> None:
        """Handle events-available signal — refresh peer markers."""
        self._apply_tile_setting()
        # Compare what the markers show, not how many there are: a moved or
        # renamed peer kept its old marker while the count stayed the same.
        state = marker_state(self._service.list_peers())
        if state != self._marker_state:
            self._marker_state = state
            self._refresh_markers()

    def _poll_gps(self) -> bool:
        """Poll GPS for new data (serial port). GLib timeout callback."""
        self._service.poll_gps()
        self._check_gps_status()
        self._update_gps_status()
        self._update_device_marker()
        return True

    def _update_gps_status(self) -> None:
        """The status beside My Location: fix, no fix, unavailable, fixed location."""
        text, pill = gps_status_label(self._service.get_gps_state())
        if self._gps_status.get_text() != text:
            logger.debug("UI: map GPS status %r", text)
            self._gps_status.set_text(text)
            self._gps_status.set_state(pill)

    def _check_gps_status(self) -> None:
        """Check GPS status and show toast for errors."""
        error = self._service.get_gps_error()
        if error and error not in self._shown_gps_errors:
            self._shown_gps_errors.add(error)
            logger.warning("GPS error: %s", error)
            self._show_toast(f"GPS: {error}")

    def _show_toast(self, message: str) -> None:
        """Show a toast message via the main window's toast overlay."""
        logger.debug("UI: toast %r", message)
        try:
            import gi

            gi.require_version("Adw", "1")

            root = self.get_root()
            if root is None:
                return

            # Look for toast overlay on the main window
            toast_overlay = getattr(root, "_toast_overlay", None)
            if toast_overlay is not None and hasattr(toast_overlay, "add_toast"):
                toast_overlay.add_toast(new_toast(message))
        except Exception as e:
            print(f"[MapView] Toast error: {e}", file=sys.stderr)

    def _refresh_markers(self) -> None:
        """Refresh all peer markers."""
        peers = self._service.list_peers()
        self._marker_state = marker_state(peers)

        # Track which peers we've seen
        seen_ids: set[str] = set()

        for peer in peers:
            if peer.latitude is None or peer.longitude is None:
                continue

            seen_ids.add(peer.peer_id)

            look = (peer.display_name, peer.is_repeater, peer.is_favorite)
            if peer.peer_id in self._peer_markers and self._marker_looks.get(peer.peer_id) != look:
                # renamed or restyled: the marker's label is built once, rebuild it
                self._marker_layer.remove_marker(self._peer_markers.pop(peer.peer_id))
            self._marker_looks[peer.peer_id] = look
            if peer.peer_id in self._peer_markers:
                # Update existing marker position
                marker = self._peer_markers[peer.peer_id]
                marker.set_location(peer.latitude, peer.longitude)
            else:
                # Create new marker
                marker = self._create_peer_marker(peer)
                self._peer_markers[peer.peer_id] = marker
                self._marker_layer.add_marker(marker)

        # Remove markers for peers no longer in list
        for peer_id in list(self._peer_markers.keys()):
            if peer_id not in seen_ids:
                marker = self._peer_markers.pop(peer_id)
                self._marker_layer.remove_marker(marker)

        # Update device marker
        self._update_device_marker()

    def _create_peer_marker(self, peer: Peer) -> Shumate.Marker:
        """Create a marker for a peer."""
        marker = Shumate.Marker.new()
        marker.set_location(peer.latitude, peer.longitude)

        # Create marker widget
        marker_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        marker_box.set_halign(Gtk.Align.CENTER)

        # Marker dot
        dot = Gtk.DrawingArea()
        dot.set_size_request(16, 16)
        dot.set_draw_func(self._draw_marker_dot, peer)
        marker_box.append(dot)

        # Label
        label = Gtk.Label(label=peer.display_name)
        label.add_css_class("map-marker-label")
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_max_width_chars(12)
        marker_box.append(label)

        marker.set_child(marker_box)

        # Store peer reference for click handling
        setattr(marker, "_peer", peer)

        # Make marker clickable
        click = Gtk.GestureClick.new()
        click.connect("released", self._on_marker_clicked, marker)
        marker_box.add_controller(click)

        return marker

    def _draw_marker_dot(
        self,
        area: Gtk.DrawingArea,
        cr: object,  # cairo.Context
        width: int,
        height: int,
        peer: Peer,
    ) -> None:
        """Draw a marker dot."""
        # Choose color based on peer type
        if peer.is_repeater:
            # Warn color (orange)
            cr.set_source_rgba(0.937, 0.725, 0.247, 1.0)  # #efb93f
        else:
            # Text color (light)
            cr.set_source_rgba(0.906, 0.933, 0.973, 1.0)  # #e7eef8

        # Draw filled circle
        cr.arc(width / 2, height / 2, 6, 0, 2 * 3.14159)
        cr.fill()

        # Draw border
        cr.set_source_rgba(0.180, 0.235, 0.286, 1.0)  # #2e3a49
        cr.arc(width / 2, height / 2, 6, 0, 2 * 3.14159)
        cr.set_line_width(2)
        cr.stroke()

    def _update_device_marker(self) -> None:
        """Update or create the device location marker."""
        location = self._service.get_device_location()

        if location is None:
            if self._device_marker is not None:
                self._marker_layer.remove_marker(self._device_marker)
                self._device_marker = None
            if self._following:
                self._set_following(False)
            return

        lat, lon = location

        if self._device_marker is None:
            self._device_marker = self._create_device_marker(lat, lon)
            self._marker_layer.add_marker(self._device_marker)
        else:
            self._device_marker.set_location(lat, lon)

        # The first GPS fix since start: centre on it once, unless the user
        # has moved the map meanwhile (a fixed position from Settings is no fix)
        if self._await_fix and self._service.has_gps_fix():
            self._await_fix = False
            self._programmatic_move = True
            self._viewport.set_zoom_level(max(self._viewport.get_zoom_level(), DEVICE_ZOOM))
            self._viewport.set_location(lat, lon)
            self._programmatic_move = False

        # Keep map centered on device when following
        if self._following:
            self._programmatic_move = True
            self._viewport.set_location(lat, lon)
            self._programmatic_move = False

    def _create_device_marker(self, lat: float, lon: float) -> Shumate.Marker:
        """Create a marker for the device location."""
        marker = Shumate.Marker.new()
        marker.set_location(lat, lon)

        # Create marker widget with pulsing effect
        marker_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        marker_box.set_halign(Gtk.Align.CENTER)

        # Marker dot with accent color
        dot = Gtk.DrawingArea()
        dot.set_size_request(20, 20)
        dot.set_draw_func(self._draw_device_dot, None)
        marker_box.append(dot)

        # Label
        label = Gtk.Label(label="You")
        label.add_css_class("map-marker-label")
        marker_box.append(label)

        marker.set_child(marker_box)
        return marker

    def _draw_device_dot(
        self,
        area: Gtk.DrawingArea,
        cr: object,  # cairo.Context
        width: int,
        height: int,
        _data: object,
    ) -> None:
        """Draw the device marker dot with accent color."""
        # Outer ring (semi-transparent)
        cr.set_source_rgba(0.208, 0.761, 0.608, 0.3)  # #35c29b at 30%
        cr.arc(width / 2, height / 2, 9, 0, 2 * 3.14159)
        cr.fill()

        # Inner dot (solid accent)
        cr.set_source_rgba(0.208, 0.761, 0.608, 1.0)  # #35c29b
        cr.arc(width / 2, height / 2, 5, 0, 2 * 3.14159)
        cr.fill()

    def _on_marker_clicked(
        self,
        gesture: Gtk.GestureClick,
        n_press: int,
        x: float,
        y: float,
        marker: Shumate.Marker,
    ) -> None:
        """Handle marker click to show details."""
        peer = getattr(marker, "_peer", None)
        if peer is None:
            return

        logger.debug("UI: map marker clicked peer=%s", peer.display_name)
        self._selected_peer = peer
        self._show_peer_details(peer)

    def _show_peer_details(self, peer: Peer) -> None:
        """Show details panel for a peer."""
        self._details_title.set_text(peer.display_name)
        self._clear_details()

        # Type badge
        type_label = Gtk.Label(label="Repeater" if peer.is_repeater else "Contact")
        type_label.add_css_class("status-pill")
        type_label.add_css_class("warn" if peer.is_repeater else "ok")
        type_label.set_halign(Gtk.Align.START)
        self._details_content.append(type_label)

        # Location
        if peer.latitude is not None and peer.longitude is not None:
            coord_str = f"{peer.latitude:.6f}, {peer.longitude:.6f}"
            self._details_content.append(DetailRow("Location:", coord_str))

        if peer.location_updated:
            time_str = to_local(peer.location_updated).strftime("%H:%M")
            self._details_content.append(DetailRow("Updated:", time_str))

        # Signal info
        if peer.rssi is not None:
            self._details_content.append(DetailRow("RSSI:", format_rssi(peer.rssi)))
        if peer.snr is not None:
            self._details_content.append(DetailRow("SNR:", format_snr(peer.snr)))

        # Last seen
        if peer.last_advert_time:
            time_str = to_local(peer.last_advert_time).strftime("%b %d at %H:%M")
            self._details_content.append(DetailRow("Last seen:", time_str))

        # Action buttons (only for contacts)
        if not peer.is_repeater:
            actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            actions.set_margin_top(16)

            message_btn = Gtk.Button.new_with_label("Send Message")
            message_btn.connect("clicked", self._on_send_message_clicked, peer)
            actions.append(message_btn)

            self._details_content.append(actions)

        # Close button
        close_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        close_box.set_halign(Gtk.Align.END)
        close_box.set_margin_top(8)

        close_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close_btn.add_css_class("flat")
        close_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Close details"])
        close_btn.connect("clicked", self._on_close_details)
        close_box.append(close_btn)

        self._details_panel.prepend(close_box)
        self._details_panel.set_visible(True)

    def _clear_details(self) -> None:
        """Clear the details content area."""
        clear_children(self._details_content)

        # Also remove close button if present
        child = self._details_panel.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            if child != self._details_title and child != self._details_content:
                self._details_panel.remove(child)
            child = next_child

    def close_active_detail(self) -> bool:
        """Close the details panel if open. Returns True if something was closed."""
        if hasattr(self, "_details_panel") and self._details_panel.get_visible():
            self._selected_peer = None
            self._details_panel.set_visible(False)
            return True
        return False

    def get_default_focus(self) -> Gtk.Widget:
        """Focus the open area picker or the map canvas when shown."""
        if self._area_picker_focus is not None and self._area_picker_focus.get_mapped():
            return self._area_picker_focus
        if hasattr(self, "_map_widget"):
            return self._map_widget
        return self

    def _on_close_details(self, _button: Gtk.Button) -> None:
        """Close the details panel."""
        self._selected_peer = None
        self._details_panel.set_visible(False)

    def _on_send_message_clicked(self, _button: Gtk.Button, peer: Peer) -> None:
        """Navigate to messages view and start a conversation with this peer."""
        navigate(self, "messages", ("select_dm", peer.display_name))
