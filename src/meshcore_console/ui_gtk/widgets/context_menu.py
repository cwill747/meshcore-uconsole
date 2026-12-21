"""A context menu for any widget: right-click, long press, or the Menu key."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, GLib, Gtk

# (label, callback); built when the menu opens, so it reflects the current state
MenuAction = tuple[str, Callable[[], None]]


def attach_context_menu(widget: Gtk.Widget, actions: Callable[[], list[MenuAction]]) -> None:
    """Open a menu of ``actions()`` on a right-click, a long press on a touch
    screen, or Menu / Shift+F10 while ``widget`` has the keyboard focus."""
    # The widget owns its controllers. Capturing it in a signal handler
    # keeps every removed row alive across list rebuilds.
    click = Gtk.GestureClick.new()
    click.set_button(Gdk.BUTTON_SECONDARY)
    click.connect("pressed", lambda g, _n, x, y: popup_menu(g.get_widget(), actions(), x, y))
    widget.add_controller(click)

    press = Gtk.GestureLongPress.new()
    press.set_touch_only(True)
    press.connect("pressed", lambda g, x, y: popup_menu(g.get_widget(), actions(), x, y))
    widget.add_controller(press)

    def on_key(
        ctrl: Gtk.EventControllerKey, keyval: int, _code: int, state: Gdk.ModifierType
    ) -> bool:
        shift_f10 = keyval == Gdk.KEY_F10 and state & Gdk.ModifierType.SHIFT_MASK
        if keyval == Gdk.KEY_Menu or shift_f10:
            popup_menu(ctrl.get_widget(), actions())
            return True
        return False

    keys = Gtk.EventControllerKey.new()
    keys.connect("key-pressed", on_key)
    widget.add_controller(keys)


def popup_menu(
    widget: Gtk.Widget,
    actions: list[MenuAction],
    x: float | None = None,
    y: float | None = None,
) -> None:
    """Show ``actions`` in a popover on ``widget``, at (x, y) if given."""
    if not actions:
        return
    popover = Gtk.Popover.new()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    for label, callback in actions:
        button = Gtk.Button.new()
        text = Gtk.Label(label=label, xalign=0.0)
        button.set_child(text)
        button.add_css_class("flat")
        button.connect("clicked", _run, callback)
        box.append(button)
    popover.set_child(box)
    popover.set_parent(widget)
    if x is not None and y is not None:
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
    # a fresh popover per opening: detach it once closed, or each one stays
    # parented to the widget
    popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
    popover.popup()


def _run(button: Gtk.Button, callback: Callable[[], None]) -> None:
    button.get_ancestor(Gtk.Popover).popdown()
    callback()
