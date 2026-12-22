"""Channel list and background thread rendering under a GTK display."""

import gi
import pytest

gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib

from meshcore_console.core.models import Channel, Message
from meshcore_console.mock import MockMeshcoreClient
from meshcore_console.ui_gtk.layout import Layout
from meshcore_console.ui_gtk.state import UiEventStore
from meshcore_console.ui_gtk.views.messages import MessagesView
from meshcore_console.ui_gtk.widgets import MessageBubble

pytestmark = pytest.mark.skipif(Gdk.Display.get_default() is None, reason="needs GTK display")


@pytest.fixture
def thread(monkeypatch):
    Adw.init()
    service = MockMeshcoreClient()
    channels = [Channel("public", "#public", unread_count=2)]
    messages = [Message(str(i), "Ada", f"Hello <{i}>") for i in range(40)]
    monkeypatch.setattr(service, "list_channels", lambda: channels)
    monkeypatch.setattr(
        service,
        "list_messages_for_channel",
        lambda channel_id, limit: messages[-limit:] if channel_id == "public" else [],
    )
    view = MessagesView(service, UiEventStore(service), Layout())
    return view, channels, messages


def bubbles(view):
    return [child for child in view._message_box if isinstance(child, MessageBubble)]


def test_preload_yields_and_completes_without_marking_read(thread):
    view, channels, messages = thread
    assert 0 < len(bubbles(view)) < len(messages)
    for _ in range(100):
        if not view._history_id:
            break
        GLib.MainContext.default().iteration(False)
    assert len(bubbles(view)) == len(messages)
    assert not view._is_at_bottom
    assert channels[0].unread_count == 2


def test_incoming_dm_preserves_thread_and_updates_unread(thread):
    view, channels, messages = thread
    first = bubbles(view)[0]
    selected = view._channel_list.get_selected_row()
    channels.insert(0, Channel("dm", "Ada", unread_count=1))
    channels[1].unread_count = 3
    messages.append(Message("extra", "Bob", "More"))
    view._poll_messages()
    assert not view._history_id
    assert len(bubbles(view)) == len(messages)
    assert bubbles(view)[0] is first
    assert view._channel_list.get_selected_row() is selected
    assert view._channel_list.get_row_at_index(0).channel_id == "dm"
    assert view._unread_labels["public"][0].get_text() == "3 unread"
    assert view._unread_labels["dm"][0].get_text() == "1 unread"


def test_switch_cancels_background_history(thread):
    view, channels, _ = thread
    channels.append(Channel("dm", "Ada"))
    view._poll_messages()
    view._channel_list.select_row(view._channel_list.get_row_at_index(1))
    assert not view._history_id
    view._finish_history()
    assert not bubbles(view)
    assert channels[0].unread_count == 2
