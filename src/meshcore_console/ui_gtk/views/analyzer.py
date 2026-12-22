from __future__ import annotations

import hashlib
import logging
import os
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import gi

logger = logging.getLogger(__name__)

gi.require_version("Gtk", "4.0")

from gi.repository import GLib, Gtk, Pango

from meshcore_console.core.enums import AnalyzerFilter, EventType
from meshcore_console.core.packets import get_handler
from meshcore_console.core.search import text_matches
from meshcore_console.core.services import MeshcoreService
from meshcore_console.meshcore.packet_scope import matching_regions
from meshcore_console.ui_gtk.helpers import clear_children, clear_listbox, navigate
from meshcore_console.ui_gtk.layout import Layout
from meshcore_console.ui_gtk.node_actions import copy_text, node_actions
from meshcore_console.ui_gtk.state import UiEventStore
from meshcore_console.ui_gtk.widgets import (
    DaySeparator,
    DetailBlock,
    ListSearch,
    PathVisualization,
)
from meshcore_console.ui_gtk.widgets.context_menu import MenuAction, attach_context_menu
from meshcore_console.ui_gtk.widgets.node_badge import STYLE_DEFAULT, STYLE_SELF


def signal_part(value: float | None, fmt: str) -> str:
    return fmt.format(value) if value is not None else "n/a"


def signal_text(rssi: int | None, snr: float | None) -> str:
    """Row label "RSSI / SNR", with n/a for values that weren't measured."""
    return f"{signal_part(rssi, '{:d}')} / {signal_part(snr, '{:.2f}')}"


@dataclass(slots=True)
class PacketRecord:
    timestamp: str
    date: str  # YYYY-MM-DD for day-change detection
    packet_type: str
    node: str
    content: str
    rssi: int | None  # None: not measured (e.g. our own TX)
    snr: float | None
    packet_id: str
    raw_hex: str
    payload_text: str
    route_type: str
    path_len: int
    path_hops: list[str]
    packet_hash: str
    payload_type_int: int | None = None
    raw_length: int | None = None
    payload_len: int | None = None
    header_byte: int | None = None
    channel_name: str = ""
    transport_codes: list[int] | None = None
    wire_hex: str = ""
    path_hash_size: int | None = None
    outgoing: bool = False


def scope_text(packet: PacketRecord, service: MeshcoreService) -> str | None:
    """Resolve on selection so changes to saved regions also apply to history."""
    if not packet.transport_codes:
        if packet.route_type == "FLOOD":
            return "Unscoped"
        return "Unknown" if packet.route_type.startswith("TRANSPORT_") else None
    code = packet.transport_codes[0]
    if code == 0:
        return "Unscoped (wildcard)"
    scopes = [
        service.get_channel_region_scope(c.channel_id)
        for c in service.list_channels()
        if c.kind == "group"
    ]
    scopes.append(service.get_settings().flood_region)
    matches = matching_regions(packet.header_byte, packet.raw_hex, code, scopes)
    if not matches:
        return "Unknown region"
    if len(matches) > 1:
        return "Multiple matches (" + ", ".join(matches) + ")"
    return matches[0] + " (local match)"


def type_matches(packet_type: str, active: AnalyzerFilter) -> bool:
    if active == AnalyzerFilter.ALL:
        return True
    if active.value == "PATH":
        return "PATH" in packet_type or "TRACE" in packet_type
    return active.value in packet_type


def packet_matches(record: PacketRecord, query: str) -> bool:
    """Search: part of the node, content or hash, or a hop of the path
    (so "13" lists the packets that hop 13 relayed)."""
    q = query.strip().casefold()
    if not q:
        return True
    return text_matches(q, record.node, record.content, record.packet_hash) or any(
        hop.casefold().startswith(q) for hop in record.path_hops
    )


