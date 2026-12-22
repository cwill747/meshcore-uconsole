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


def test_analyzer_search_reuses_history_and_selection(analyzer):
    drain()
    original = list(analyzer._stream)
    selected = original[10]
    analyzer._stream.select_row(selected)
    analyzer._on_search_changed("station-189")
    assert list(analyzer._stream) == [selected]
    assert analyzer._stream.get_selected_row() is selected
    analyzer._on_search_changed("")
    drain()
    assert list(analyzer._stream) == original
    assert analyzer._stream.get_selected_row() is selected
    analyzer._on_search_changed("station-101")
    assert analyzer._selected_packet is None
    assert not analyzer._details_revealer.get_reveal_child()


def test_analyzer_burst_replaces_pending_history(analyzer, monkeypatch):
    drain()
    burst = [packet(i) for i in range(200, 600)]
    monkeypatch.setattr(analyzer._service, "poll_events", lambda limit: burst)
    analyzer._event_store.pump(limit=400)
    assert nodes(analyzer) == [f"station-{i}" for i in range(599, 575, -1)]
    analyzer._on_search_changed("station-212")
    drain()
    assert nodes(analyzer) == ["station-212"]
    analyzer._on_search_changed("")
    drain()
    assert nodes(analyzer) == [f"station-{i}" for i in range(599, 419, -1)]
    assert len(analyzer._rows) == 180


def test_analyzer_cached_row_receives_decoded_text(analyzer, monkeypatch):
    drain()
    event = packet(200)
    event["data"].update(payload_type_name="GRP_TXT", packet_hash="ABC")
    monkeypatch.setattr(analyzer._service, "poll_events", lambda limit: [event])
    analyzer._event_store.pump()
    row = analyzer._stream.get_row_at_index(0)
    analyzer._on_search_changed("station-101")
    assert row.get_parent() is None
    event = {
        "type": "mesh.channel.message.new",
        "data": {"packet_hash": "ABC", "sender_name": "Alice", "message_text": "hello"},
    }
    analyzer._event_store.pump()
    analyzer._on_search_changed("")
    drain()
    assert analyzer._stream.get_row_at_index(0) is row
    _, _, node, _, content, _ = row.get_child()
    assert node.get_text() == node.get_tooltip_text() == "Alice"
    assert "hello" in content.get_text()


def test_analyzer_day_boundary_moves_with_filter(analyzer, monkeypatch):
    drain()
    batch = [dict(packet(i), received_at="2020-01-01T12:00:00Z") for i in (200, 201)]
    monkeypatch.setattr(analyzer._service, "poll_events", lambda limit: batch)
    analyzer._event_store.pump()

    def entries():
        return [
            row._packet_record.node if hasattr(row, "_packet_record") else "day"
            for row in analyzer._stream
        ]

    assert entries()[:5] == ["day", "station-201", "station-200", "day", "station-199"]
    analyzer._on_search_changed("station-200")
    assert entries() == ["day", "station-200"]
    analyzer._on_search_changed("")
    drain()
    assert entries()[:5] == ["day", "station-201", "station-200", "day", "station-199"]


def test_analyzer_dedupe_keeps_latest_reception(analyzer, monkeypatch):
    drain()
    analyzer._dedupe_btn.set_active(True)
    batch = [packet(i) for i in (200, 201)]
    for event in batch:
        event["data"]["packet_hash"] = "ABC"
    monkeypatch.setattr(analyzer._service, "poll_events", lambda limit: batch)
    analyzer._event_store.pump()
    assert nodes(analyzer)[:2] == ["station-201", "station-199"]
    analyzer._dedupe_btn.set_active(False)
    assert nodes(analyzer)[:3] == ["station-201", "station-200", "station-199"]


def test_single_arrivals_retire_old_rows_and_their_day_separator(analyzer, monkeypatch):
    drain()
    # Make just the last visible record yesterday's, then push it out.
    analyzer._packets[179].date = "2020-01-01"
    analyzer._refresh_stream()
    assert len(analyzer._separators) == 1
    first = analyzer._stream.get_row_at_index(0)
    analyzer._stream.select_row(first)
    for i in range(200, 205):
        monkeypatch.setattr(analyzer._service, "poll_events", lambda limit, n=i: [packet(n)])
        analyzer._event_store.pump()
    assert not analyzer._separators
    assert len(analyzer._rows) == len(analyzer._visible_ids) == 180
    assert analyzer._stream.get_selected_row() is first
    assert nodes(analyzer) == [f"station-{i}" for i in range(204, 24, -1)]


def test_navigation_does_not_reactivate_the_previous_tab(monkeypatch):
    Adw.init()
    monkeypatch.setattr(MainWindow, "_autoconnect", lambda self: False)
    window = MainWindow(application=None, service=MockMeshcoreClient())
    try:
        drain()
        buttons = window._nav_buttons
        toggles = []
        pages = []
        for name, button in buttons.items():
            button.connect("toggled", lambda b, tab=name: toggles.append((tab, b.get_active())))
        window._stack.connect(
            "notify::visible-child-name",
            lambda stack, _: pages.append(stack.get_visible_child_name()),
        )
        buttons["analyzer"].emit("clicked")
        assert not toggles and not pages
        buttons["peers"].emit("clicked")
        window.navigate_to("messages")
        assert toggles == [
            ("analyzer", False),
            ("peers", True),
            ("peers", False),
            ("messages", True),
        ]
        assert window._on_key_pressed(None, Gdk.KEY_6, 0, Gdk.ModifierType.CONTROL_MASK)
        assert not any(button.get_active() for button in buttons.values())
        assert pages == ["peers", "messages", "settings"]
        buttons["messages"].emit("clicked")
        assert pages[-1] == "messages"
        assert buttons["messages"].get_active()
    finally:
        window.destroy()
