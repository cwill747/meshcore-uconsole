"""What can be done with a node, wherever it is listed.

One set of actions for the context menus of every list that shows nodes
(Peers, Admin, the Analyzer, a repeater's neighbours), so a node offers the
same things everywhere and each view links to the others.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, Gtk

from meshcore_console.ui_gtk.helpers import navigate
from meshcore_console.ui_gtk.widgets.context_menu import MenuAction

if TYPE_CHECKING:
    from meshcore_console.core.models import Peer
    from meshcore_console.core.services import MeshcoreService


def node_actions(
    origin: Gtk.Widget,
    service: MeshcoreService,
    peer: Peer,
    here: str,
    on_changed: Callable[[], None] | None = None,
) -> list[MenuAction]:
    """The actions for ``peer`` in the view named ``here`` (which has no link
    to itself); ``on_changed`` runs after the peer was changed (favourite)."""
    name = peer.display_name
    actions: list[MenuAction] = []
    if not peer.is_repeater:
        actions.append(("Send Message", lambda: navigate(origin, "messages", ("select_dm", name))))
    if here != "peers":
        actions.append(
            ("Show in Peers", lambda: navigate(origin, "peers", ("select_peer", peer.peer_id)))
        )
    if here != "map" and peer.latitude is not None and peer.longitude is not None:
        actions.append(("Show on Map", lambda: navigate(origin, "map", ("show_peer", name))))
    if here != "admin" and peer.is_repeater:
        actions.append(
            ("Manage in Admin", lambda: navigate(origin, "admin", ("select_repeater", name)))
        )
    if here != "analyzer":
        actions.append(
            ("Show its packets", lambda: navigate(origin, "analyzer", ("search_for", name)))
        )

    def toggle_favourite() -> None:
        service.set_favorite(peer.peer_id, not peer.is_favorite)
        if on_changed is not None:
            on_changed()

    actions.append(
        ("Remove from favourites" if peer.is_favorite else "Add to favourites", toggle_favourite)
    )
    if peer.public_key:
        key = peer.public_key
        actions.append(("Copy public key", lambda: copy_text(origin, key)))
    return actions


def copy_text(widget: Gtk.Widget, text: str) -> None:
    widget.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(text))