class AnalyzerView(Gtk.Box):
    # Column widths in characters -- sized to fit content at any monospace font.
    COL_TIME_CHARS = 8  # HH:MM:SS (the details show the hundredths)
    COL_TYPE_CHARS = 4  # Short labels: GRPT, RESP, CTRL, etc.
    COL_NODE_CHARS = 17  # display name cap
    COL_ROUTE_CHARS = 3  # "D" or "2R"
    COL_SIGNAL_CHARS = 14  # -112 / -9.00 + padding

    def __init__(self, service: MeshcoreService, event_store: UiEventStore, layout: Layout) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._service = service
        self._event_store = event_store
        self._layout = layout
        self._geom_debug = os.environ.get("MESHCORE_UI_GEOM_DEBUG", "0") == "1"
        self._cursor = 0
        self._packets: deque[PacketRecord] = deque(maxlen=400)
        self._selected_packet: PacketRecord | None = None
        self._paused = False
        self._render_pending = False
        self._dedupe = False
        self._active_filter = AnalyzerFilter.ALL
        self._query = ""

        # One slim row of filter chips: the card it used to sit in took a
        # fifth of the 576 px tall screen.
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        toolbar.add_css_class("analyzer-toolbar")
        self.append(toolbar)

        # The filters scroll sideways instead of widening the window past a
        # 1024 px screen.
        filters = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        filter_scroll = Gtk.ScrolledWindow()
        filter_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        filter_scroll.set_propagate_natural_width(True)
        filter_scroll.set_hexpand(True)
        filter_scroll.set_child(filters)
        toolbar.append(filter_scroll)

        self._filter_buttons: dict[AnalyzerFilter, Gtk.ToggleButton] = {}
        for filter_type in AnalyzerFilter:
            button = Gtk.ToggleButton.new_with_label(filter_type.value)
            button.add_css_class("analyzer-filter")
            button.add_css_class(f"filter-{self._type_class(filter_type.value)}")
            button.connect("clicked", self._on_filter_clicked, filter_type)
            self._filter_buttons[filter_type] = button
            filters.append(button)
        self._filter_buttons[AnalyzerFilter.ALL].set_active(True)

        # Dedupe toggle
        self._dedupe_btn = Gtk.ToggleButton.new_with_label("DEDUPE")
        self._dedupe_btn.add_css_class("analyzer-filter")
        self._dedupe_btn.set_tooltip_text("Hide duplicate packets (same hash, different hops)")
        self._dedupe_btn.connect("toggled", self._on_dedupe_toggled)
        filters.append(self._dedupe_btn)

        # Play/pause toggle button with icon
        self._pause = Gtk.ToggleButton()
        self._pause_icon = Gtk.Image.new_from_icon_name("media-playback-pause-symbolic")
        self._pause.set_child(self._pause_icon)
        self._pause.add_css_class("circular")
        self._pause.add_css_class("flat")
        self._pause.set_tooltip_text("Pause stream")
        self._pause.connect("toggled", self._on_pause_toggled)
        toolbar.append(self._pause)

        # Typing in the view (or Ctrl+F) searches the packets
        self._search = ListSearch(
            self, "Search packets by node, text, hash or path hop", self._on_search_changed
        )
        self.append(self._search)

        # Main content area with stream and details overlay
        center_overlay = Gtk.Overlay.new()
        center_overlay.set_hexpand(True)
        center_overlay.set_vexpand(True)
        self.append(center_overlay)

        center = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        center.set_hexpand(True)
        center.set_vexpand(True)
        center_overlay.set_child(center)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.add_css_class("analyzer-stream-header")
        # Align with stream rows: stream padding (6px) + row border (3px) + row margin (4px)
        header.set_margin_start(13)
        header.set_margin_end(10)
        header.append(self._header_label("TIME", self.COL_TIME_CHARS))
        header.append(self._header_label("TYPE", self.COL_TYPE_CHARS))
        header.append(self._header_label("NODE", self.COL_NODE_CHARS))
        header.append(self._header_label("RT", self.COL_ROUTE_CHARS))
        # Content header expands to fill remaining space
        content_header = self._header_label("CONTENT", -1)
        content_header.set_hexpand(True)
        header.append(content_header)
        header.append(self._header_label("SIGNAL", self.COL_SIGNAL_CHARS))
        center.append(header)

        # Wrap stream in ScrolledWindow to prevent infinite expansion
        stream_scroll = Gtk.ScrolledWindow.new()
        stream_scroll.set_vexpand(True)
        stream_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._stream = Gtk.ListBox.new()
        self._stream.add_css_class("panel-card")
        self._stream.add_css_class("analyzer-stream")
        self._stream.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._stream.connect("row-selected", self._on_packet_selected)
        stream_scroll.set_child(self._stream)
        center.append(stream_scroll)

        self._details_revealer = Gtk.Revealer.new()
        self._details_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_LEFT)
        self._details_revealer.set_transition_duration(220)
        self._details_revealer.set_reveal_child(False)
        self._details_revealer.set_halign(Gtk.Align.END)
        self._details_revealer.set_valign(Gtk.Align.FILL)
        center_overlay.add_overlay(self._details_revealer)
        center_overlay.set_measure_overlay(self._details_revealer, False)

        self._details = PacketDetails(service, layout, self._on_close_details_clicked)
        self._details_revealer.set_child(self._details)

        self._event_store.connect("events-available", lambda _store: self._poll_events())
        # Load stored packets from persistent storage
        self._history_source = 0
        self._load_stored_packets()
        self._refresh_stream(startup=True)
        self._refresh_details()

    def _load_stored_packets(self) -> None:
        """Load packets from persistent storage on startup."""
        try:
            stored = self._service.list_stored_packets(limit=400)
            # stored is chronological [oldest...newest], appendleft reverses to newest-first
            for packet_event in stored:
                record = self.packet_record(packet_event)
                if record is not None:
                    self._packets.appendleft(record)
            if stored:
                logger.debug("AnalyzerView: loaded %d packets from storage", len(self._packets))
        except (OSError, ValueError) as e:
            logger.warning("AnalyzerView: error loading stored packets: %s", e)

    def _on_pause_toggled(self, button: Gtk.ToggleButton) -> None:
        self._paused = button.get_active()
        logger.debug("UI: pause toggled paused=%s", self._paused)
        if self._paused:
            self._pause_icon.set_from_icon_name("media-playback-start-symbolic")
            button.set_tooltip_text("Resume stream")
        else:
            self._pause_icon.set_from_icon_name("media-playback-pause-symbolic")
            button.set_tooltip_text("Pause stream")
            if self._render_pending:
                self._render_pending = False
                self._refresh_all()

    def _on_dedupe_toggled(self, button: Gtk.ToggleButton) -> None:
        self._dedupe = button.get_active()
        self._refresh_all()

    def start_search(self) -> None:
        self._search.start()

    def search_for(self, text: str) -> None:
        """Show only the packets matching ``text`` (for navigate())."""
        self._search.set_query(text)

    def _packet_actions(self, row: Gtk.ListBoxRow, packet: PacketRecord) -> list[MenuAction]:
        actions: list[MenuAction] = [("Show details", lambda: self._stream.select_row(row))]
        if packet.node != "Unknown":
            actions.append(("Only this node's packets", lambda: self.search_for(packet.node)))
        if packet.raw_hex:
            actions.append(
                ("Copy packet as hex", lambda: copy_text(self, packet.wire_hex or packet.raw_hex))
            )
        peer = next((p for p in self._service.list_peers() if p.display_name == packet.node), None)
        if peer is not None:
            actions += node_actions(self, self._service, peer, "analyzer")
        return actions

    def _on_search_changed(self, query: str) -> None:
        self._query = query
        self._refresh_all()

    def _on_filter_clicked(self, _button: Gtk.ToggleButton, filter_type: AnalyzerFilter) -> None:
        logger.debug("UI: filter clicked filter=%s", filter_type.value)
        self._active_filter = filter_type
        for key, btn in self._filter_buttons.items():
            btn.set_active(key == filter_type)
        self._refresh_all()

    def _poll_events(self) -> bool:
        # Keep collecting while paused (only rendering stops): the event store
        # keeps a bounded window, so a paused cursor fell behind and the
        # packets received meanwhile were skipped on resume.
        # the whole store window (500): a smaller limit dropped the oldest of a burst
        self._cursor, events = self._event_store.since(self._cursor, limit=500)
        if not events:
            return True
        if self._geom_debug:
            print(
                f"[ui-geom] analyzer pre-refresh packets={len(self._packets)} new_events={len(events)}"
            )
            self._debug_width_report("pre")
        new_records: list[PacketRecord] = []
        for event in events:
            etype = event.get("type", "")
            # Handler events carry decrypted data — back-fill the most recent
            # unenriched packet record so the analyzer shows sender + text.
            if etype in (EventType.MESH_CHANNEL_MESSAGE_NEW, EventType.MESH_MESSAGE_NEW):
                self._enrich_recent_record(event)
                continue
            record = self.packet_record(event)
            if record is not None:
                self._packets.appendleft(record)
                new_records.append(record)
        if new_records:
            if self._paused:
                self._render_pending = True
            else:
                self._append_new_rows(new_records)
        if self._geom_debug:
            print(f"[ui-geom] analyzer post-refresh packets={len(self._packets)}")
            self._debug_width_report("post")
        return True

    def _enrich_recent_record(self, handler_event: dict) -> None:
        """Back-fill a recent GRP_TXT/TXT_MSG PacketRecord with decrypted handler data."""
        data = handler_event.get("data")
        if not isinstance(data, dict):
            return
        etype = handler_event.get("type", "")
        target_type = "GRP_TXT" if etype == EventType.MESH_CHANNEL_MESSAGE_NEW else "TXT_MSG"
        sender = data.get("sender_name") or data.get("peer_name") or ""
        msg_text = data.get("message_text") or data.get("payload_text") or data.get("text") or ""
        channel = data.get("channel_name") or ""

        # Never attach decoded text to another message of the same type.
        key = str(data.get("packet_hash") or data.get("message_id") or "")[:16].upper()
        if not key:
            return
        for record in self._packets:
            if record.packet_type != target_type or record.packet_hash.upper() != key:
                continue
            if record.payload_text:
                continue  # Already enriched
            # Update the record fields
            if sender:
                record.node = str(sender)
            if msg_text:
                record.payload_text = str(msg_text)
                handler = get_handler(record.packet_type)
                record.content = handler.format_content(str(msg_text), data)
            if channel and target_type == "GRP_TXT":
                record.content = f"[#{channel}] {msg_text}" if msg_text else f"[#{channel}]"
            # Update the visible GTK row
            self._update_row_for_record(record)
            break

    def _update_row_for_record(self, record: PacketRecord) -> None:
        """Find and update the GTK row displaying *record*."""
        for idx in range(
            self._stream.get_n_items() if hasattr(self._stream, "get_n_items") else 500
        ):
            row = self._stream.get_row_at_index(idx)
            if row is None:
                break
            if getattr(row, "_packet_record", None) is record:
                line = row.get_child()
                if line is None:
                    break
                # Children: time, type, node, route, content, signal
                children = []
                child = line.get_first_child()
                while child is not None:
                    children.append(child)
                    child = child.get_next_sibling()
                if len(children) >= 5:
                    children[2].set_label(record.node)  # node label
                    children[4].set_label(record.content)  # content label
                break

    @staticmethod
    def _measure_h(widget: Gtk.Widget) -> tuple[int, int]:
        minimum, natural, _min_baseline, _nat_baseline = widget.measure(
            Gtk.Orientation.HORIZONTAL, -1
        )
        return minimum, natural

    def _debug_width_report(self, stage: str) -> None:
        widgets: list[tuple[str, Gtk.Widget]] = [
            ("analyzer", self),
            ("stream", self._stream),
            ("details", self._details),
            ("revealer", self._details_revealer),
        ]
        for name, widget in widgets:
            min_w, nat_w = self._measure_h(widget)
            print(
                f"[ui-geom] analyzer.{stage}.{name} "
                f"alloc={widget.get_width()}x{widget.get_height()} pref={min_w}/{nat_w}"
            )

        row = self._stream.get_row_at_index(0)
        if row is None:
            return
        row_min, row_nat = self._measure_h(row)
        print(
            f"[ui-geom] analyzer.{stage}.row0 alloc={row.get_width()}x{row.get_height()} pref={row_min}/{row_nat}"
        )
        line = row.get_child()
        if not isinstance(line, Gtk.Box):
            return
        child = line.get_first_child()
        idx = 0
        while child is not None:
            child_min, child_nat = self._measure_h(child)
            text = ""
            if isinstance(child, Gtk.Label):
                text = child.get_text()
                if len(text) > 40:
                    text = f"{text[:37]}..."
            print(
                f"[ui-geom] analyzer.{stage}.row0.col{idx} "
                f"alloc={child.get_width()} pref={child_min}/{child_nat} text='{text}'"
            )
            child = child.get_next_sibling()
            idx += 1

    @staticmethod
    def packet_record(event: dict[str, object]) -> PacketRecord | None:
        event_type = str(event.get("type", ""))

        # Only process decoded "packet" events for main display
        # Skip "raw_packet" - we were getting duplicates and missing sender info
        if event_type != EventType.PACKET:
            return None

        data = event.get("data")
        if not isinstance(data, dict):
            data = {}

        # Use payload_type_name (GRP_TXT, TXT_MSG, ADVERT, etc.) for the type column
        packet_type = str(data.get("payload_type_name") or "UNKNOWN").upper()

        # Try to get sender name from various sources (in order of preference)
        node = (
            data.get("sender_name")
            or data.get("advert_name")
            or data.get("contact_name")
            or data.get("peer_name")
            or data.get("name")
        )
        # Use sender_id as fallback (truncated for display)
        if not node:
            sender_id = data.get("sender_id") or data.get("peer_id") or data.get("peer")
            if sender_id:
                node = str(sender_id)

        if not node:
            node = "Unknown"
        node = str(node)

        # Decoded payload text (only set for successfully decrypted packets)
        payload_text = str(data.get("payload_text") or "")

        # Build display content: prefer decoded text, then type-specific, then hex
        handler = get_handler(packet_type)
        if payload_text:
            content = handler.format_content(payload_text, data)
        else:
            content = handler.content_summary(data)

        if not content:
            # Last resort for unknown/unhandled types: hex preview
            payload_hex = data.get("payload_hex") or ""
            if payload_hex:
                content = (
                    f"[{payload_hex[:40]}...]" if len(payload_hex) > 40 else f"[{payload_hex}]"
                )
            else:
                content = f"type={data.get('payload_type', '?')}"
        content = content.replace("\n", " ").replace("\r", " ")
        if len(content) > 160:
            content = f"{content[:157]}..."

        # Generate packet ID from signature
        signature = f"{packet_type}:{node}:{data.get('payload_hex', '')[:32]}"
        digest = hashlib.sha1(signature.encode("utf-8")).hexdigest()[:8].upper()

        # Missing values stay missing: "or -112" turned a real SNR of 0.0 into
        # -9.00 and made unmeasured packets look measured.
        rssi = int(data["rssi"]) if data.get("rssi") is not None else None
        snr = float(data["snr"]) if data.get("snr") is not None else None
        route_type = str(data.get("route_type_name") or "FLOOD")
        # packet events don't have raw_hex, only payload_hex
        raw_hex = str(data.get("payload_hex") or "")

        # Extract routing path information
        path_len = int(data.get("path_len") or 0)
        path_hops = data.get("path_hops") or []
        packet_hash = str(data.get("packet_hash") or "")
        channel_name = str(data.get("channel_name") or "")

        # Wire-level packet info (for details panel)
        payload_type_int = data.get("payload_type")
        if payload_type_int is not None:
            payload_type_int = int(payload_type_int)
        raw_length = data.get("raw_length")
        if raw_length is not None:
            raw_length = int(raw_length)
        payload_len = data.get("payload_len")
        if payload_len is not None:
            payload_len = int(payload_len)
        header_byte = data.get("header")
        if header_byte is not None:
            header_byte = int(header_byte)

        # Region-scoping transport codes (TRANSPORT_FLOOD / TRANSPORT_DIRECT)
        raw_codes = data.get("transport_codes")
        transport_codes = [int(c) for c in raw_codes] if raw_codes else None

        # Use stored timestamp if available, otherwise current time
        timestamp, date = AnalyzerView._parse_event_timestamp(event)

        return PacketRecord(
            timestamp=timestamp,
            date=date,
            packet_type=packet_type,
            node=node,
            content=content,
            rssi=rssi,
            snr=snr,
            packet_id=digest,
            raw_hex=raw_hex,
            payload_text=payload_text,
            route_type=route_type,
            path_len=path_len,
            path_hops=path_hops,
            packet_hash=packet_hash,
            payload_type_int=payload_type_int,
            raw_length=raw_length,
            payload_len=payload_len,
            header_byte=header_byte,
            channel_name=channel_name,
            transport_codes=transport_codes,
            wire_hex=data.get("wire_hex") or "",
            path_hash_size=data.get("path_hash_size"),
            outgoing=bool(data.get("outgoing")),
        )

    @staticmethod
    def _extract_type_specific_content(packet_type: str, data: dict) -> str:
        """Extract human-readable content based on packet type."""
        return get_handler(packet_type).content_summary(data)

    @staticmethod
    def _parse_event_timestamp(event: dict[str, object]) -> tuple[str, str]:
        """Extract timestamp and date from event, falling back to current time.

        Returns (time_str, date_str) where time_str is "HH:MM:SS.mm" and
        date_str is "YYYY-MM-DD".
        """
        received_at = event.get("received_at")
        if received_at and isinstance(received_at, str):
            try:
                # Parse ISO format timestamp
                dt = datetime.fromisoformat(received_at.replace("Z", "+00:00"))
                # Convert to local time
                local_dt = dt.astimezone()
                time_str = local_dt.strftime("%H:%M:%S.%f")[:11]
                date_str = local_dt.strftime("%Y-%m-%d")
                return time_str, date_str
            except (ValueError, OSError):
                pass
        # Fallback to current time
        now = GLib.DateTime.new_now_local()
        return now.format("%H:%M:%S.%f")[:11], now.format("%Y-%m-%d")

    def _filtered_packets(self) -> list[PacketRecord]:
        packets = [p for p in self._packets if self._matches_filter(p)]
        if self._dedupe:
            seen: set[str] = set()
            deduped: list[PacketRecord] = []
            for p in packets:
                if p.packet_hash and p.packet_hash in seen:
                    continue
                if p.packet_hash:
                    seen.add(p.packet_hash)
                deduped.append(p)
            return deduped
        return packets

    def _matches_filter(self, record: PacketRecord) -> bool:
        """Check if a record matches the type filter and the search."""
        return packet_matches(record, self._query) and type_matches(
            record.packet_type, self._active_filter
        )

    def _refresh_all(self) -> None:
        self._refresh_stream()
        self._refresh_details()

    def _append_new_rows(self, new_records: list[PacketRecord]) -> None:
        """Incrementally prepend new rows to the stream ListBox."""
        if self._history_source:
            # The deque already includes the new arrivals. Rebuild once so
            # the remaining history cannot append stale rows past the limit.
            self._refresh_all()
            return
        # Filter new records that match the current filter and dedupe.
        # For dedupe: keep the first of each hash within the new batch, and
        # suppress any whose hash already existed in the deque before this batch.
        new_set = set(id(r) for r in new_records)
        seen_hashes: set[str] = set()
        matching: list[PacketRecord] = []
        for r in new_records:
            if not self._matches_filter(r):
                continue
            if self._dedupe and r.packet_hash:
                if r.packet_hash in seen_hashes:
                    continue
                seen_hashes.add(r.packet_hash)
                if any(
                    p.packet_hash == r.packet_hash for p in self._packets if id(p) not in new_set
                ):
                    continue
            matching.append(r)
        if not matching:
            return

        # If new records span multiple dates, or bridge a date boundary with
        # existing rows, do a full rebuild so day separators are inserted.
        dates = {r.date for r in matching}
        # Find the first actual packet row (skip DaySeparator rows)
        idx = 0
        while True:
            existing = self._stream.get_row_at_index(idx)
            if existing is None:
                break
            rec = getattr(existing, "_packet_record", None)
            if rec:
                dates.add(rec.date)
                break
            idx += 1
        if len(dates) > 1:
            self._refresh_all()
            return

        # Single date — fast incremental prepend.  matching is oldest-first
        # (chronological from event store), so inserting each at the insert
        # position naturally reverses to newest-first.
        # Insert after the leading date separator (position 1) if one exists,
        # otherwise at position 0.
        insert_pos = 1 if isinstance(self._stream.get_row_at_index(0), DaySeparator) else 0
        for record in matching:
            row = self._build_stream_row(record)
            self._stream.insert(row, insert_pos)

        # Trim overflow rows from the bottom
        max_rows = 180
        idx = max_rows
        while True:
            overflow = self._stream.get_row_at_index(idx)
            if overflow is None:
                break
            self._stream.remove(overflow)
            idx = max_rows  # re-check same index after removal

    def _build_stream_row(self, packet: PacketRecord) -> Gtk.ListBoxRow:
        """Create a single ListBoxRow for a packet record."""
        row = Gtk.ListBoxRow.new()
        setattr(row, "_packet_record", packet)
        row.add_css_class(f"row-{self._type_class(packet.packet_type)}")

        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        line.add_css_class("analyzer-stream-row")
        line.set_margin_start(4)
        line.set_margin_end(4)

        time_label = Gtk.Label(label=packet.timestamp[: self.COL_TIME_CHARS])
        time_label.add_css_class("panel-muted")
        time_label.set_xalign(0)
        time_label.set_width_chars(self.COL_TIME_CHARS)
        time_label.set_max_width_chars(self.COL_TIME_CHARS)
        time_label.set_single_line_mode(True)
        time_label.set_ellipsize(Pango.EllipsizeMode.END)
        line.append(time_label)

        handler = get_handler(packet.packet_type)
        type_label = Gtk.Label(label=handler.short_label)
        type_label.add_css_class("packet-type")
        type_label.add_css_class(handler.css_class)
        type_label.set_xalign(0)
        type_label.set_width_chars(self.COL_TYPE_CHARS)
        type_label.set_max_width_chars(self.COL_TYPE_CHARS)
        type_label.set_single_line_mode(True)
        type_label.set_ellipsize(Pango.EllipsizeMode.END)
        line.append(type_label)

        node_label = Gtk.Label(label=packet.node)
        node_label.set_tooltip_text(packet.node)
        node_label.set_xalign(0)
        node_label.set_width_chars(self.COL_NODE_CHARS)
        node_label.set_max_width_chars(self.COL_NODE_CHARS)
        node_label.set_single_line_mode(True)
        node_label.set_ellipsize(Pango.EllipsizeMode.END)
        line.append(node_label)

        is_direct = packet.path_len == 0
        route_text = "D" if is_direct else f"{packet.path_len}R"
        route_label = Gtk.Label(label=route_text)
        route_label.add_css_class("route-indicator")
        route_label.add_css_class("route-direct" if is_direct else "route-relayed")
        route_label.set_xalign(0.5)
        route_label.set_width_chars(self.COL_ROUTE_CHARS)
        route_label.set_max_width_chars(self.COL_ROUTE_CHARS)
        route_label.set_single_line_mode(True)
        line.append(route_label)

        row.add_css_class("route-direct" if is_direct else "route-relayed")

        content_label = Gtk.Label(label=packet.content)
        content_label.add_css_class("panel-muted")
        content_label.set_xalign(0)
        content_label.set_hexpand(True)
        content_label.set_single_line_mode(True)
        content_label.set_ellipsize(Pango.EllipsizeMode.END)
        line.append(content_label)

        sig_label = Gtk.Label(label=signal_text(packet.rssi, packet.snr))
        sig_label.add_css_class("analyzer-rssi")
        sig_label.set_xalign(0)
        sig_label.set_width_chars(self.COL_SIGNAL_CHARS)
        sig_label.set_max_width_chars(self.COL_SIGNAL_CHARS)
        sig_label.set_single_line_mode(True)
        sig_label.set_ellipsize(Pango.EllipsizeMode.END)
        line.append(sig_label)

        row.set_child(line)
        row_ref = row.weak_ref()
        attach_context_menu(row, lambda: self._packet_actions(row_ref(), packet))
        return row

    def _refresh_stream(self, *, startup: bool = False) -> None:
        """Cancel unfinished history on a new filter, search, or stream rebuild."""
        if self._history_source:
            GLib.source_remove(self._history_source)
            self._history_source = 0
        packets = self._filtered_packets()[:180]
        clear_listbox(self._stream)

        # All records are searchable immediately. Only build the first
        # screen of widgets before the first frame and radio autoconnect.
        today = GLib.DateTime.new_now_local().format("%Y-%m-%d")
        index = 0

        def append_batch() -> bool:
            nonlocal index
            end = min(index + 24, len(packets)) if startup else len(packets)
            while index < end:
                packet = packets[index]
                previous = packets[index - 1].date if index else today
                if packet.date != previous:
                    self._stream.append(DaySeparator(packet.date))
                self._stream.append(self._build_stream_row(packet))
                index += 1
            if index == len(packets):
                self._history_source = 0
                return False
            return True

        if append_batch():
            self._history_source = GLib.idle_add(append_batch, priority=GLib.PRIORITY_LOW)

        if self._selected_packet is None:
            self._stream.unselect_all()
            return

        # Re-select the previously selected packet by matching packet_id
        found = False
        idx = 0
        while True:
            row = self._stream.get_row_at_index(idx)
            if row is None:
                break
            rec = getattr(row, "_packet_record", None)
            if rec is not None and rec.packet_id == self._selected_packet.packet_id:
                self._stream.select_row(row)
                found = True
                break
            idx += 1
        if not found:
            self._selected_packet = None
            self._stream.unselect_all()
            self._details_revealer.set_reveal_child(False)

    def _on_packet_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            self._selected_packet = None
            self._details_revealer.set_reveal_child(False)
            return
        self._selected_packet = getattr(row, "_packet_record", None)
        if self._selected_packet:
            logger.debug(
                "UI: packet selected id=%s type=%s",
                self._selected_packet.packet_id,
                self._selected_packet.packet_type,
            )
        self._refresh_details()
        self._details_revealer.set_reveal_child(True)

    def _refresh_details(self) -> None:
        packet = self._selected_packet
        if packet is None:
            self._details_revealer.set_reveal_child(False)
            return
        self._details.render(packet)

        # "View in Channel" action for group text/data packets
        if packet.channel_name and packet.packet_type in ("GRP_TXT", "GRP_DATA"):
            nav_btn = Gtk.Button()
            nav_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            nav_box.append(Gtk.Label(label="View in Channel"))
            nav_box.append(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            nav_btn.set_child(nav_box)
            nav_btn.add_css_class("flat")
            nav_btn.set_margin_top(4)
            nav_btn.connect(
                "clicked", lambda _b, ch=packet.channel_name: self._navigate_to_channel(ch)
            )
            self._details.content.append(nav_btn)

    def close_active_detail(self) -> bool:
        """Close the details panel if open. Returns True if something was closed."""
        if self._details_revealer.get_reveal_child():
            self._selected_packet = None
            self._stream.unselect_all()
            self._details_revealer.set_reveal_child(False)
            return True
        return False

    def get_default_focus(self) -> Gtk.Widget:
        """Return the widget that should receive focus when this view is shown."""
        return self._stream

    def _on_close_details_clicked(self, _button: Gtk.Button) -> None:
        logger.debug("UI: close analyzer details")
        self._selected_packet = None
        self._stream.unselect_all()
        self._details_revealer.set_reveal_child(False)

    def _navigate_to_channel(self, channel_name: str) -> None:
        """Navigate to messages view and select the given channel."""
        navigate(self, "messages", ("select_channel", channel_name))

    @staticmethod
    def _type_class(packet_type: str) -> str:
        """Map packet type to CSS class for styling."""
        return get_handler(packet_type).css_class

    @staticmethod
    def _header_label(text: str, chars: int) -> Gtk.Label:
        label = Gtk.Label(label=text)
        label.add_css_class("panel-muted")
        label.set_xalign(0)
        label.set_halign(Gtk.Align.START)
        if chars > 0:
            label.set_width_chars(chars)
            label.set_max_width_chars(chars)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_single_line_mode(True)
        return label


class PacketDetails(Gtk.Box):
    """One scrollable packet inspector shared by Analyzer and Messages."""

    def __init__(self, service: MeshcoreService, layout: Layout, on_close: Callable) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._service = service
        self._layout = layout
        self.add_css_class("panel-card")
        self.add_css_class("analyzer-details")
        self.add_css_class("analyzer-drawer")
        self.set_size_request(layout.analyzer_details_width, -1)
        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title = Gtk.Label(label="Packet Details")
        title.add_css_class("panel-title")
        title.set_halign(Gtk.Align.START)
        title.set_hexpand(True)
        title_row.append(title)

        close = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close.add_css_class("flat")
        close.update_property([Gtk.AccessibleProperty.LABEL], ["Close details"])
        close.connect("clicked", on_close)
        title_row.append(close)
        self.append(title_row)

        self.scroll = Gtk.ScrolledWindow(vexpand=True)
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.scroll.set_child(self.content)
        self.append(self.scroll)

    def reset(self) -> None:
        clear_children(self.content)
        self.scroll.get_vadjustment().set_value(0)

    def render(self, packet: PacketRecord) -> None:
        self.reset()
        subtitle = Gtk.Label(label=f"{packet.packet_type}  •  ID: {packet.packet_id}")
        subtitle.add_css_class("panel-muted")
        subtitle.set_halign(Gtk.Align.START)
        subtitle.set_ellipsize(Pango.EllipsizeMode.END)
        subtitle.set_single_line_mode(True)
        subtitle.set_max_width_chars(28)
        self.content.append(subtitle)

        self.content.append(
            self._text_block(
                "Sent" if packet.outgoing else "Received", f"{packet.date} {packet.timestamp}"
            )
        )
        if not packet.outgoing:
            self.content.append(
                self._text_block(
                    "Radio Signal",
                    f"RSSI {signal_part(packet.rssi, '{:d} dBm')}   "
                    f"SNR {signal_part(packet.snr, '{:.2f} dB')}",
                )
            )
        self.content.append(self._packet_info_block(packet))
        self.content.append(self._routing_block(packet))
        self.content.append(
            self._text_block("Decoded Payload", packet.payload_text or "(binary payload)")
        )
        self.content.append(self._raw_block(packet))

    def _packet_info_block(self, packet: PacketRecord) -> DetailBlock:
        wrap = self._layout.detail_block_wrap_chars
        block = DetailBlock("Decoded Packet", wrap_chars=wrap)

        lines: list[str] = []
        # Payload type name + integer
        type_str = packet.packet_type
        if packet.payload_type_int is not None:
            type_str = f"{packet.packet_type} ({packet.payload_type_int})"
        lines.append(f"Type: {type_str}")

        # Packet size (total wire bytes)
        if packet.raw_length is not None:
            lines.append(f"Size: {packet.raw_length} bytes")

        # Payload length
        if packet.payload_len is not None:
            lines.append(f"Payload: {packet.payload_len} bytes")

        # Header byte in hex
        if packet.header_byte is not None:
            lines.append(f"Header: 0x{packet.header_byte:02X}")

        info_label = Gtk.Label(label="\n".join(lines))
        info_label.set_halign(Gtk.Align.START)
        info_label.set_xalign(0)
        block.set_content(info_label)
        return block

    def _text_block(self, title: str, text: str) -> DetailBlock:
        block = DetailBlock(title)
        label = Gtk.Label(
            label=text,
            xalign=0,
            selectable=True,
            wrap=True,
            max_width_chars=self._layout.detail_block_wrap_chars,
        )
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        block.set_content(label)
        return block

    def _routing_block(self, packet: PacketRecord) -> DetailBlock:
        block = DetailBlock("Routing", wrap_chars=self._layout.detail_block_wrap_chars)

        # Show route type and hop count
        if packet.path_len == 0:
            route_desc = f"{packet.route_type} (no hops)"
        else:
            route_desc = (
                f"{packet.route_type} ({packet.path_len} hop{'s' if packet.path_len != 1 else ''})"
            )
        if packet.path_hash_size and packet.packet_type != "TRACE":
            route_desc += f"\n{packet.path_hash_size} B per hop"
        route_label = Gtk.Label(label=route_desc, xalign=0)
        route_label.set_wrap(True)
        route_label.set_max_width_chars(self._layout.detail_block_wrap_chars)
        route_label.add_css_class("route-hop")
        route_label.set_halign(Gtk.Align.START)
        block.set_content(route_label)

        scope = scope_text(packet, self._service)
        if scope:
            scope_label = Gtk.Label(label=f"Scope: {scope}", xalign=0)
            scope_label.set_max_width_chars(self._layout.detail_block_wrap_chars)
            scope_label.set_wrap(True)
            scope_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            scope_label.set_selectable(True)
            block.set_content(scope_label)

        # Region-scoping transport codes: codes[0] is the scope code, codes[1]
        # is reserved for the home region (issue #90).
        if packet.transport_codes:
            codes = " ".join(f"0x{c:04X}" for c in packet.transport_codes)
            codes_label = Gtk.Label(label=f"Transport codes: {codes}")
            codes_label.add_css_class("panel-muted")
            codes_label.set_halign(Gtk.Align.START)
            block.set_content(codes_label)

        # Show actual path if there are hops
        if packet.path_hops:
            from meshcore_console.ui_gtk.widgets.node_badge import find_peer_for_hop

            all_peers = self._service.list_peers()
            sender_name = packet.node if packet.node else "Sender"
            sender_peer = find_peer_for_hop(all_peers, packet.node) if packet.node else None
            sender_prefix = (packet.node or "??")[:2].upper()
            self_key = self._service.get_self_public_key()
            self_prefix = (self_key or "")[:2].upper() or "Me"
            self_name = self._service.get_status().node_id

            path = PathVisualization(
                hops=list(reversed(packet.path_hops)) if packet.outgoing else packet.path_hops,
                peers=all_peers,
                arrow="→" if packet.outgoing else "←",
                start=(self_prefix, self_name, None, STYLE_SELF),
                end=None
                if packet.outgoing
                else (sender_prefix, sender_name, sender_peer, STYLE_DEFAULT),
            )
            path.set_margin_top(4)
            block.set_content(path)

        # Show packet hash for deduplication reference
        if packet.packet_hash:
            hash_label = Gtk.Label(label=f"Hash: {packet.packet_hash}")
            hash_label.add_css_class("panel-muted")
            hash_label.set_halign(Gtk.Align.START)
            hash_label.set_margin_top(4)
            block.set_content(hash_label)

        return block

    def _raw_block(self, packet: PacketRecord) -> DetailBlock:
        raw_display = packet.wire_hex or packet.raw_hex or "(no raw data)"
        wrap = self._layout.detail_block_wrap_chars
        block = DetailBlock("Raw Packet" if packet.wire_hex else "Raw Payload", wrap_chars=wrap)
        formatted = DetailBlock._wrap_text(raw_display, wrap)
        raw = Gtk.Label(label=formatted)
        raw.add_css_class("analyzer-raw")
        raw.set_halign(Gtk.Align.START)
        raw.set_xalign(0)
        raw.set_selectable(True)
        block.set_content(raw)
        return block
