from __future__ import annotations

import logging
from datetime import date
from typing import TYPE_CHECKING

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import GLib, Gtk, Pango

if TYPE_CHECKING:
    pass

from meshcore_console.core.models import Peer
from meshcore_console.core.radio import format_rssi, format_snr
from meshcore_console.core.search import peer_matches
from meshcore_console.core.services import MeshcoreService
from meshcore_console.ui_gtk.helpers import clear_children, navigate
from meshcore_console.ui_gtk.layout import Layout
from meshcore_console.ui_gtk.node_actions import node_actions
from meshcore_console.ui_gtk.state import UiEventStore
from meshcore_console.core.time import to_local
from meshcore_console.ui_gtk.widgets import (
    DetailRow,
    EmptyState,
    ListSearch,
    PathVisualization,
    PeerListRow,
)
from meshcore_console.ui_gtk.widgets.context_menu import attach_context_menu
from meshcore_console.ui_gtk.widgets.node_badge import STYLE_DEFAULT, STYLE_SELF

logger = logging.getLogger(__name__)


def format_public_key(key: str | None) -> str:
    """Format public key as two-byte hex chunks."""
    if not key:
        return "Unknown"
    # Split into 4-char (2 byte) chunks
    chunks = [key[i : i + 4] for i in range(0, len(key), 4)]
    return " ".join(chunks)


def format_coordinates(lat: float | None, lon: float | None) -> str:
    """Format lat/lon coordinates for display."""
    if lat is None or lon is None:
        return "Unknown"
    lat_dir = "N" if lat >= 0 else "S"
    lon_dir = "E" if lon >= 0 else "W"
    return f"{abs(lat):.5f}° {lat_dir}, {abs(lon):.5f}° {lon_dir}"


