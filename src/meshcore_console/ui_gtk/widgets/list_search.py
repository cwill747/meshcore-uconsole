"""Type-to-search bar for a list: takes no space until it is used."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, Gtk


class ListSearch(Gtk.SearchBar):
    """A search bar that stays hidden until the user types in ``capture``
    (or the window's Ctrl+F calls :meth:`start`).

    A permanent search entry would cost every list a row of the 576 px tall
    screen.  Escape closes the bar and clears the filter.
    ``on_changed(query)`` runs as the text changes, ``on_activate(query)`` on
    Enter, and ``on_down()`` on the Down key, to move into the results.
    """

    def __init__(
        self,
        capture: Gtk.Widget,
        placeholder: str,
        on_changed: Callable[[str], None],
        on_activate: Callable[[str], None] | None = None,
        on_down: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._on_changed = on_changed
        self._on_down = on_down
        self._entry = Gtk.SearchEntry(placeholder_text=placeholder)
        self._entry.set_hexpand(True)
        self._entry.update_property([Gtk.AccessibleProperty.LABEL], [placeholder])
        self.set_child(self._entry)
        # The entry fills the bar, but its expand must stop here: propagated
        # up, it made every list column holding a bar grab half the window.
        self.set_hexpand(False)
        self.connect_entry(self._entry)
        self.set_key_capture_widget(capture)
        self._entry.connect("search-changed", lambda _e: self._on_changed(self.query))
        if on_activate is not None:
            self._entry.connect("activate", lambda _e: on_activate(self.query))
        keys = Gtk.EventControllerKey.new()
        keys.connect("key-pressed", self._on_key)
        self._entry.add_controller(keys)
        self.connect("notify::search-mode-enabled", self._on_mode)

    @property
    def query(self) -> str:
        return self._entry.get_text().strip() if self.get_search_mode() else ""

    def start(self) -> None:
        self.set_search_mode(True)
        self._entry.grab_focus()

    def set_query(self, text: str) -> None:
        """Open the bar searching for ``text`` (e.g. from another view's menu)."""
        self.set_search_mode(True)
        self._entry.set_text(text)
        self._entry.set_position(-1)
        self._on_changed(self.query)  # at once, not after the search delay

    def _on_mode(self, *_args: object) -> None:
        if not self.get_search_mode():
            self._entry.set_text("")
            self._on_changed("")  # at once, not after the entry's search delay

    def _on_key(
        self, _ctrl: Gtk.EventControllerKey, keyval: int, _code: int, _state: Gdk.ModifierType
    ) -> bool:
        if keyval == Gdk.KEY_Down and self._on_down is not None:
            self._on_down()
            return True
        return False
