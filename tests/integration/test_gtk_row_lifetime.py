"""GTK lifetime checks. Run under Xvfb when no desktop is available."""

import gc

import gi
import pytest

gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk

from meshcore_console.core.models import Peer
from meshcore_console.mock import MockMeshcoreClient
from meshcore_console.ui_gtk.layout import Layout
from meshcore_console.ui_gtk.state import UiEventStore
from meshcore_console.ui_gtk.views.peers import PeersView
from meshcore_console.ui_gtk.widgets.node_badge import NodeBadge

pytestmark = pytest.mark.skipif(Gdk.Display.get_default() is None, reason="needs GTK display")


def test_advert_releases_previous_peer_row_and_badge(monkeypatch):
    Adw.init()
    service = MockMeshcoreClient()
    peer = Peer("abc", "Test", public_key="ab" * 32)
    monkeypatch.setattr(service, "list_peers", lambda: [peer])
    view = PeersView(service, UiEventStore(service), Layout(1264))
    row = view._contacts_list.get_row_at_index(0)
    badge = row.get_child().get_first_child()
    assert isinstance(badge, NodeBadge)
    # Native weak references also catch leaks where only GTK owns the widget.
    old_row, old_badge = row.weak_ref(), badge.weak_ref()
    del row, badge

    peer.rssi = -60
    view._poll_peers()
    gc.collect()
    assert old_row() is None
    assert old_badge() is None
    assert view._contacts_list.get_row_at_index(0).peer is peer


def test_select_channel_builds_thread_once(monkeypatch):
    from unittest.mock import Mock

    from meshcore_console.core.models import Message
    from meshcore_console.ui_gtk.views.messages import MessagesView

    Adw.init()
    service = MockMeshcoreClient()
    messages = [Message(str(i), "Ada", "Hello") for i in range(5)]
    history = Mock(return_value=messages)
    peers = Mock(return_value=[])
    monkeypatch.setattr(service, "list_messages_for_channel", history)
    monkeypatch.setattr(service, "list_peers", peers)
    view = MessagesView(service, UiEventStore(service), Layout(1264))
    history.assert_called_once()
    peers.assert_called_once()
    history.reset_mock()
    peers.reset_mock()
    view.select_channel("public")
    history.assert_called_once_with("public", limit=100)
    peers.assert_called_once()
