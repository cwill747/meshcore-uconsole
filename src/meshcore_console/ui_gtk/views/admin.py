from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from meshcore_console.core.enums import EventType
from meshcore_console.core.models import Peer
from meshcore_console.core.radio import format_rssi, format_snr
from meshcore_console.core.search import peer_matches
from meshcore_console.core.services import MeshcoreService
from meshcore_console.core.time import to_local
from meshcore_console.meshcore.repeater_privacy import PASSWORD_WRITE, mask_command, mask_echo
from meshcore_console.ui_gtk.compat import build_alert_dialog, present_dialog
from meshcore_console.ui_gtk.helpers import clear_children
from meshcore_console.ui_gtk.layout import Layout
from meshcore_console.ui_gtk.node_actions import node_actions
from meshcore_console.ui_gtk.state import UiEventStore
from meshcore_console.ui_gtk.views.repeater_tabs import (
    AccessTab,
    NeighboursTab,
    OverviewTab,
    RepeaterJobs,
    SettingsTab,
)
from meshcore_console.ui_gtk.widgets import DetailRow, EmptyState, ListSearch
from meshcore_console.ui_gtk.widgets.context_menu import attach_context_menu

if TYPE_CHECKING:
    from meshcore_console.core.models import RepeaterLoginState

logger = logging.getLogger(__name__)

_MAX_HISTORY = 50


# Admin notebook: 0 Overview, 1 Neighbours, 2 Settings, 3 Access, 4 Console
CONSOLE_PAGE = 4


def repeater_list_state(peers: list[Peer], logged_in: list[str]) -> tuple:
    """What the repeater list shows; the list is rebuilt only when this changes."""
    shown = sorted(
        (p.display_name, p.public_key or "", p.is_favorite) for p in peers if p.is_repeater
    )
    return tuple(shown), tuple(sorted(logged_in))


