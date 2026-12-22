"""Run with a display (or Xvfb) to exercise the real GTK event loop."""

from unittest.mock import Mock

import gi
import pytest

gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib

from meshcore_console.mock import MockMeshcoreClient
from meshcore_console.ui_gtk.layout import Layout
from meshcore_console.ui_gtk.state import UiEventStore
from meshcore_console.ui_gtk.views.analyzer import AnalyzerView
from meshcore_console.ui_gtk.windows.main_window import MainWindow

pytestmark = pytest.mark.skipif(Gdk.Display.get_default() is None, reason="needs GTK display")


def packet(i):
    return {"type": "packet", "data": {"sender_name": f"station-{i}"}}


def drain():
    context = GLib.MainContext.default()
    for _ in range(1000):
        if not context.iteration(False):
            return
    pytest.fail("GTK did not become idle")


@pytest.fixture
def analyzer(monkeypatch):
    Adw.init()
    service = MockMeshcoreClient()
    history = [packet(i) for i in range(200)]
    monkeypatch.setattr(service, "list_stored_packets", lambda limit: history)
    view = AnalyzerView(service, UiEventStore(service), Layout(1264))
    assert len(view._packets) == 200
    assert view._history_source
    return view


def nodes(view):
    return [row._packet_record.node for row in view._stream if hasattr(row, "_packet_record")]


def test_history_fills_in_order(analyzer):
    assert 0 < len(nodes(analyzer)) < 180
    drain()
    assert nodes(analyzer) == [f"station-{i}" for i in range(199, 19, -1)]


def test_search_before_history_finishes(analyzer):
    analyzer._on_search_changed("station-101")
    drain()
    assert nodes(analyzer) == ["station-101"]


def test_live_packet_during_history_load(analyzer, monkeypatch):
    monkeypatch.setattr(analyzer._service, "poll_events", lambda limit: [packet(200)])
    analyzer._event_store.pump()
    drain()
    assert nodes(analyzer) == [f"station-{i}" for i in range(200, 20, -1)]


def test_first_visit_and_gps_before_map(monkeypatch):
    Adw.init()
    service = MockMeshcoreClient()
    poll = Mock(return_value=True)
    monkeypatch.setattr(service, "poll_gps", poll)
    monkeypatch.setattr(MainWindow, "_autoconnect", lambda self: False)
    window = MainWindow(application=None, service=service)
    try:
        drain()
        assert window._stack.get_visible_child_name() == "analyzer"
        assert window._stack.get_child_by_name("map") is None
        window._poll_gps()
        poll.assert_called_once()
        for name in ("peers", "messages", "admin", "settings", "map"):
            assert window._stack.get_child_by_name(name) is None
            window.navigate_to(name)
            page = window._stack.get_visible_child()
            assert window._stack.get_visible_child_name() == name
            window.navigate_to("analyzer")
            window.navigate_to(name)
            assert window._stack.get_visible_child() is page
        window._poll_gps()
        assert poll.call_count == 2
    finally:
        window.destroy()


def test_preload_keeps_selection_and_unread_state(monkeypatch):
    Adw.init()
    service = MockMeshcoreClient()
    read = Mock()
    monkeypatch.setattr(service, "mark_channel_read", read)
    monkeypatch.setattr(MainWindow, "_autoconnect", lambda self: False)
    window = MainWindow(application=None, service=service)
    try:
        drain()
        stack = window._stack
        # A user opening a tab before the first frame takes priority.
        window.navigate_to("settings")
        settings = stack.get_visible_child()
        window.present()
        loop = GLib.MainLoop()
        deadline = GLib.get_monotonic_time() + 5_000_000

        def wait_for_pages():
            if stack.get_child_by_name("map") is None and GLib.get_monotonic_time() < deadline:
                return True
            loop.quit()
            return False

        GLib.timeout_add(10, wait_for_pages)
        loop.run()
        assert stack.get_visible_child() is settings
        assert stack.get_pages().get_n_items() == 6
        for name in ("analyzer", "messages", "peers", "admin", "settings", "map"):
            assert stack.get_child_by_name(name) is not None
        read.assert_not_called()
        messages = stack.get_child_by_name("messages")
        window.navigate_to("messages")
        assert stack.get_visible_child() is messages
        read.assert_called_with(messages._selected_channel_id)
    finally:
        window.destroy()