class PeersView(Gtk.Box):
    def __init__(self, service: MeshcoreService, event_store: UiEventStore, layout: Layout) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._service = service
        self._event_store = event_store
        self._last_peer_snapshot: dict[int, tuple] = {}
        self._selected_peer: Peer | None = None
        self._refreshing = False
        self._peer_telemetry: dict[str, dict] = {}
        self._query = ""

        # Typing anywhere in the view searches both lists, by name or key
        # prefix; the bar takes no room until then.
        self._search = ListSearch(
            self,
            "Search contacts and repeaters by name or key",
            self._on_search_changed,
            on_activate=lambda _q: self._select_first_match(),
            on_down=self._focus_first_match,
        )
        self.append(self._search)
        columns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        columns.set_vexpand(True)
        self.append(columns)

        # Column 1: Contacts
        contacts_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        contacts_column.add_css_class("panel-card")
        contacts_column.set_size_request(layout.peers_list_width, -1)

        contacts_header = Gtk.Label(label="Contacts")
        contacts_header.add_css_class("panel-title")
        contacts_header.set_halign(Gtk.Align.START)
        contacts_header.set_margin_start(12)
        contacts_header.set_margin_top(10)
        contacts_header.set_margin_bottom(8)
        header = Gtk.Box(spacing=8)
        contacts_header.set_hexpand(True)
        header.append(contacts_header)
        self._pending = Gtk.MenuButton(label="Pending")
        self._pending.set_valign(Gtk.Align.CENTER)
        self._pending.set_tooltip_text("Recent adverts skipped by contact settings")
        self._pending.set_popover(Gtk.Popover())
        self._pending.get_popover().connect("show", self._show_pending)
        self._pending.set_visible(bool(service.pending_contacts()))
        header.append(self._pending)
        contacts_column.append(header)

        contacts_scroll = Gtk.ScrolledWindow.new()
        contacts_scroll.set_vexpand(True)
        contacts_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._contacts_list = Gtk.ListBox.new()
        self._contacts_list.add_css_class("peer-list")
        self._contacts_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._contacts_list.connect("row-selected", self._on_peer_selected)
        # A click shows the details; Enter or a double-click opens the DM.
        self._contacts_list.set_activate_on_single_click(False)
        self._contacts_list.connect("row-activated", self._on_contact_activated)
        contacts_scroll.set_child(self._contacts_list)
        contacts_column.append(contacts_scroll)

        columns.append(contacts_column)

        # Column 2: Repeaters/Network
        network_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        network_column.add_css_class("panel-card")
        network_column.set_size_request(layout.peers_list_width, -1)

        network_header = Gtk.Label(label="Repeaters")
        network_header.add_css_class("panel-title")
        network_header.set_halign(Gtk.Align.START)
        network_header.set_margin_start(12)
        network_header.set_margin_top(10)
        network_header.set_margin_bottom(8)
        network_column.append(network_header)

        network_scroll = Gtk.ScrolledWindow.new()
        network_scroll.set_vexpand(True)
        network_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._network_list = Gtk.ListBox.new()
        self._network_list.add_css_class("peer-list")
        self._network_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._network_list.connect("row-selected", self._on_peer_selected)
        network_scroll.set_child(self._network_list)
        network_column.append(network_scroll)

        columns.append(network_column)

        # Column 3: Details panel
        details_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        details_column.add_css_class("panel-card")
        details_column.set_hexpand(True)

        self._details_title = Gtk.Label(label="Select a peer")
        self._details_title.add_css_class("panel-title")
        self._details_title.set_halign(Gtk.Align.START)
        self._details_title.set_margin_start(12)
        self._details_title.set_margin_top(10)
        self._details_title.set_margin_bottom(8)
        details_column.append(self._details_title)

        self._details_scroll = Gtk.ScrolledWindow.new()
        details_scroll = self._details_scroll
        details_scroll.set_vexpand(True)
        details_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._details_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._details_content.set_margin_start(12)
        self._details_content.set_margin_end(12)
        self._details_content.set_margin_bottom(12)
        details_scroll.set_child(self._details_content)
        details_column.append(details_scroll)

        columns.append(details_column)

        for listbox in (self._contacts_list, self._network_list):
            listbox.set_filter_func(self._row_matches)
            listbox.set_placeholder(EmptyState("No match"))

        self._show_empty_details()
        self._refresh_peers()
        self._event_store.connect("events-available", lambda _store: self._poll_peers())

    def _show_pending(self, popover: Gtk.Popover) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        status = Gtk.Label(label="Recent adverts · this session", xalign=0)
        box.append(status)
        scroll = Gtk.ScrolledWindow(min_content_height=230, min_content_width=320)
        box.append(scroll)
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        scroll.set_child(rows)

        def approve(button: Gtk.Button, key: str) -> None:
            if self._service.add_pending_contact(key):
                popover.popdown()
                self._poll_peers()
            elif key in self._service.pending_contacts():
                status.set_text("Contact list full. No eligible replacement.")
            else:
                status.set_text("Advert expired. Reopen Pending.")
                button.set_sensitive(False)

        for key, name in self._service.pending_contacts().items():
            row = Gtk.Box(spacing=8)
            label = Gtk.Label(
                label=name,
                xalign=0,
                hexpand=True,
                max_width_chars=20,
                ellipsize=Pango.EllipsizeMode.END,
            )
            label.set_tooltip_text(key)
            row.append(label)
            row.append(Gtk.Label(label=key[:10]))
            button = Gtk.Button(label="Add")
            button.connect("clicked", approve, key)
            row.append(button)
            rows.append(row)
        popover.set_child(box)

    # -- Search ----------------------------------------------------------------

    def start_search(self) -> None:
        self._search.start()

    def _row_matches(self, row: Gtk.ListBoxRow) -> bool:
        if not self._query:
            return True
        peer = getattr(row, "peer", None)  # the "No contacts yet" row has none
        return peer is not None and peer_matches(peer, self._query)

    def _on_search_changed(self, query: str) -> None:
        self._query = query
        for listbox in (self._contacts_list, self._network_list):
            listbox.invalidate_filter()

    def _first_match(self) -> Gtk.ListBoxRow | None:
        for listbox in (self._contacts_list, self._network_list):
            i = 0
            while (row := listbox.get_row_at_index(i)) is not None:
                if row.get_child_visible() and getattr(row, "peer", None) is not None:
                    return row
                i += 1
        return None

    def _focus_first_match(self) -> None:
        row = self._first_match()
        if row is not None:
            row.grab_focus()

    def _select_first_match(self) -> None:
        row = self._first_match()
        if row is not None:
            listbox = row.get_parent()
            if isinstance(listbox, Gtk.ListBox):
                listbox.select_row(row)
            row.grab_focus()

    @staticmethod
    def _peer_snapshot(peers: list[Peer]) -> dict[int, tuple]:
        # Rows and their menu callbacks hold the Peer object. Replace a row
        # when the object changes or when its displayed values change in place.
        today = date.today()
        return {
            id(p): (
                p.peer_id,
                today,
                p.display_name,
                p.public_key,
                p.is_repeater,
                p.is_favorite,
                p.last_advert_time,
                p.signal_quality,
                p.rssi,
                p.snr,
            )
            for p in peers
        }

    def _poll_peers(self) -> bool:
        """Check for peer changes and refresh if needed."""
        peers = self._service.list_peers()
        self._pending.set_visible(bool(self._service.pending_contacts()))
        snapshot = self._peer_snapshot(peers)
        if snapshot != self._last_peer_snapshot:
            self._refresh_peers()
        return True

    def _refresh_peers(self) -> None:
        """Refresh the peers list display, preserving selection, focus and the
        details panel.

        This runs on every advert anywhere in the mesh.  The rebuild used to
        re-render the details panel (scroll jumped to the top, an in-flight
        telemetry request lost its spinner and the button re-armed, inviting
        duplicate requests) and move keyboard focus to another row.
        """
        selected_name = self._selected_peer.display_name if self._selected_peer else None
        focus_list, focus_index = self._focused_row()
        self._refreshing = True
        try:
            self._rebuild_lists(selected_name)
        finally:
            self._refreshing = False
        # The new rows aren't mapped until the next frame, so restore focus
        # (and undo the selection GTK makes when focus falls back to the list)
        # once they are.
        GLib.idle_add(self._restore_focus, selected_name is None, focus_list, focus_index)

    def _restore_focus(
        self, had_no_selection: bool, focus_list: Gtk.ListBox | None, focus_index: int
    ) -> bool:
        if focus_list is not None:
            row = focus_list.get_row_at_index(focus_index)
            if row is not None:
                row.grab_focus()
        if had_no_selection:
            self._refreshing = True  # a rebuild must not select anything by itself
            try:
                for listbox in (self._contacts_list, self._network_list):
                    listbox.unselect_all()
            finally:
                self._refreshing = False
        return False

    def _focused_row(self) -> tuple[Gtk.ListBox | None, int]:
        root = self.get_root()
        focus = root.get_focus() if root is not None else None
        if isinstance(focus, Gtk.ListBoxRow):
            for listbox in (self._contacts_list, self._network_list):
                if focus.get_parent() is listbox:
                    return listbox, focus.get_index()
        return None, -1

    def _rebuild_lists(self, selected_name: str | None) -> None:
        peers = self._service.list_peers()
        snapshot = self._peer_snapshot(peers)
        # Remove changed or missing rows before inserting replacements.
        # This lets unchanged rows slide into their sorted positions.
        for listbox in (self._contacts_list, self._network_list):
            for row in list(listbox):
                if isinstance(row, PeerListRow):
                    key = id(row.peer)
                    if key in snapshot and self._last_peer_snapshot.get(key) == snapshot[key]:
                        continue
                listbox.remove(row)
        self._last_peer_snapshot = snapshot

        contacts = sorted(
            (p for p in peers if not p.is_repeater),
            key=lambda p: (p.is_favorite, p.last_advert_time is not None, p.last_advert_time),
            reverse=True,
        )
        network = sorted(
            (p for p in peers if p.is_repeater),
            key=lambda p: (p.is_favorite, p.last_advert_time is not None, p.last_advert_time),
            reverse=True,
        )

        self._populate_list(self._contacts_list, contacts, "No contacts yet")
        self._populate_list(self._network_list, network, "No repeaters yet")

        # Restore selection
        if selected_name:
            self._reselect_peer(selected_name)

    def _populate_list(self, listbox: Gtk.ListBox, peers: list[Peer], empty_msg: str) -> None:
        """Populate a listbox with peers."""
        if not peers:
            row = Gtk.ListBoxRow.new()
            row.set_selectable(False)
            row.set_child(EmptyState(empty_msg))
            listbox.append(row)
            return

        retained = {id(row.peer): row for row in listbox}
        for index, peer in enumerate(peers):
            existing = retained.get(id(peer))
            if existing is not None:
                if existing.get_index() != index:
                    listbox.remove(existing)
                    listbox.insert(existing, index)
                continue
            row = PeerListRow(peer)
            attach_context_menu(
                row,
                lambda peer=peer: node_actions(
                    self, self._service, peer, "peers", lambda: GLib.idle_add(self._refresh_peers)
                ),
            )
            listbox.insert(row, index)

    def _on_peer_selected(self, listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        """Handle peer selection to show details."""
        if self._refreshing:
            # Rows are being rebuilt: keep the details panel as it is, only
            # pick up the fresh Peer object for the same selection.
            peer = getattr(row, "peer", None) if row is not None else None
            if peer is not None and self._selected_peer is not None:
                if peer.display_name == self._selected_peer.display_name:
                    self._selected_peer = peer
            return
        # Deselect the other list
        other = self._network_list if listbox == self._contacts_list else self._contacts_list
        other.unselect_all()

        if row is None:
            if listbox.get_selected_row() is None and other.get_selected_row() is None:
                self._selected_peer = None  # or the next refresh re-selects it
            self._show_empty_details()
            return

        peer = getattr(row, "peer", None)
        if peer is None:
            self._show_empty_details()
            return

        logger.debug("UI: peer selected name=%s id=%s", peer.display_name, peer.peer_id)
        self._selected_peer = peer
        self._show_peer_details(peer)

    def get_default_focus(self) -> Gtk.Widget:
        """Return the widget that should receive focus when this view is shown."""
        return self._contacts_list

    def _show_empty_details(self) -> None:
        """Show empty state in details panel."""
        self._details_title.set_text("Peer Details")
        self._clear_details()
        self._details_content.append(
            EmptyState("Select a contact or repeater to view details", vexpand=True)
        )

    def _clear_details(self) -> None:
        """Clear the details content area."""
        clear_children(self._details_content)

    def _show_peer_details(self, peer: Peer) -> None:
        """Show details for a selected peer."""
        self._details_title.set_text(peer.display_name)
        self._clear_details()

        # Type badge
        type_label = Gtk.Label(label="Repeater" if peer.is_repeater else "Contact")
        type_label.add_css_class("status-pill")
        type_label.add_css_class("ok" if not peer.is_repeater else "warn")
        type_label.set_halign(Gtk.Align.START)
        self._details_content.append(type_label)

        # The actions come first: below all the sections they were off screen.
        self._details_content.append(self._build_actions(peer))

        # === Signal Section ===
        self._add_section_header("Signal")

        if peer.rssi is not None:
            self._details_content.append(DetailRow("RSSI:", format_rssi(peer.rssi)))
        if peer.snr is not None:
            self._details_content.append(DetailRow("SNR:", format_snr(peer.snr)))
        if peer.signal_quality is not None:
            self._details_content.append(DetailRow("Quality:", f"{peer.signal_quality}%"))

        if peer.rssi is None and peer.snr is None and peer.signal_quality is None:
            no_signal = Gtk.Label(label="No signal data available")
            no_signal.add_css_class("panel-muted")
            no_signal.set_halign(Gtk.Align.START)
            self._details_content.append(no_signal)

        # === Location Section ===
        self._add_section_header("Location")

        if peer.latitude is not None and peer.longitude is not None:
            coords = format_coordinates(peer.latitude, peer.longitude)
            self._details_content.append(DetailRow("Coordinates:", coords))

            if peer.location_updated:
                loc_time = to_local(peer.location_updated).strftime("%b %d at %H:%M")
                self._details_content.append(DetailRow("Updated:", loc_time))
        else:
            no_loc = Gtk.Label(label="No location reported")
            no_loc.add_css_class("panel-muted")
            no_loc.set_halign(Gtk.Align.START)
            self._details_content.append(no_loc)

        # === Last Seen Section ===
        self._add_section_header("Activity")

        if peer.last_advert_time:
            time_str = to_local(peer.last_advert_time).strftime("%b %d, %Y at %I:%M %p")
            self._details_content.append(DetailRow("Last Seen:", time_str))
        else:
            self._details_content.append(DetailRow("Last Seen:", "Unknown"))

        # === Network Path Section ===
        self._add_section_header("Network Path")

        if peer.last_path:
            peer_prefix = (peer.public_key or peer.display_name)[:2].upper()
            self_key = self._service.get_self_public_key()
            self_prefix = (self_key or "")[:2].upper() or "Me"
            self_name = self._service.get_status().node_id
            path = PathVisualization(
                hops=peer.last_path,
                peers=self._service.list_peers(),
                start=(self_prefix, self_name, None, STYLE_SELF),
                end=(peer_prefix, peer.display_name, peer, STYLE_DEFAULT),
            )
            self._details_content.append(path)
        else:
            direct_label = Gtk.Label(label="Direct connection (no hops)")
            direct_label.add_css_class("panel-muted")
            direct_label.set_halign(Gtk.Align.START)
            self._details_content.append(direct_label)

        # === Public Key Section ===
        self._add_section_header("Public Key")

        key_text = format_public_key(peer.public_key)
        key_label = Gtk.Label(label=key_text)
        key_label.add_css_class("analyzer-raw")
        key_label.set_halign(Gtk.Align.START)
        key_label.set_wrap(True)
        key_label.set_wrap_mode(Pango.WrapMode.CHAR)
        key_label.set_selectable(True)
        self._details_content.append(key_label)

        # === Cached Telemetry ===
        cached = self._peer_telemetry.get(peer.peer_id)
        if cached is not None:
            self._render_telemetry(cached)

    def _build_actions(self, peer: Peer) -> Gtk.FlowBox:
        """The peer's action buttons (wrapping rather than widening the window)."""
        actions = Gtk.FlowBox()
        actions.set_selection_mode(Gtk.SelectionMode.NONE)
        actions.set_column_spacing(8)
        actions.set_row_spacing(8)
        actions.set_max_children_per_line(3)

        fav_label = "☆ Favorite" if not peer.is_favorite else "★ Unfavorite"
        fav_btn = Gtk.Button.new_with_label(fav_label)
        fav_btn.connect("clicked", self._on_toggle_favorite_clicked, peer)
        actions.append(fav_btn)

        if not peer.is_repeater:
            message_btn = Gtk.Button.new_with_label("Send Message")
            message_btn.add_css_class("suggested-action")
            message_btn.set_tooltip_text("Enter or a double-click on the contact does this too")
            message_btn.connect("clicked", self._on_send_message_clicked, peer)
            actions.append(message_btn)

        telem_btn = Gtk.Button.new_with_label("Request Telemetry")
        telem_btn.connect("clicked", self._on_request_telemetry_clicked, peer)
        actions.append(telem_btn)

        if peer.latitude is not None and peer.longitude is not None:
            map_btn = Gtk.Button.new_with_label("Show on Map")
            map_btn.connect(
                "clicked", lambda _b: navigate(self, "map", ("show_peer", peer.display_name))
            )
            actions.append(map_btn)
        return actions

    def _add_section_header(self, title: str) -> None:
        """Add a section header to the details panel."""
        header = Gtk.Label(label=title)
        header.add_css_class("message-detail-header")
        header.set_halign(Gtk.Align.START)
        header.set_margin_top(12)
        self._details_content.append(header)

    def select_peer(self, peer_id: str) -> None:
        """Select a peer programmatically and show its details."""
        self._search.set_search_mode(False)  # the search could be hiding it
        for listbox in (self._contacts_list, self._network_list):
            index = 0
            while True:
                row = listbox.get_row_at_index(index)
                if row is None:
                    break
                peer = getattr(row, "peer", None)
                if peer and peer.peer_id == peer_id:
                    listbox.select_row(row)
                    return
                index += 1

    def _reselect_peer(self, display_name: str) -> None:
        """Re-select a peer by name after a list refresh."""
        for listbox in (self._contacts_list, self._network_list):
            index = 0
            while True:
                row = listbox.get_row_at_index(index)
                if row is None:
                    break
                peer = getattr(row, "peer", None)
                if peer and peer.display_name == display_name:
                    listbox.select_row(row)
                    return
                index += 1

    def _on_toggle_favorite_clicked(self, _button: Gtk.Button, peer: Peer) -> None:
        """Toggle the favorite status of a peer."""
        logger.debug(
            "UI: toggle favorite peer=%s currently=%s", peer.display_name, peer.is_favorite
        )
        self._service.set_favorite(peer.peer_id, not peer.is_favorite)
        GLib.idle_add(self._refresh_peers)

    def _on_send_message_clicked(self, _button: Gtk.Button | None, peer: Peer) -> None:
        """Navigate to messages view and start a conversation with this peer."""
        logger.debug("UI: send message to peer=%s", peer.display_name)
        navigate(self, "messages", ("select_dm", peer.display_name))

    def _on_contact_activated(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        peer = getattr(row, "peer", None)
        if peer is not None:
            self._on_send_message_clicked(None, peer)

    def _on_request_telemetry_clicked(self, button: Gtk.Button, peer: Peer) -> None:
        """Request telemetry from a peer in a background thread."""
        import threading

        button.set_sensitive(False)
        button.set_label("Requesting...")

        # A spinner at the end, where the result will appear
        spinner_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        spinner_box.set_halign(Gtk.Align.START)
        spinner = Gtk.Spinner()
        spinner.start()
        spinner_box.append(spinner)
        spinner_label = Gtk.Label(label="Waiting for telemetry response...")
        spinner_label.add_css_class("panel-muted")
        spinner_box.append(spinner_label)
        self._details_content.append(spinner_box)
        self._scroll_details_to_bottom()

        def _do_request() -> None:
            try:
                logger.debug("telemetry request starting for peer=%s", peer.display_name)
                result = self._service.request_telemetry(peer.display_name)
                logger.debug("telemetry request result: %s", result)
                GLib.idle_add(self._show_telemetry_result, spinner_box, button, peer, result)
            except Exception as exc:
                logger.exception("telemetry request failed for peer=%s", peer.display_name)
                GLib.idle_add(self._show_telemetry_error, spinner_box, button, peer, str(exc))

        threading.Thread(target=_do_request, daemon=True, name="telemetry-req").start()

    def _show_telemetry_result(
        self, spinner_box: Gtk.Box, button: Gtk.Button, peer: Peer, result: dict
    ) -> None:
        """Display telemetry results in the details panel (called on main thread)."""
        self._peer_telemetry[peer.peer_id] = result

        if self._selected_peer is None or self._selected_peer.peer_id != peer.peer_id:
            return

        if spinner_box.get_parent() is not None:
            self._details_content.remove(spinner_box)
        button.set_sensitive(True)
        button.set_label("Request Telemetry")

        self._render_telemetry(result)
        self._scroll_details_to_bottom()

    def _show_telemetry_error(
        self, spinner_box: Gtk.Box, button: Gtk.Button, peer: Peer, error: str
    ) -> None:
        """Display telemetry error in the details panel (called on main thread)."""
        if self._selected_peer is None or self._selected_peer.peer_id != peer.peer_id:
            return

        if spinner_box.get_parent() is not None:
            self._details_content.remove(spinner_box)
        button.set_sensitive(True)
        button.set_label("Request Telemetry")

        self._add_section_header("Telemetry")

        err_scroll = Gtk.ScrolledWindow()
        err_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        err_scroll.set_max_content_height(120)
        err_scroll.set_propagate_natural_height(True)

        err_label = Gtk.Label(label=f"Request failed: {error}")
        err_label.add_css_class("panel-muted")
        err_label.set_halign(Gtk.Align.START)
        err_label.set_wrap(True)
        err_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        err_label.set_selectable(True)
        err_scroll.set_child(err_label)
        self._details_content.append(err_scroll)

        self._scroll_details_to_bottom()

    def _render_telemetry(self, result: dict) -> None:
        """Render telemetry data widgets into the details panel."""
        self._add_section_header("Telemetry")

        if not result or not result.get("success"):
            reason = result.get("reason", "No telemetry data returned") if result else "No response"
            no_data = Gtk.Label(label=reason)
            no_data.add_css_class("panel-muted")
            no_data.set_halign(Gtk.Align.START)
            self._details_content.append(no_data)
            return

        rtt = result.get("rtt_ms")
        if rtt is not None:
            self._details_content.append(DetailRow("RTT:", f"{rtt:.0f} ms"))

        telemetry = result.get("telemetry_data") or {}
        sensors = telemetry.get("sensors", [])

        if not sensors:
            text = telemetry.get("formatted") or result.get("response_text") or "No sensor data"
            fallback = Gtk.Label(label=text)
            fallback.add_css_class("panel-muted")
            fallback.set_halign(Gtk.Align.START)
            self._details_content.append(fallback)
            return

        for sensor in sensors:
            value = sensor.get("value")
            sensor_type = sensor.get("type", "Unknown")

            if isinstance(value, dict) and "latitude" in value:
                self._details_content.append(
                    DetailRow(
                        "Location:", format_coordinates(value["latitude"], value["longitude"])
                    )
                )
                alt = value.get("altitude")
                if alt is not None and alt != 0.0:
                    self._details_content.append(DetailRow("Altitude:", f"{alt:.1f} m"))
            elif sensor_type == "Voltage":
                self._details_content.append(DetailRow("Battery:", f"{value:.2f} V"))
            elif sensor_type == "Temperature":
                self._details_content.append(DetailRow("Temperature:", f"{value:.1f} °C"))
            elif sensor_type == "Humidity":
                self._details_content.append(DetailRow("Humidity:", f"{value:.0f}%"))
            elif sensor_type == "Barometer":
                self._details_content.append(DetailRow("Pressure:", f"{value:.1f} hPa"))
            else:
                self._details_content.append(DetailRow(f"{sensor_type}:", str(value)))

    def _scroll_details_to_bottom(self) -> None:
        """Scroll the details panel to the bottom after content is added."""

        def _do_scroll() -> bool:
            vadj = self._details_scroll.get_vadjustment()
            vadj.set_value(vadj.get_upper())
            return False

        # Defer so GTK has time to allocate the new widgets
        GLib.idle_add(_do_scroll)