class AdminView(Gtk.Box):
    def __init__(self, service: MeshcoreService, event_store: UiEventStore, layout: Layout) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._service = service
        self._event_store = event_store
        self._event_cursor = 0
        self._selected_repeater: Peer | None = None
        self._command_history: list[str] = []
        self._history_index = -1
        # one request to a repeater at a time, console and tabs alike
        self._jobs = RepeaterJobs(on_idle=self._on_jobs_idle)
        self._refreshing_list = False
        self._list_state: tuple | None = None

        # -- Left: repeater list -----------------------------------------------
        list_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        list_col.add_css_class("panel-card")
        list_col.set_size_request(layout.admin_list_width, -1)

        header = Gtk.Label(label="Repeaters")
        header.add_css_class("panel-title")
        header.set_halign(Gtk.Align.START)
        header.set_margin_start(12)
        header.set_margin_top(10)
        header.set_margin_bottom(8)
        list_col.append(header)

        # Typing in the list searches it, by name or key prefix
        self._query = ""
        self._search = ListSearch(
            list_col,
            "Search repeaters",
            self._on_search_changed,
            on_activate=lambda _q: self._select_first_match(),
            on_down=self._focus_first_match,
        )
        list_col.append(self._search)

        scroll = Gtk.ScrolledWindow.new()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._repeater_list = Gtk.ListBox.new()
        self._repeater_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._repeater_list.connect("row-selected", self._on_repeater_selected)
        self._repeater_list.set_filter_func(self._row_matches)
        self._repeater_list.set_placeholder(EmptyState("No match"))
        scroll.set_child(self._repeater_list)
        list_col.append(scroll)
        self.append(list_col)

        # -- Right: panel with notebook ----------------------------------------
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        panel.add_css_class("panel-card")
        panel.set_hexpand(True)

        self._panel_stack = Gtk.Stack.new()
        self._panel_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._panel_stack.set_transition_duration(150)

        # Empty state
        empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        empty.set_valign(Gtk.Align.CENTER)
        empty.set_halign(Gtk.Align.CENTER)
        empty_label = Gtk.Label(label="Select a repeater")
        empty_label.add_css_class("panel-muted")
        empty.append(empty_label)
        self._panel_stack.add_named(empty, "empty")

        # Admin panel with title + notebook
        admin_outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self._admin_title = Gtk.Label(label="")
        self._admin_title.add_css_class("panel-title")
        self._admin_title.set_halign(Gtk.Align.START)
        self._admin_title.set_margin_start(12)
        self._admin_title.set_margin_top(10)
        self._admin_title.set_margin_bottom(4)
        admin_outer.append(self._admin_title)

        # Login bar (always visible at top of admin panel)
        self._login_box = self._build_login_bar()
        admin_outer.append(self._login_box)

        sep = Gtk.Separator.new(Gtk.Orientation.HORIZONTAL)
        sep.set_margin_start(12)
        sep.set_margin_end(12)
        admin_outer.append(sep)

        self._notebook = Gtk.Notebook.new()
        self._notebook.set_vexpand(True)
        self._notebook.set_margin_start(4)
        self._notebook.set_margin_end(4)
        self._notebook.set_margin_bottom(4)
        self._notebook.set_scrollable(True)

        # Overview tab: what the repeater reports, then what this app knows
        self._overview = OverviewTab(service, self._jobs)
        self._status_scroll = Gtk.ScrolledWindow.new()
        self._status_scroll.set_vexpand(True)
        self._status_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        overview_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        overview_page.set_margin_start(12)
        overview_page.set_margin_end(12)
        overview_page.set_margin_top(8)
        overview_page.set_margin_bottom(8)
        overview_page.append(self._overview)
        self._status_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        overview_page.append(self._status_content)
        self._status_scroll.set_child(overview_page)
        self._notebook.append_page(self._status_scroll, Gtk.Label(label="Overview"))

        self._neighbours = NeighboursTab(service, self._jobs)
        self._notebook.append_page(self._neighbours, Gtk.Label(label="Neighbours"))
        self._settings = SettingsTab(service, self._jobs)
        self._notebook.append_page(self._settings, Gtk.Label(label="Settings"))
        self._access = AccessTab(service, self._jobs)
        self._notebook.append_page(self._access, Gtk.Label(label="Access"))
        # notebook page -> the remote tab on it
        self._remote_tabs = {
            0: self._overview,
            1: self._neighbours,
            2: self._settings,
            3: self._access,
        }

        console_page = self._build_console_tab()
        self._notebook.append_page(console_page, Gtk.Label(label="Console"))
        assert self._notebook.get_n_pages() - 1 == CONSOLE_PAGE
        self._notebook.connect("switch-page", self._on_switch_page)

        admin_outer.append(self._notebook)
        self._panel_stack.add_named(admin_outer, "admin")

        self._panel_stack.set_visible_child_name("empty")
        panel.append(self._panel_stack)
        self.append(panel)

        # Wire events
        event_store.connect("events-available", self._on_events)
        GLib.idle_add(self._refresh_list)

    # -- Build login bar -------------------------------------------------------

    def _build_login_bar(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_bottom(8)

        # Status line
        self._status_label = Gtk.Label(label="Not logged in")
        self._status_label.add_css_class("login-status-offline")
        self._status_label.set_halign(Gtk.Align.START)
        box.append(self._status_label)

        # Password row
        pw_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._password_entry = Gtk.PasswordEntry.new()
        self._password_entry.set_property("placeholder-text", "Password")
        self._password_entry.set_show_peek_icon(True)
        self._password_entry.set_hexpand(True)
        self._password_entry.connect("activate", self._on_login_activate)
        pw_row.append(self._password_entry)

        self._login_btn = Gtk.Button.new_with_label("Login")
        self._login_btn.connect("clicked", self._on_login_clicked)
        pw_row.append(self._login_btn)

        self._guest_btn = Gtk.Button.new_with_label("Guest")
        self._guest_btn.connect("clicked", self._on_guest_clicked)
        pw_row.append(self._guest_btn)
        box.append(pw_row)

        # Save password / forget / logout row
        save_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._save_check = Gtk.CheckButton.new_with_label("Save password")
        save_row.append(self._save_check)

        self._forget_btn = Gtk.Button.new_with_label("Forget saved")
        self._forget_btn.connect("clicked", self._on_forget_clicked)
        self._forget_btn.set_visible(False)
        save_row.append(self._forget_btn)

        self._logout_btn = Gtk.Button.new_with_label("Logout")
        self._logout_btn.connect("clicked", self._on_logout_clicked)
        self._logout_btn.set_sensitive(False)
        save_row.append(self._logout_btn)
        box.append(save_row)

        return box

    # -- Build console tab -----------------------------------------------------

    def _build_console_tab(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        # Quick command buttons
        quick_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        quick_row.set_margin_start(8)
        quick_row.set_margin_end(8)
        quick_row.set_margin_top(8)
        quick_row.set_margin_bottom(4)
        # Only real repeater CLI commands: there is no "telemetry" command
        # (firmware answers "Unknown command"); telemetry is a binary request,
        # available from the Peers view.
        for cmd in ("neighbors", "clock", "get repeat", "reboot", "ver"):
            btn = Gtk.Button.new_with_label(cmd)
            btn.add_css_class("quick-cmd-btn")
            btn.connect("clicked", self._on_quick_cmd, cmd)
            quick_row.append(btn)
        self._quick_row = quick_row
        box.append(quick_row)

        # Console output
        console_scroll = Gtk.ScrolledWindow.new()
        console_scroll.set_vexpand(True)
        console_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        console_scroll.set_margin_start(8)
        console_scroll.set_margin_end(8)

        self._console_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._console_box.add_css_class("cli-console")
        console_scroll.set_child(self._console_box)
        self._console_scroll = console_scroll
        box.append(console_scroll)

        # Command entry
        entry_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        entry_row.set_margin_start(8)
        entry_row.set_margin_end(8)
        entry_row.set_margin_top(4)
        entry_row.set_margin_bottom(8)

        self._cmd_entry = Gtk.Entry.new()
        self._cmd_entry.add_css_class("cli-entry")
        self._cmd_entry.set_placeholder_text("Type a command...")
        self._cmd_entry.set_hexpand(True)
        self._cmd_entry.connect("activate", self._on_cmd_activate)

        key_ctrl = Gtk.EventControllerKey.new()
        key_ctrl.connect("key-pressed", self._on_cmd_key)
        self._cmd_entry.add_controller(key_ctrl)

        entry_row.append(self._cmd_entry)

        self._send_btn = Gtk.Button.new_with_label("Send")
        self._send_btn.connect("clicked", self._on_send_clicked)
        entry_row.append(self._send_btn)
        box.append(entry_row)

        self._set_cli_sensitive(False)
        return box

    # -- Build status tab content ----------------------------------------------

    def _populate_status(self, peer: Peer) -> None:
        clear_children(self._status_content)

        # Signal section
        self._add_section_header("Signal")

        if peer.rssi is not None:
            self._status_content.append(DetailRow("RSSI:", format_rssi(peer.rssi)))
        if peer.snr is not None:
            self._status_content.append(DetailRow("SNR:", format_snr(peer.snr)))
        if peer.signal_quality is not None:
            self._status_content.append(DetailRow("Quality:", f"{peer.signal_quality}%"))

        if peer.rssi is None and peer.snr is None and peer.signal_quality is None:
            no_signal = Gtk.Label(label="No signal data available")
            no_signal.add_css_class("panel-muted")
            no_signal.set_halign(Gtk.Align.START)
            self._status_content.append(no_signal)

        # Location section
        self._add_section_header("Location")

        if peer.latitude is not None and peer.longitude is not None:
            lat_dir = "N" if peer.latitude >= 0 else "S"
            lon_dir = "E" if peer.longitude >= 0 else "W"
            coords = f"{abs(peer.latitude):.5f}° {lat_dir}, {abs(peer.longitude):.5f}° {lon_dir}"
            self._status_content.append(DetailRow("Coordinates:", coords))

            if peer.location_updated:
                loc_time = to_local(peer.location_updated).strftime("%b %d at %H:%M")
                self._status_content.append(DetailRow("Updated:", loc_time))
        else:
            no_loc = Gtk.Label(label="No location reported")
            no_loc.add_css_class("panel-muted")
            no_loc.set_halign(Gtk.Align.START)
            self._status_content.append(no_loc)

        # Activity section
        self._add_section_header("Activity")

        if peer.last_advert_time:
            time_str = to_local(peer.last_advert_time).strftime("%b %d, %Y at %I:%M %p")
            self._status_content.append(DetailRow("Last Seen:", time_str))
        else:
            self._status_content.append(DetailRow("Last Seen:", "Unknown"))

        # Login state section
        state = self._service.get_repeater_login_state(peer.display_name)
        self._add_section_header("Login")

        if state is not None:
            role = "Admin" if state.is_admin else "Guest"
            self._status_content.append(DetailRow("Role:", role))
            if state.firmware_ver_level is not None:
                self._status_content.append(DetailRow("Firmware:", f"v{state.firmware_ver_level}"))
            if state.keep_alive_interval:
                self._status_content.append(
                    DetailRow("Keep-alive:", f"{state.keep_alive_interval}s")
                )
        else:
            not_logged = Gtk.Label(label="Not logged in")
            not_logged.add_css_class("panel-muted")
            not_logged.set_halign(Gtk.Align.START)
            self._status_content.append(not_logged)

        # Public key section
        if peer.public_key:
            self._add_section_header("Public Key")
            chunks = [peer.public_key[i : i + 4] for i in range(0, len(peer.public_key), 4)]
            key_label = Gtk.Label(label=" ".join(chunks))
            key_label.add_css_class("analyzer-raw")
            key_label.set_halign(Gtk.Align.START)
            key_label.set_wrap(True)
            key_label.set_wrap_mode(Pango.WrapMode.CHAR)
            key_label.set_selectable(True)
            self._status_content.append(key_label)

    def _add_section_header(self, title: str) -> None:
        header = Gtk.Label(label=title)
        header.add_css_class("message-detail-header")
        header.set_halign(Gtk.Align.START)
        header.set_margin_top(12)
        self._status_content.append(header)

    # -- List management -------------------------------------------------------

    def _refresh_list(self) -> bool:
        peers = self._service.list_peers()
        repeaters = sorted(
            [p for p in peers if p.is_repeater],
            key=lambda p: (not p.is_favorite, p.display_name),
        )
        logged_in_names = self._service.list_logged_in_repeaters()
        self._list_state = repeater_list_state(peers, logged_in_names)
        logged_in = set(logged_in_names)

        # Suppress selection handler during rebuild
        self._refreshing_list = True

        child = self._repeater_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._repeater_list.remove(child)
            child = nxt

        for rp in repeaters:
            row = self._make_repeater_row(rp, rp.display_name in logged_in)
            self._repeater_list.append(row)

        # Re-select if still valid, and update the peer object; by key too,
        # since a repeater renamed from the Settings tab comes back renamed
        if self._selected_repeater:
            key = self._selected_repeater.public_key
            for i, rp in enumerate(repeaters):
                if rp.display_name == self._selected_repeater.display_name or (
                    key and rp.public_key == key
                ):
                    self._selected_repeater = rp
                    self._admin_title.set_text(rp.display_name)
                    row_widget = self._repeater_list.get_row_at_index(i)
                    if row_widget:
                        self._repeater_list.select_row(row_widget)
                    break

        self._refreshing_list = False
        return False

    def _make_repeater_row(self, peer: Peer, logged_in: bool) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow.new()
        row._peer = peer  # type: ignore[attr-defined]
        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hbox.add_css_class("admin-repeater-row")

        dot = Gtk.Label(label="●")
        dot.add_css_class("admin-login-dot" if logged_in else "admin-login-dot-off")
        hbox.append(dot)

        name = Gtk.Label(label=peer.display_name)
        name.set_halign(Gtk.Align.START)
        name.set_hexpand(True)
        name.set_ellipsize(Pango.EllipsizeMode.END)
        name.set_max_width_chars(20)
        hbox.append(name)

        if peer.is_favorite:
            star = Gtk.Image.new_from_icon_name("starred-symbolic")
            star.add_css_class("panel-muted")
            hbox.append(star)

        if peer.rssi is not None:
            rssi = Gtk.Label(label=f"{peer.rssi} dBm")
            rssi.add_css_class("panel-muted")
            hbox.append(rssi)

        row.set_child(hbox)
        attach_context_menu(
            row,
            lambda: node_actions(
                self, self._service, peer, "admin", lambda: GLib.idle_add(self._refresh_list)
            ),
        )
        return row

    def select_repeater(self, peer_name: str) -> None:
        """Select ``peer_name`` in the list (for navigate())."""
        self._search.set_search_mode(False)
        i = 0
        while (row := self._repeater_list.get_row_at_index(i)) is not None:
            peer = getattr(row, "_peer", None)
            if peer is not None and peer.display_name == peer_name:
                self._repeater_list.select_row(row)
                row.grab_focus()
                return
            i += 1

    # -- Search ----------------------------------------------------------------

    def start_search(self) -> None:
        self._search.start()

    def _row_matches(self, row: Gtk.ListBoxRow) -> bool:
        peer = getattr(row, "_peer", None)
        return not self._query or (peer is not None and peer_matches(peer, self._query))

    def _on_search_changed(self, query: str) -> None:
        self._query = query
        self._repeater_list.invalidate_filter()

    def _first_match(self) -> Gtk.ListBoxRow | None:
        i = 0
        while (row := self._repeater_list.get_row_at_index(i)) is not None:
            if row.get_child_visible():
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
            self._repeater_list.select_row(row)
            row.grab_focus()

    # -- Selection -------------------------------------------------------------

    def _on_repeater_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if self._refreshing_list:
            return
        if row is None:
            self._selected_repeater = None
            self._panel_stack.set_visible_child_name("empty")
            for tab in self._remote_tabs.values():
                tab.set_repeater(None, None)
            return
        peer: Peer = row._peer  # type: ignore[attr-defined]
        self._selected_repeater = peer
        self._show_admin_panel(peer)

    def _show_admin_panel(self, peer: Peer) -> None:
        self._admin_title.set_text(peer.display_name)
        self._panel_stack.set_visible_child_name("admin")

        # Update login state UI
        state = self._service.get_repeater_login_state(peer.display_name)
        self._update_login_ui(state)

        # Pre-fill saved password
        saved = self._service.get_saved_repeater_password(peer.display_name)
        if saved:
            self._password_entry.set_text(saved)
            self._forget_btn.set_visible(True)
            self._save_check.set_active(True)
        else:
            self._password_entry.set_text("")
            self._forget_btn.set_visible(False)
            self._save_check.set_active(False)

        # Populate status tab
        self._populate_status(peer)

        # Clear console for new repeater
        clear_children(self._console_box)

    def _update_remote_tabs(self, state: RepeaterLoginState | None) -> None:
        name = self._selected_repeater.display_name if self._selected_repeater else None
        for tab in self._remote_tabs.values():
            tab.set_repeater(name, state)
        current = self._remote_tabs.get(self._notebook.get_current_page())
        if current is not None:
            current.on_shown()

    def _on_jobs_idle(self) -> None:
        current = self._remote_tabs.get(self._notebook.get_current_page())
        if current is not None:
            current.on_shown()

    def _on_switch_page(self, _notebook: Gtk.Notebook, _page: Gtk.Widget, num: int) -> None:
        tab = self._remote_tabs.get(num)
        if tab is not None:
            tab.on_shown()

    def _update_login_ui(self, state: RepeaterLoginState | None) -> None:
        self._update_remote_tabs(state)
        if state is None:
            self._status_label.set_text("Not logged in")
            self._status_label.remove_css_class("login-status-admin")
            self._status_label.remove_css_class("login-status-guest")
            self._status_label.add_css_class("login-status-offline")
            self._login_btn.set_sensitive(True)
            self._guest_btn.set_sensitive(True)
            self._password_entry.set_sensitive(True)
            self._logout_btn.set_sensitive(False)
            self._set_cli_sensitive(False)
        else:
            if state.is_admin:
                self._status_label.set_text("Logged in (admin)")
                self._status_label.remove_css_class("login-status-offline")
                self._status_label.remove_css_class("login-status-guest")
                self._status_label.add_css_class("login-status-admin")
            else:
                self._status_label.set_text("Logged in (guest)")
                self._status_label.remove_css_class("login-status-offline")
                self._status_label.remove_css_class("login-status-admin")
                self._status_label.add_css_class("login-status-guest")
            if state.firmware_ver_level is not None:
                self._status_label.set_text(
                    self._status_label.get_text() + f"  FW: v{state.firmware_ver_level}"
                )
            self._login_btn.set_sensitive(False)
            self._guest_btn.set_sensitive(False)
            self._password_entry.set_sensitive(False)
            self._logout_btn.set_sensitive(True)
            # The repeater only runs CLI commands for admin sessions (firmware
            # checks isAdmin()); a guest's commands just timed out.
            self._set_cli_sensitive(state.is_admin)

    def _set_cli_sensitive(self, sensitive: bool) -> None:
        self._cmd_entry.set_sensitive(sensitive)
        self._send_btn.set_sensitive(sensitive)
        child = self._quick_row.get_first_child()
        while child is not None:
            child.set_sensitive(sensitive)
            child = child.get_next_sibling()

    # -- Login actions ---------------------------------------------------------

    def _on_login_activate(self, _entry: Gtk.PasswordEntry) -> None:
        self._do_login(self._password_entry.get_text())

    def _on_login_clicked(self, _btn: Gtk.Button) -> None:
        self._do_login(self._password_entry.get_text())

    def _on_guest_clicked(self, _btn: Gtk.Button) -> None:
        self._do_login("")

    def _refused_while_busy(self) -> bool:
        """One request at a time (a command can take 20 s); say so instead of
        silently ignoring the click or Enter."""
        if self._jobs.busy:
            self._append_console_error("Still waiting for the previous request; try again shortly.")
        return self._jobs.busy

    def _do_login(self, password: str) -> None:
        if self._selected_repeater is None or self._refused_while_busy():
            return
        peer_name = self._selected_repeater.display_name
        save = self._save_check.get_active()
        self._jobs.busy = True
        self._login_btn.set_sensitive(False)
        self._guest_btn.set_sensitive(False)
        self._status_label.set_text("Logging in...")

        def work() -> None:
            error: str | None = None
            result: dict = {}
            try:
                result = self._service.login_to_repeater(peer_name, password, save_password=save)
            except Exception as exc:
                error = str(exc) or type(exc).__name__

            def done() -> bool:
                self._jobs.release()
                still_selected = (
                    self._selected_repeater is not None
                    and self._selected_repeater.display_name == peer_name
                )
                if error:
                    self._append_console_error(f"Login failed: {error}")
                    if still_selected:
                        self._login_btn.set_sensitive(True)
                        self._guest_btn.set_sensitive(True)
                        self._update_login_ui(None)
                elif not result.get("success"):
                    reason = result.get("reason", "Login failed")
                    self._append_console_error(reason)
                    if still_selected:
                        self._login_btn.set_sensitive(True)
                        self._guest_btn.set_sensitive(True)
                        self._update_login_ui(None)
                else:
                    if still_selected and self._selected_repeater is not None:
                        # the tab on show fetches from the repeater now
                        state = self._service.get_repeater_login_state(peer_name)
                        self._update_login_ui(state)
                        self._populate_status(self._selected_repeater)
                    self._append_console_response("Login successful")
                    self._refresh_list()
                return False

            GLib.idle_add(done)

        threading.Thread(target=work, daemon=True).start()

    def _on_logout_clicked(self, _btn: Gtk.Button) -> None:
        if self._selected_repeater is None or self._refused_while_busy():
            return
        peer_name = self._selected_repeater.display_name
        self._jobs.busy = True
        self._logout_btn.set_sensitive(False)

        def work() -> None:
            error: str | None = None
            try:
                self._service.logout_from_repeater(peer_name)
            except Exception as exc:
                error = str(exc) or type(exc).__name__

            def done() -> bool:
                self._jobs.release()
                if error:
                    self._append_console_error(f"Logout failed: {error}")
                    self._logout_btn.set_sensitive(True)
                    return False
                if self._selected_repeater and self._selected_repeater.display_name == peer_name:
                    self._update_login_ui(None)
                    self._populate_status(self._selected_repeater)
                self._append_console_response("Logged out")
                self._refresh_list()
                return False

            GLib.idle_add(done)

        threading.Thread(target=work, daemon=True).start()

    def _on_forget_clicked(self, _btn: Gtk.Button) -> None:
        if self._selected_repeater is None:
            return
        self._service.delete_saved_repeater_password(self._selected_repeater.display_name)
        self._password_entry.set_text("")
        self._forget_btn.set_visible(False)
        self._save_check.set_active(False)

    # -- CLI actions -----------------------------------------------------------

    def _on_quick_cmd(self, _btn: Gtk.Button, command: str) -> None:
        if command == "reboot":
            self._confirm_reboot()
            return
        self._send_command(command)

    def _confirm_reboot(self) -> None:
        """Reboot sits next to harmless quick commands; one slip of the
        trackball shouldn't take a remote repeater offline."""
        name = self._selected_repeater.display_name if self._selected_repeater else "repeater"
        bound = self._reboot_binding()
        dialog = build_alert_dialog(
            self.get_root(),
            f"Reboot {name}?",
            "The repeater stops relaying until it has restarted.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("reboot", "Reboot")
        dialog.set_response_appearance("reboot", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(_dialog: object, response: str) -> None:
            if response != "reboot":
                return
            if bound is None or self._reboot_binding() != bound:
                self._append_console_error("The repeater or its login changed; not rebooted.")
                return
            self._send_command("reboot")

        dialog.connect("response", on_response)
        present_dialog(dialog, self.get_root())

    def _reboot_binding(self) -> tuple | None:
        """The repeater and the login a reboot was confirmed for."""
        if self._selected_repeater is None:
            return None
        name = self._selected_repeater.display_name
        state = self._service.get_repeater_login_state(name)
        return None if state is None else (name, state.logged_in_at)

    def _on_cmd_activate(self, _entry: Gtk.Entry) -> None:
        text = self._cmd_entry.get_text().strip()
        if text:
            self._send_command(text)

    def _on_send_clicked(self, _btn: Gtk.Button) -> None:
        text = self._cmd_entry.get_text().strip()
        if text:
            self._send_command(text)

    def _on_cmd_key(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        # Only consume Up/Down while there is history to move through, so they
        # still move keyboard focus out of the entry otherwise.
        if keyval == Gdk.KEY_Up:
            if self._command_history and self._history_index < len(self._command_history) - 1:
                self._history_index += 1
                self._cmd_entry.set_text(self._command_history[-(self._history_index + 1)])
                self._cmd_entry.set_position(-1)
                return True
            return False
        if keyval == Gdk.KEY_Down:
            if self._history_index > 0:
                self._history_index -= 1
                self._cmd_entry.set_text(self._command_history[-(self._history_index + 1)])
                self._cmd_entry.set_position(-1)
                return True
            if self._history_index == 0:
                self._history_index = -1
                self._cmd_entry.set_text("")
                return True
            return False
        return False

    def _send_command(self, command: str) -> None:
        if self._selected_repeater is None or self._refused_while_busy():
            return
        peer_name = self._selected_repeater.display_name

        # Never recall a password write, even as a command that would set "***".
        if not PASSWORD_WRITE.match(command):
            self._command_history.append(command)
            if len(self._command_history) > _MAX_HISTORY:
                self._command_history = self._command_history[-_MAX_HISTORY:]
        self._history_index = -1

        self._cmd_entry.set_text("")
        self._append_console_command(mask_command(command))
        self._jobs.busy = True
        self._send_btn.set_sensitive(False)

        def work() -> None:
            error: str | None = None
            result: dict = {}
            try:
                result = self._service.send_repeater_command(peer_name, command)
            except Exception as exc:
                error = str(exc) or type(exc).__name__

            def done() -> bool:
                self._jobs.release()
                self._send_btn.set_sensitive(True)
                still_selected = (
                    self._selected_repeater is not None
                    and self._selected_repeater.display_name == peer_name
                )
                if not still_selected:
                    return False
                if error:
                    self._append_console_error(f"Error: {error}")
                elif not result.get("success"):
                    reason = result.get("reason", "No response")
                    self._append_console_error(reason)
                else:
                    text = result.get("response_text", "")
                    if text:
                        self._append_console_response(mask_echo(text))
                    else:
                        self._append_console_response("(no response)")
                return False

            GLib.idle_add(done)

        threading.Thread(target=work, daemon=True).start()

    # -- Console output --------------------------------------------------------

    def _make_console_label(self, text: str, css_class: str) -> Gtk.Label:
        label = Gtk.Label(label=text)
        label.add_css_class(css_class)
        label.set_halign(Gtk.Align.START)
        label.set_xalign(0.0)
        label.set_wrap(True)
        label.set_wrap_mode(Pango.WrapMode.CHAR)
        label.set_selectable(True)
        label.set_size_request(10, -1)
        label.set_hexpand(True)
        return label

    def _append_console_command(self, text: str) -> None:
        self._console_box.append(self._make_console_label(f"> {text}", "cli-command"))
        self._scroll_console()

    def _append_console_response(self, text: str) -> None:
        self._console_box.append(self._make_console_label(text, "cli-response"))
        self._scroll_console()

    def _append_console_error(self, text: str) -> None:
        self._console_box.append(self._make_console_label(text, "cli-error"))
        self._scroll_console()

    def _scroll_console(self) -> None:
        def _do_scroll() -> bool:
            adj = self._console_scroll.get_vadjustment()
            adj.set_value(adj.get_upper())
            return False

        GLib.idle_add(_do_scroll)

    # -- Events ----------------------------------------------------------------

    def _on_events(self, _store: object) -> None:
        self._event_cursor, events = self._event_store.since(self._event_cursor, limit=200)
        for event in events:
            data = event.get("data") or {}
            if (
                event.get("type") == EventType.REPEATER_COMMAND_RESPONSE
                and data.get("late")
                and self._selected_repeater is not None
                and data.get("peer_name") == self._selected_repeater.display_name
            ):
                self._append_console_response(f"(late reply) {data.get('response_text', '')}")
        # Repeaters arrive through adverts (plain "packet" events), discovery,
        # contact events and logins; compare what the list shows instead of
        # enumerating event types (the old list matched types nothing emits).
        peers = self._service.list_peers()
        # neighbours and access entries known only by key prefix get their
        # names as the adverts come in, without a refetch over the air
        for tab in self._remote_tabs.values():
            tab.update_names(peers)
        state = repeater_list_state(peers, self._service.list_logged_in_repeaters())
        if state != self._list_state:
            self._refresh_list()
            if self._selected_repeater is not None:
                # e.g. a disconnect ended every repeater session: the panel
                # kept showing "Logged in" with the command line enabled.
                self._update_login_ui(
                    self._service.get_repeater_login_state(self._selected_repeater.display_name)
                )

    # -- Public API for MainWindow.navigate_to ---------------------------------

    def get_default_focus(self) -> Gtk.Widget | None:
        return self._repeater_list
