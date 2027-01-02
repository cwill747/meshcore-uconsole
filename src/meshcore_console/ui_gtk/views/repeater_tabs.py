"""Remote repeater management tabs for the Admin view.

Overview, Neighbours, Settings and Access fetch from the selected repeater
over the air.  Nothing polls: a tab loads when it is first shown after a
login, and again only on Refresh/Load.  Each request takes seconds on
LoRa, so they all go through one RepeaterJobs queue of length one, shared
with the console (openhop_core also waits for one CLI reply per repeater at
a time).
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, GLib, Gtk, Pango

from meshcore_console.meshcore import repeater_settings as rs
from meshcore_console.ui_gtk.compat import build_alert_dialog, present_dialog
from meshcore_console.ui_gtk.helpers import clear_children
from meshcore_console.ui_gtk.node_actions import copy_text, node_actions
from meshcore_console.ui_gtk.widgets.context_menu import MenuAction, attach_context_menu

if TYPE_CHECKING:
    from meshcore_console.core.models import Peer, RepeaterLoginState
    from meshcore_console.core.services import MeshcoreService


# -- formatting (pure) ---------------------------------------------------------


def format_duration(secs: int) -> str:
    """3 d 5 h / 5 h 12 m / 12 m 3 s / 42 s."""
    secs = max(0, int(secs))
    days, rest = divmod(secs, 86400)
    hours, rest = divmod(rest, 3600)
    mins, s = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {mins} m"
    if mins:
        return f"{mins} m {s} s"
    return f"{s} s"


def status_rows(status: dict) -> list[tuple[str, str]]:
    """GET_STATUS counters as (label, value) rows, most useful first."""
    uptime = status.get("uptime", 0)
    tx_air, rx_air = status.get("airtime", 0), status.get("rx_airtime", 0)

    def share(air: int) -> str:
        return (
            f"{format_duration(air)} ({100 * air / uptime:.1f} %)"
            if uptime
            else format_duration(air)
        )

    return [
        ("Battery", f"{status.get('bat', 0) / 1000:.2f} V"),
        ("Uptime", format_duration(uptime)),
        ("TX airtime", share(tx_air)),
        ("RX airtime", share(rx_air)),
        ("Noise floor", f"{status.get('noise_floor', 0)} dBm"),
        (
            "Last RSSI / SNR",
            f"{status.get('last_rssi', 0)} dBm / {status.get('last_snr', 0):.1f} dB",
        ),
        (
            "Received",
            f"{status.get('nb_recv', 0)} (flood {status.get('recv_flood', 0)}, direct {status.get('recv_direct', 0)})",
        ),
        (
            "Sent",
            f"{status.get('nb_sent', 0)} (flood {status.get('sent_flood', 0)}, direct {status.get('sent_direct', 0)})",
        ),
        (
            "Duplicates",
            f"flood {status.get('flood_dups', 0)}, direct {status.get('direct_dups', 0)}",
        ),
        (
            "TX queue / full events",
            f"{status.get('tx_queue_len', 0)} / {status.get('full_evts', 0)}",
        ),
    ]


def sort_neighbours(
    neighbours: list[dict], by: str, favourites: frozenset[str] = frozenset()
) -> list[dict]:
    """Favourites (by key prefix) first, then by: "heard" (most recent first)
    or "signal" (strongest first)."""
    if by == "signal":
        return sorted(neighbours, key=lambda n: (n["pubkey"] not in favourites, -n.get("snr", 0)))
    return sorted(neighbours, key=lambda n: (n["pubkey"] not in favourites, n.get("secs_ago", 0)))


def favourite_prefixes(prefixes: list[str], peers: list[Peer]) -> frozenset[str]:
    """The prefixes whose known peer is a favourite."""
    favourites = [p for p in peers if p.is_favorite]
    return frozenset(names_by_prefix(prefixes, favourites))


def names_by_prefix(prefixes: list[str], peers: list[Peer]) -> dict[str, str]:
    """The name of the known peer whose key starts with each prefix (hex).

    Prefixes no known peer has are left out.  Names come from adverts, so the
    tabs ask again as peers arrive instead of naming entries once per fetch.
    """
    keys = [(p.public_key.lower(), p.display_name) for p in peers if p.public_key]
    names: dict[str, str] = {}
    for prefix in prefixes:
        low = prefix.lower()
        name = next((n for key, n in keys if low and key.startswith(low)), None)
        if name is not None:
            names[prefix] = name
    return names


def prefix_label(prefix: str, name: str | None) -> tuple[str, str]:
    """Row text and tooltip for a node the repeater names only by key prefix."""
    if name:
        return name, prefix
    return f"unknown · {prefix}", f"No advert from {prefix} heard yet: its name shows once one is."


# -- one request at a time -----------------------------------------------------


class RepeaterJobs:
    """Runs one repeater request at a time on a worker thread; ``done`` gets
    (result, error) on the GTK main loop.  ``on_idle`` runs after each request
    (a tab refused while busy loads then)."""

    def __init__(self, on_idle: Callable[[], None] | None = None) -> None:
        self.busy = False
        self._on_idle = on_idle

    def release(self) -> None:
        """A request finished (also for the Admin view's own login/console threads)."""
        self.busy = False
        if self._on_idle is not None:
            GLib.idle_add(lambda: self._on_idle() if not self.busy else None)

    def run(self, work: Callable[[], Any], done: Callable[[Any, str | None], None]) -> bool:
        if self.busy:
            return False
        self.busy = True

        def thread() -> None:
            result: Any = None
            error: str | None = None
            try:
                result = work()
            except Exception as exc:
                error = str(exc) or type(exc).__name__

            def finish() -> bool:
                self.release()
                done(result, error)
                return False

            GLib.idle_add(finish)

        threading.Thread(target=thread, daemon=True).start()
        return True


# -- shared tab plumbing -------------------------------------------------------


def _muted(text: str) -> Gtk.Label:
    label = Gtk.Label(label=text)
    label.add_css_class("panel-muted")
    label.set_halign(Gtk.Align.START)
    label.set_xalign(0.0)
    label.set_wrap(True)
    label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    label.set_size_request(10, -1)  # natural width must not follow the text (AGENTS.md)
    return label


class _RemoteTab(Gtk.Box):
    """A tab whose content comes from the selected repeater."""

    needs_admin = False
    what = ""  # for "Log in to see <what>."

    def __init__(self, service: MeshcoreService, jobs: RepeaterJobs) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.set_margin_start(12)
        self.set_margin_end(12)
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self._service = service
        self._jobs = jobs
        self._peer_name: str | None = None
        self._state: RepeaterLoginState | None = None
        self._loaded = False
        self._auto_tried = False

        self._bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._note = _muted("")
        self._note.set_hexpand(True)
        self._bar.append(self._note)
        self.append(self._bar)

    # -- called by AdminView

    def set_repeater(self, peer_name: str | None, state: RepeaterLoginState | None) -> None:
        """A repeater was selected, or its login changed: forget what was shown."""
        changed = peer_name != self._peer_name or _login_key(state) != _login_key(self._state)
        self._peer_name, self._state = peer_name, state
        if changed:
            self._loaded = False
            self._auto_tried = False
            self._clear()
        allowed = self.allowed
        for child in self._actions():
            child.set_sensitive(allowed)
        if state is None:
            self._note.set_text(f"Log in to see {self.what}.")
        elif not allowed:
            self._note.set_text(f"Needs an admin login: {self.what} are admin only.")
        elif changed:
            self._note.set_text("")

    def on_shown(self) -> None:
        """The tab became visible: fetch once per login (after a failure, the
        user retries with Refresh; login-state updates don't re-send)."""
        if self.allowed and self.auto_load and not self._loaded and not self._auto_tried:
            # refused while busy (e.g. the login itself still running): the
            # Admin view calls on_shown() again when the request is done
            self._auto_tried = self.load()
            if not self._auto_tried:
                self._note.set_text("Waiting for the current request to finish...")

    @property
    def allowed(self) -> bool:
        return self._state is not None and (self._state.is_admin or not self.needs_admin)

    auto_load = True

    def update_names(self, peers: list[Peer]) -> None:
        """Peers changed: name entries known only by key prefix again."""

    # -- for subclasses

    def load(self) -> bool:
        """Start fetching; False if refused because another request runs."""
        raise NotImplementedError

    def _clear(self) -> None:
        raise NotImplementedError

    def _actions(self) -> list[Gtk.Widget]:
        return []

    def _binding(self) -> tuple | None:
        """The repeater and the login a request belongs to."""
        return None if self._peer_name is None else (self._peer_name, _login_key(self._state))

    def _start(
        self,
        busy_text: str,
        work: Callable[[str], Any],
        done: Callable[[Any], None],
        bound: tuple | None = None,
    ) -> bool:
        """Run ``work(peer_name)``; ``done(result)`` only while the same
        repeater is selected under the same login (after a logout or a new
        login the result is stale).  ``bound`` is ``_binding()`` from when a
        change was asked for: if the selection or the login has changed since
        (e.g. while a confirmation was open), nothing is sent."""
        binding = self._binding()
        if binding is None:
            return False
        if not self.allowed or (bound is not None and bound != binding):
            self._note.set_text("The repeater or its login changed; nothing was sent.")
            return False
        peer_name = binding[0]

        def finished(result: Any, error: str | None) -> None:
            if self._binding() != binding:
                return
            for child in self._actions():
                child.set_sensitive(self.allowed)
            if error:
                self._note.set_text(f"Failed: {error}")
                return
            done(result)

        if not self._jobs.run(lambda: work(peer_name), finished):
            self._note.set_text("Busy with another request to a repeater; try again in a moment.")
            return False
        for child in self._actions():
            child.set_sensitive(False)
        self._note.set_text(busy_text)
        return True

    def _confirm(self, heading: str, body: str, verb: str, then: Callable[[], None]) -> None:
        dialog = build_alert_dialog(self.get_root(), heading, body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("go", verb)
        dialog.set_response_appearance("go", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, response: then() if response == "go" else None)
        present_dialog(dialog, self.get_root())


def _login_key(state: RepeaterLoginState | None) -> tuple | None:
    """One login: a new one, even with the same rights, is another key."""
    return None if state is None else (state.logged_in_at, state.is_admin)


def _button(label: str, callback: Callable[[], None], css: str | None = None) -> Gtk.Button:
    button = Gtk.Button.new_with_label(label)
    if css:
        button.add_css_class(css)
    button.connect("clicked", lambda _b: callback())
    return button


def _grid() -> Gtk.Grid:
    grid = Gtk.Grid()
    grid.set_column_spacing(12)
    grid.set_row_spacing(4)
    return grid


def _cell(text: str, css: str | None = None, expand: bool = False) -> Gtk.Label:
    label = Gtk.Label(label=text)
    label.set_halign(Gtk.Align.START)
    label.set_xalign(0.0)
    if css:
        label.add_css_class(css)
    if expand:
        label.set_hexpand(True)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_size_request(10, -1)
    return label


# -- Overview ------------------------------------------------------------------


class OverviewTab(_RemoteTab):
    """Live counters, firmware and owner info; clock and advert for admins."""

    what = "the repeater's status"

    def __init__(self, service: MeshcoreService, jobs: RepeaterJobs) -> None:
        super().__init__(service, jobs)
        self.set_margin_start(0)
        self.set_margin_end(0)
        self._refresh_btn = _button("Refresh", self.load)
        self._clock_btn = _button("Sync clock", self._sync_clock)
        self._clock_btn.set_tooltip_text("Set the repeater's clock to this device's time")
        self._advert_btn = _button("Send advert", self._send_advert)
        self._advert_btn.set_tooltip_text("The repeater announces itself to the whole mesh now")
        self._local_advert_btn = _button("Local advert", self._send_local_advert)
        self._local_advert_btn.set_tooltip_text(
            "The repeater announces itself to direct neighbours only (zero hop)"
        )
        self._clear_btn = _button("Clear stats", self._confirm_clear_stats)
        self._clear_btn.set_tooltip_text("Set the packet counters back to zero")
        self._admin_btns = (
            self._clock_btn,
            self._advert_btn,
            self._local_advert_btn,
            self._clear_btn,
        )
        # Two rows: in one, the buttons nearly fill a 1024 px screen and leave
        # the repeater's replies no room.
        self._bar.remove(self._note)
        for button in (self._refresh_btn, self._clock_btn, self._clear_btn):
            self._bar.append(button)
        second = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        for child in (self._advert_btn, self._local_advert_btn, self._note):
            second.append(child)
        self.append(second)
        self._grid = _grid()
        self.append(self._grid)

    def set_repeater(self, peer_name: str | None, state: RepeaterLoginState | None) -> None:
        super().set_repeater(peer_name, state)
        admin = state is not None and state.is_admin
        for button in self._admin_btns:
            button.set_visible(admin)

    def _actions(self) -> list[Gtk.Widget]:
        return [self._refresh_btn, *self._admin_btns]

    def _clear(self) -> None:
        clear_children(self._grid)

    def load(self) -> bool:
        admin = self._state is not None and self._state.is_admin

        def work(peer: str) -> dict:
            status = self._service.get_repeater_status(peer)
            owner = self._service.get_repeater_owner_info(peer)
            clock = self._service.send_repeater_command(peer, "clock") if admin else None
            return {"status": status, "owner": owner, "clock": clock}

        return self._start("Asking the repeater...", work, self._show)

    def _show(self, result: dict) -> None:
        self._loaded = True
        self._clear()
        rows: list[tuple[str, str]] = []
        owner = result.get("owner")
        if owner:
            rows.append(("Firmware", owner.get("version") or "?"))
            if owner.get("owner_info"):
                rows.append(("Owner", owner["owner_info"]))
        clock = result.get("clock")
        if clock and clock.get("success") and clock.get("response_text"):
            rows.append(("Clock", clock["response_text"]))
        status = result.get("status")
        if status:
            rows.extend(status_rows(status))
        for i, (label, value) in enumerate(rows):
            self._grid.attach(_cell(label, "panel-muted"), 0, i, 1, 1)
            cell = _cell(value)
            cell.set_wrap(True)
            cell.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            cell.set_size_request(10, -1)
            cell.set_hexpand(True)
            cell.set_selectable(True)
            self._grid.attach(cell, 1, i, 1, 1)
        missing = [n for n, v in (("status", status), ("owner info", owner)) if not v]
        self._note.set_text(f"No reply for {' and '.join(missing)}." if missing else "")

    def _sync_clock(self) -> None:
        self._command("clock sync")

    def _send_advert(self) -> None:
        self._command("advert")

    def _send_local_advert(self) -> None:
        self._command("advert.zerohop")

    def _confirm_clear_stats(self) -> None:
        bound = self._binding()
        self._confirm(
            "Clear the statistics?",
            "The repeater's packet counters go back to zero. Uptime and airtime stay.",
            "Clear",
            lambda: self._command("clear stats", bound),
        )

    def _command(self, command: str, bound: tuple | None = None) -> None:
        def done(result: dict) -> None:
            text = result.get("response_text") if result.get("success") else None
            self._note.set_text(text or "No reply")

        self._start(
            f"Sending {command}...",
            lambda p: self._service.send_repeater_command(p, command),
            done,
            bound,
        )


# -- Neighbours ----------------------------------------------------------------


class NeighboursTab(_RemoteTab):
    """Who the repeater hears directly, with SNR and when it last heard them."""

    what = "the repeater's neighbours"

    def __init__(self, service: MeshcoreService, jobs: RepeaterJobs) -> None:
        super().__init__(service, jobs)
        self._neighbours: list[dict] = []
        self._names: dict[str, str] = {}
        self._favourites: frozenset[str] = frozenset()
        self._sort = Gtk.DropDown.new_from_strings(["Last heard", "Signal"])
        self._sort.set_tooltip_text("Sort by")
        self._sort.connect("notify::selected", lambda *_a: self._render())
        self._refresh_btn = _button("Refresh", self.load)
        self._discover_btn = _button("Discover", self._discover)
        self._discover_btn.set_tooltip_text("The repeater asks others in direct range to answer")
        self._bar.append(self._sort)
        self._bar.append(self._discover_btn)
        self._bar.append(self._refresh_btn)

        scroll = Gtk.ScrolledWindow.new()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._list = Gtk.ListBox.new()
        self._list.set_selection_mode(Gtk.SelectionMode.NONE)
        scroll.set_child(self._list)
        self.append(scroll)

    def set_repeater(self, peer_name: str | None, state: RepeaterLoginState | None) -> None:
        super().set_repeater(peer_name, state)
        self._discover_btn.set_visible(state is not None and state.is_admin)

    def _actions(self) -> list[Gtk.Widget]:
        return [self._discover_btn, self._refresh_btn]

    def _discover(self) -> None:
        def done(result: dict) -> None:
            text = result.get("response_text") if result.get("success") else None
            asked = rs.set_succeeded(text)
            self._note.set_text(
                "Asked; Refresh in half a minute to see who answered."
                if asked
                else text or "No reply"
            )

        self._start(
            "Asking the repeater to look around...",
            lambda p: self._service.send_repeater_command(p, "discover.neighbors"),
            done,
        )

    def _clear(self) -> None:
        self._neighbours = []
        self._names = {}
        self._favourites = frozenset()
        clear_children(self._list)

    def update_names(self, peers: list[Peer]) -> None:
        prefixes = [n["pubkey"] for n in self._neighbours]
        names = names_by_prefix(prefixes, peers)
        favourites = favourite_prefixes(prefixes, peers)
        if (names, favourites) != (self._names, self._favourites):
            self._names, self._favourites = names, favourites
            self._render()

    def load(self) -> bool:
        return self._start(
            "Fetching neighbours...", self._service.get_repeater_neighbours, self._show
        )

    def _show(self, neighbours: list[dict] | None) -> None:
        if neighbours is None:
            self._note.set_text("No reply.")
            return
        self._loaded = True
        self._neighbours = neighbours
        prefixes, peers = [n["pubkey"] for n in neighbours], self._service.list_peers()
        self._names = names_by_prefix(prefixes, peers)
        self._favourites = favourite_prefixes(prefixes, peers)
        self._note.set_text(f"{len(neighbours)} neighbour{'s' if len(neighbours) != 1 else ''}")
        self._render()

    def _render(self) -> None:
        clear_children(self._list)
        by = "signal" if self._sort.get_selected() == 1 else "heard"
        admin = self._state is not None and self._state.is_admin
        for n in sort_neighbours(self._neighbours, by, self._favourites):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            row.add_css_class("admin-repeater-row")
            known = self._names.get(n["pubkey"])
            text, tip = prefix_label(n["pubkey"], known)
            if n["pubkey"] in self._favourites:
                text = f"\u2605 {text}"
            name = _cell(text, expand=True)
            name.set_tooltip_text(tip)
            if not known:
                name.add_css_class("panel-muted")
            row.append(name)
            row.append(_cell(f"{n.get('snr', 0):+.1f} dB"))
            row.append(_cell(f"{format_duration(n.get('secs_ago', 0))} ago", "panel-muted"))
            if admin:
                remove = Gtk.Button.new_from_icon_name("user-trash-symbolic")
                remove.add_css_class("flat")
                remove.set_tooltip_text("Remove from the repeater's neighbour list")
                remove.connect("clicked", lambda _b, key=n["pubkey"]: self._remove(key))
                row.append(remove)
            self._list.append(row)
            attach_context_menu(row.get_parent(), lambda n=n: self._neighbour_actions(n["pubkey"]))

    def _neighbour_actions(self, prefix: str) -> list[MenuAction]:
        actions: list[MenuAction] = [("Copy key prefix", lambda: copy_text(self, prefix))]
        if self._state is not None and self._state.is_admin:
            actions.append(("Remove from the neighbour list", lambda: self._remove(prefix)))
        name = self._names.get(prefix)
        peer = next((p for p in self._service.list_peers() if p.display_name == name), None)
        if peer is not None:
            actions += node_actions(self, self._service, peer, "neighbours")
        return actions

    def _remove(self, key: str) -> None:
        def done(result: dict) -> None:
            if result.get("success") and rs.set_succeeded(result.get("response_text")):
                self._neighbours = [n for n in self._neighbours if n["pubkey"] != key]
                self._note.set_text("Removed; it comes back when the repeater hears it again.")
                self._render()
            else:
                self._note.set_text(result.get("response_text") or "No reply")

        self._start(
            "Removing...",
            lambda p: self._service.send_repeater_command(p, f"neighbor.remove {key}"),
            done,
        )


# -- Access list ---------------------------------------------------------------


class AccessTab(_RemoteTab):
    """Who may log in (read-only; keys are 6-byte prefixes)."""

    needs_admin = True
    what = "access lists"

    def __init__(self, service: MeshcoreService, jobs: RepeaterJobs) -> None:
        super().__init__(service, jobs)
        self._entries: list[dict] = []
        self._names: dict[str, str] = {}
        self._refresh_btn = _button("Refresh", self.load)
        self._bar.append(self._refresh_btn)
        self._grid = _grid()
        self.append(self._grid)
        hint = _muted("Change permissions from the console: setperm <pubkey> <0-3>.")
        self.append(hint)

    def _actions(self) -> list[Gtk.Widget]:
        return [self._refresh_btn]

    def _clear(self) -> None:
        self._entries = []
        self._names = {}
        clear_children(self._grid)

    def update_names(self, peers: list[Peer]) -> None:
        names = names_by_prefix([e["key"] for e in self._entries], peers)
        if names != self._names:
            self._names = names
            self._render()

    def load(self) -> bool:
        return self._start(
            "Fetching the access list...", self._service.get_repeater_access_list, self._show
        )

    def _show(self, entries: list[dict] | None) -> None:
        if entries is None:
            self._note.set_text("No reply.")
            return
        self._loaded = True
        self._entries = entries
        self._names = names_by_prefix([e["key"] for e in entries], self._service.list_peers())
        self._note.set_text(f"{len(entries)} entr{'ies' if len(entries) != 1 else 'y'}")
        self._render()

    def _render(self) -> None:
        clear_children(self._grid)
        me = (self._service.get_self_public_key() or "")[:12].lower()
        for i, e in enumerate(self._entries):
            if me and e["key"].lower() == me:
                text, tip = f"{self._service.get_settings().node_name} (you)", e["key"]
                known = True
            else:
                known = e["key"] in self._names
                text, tip = prefix_label(e["key"], self._names.get(e["key"]))
            name = _cell(text, expand=True)
            name.set_tooltip_text(tip)
            if not known:
                name.add_css_class("panel-muted")
            self._grid.attach(name, 0, i, 1, 1)
            self._grid.attach(_cell(e["role"], "panel-muted"), 1, i, 1, 1)


# -- Settings ------------------------------------------------------------------


FROM_GPS = "Filled in from GPS"


class _Field:
    """One setting's row: the editor widget, and the value last read from the repeater."""

    def __init__(self, setting: rs.RepeaterSetting) -> None:
        self.setting = setting
        self.loaded: str | None = None
        self.unconfirmed = False  # sent without a reply: either value may hold
        self.label = _cell(setting.label)
        self.result = _muted("")
        self.widget = self._make_widget()
        self.label.set_mnemonic_widget(self.widget)
        self.widget.set_hexpand(True)  # keeps the "?" column at the edge
        self.info = self._make_info()
        for w in (self.label, self.widget):
            w.set_tooltip_text(setting.help)
        self.parts = (self.label, self.widget, self.info, self.result)

    def _make_info(self) -> Gtk.MenuButton:
        """The hint again, for keyboard and touch, where nothing hovers."""
        text = _muted(self.setting.help)
        text.set_size_request(300, -1)
        text.set_max_width_chars(40)  # or the popover takes the width of the unwrapped text
        popover = Gtk.Popover()
        popover.set_child(text)
        button = Gtk.MenuButton(child=Gtk.Label(label="?"), popover=popover)
        button.add_css_class("flat")
        button.set_valign(Gtk.Align.CENTER)
        button.update_property(
            [Gtk.AccessibleProperty.LABEL], [f"What does {self.setting.label} do?"]
        )
        return button

    def _make_widget(self) -> Gtk.Widget:
        s = self.setting
        if s.kind == "onoff":
            switch = Gtk.Switch()
            switch.set_halign(Gtk.Align.START)
            return switch
        if s.kind == "choice":
            self._choices = s.choices
            dropdown = Gtk.DropDown.new_from_strings(list(s.labels or s.choices))
            dropdown.set_halign(Gtk.Align.START)
            return dropdown
        if s.key == "owner.info":
            view = Gtk.TextView()
            view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            view.set_size_request(10, 54)
            view.add_css_class("cli-entry")
            return view
        entry = Gtk.PasswordEntry() if s.kind == "secret" else Gtk.Entry()
        if s.kind == "secret":
            entry.set_show_peek_icon(True)
            entry.set_property("placeholder-text", "unchanged")
        else:
            entry.set_width_chars(8 if s.kind in ("int", "float") else 16)
            if s.unit:
                entry.set_placeholder_text(s.unit)
        entry.set_hexpand(True)
        return entry

    def saved(self, value: str) -> None:
        """The repeater has ``value`` now, whatever the editor shows."""
        self.loaded, self.unconfirmed = value, False

    def follow(self, value: str) -> None:
        """The repeater changed to ``value`` on its own: show it, unless the
        user has edited the field meanwhile."""
        if self.loaded is not None and self.text() == rs.display_value(self.setting, self.loaded):
            self.show(value)
        else:
            self.saved(value)

    def reset(self) -> None:
        """Forget the repeater's value, and a typed password with it."""
        self.loaded, self.unconfirmed = None, False
        self.widget.set_sensitive(True)
        if isinstance(self.widget, Gtk.TextView):
            self.widget.get_buffer().set_text("")
        elif not isinstance(self.widget, (Gtk.Switch, Gtk.DropDown)):
            self.widget.set_text("")

    def refuse(self) -> None:
        """This repeater can't do it: back to its value, and don't send it again."""
        if self.loaded is not None:
            self.show(self.loaded)
        self.widget.set_sensitive(False)

    def show(self, value: str) -> None:
        self.saved(value)
        w, s = self.widget, self.setting
        if isinstance(w, Gtk.Switch):
            w.set_active(value == "on")
        elif isinstance(w, Gtk.DropDown):
            # A value this app doesn't list gets an entry of its own: GTK would
            # select the first one, and Apply would send that.
            other = () if value in s.choices else (value,)
            self._choices = (*s.choices, *other)
            w.set_model(Gtk.StringList.new([*(s.labels or s.choices), *other]))
            w.set_selected(self._choices.index(value))
        elif isinstance(w, Gtk.TextView):
            w.get_buffer().set_text(rs.display_value(s, value))
        else:
            w.set_text(value)

    def text(self) -> str:
        w = self.widget
        if isinstance(w, Gtk.Switch):
            return "on" if w.get_active() else "off"
        if isinstance(w, Gtk.DropDown):
            return self._choices[w.get_selected()]
        if isinstance(w, Gtk.TextView):
            buf = w.get_buffer()
            return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        return w.get_text()

    def change(self) -> str | None:
        """The value to send, None if unchanged; ValueError if invalid."""
        value = rs.changed_value(self.setting, self.loaded, self.text())
        if value is None and self.unconfirmed and self.loaded is not None:
            if self.setting.kind == "choice":
                return self.text()  # may be one this app doesn't list
            return rs.validate(self.setting, self.text())
        return value

    def set_result(self, text: str, error: bool = False) -> None:
        self.result.set_text(text)
        if error:
            self.result.add_css_class("cli-error")
        else:
            self.result.remove_css_class("cli-error")


class _Group(Gtk.Box):
    """A settings group: loaded and applied on its own (each key is a round trip)."""

    def __init__(self, tab: SettingsTab, title: str) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._tab = tab
        self.title = title
        self.fields = [_Field(s) for s in rs.SETTINGS if s.group == title]
        self.loaded = False

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        heading = Gtk.Label(label=title)
        heading.add_css_class("message-detail-header")
        heading.set_halign(Gtk.Align.START)
        heading.set_hexpand(True)
        head.append(heading)
        self.load_btn = _button("Load", lambda: tab.load_group(self))
        self.apply_btn = _button("Apply", lambda: tab.apply_group(self), "suggested-action")
        self.apply_btn.set_sensitive(False)
        head.append(self.load_btn)
        head.append(self.apply_btn)
        self.append(head)
        self.extra = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.extra.set_visible(False)
        self.append(self.extra)

        self.note = _muted("")
        self.append(self.note)
        self.grid = _grid()
        self.grid.set_visible(False)
        for i, f in enumerate(self.fields):
            self.grid.attach(f.label, 0, 2 * i, 1, 1)
            self.grid.attach(f.widget, 1, 2 * i, 1, 1)
            self.grid.attach(f.info, 2, 2 * i, 1, 1)
            self.grid.attach(f.result, 1, 2 * i + 1, 1, 1)
        self.append(self.grid)

    def reset(self) -> None:
        self.loaded = False
        self.apply_btn.set_sensitive(False)
        self.grid.set_visible(False)
        self.note.set_text("")
        for f in self.fields:
            f.reset()
            f.set_result("")
            for w in f.parts:
                w.set_visible(True)


class SettingsTab(_RemoteTab):
    """Grouped settings forms; Apply sends only what changed, key by key."""

    needs_admin = True
    what = "settings"
    auto_load = False  # ~2-3 s per key: the user loads the groups they want

    def __init__(self, service: MeshcoreService, jobs: RepeaterJobs) -> None:
        super().__init__(service, jobs)
        self._note.set_text("")
        scroll = Gtk.ScrolledWindow.new()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_margin_end(8)
        self._groups = [_Group(self, title) for title in rs.GROUPS]
        for group in self._groups:
            box.append(group)
        box.append(self._build_admin_password())
        scroll.set_child(box)
        self.append(scroll)

        identity = self._groups[0]
        self._gps_btn = _button("Use my position", self._use_my_position)
        self._gps_btn.set_tooltip_text("Fill latitude/longitude from this device's GPS")
        identity.extra.append(self._gps_btn)
        self._remote_gps_btn = _button("Use its GPS position", self._use_remote_position)
        self._remote_gps_btn.set_tooltip_text(
            "Fill latitude/longitude from the repeater's own GPS (firmware v1.19 or newer)"
        )
        identity.extra.append(self._remote_gps_btn)
        for f in identity.fields:
            if f.setting.key in ("lat", "lon"):
                f.widget.connect("changed", self._on_position_edited)
        self._advert_check = Gtk.CheckButton.new_with_label("Advert after apply")
        self._advert_check.set_tooltip_text(
            "Flood an advert so others see the new name or position"
        )
        self._advert_check.set_active(True)
        identity.insert_child_after(self._advert_check, identity.extra)
        identity.extra.set_visible(True)

        self._gps = next(g for g in self._groups if g.title == rs.GPS)
        self._gps_sync_btn = _button("Sync clock from GPS", self._sync_clock_from_gps)
        self._gps_sync_btn.set_tooltip_text(
            "Ask the repeater to set its clock once GPS has a position"
        )
        self._gps.extra.append(self._gps_sync_btn)

    def _build_admin_password(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        heading = Gtk.Label(label="Admin password")
        heading.add_css_class("message-detail-header")
        heading.set_halign(Gtk.Align.START)
        heading.set_hexpand(True)
        head.append(heading)
        self._pw_btn = _button("Change", self._change_admin_password, "destructive-action")
        head.append(self._pw_btn)
        box.append(head)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._pw1, self._pw2 = Gtk.PasswordEntry(), Gtk.PasswordEntry()
        for entry, hint in ((self._pw1, "new password"), (self._pw2, "again")):
            entry.set_property("placeholder-text", hint)
            entry.set_hexpand(True)
            row.append(entry)
        box.append(row)
        self._pw_note = _muted("A typo here locks you out until someone resets it on site.")
        box.append(self._pw_note)
        return box

    def _actions(self) -> list[Gtk.Widget]:
        widgets: list[Gtk.Widget] = [
            self._pw_btn,
            self._gps_btn,
            self._remote_gps_btn,
            self._gps_sync_btn,
        ]
        for g in self._groups:
            widgets.append(g.load_btn)
            if g.loaded:
                widgets.append(g.apply_btn)
        return widgets

    def _clear(self) -> None:
        for g in self._groups:
            g.reset()
        self._gps.extra.set_visible(False)
        self._pw1.set_text("")
        self._pw2.set_text("")

    def load(self) -> bool:
        return False  # per group, from its Load button

    # -- load / apply

    def load_group(self, group: _Group) -> None:
        keys = [f.setting.key for f in group.fields]
        before = {f.setting.key: f.text() for f in group.fields}

        def done(result: rs.ReadResult) -> None:
            group.grid.set_visible(True)
            for f in group.fields:
                key = f.setting.key
                if not f.widget.get_sensitive():  # refused, see _Field.refuse()
                    if key in result.values:  # firmware may have stored it all the same
                        f.show(result.values[key])
                    continue
                f.set_result("")
                known = key in result.values or f.loaded is not None
                for w in f.parts:
                    w.set_visible(
                        key not in result.unsupported and (known or f.setting.kind == "secret")
                    )
                if key in result.values:
                    if f.text() == before[key]:
                        f.show(result.values[key])
                    else:  # edited while this was loading
                        f.saved(result.values[key])
                    f.set_result(result.details.get(key, ""))
            group.loaded = result.failed is None
            group.apply_btn.set_sensitive(group.loaded)
            if result.failed:
                group.note.set_text(f"No usable reply for {result.failed}; stopped. Load again.")
            else:
                no_gps = group is self._gps and "gps" in result.unsupported
                group.note.set_text("This repeater has no GPS." if no_gps else "")
                if no_gps and not result.values:
                    group.apply_btn.set_sensitive(False)
                    group.loaded = False
            if group is self._gps:
                group.extra.set_visible("gps" in result.values)
            self._note.set_text("")

        self._start(
            f"Reading {group.title.lower()}...",
            lambda peer: rs.read_settings(
                lambda c: self._service.send_repeater_command(peer, c), keys
            ),
            done,
        )

    def apply_group(self, group: _Group) -> None:
        bound = self._binding()  # the values were read under this login
        changes: list[tuple[str, str]] = []
        bad = False
        for f in group.fields:
            if not f.widget.get_visible() or not f.widget.get_sensitive():
                continue
            try:
                value = f.change()
            except ValueError as exc:
                f.set_result(str(exc), error=True)
                bad = True
                continue
            if not f.result.get_text().startswith(FROM_GPS):  # true until it is sent
                f.set_result("")
            if value is not None:
                changes.append((rs.set_command(f.setting, value), f.setting.key))
        if bad:
            group.note.set_text("Fix the marked values first.")
            return
        if not changes:
            group.note.set_text("Nothing changed.")
            return
        if group.title == rs.IDENTITY and self._advert_check.get_active():
            changes.append(("advert", "advert"))
        changes = rs.in_sending_order(changes)
        dangerous = [k for _c, k in changes if k in rs.BY_KEY and rs.BY_KEY[k].dangerous]
        if dangerous:
            self._confirm(
                "Change the radio parameters?",
                "They take effect when the repeater reboots. If they don't match "
                "this device's, you lose contact with the repeater until they are "
                "fixed on site.",
                "Change",
                lambda: self._send_changes(group, changes, bound),
            )
        else:
            self._send_changes(group, changes, bound)

    def _send_changes(
        self, group: _Group, changes: list[tuple[str, str]], bound: tuple | None
    ) -> None:
        by_key = {f.setting.key: f for f in group.fields}
        sent = {
            k: c.removeprefix(rs.set_command(by_key[k].setting, ""))
            for c, k in changes
            if k in by_key
        }

        def done(results: list[rs.ApplyResult]) -> None:
            note = ""
            for r in results:
                field = by_key.get(r.key)
                if field is None:  # the advert
                    note = r.reply
                elif not r.ok:
                    field.set_result(r.reply, error=True)
                    if r.reply in rs.REFUSALS:
                        field.refuse()
                    if not r.answered:
                        field.unconfirmed = True
                        if r.key == "gps.period":  # it may have turned GPS on
                            by_key["gps"].unconfirmed = True
                else:
                    field.set_result("Saved" if r.reply.upper() == "OK" else r.reply)
                    if field.setting.kind == "secret":
                        if field.text() == sent[r.key]:  # not one typed meanwhile
                            field.widget.set_text("")
                    else:
                        field.saved(sent[r.key])
                    if r.key == "gps.period":  # firmware turns GPS on with it
                        gps = by_key["gps"]
                        if "gps" in sent:
                            gps.saved("on")
                        else:
                            gps.follow("on")
            if len(results) < len(changes):
                note = "The repeater stopped answering; the rest was not sent."
            elif results and not results[-1].answered:
                note = "No reply to the last change; it may or may not be saved."
            group.note.set_text(note)
            self._note.set_text("")

        self._start(
            "Applying...",
            lambda peer: rs.apply_settings(
                lambda c: self._service.send_repeater_command(peer, c), changes
            ),
            done,
            bound,
        )

    def _use_my_position(self) -> None:
        position = self._service.get_device_location()
        identity = self._groups[0]
        if position is None:
            identity.note.set_text(
                "This device has no position (no GPS fix, none set in Settings)."
            )
            return
        fields = {f.setting.key: f for f in identity.fields}
        fields["lat"].widget.set_text(f"{position[0]:.6f}")
        fields["lon"].widget.set_text(f"{position[1]:.6f}")
        identity.note.set_text("Position filled in; Apply sends it.")

    def _on_position_edited(self, _entry: Gtk.Entry) -> None:
        """The GPS label describes the position it was filled in with, no other."""
        lat = next(f for f in self._groups[0].fields if f.setting.key == "lat")
        if lat.result.get_text().startswith(FROM_GPS):
            lat.set_result("")
            self._groups[0].note.set_text("")

    def _use_remote_position(self) -> None:
        """Only fills the fields in: the user sees the position, and Apply sends
        it like any other.  "gps setloc" would save one nobody has checked."""
        identity = self._groups[0]
        if not identity.loaded:  # Load would replace what this fills in
            identity.note.set_text("Load first.")
            return
        lat, lon = (
            next(f for f in identity.fields if f.setting.key == key) for key in ("lat", "lon")
        )
        before = lat.text(), lon.text()

        def done(result: dict) -> None:
            self._note.set_text("")
            text = result.get("response_text") if result.get("success") else None
            try:
                new_lat, new_lon, age = rs.parse_gps_fix(text)
            except ValueError as exc:
                identity.note.set_text(str(exc))
                return
            if (lat.text(), lon.text()) != before:
                identity.note.set_text("You edited the position meanwhile; yours was kept.")
                return
            lat.widget.set_text(new_lat)
            lon.widget.set_text(new_lon)
            # next to the value: a later "No reply" replaces the note, not this
            lat.set_result(f"{FROM_GPS}, {age} ago" if age else FROM_GPS)
            identity.note.set_text(
                f"Position from {age} ago filled in; if the repeater hasn't moved since, "
                "Apply sends it."
                if age
                else "Position filled in; Apply sends it."
            )

        self._start(
            "Reading the repeater's GPS position...",
            lambda p: self._service.send_repeater_command(p, "gps fix"),
            done,
        )

    def _sync_clock_from_gps(self) -> None:
        def done(result: dict) -> None:
            text = result.get("response_text") if result.get("success") else None
            self._gps.note.set_text(
                "Requested. The clock is set once GPS has a position; check it on Overview."
                if rs.set_succeeded(text)
                else text or "No reply"
            )
            self._note.set_text("")

        self._start(
            "Syncing the clock from GPS...",
            lambda p: self._service.send_repeater_command(p, "gps sync"),
            done,
        )

    def _change_admin_password(self) -> None:
        bound = self._binding()
        pw1, pw2 = self._pw1.get_text(), self._pw2.get_text()
        if pw1 != pw2:
            self._pw_note.set_text("The two entries differ.")
            return
        try:
            command = rs.admin_password_command(pw1)
        except ValueError as exc:
            self._pw_note.set_text(f"Password: {exc}")
            return
        self._confirm(
            "Change the admin password?",
            "Your current session stays logged in. Log in with the new password next time.",
            "Change",
            lambda: self._send_password(command, bound),
        )

    def _send_password(self, command: str, bound: tuple | None) -> None:
        peer = self._peer_name

        def done(result: dict) -> None:
            text = result.get("response_text") if result.get("success") else None
            # firmware echoes the new password ("password now: ..."); don't show it
            if text and text.startswith("password now"):
                for entry in (self._pw1, self._pw2):
                    if command == f"password {entry.get_text()}":  # not one typed meanwhile
                        entry.set_text("")
                note = "Changed."
                if peer and self._service.get_saved_repeater_password(peer):
                    self._service.delete_saved_repeater_password(peer)
                    note += " The saved (old) password was removed."
                self._pw_note.set_text(note)
            else:
                self._pw_note.set_text(
                    "No confirmation from the repeater; check before logging out."
                )
            self._note.set_text("")

        self._start(
            "Changing the admin password...",
            lambda p: self._service.send_repeater_command(p, command),
            done,
            bound,
        )
