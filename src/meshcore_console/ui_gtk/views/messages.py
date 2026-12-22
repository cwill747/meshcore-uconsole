from __future__ import annotations

import logging
import threading
from collections.abc import Iterator

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from meshcore_console.core.models import Channel, Message, Peer, is_public_key
from meshcore_console.core.search import best_matches, text_matches
from meshcore_console.core.radio import snr_to_quality
from meshcore_console.core.services import MeshcoreService
from meshcore_console.ui_gtk.compat import (
    activate_dialog_response,
    build_alert_dialog,
    present_dialog,
)
from meshcore_console.ui_gtk.helpers import clear_children, clear_listbox, navigate
from meshcore_console.ui_gtk.layout import Layout
from meshcore_console.ui_gtk.state import UiEventStore
from meshcore_console.ui_gtk.views.analyzer import AnalyzerView, PacketDetails, PacketRecord
from meshcore_console.core.time import to_local
from meshcore_console.ui_gtk.widgets import (
    DaySeparator,
    DetailRow,
    EmptyState,
    ListSearch,
    MessageBubble,
    PathVisualization,
)
from meshcore_console.ui_gtk.widgets.mention import parse_mentions
from meshcore_console.ui_gtk.widgets.peer_list_row import seen_text
from meshcore_console.ui_gtk.widgets.node_badge import STYLE_DEFAULT, STYLE_SELF, find_peer_for_hop

logger = logging.getLogger(__name__)


def send_status_text(display: str, delivered: bool | None) -> str:
    """What the compose status line says after a send."""
    if delivered is None:
        return f"Sent to {display}"  # channel messages are not acknowledged
    if delivered:
        return f"Delivered to {display}"
    return f"Sent to {display}, but no acknowledgement came back"


def messages_after(messages: list[Message], last_id: str | None) -> list[Message] | None:
    """The messages newer than the one with ``last_id``, oldest first.

    None when ``last_id`` is no longer among ``messages`` (the window moved past
    it or it was removed), meaning the view must be rebuilt.  Comparing counts
    instead stopped working once a channel held a full window of 100 messages.
    """
    if last_id is None:
        return messages
    for index in reversed(range(len(messages))):
        if messages[index].message_id == last_id:
            return messages[index + 1 :]
    return None


def _can_dm(peer: Peer) -> bool:
    return not peer.is_repeater and is_public_key(peer.public_key)


def dm_candidates(peers: list[Peer], query: str = "", self_key: str | None = None) -> list[Peer]:
    """The contacts a new DM can go to, matching ``query`` (part of the name or
    the start of the public key), best first: names starting with the query,
    then favourites, then the most recently heard.

    Only nodes whose advert was heard are peers at all: a DM is encrypted to
    the recipient's public key, and only an advert carries it.  Repeaters take
    no messages, and this device is not a recipient."""
    contacts = [p for p in peers if _can_dm(p) and p.public_key != self_key]
    return best_matches(contacts, query)


def sender_contact(message: Message, peers: list[Peer]) -> Peer | None:
    """The contact who wrote ``message``, to answer it directly.

    A channel message names its sender but carries no key, so this is the
    contact of exactly that name: None until that sender's advert was heard."""
    if message.is_outgoing:
        return None
    return next((p for p in peers if p.display_name == message.sender_id and _can_dm(p)), None)


def message_packet(message: Message) -> PacketRecord | None:
    """Use the saved frame for routing and the decoded message for its content."""
    if not message.packet_data:
        return None
    return AnalyzerView.packet_record(
        {
            "type": "packet",
            "received_at": message.created_at.isoformat(),
            "data": {
                **message.packet_data,
                "sender_name": message.sender_id,
                "payload_text": message.body,
                "outgoing": message.is_outgoing,
            },
        }
    )


class MessagesView(Gtk.Box):
    def __init__(self, service: MeshcoreService, event_store: UiEventStore, layout: Layout) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._service = service
        self._event_store = event_store
        self._selected_channel_id = "public"
        self._last_message_id: str | None = None
        self._unread_labels: dict[str, tuple[Gtk.Label, int]] = {}
        self._history: Iterator[bool] | None = None
        self._history_id = 0
        self._sending = False
        self._last_message_date: str | None = None
        self._selected_bubble: Gtk.Button | None = None

        # Main content area (channels + chat)
        split = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        split.set_vexpand(True)
        self.append(split)

        channel_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        channel_panel.set_size_request(layout.messages_channel_width, -1)

        # Typing in the channel list searches channels and DM threads
        self._channel_query = ""
        self._channel_search = ListSearch(
            channel_panel,
            "Search channels",
            self._on_channel_search_changed,
            on_activate=lambda _q: self._select_first_channel_match(),
            on_down=self._focus_first_channel_match,
        )
        channel_panel.append(self._channel_search)

        # Wrap the channel list in a ScrolledWindow so many channels scroll
        # instead of growing the panel's natural height past the screen (#92).
        # Matches the pattern used by the Peers/Admin list columns.
        channel_scroll = Gtk.ScrolledWindow.new()
        channel_scroll.set_vexpand(True)
        channel_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._channel_list = Gtk.ListBox.new()
        self._channel_list.add_css_class("panel-card")
        self._channel_list.add_css_class("channel-list")
        self._channel_list.add_css_class("side-list")
        self._channel_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._channel_list.connect("row-selected", self._on_channel_selected)
        self._channel_list.set_vexpand(True)
        self._channel_list.set_filter_func(
            lambda row: text_matches(self._channel_query, getattr(row, "search_text", ""))
        )
        self._channel_list.set_placeholder(EmptyState("No match"))
        channel_scroll.set_child(self._channel_list)
        channel_panel.append(channel_scroll)

        # A DM could only be started from a contact's details in Peers (or
        # the Map): starting one belongs where the conversations are.
        new_dm_btn = Gtk.Button.new()
        new_dm_btn.set_child(Gtk.Label(label="+ New Message"))
        new_dm_btn.add_css_class("flat")
        new_dm_btn.set_margin_start(4)
        new_dm_btn.set_margin_end(4)
        new_dm_btn.set_margin_top(4)
        new_dm_btn.connect("clicked", self._on_new_dm_clicked)
        channel_panel.append(new_dm_btn)

        add_channel_btn = Gtk.Button.new()
        add_channel_btn.set_child(Gtk.Label(label="+ Add Channel"))
        add_channel_btn.add_css_class("flat")
        add_channel_btn.set_margin_start(4)
        add_channel_btn.set_margin_end(4)
        add_channel_btn.set_margin_bottom(4)
        add_channel_btn.connect("clicked", self._on_add_channel_clicked)
        channel_panel.append(add_channel_btn)

        split.append(channel_panel)

        # Chat area with scrolling
        self._chat_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._chat_panel.add_css_class("panel-card")
        self._chat_panel.add_css_class("chat-panel")
        self._chat_panel.set_hexpand(True)
        self._chat_panel.set_vexpand(True)

        self._thread_title = Gtk.Label(label="#public")
        self._thread_title.add_css_class("panel-title")
        self._thread_title.set_halign(Gtk.Align.START)
        self._thread_title.set_hexpand(True)
        self._thread_title.set_margin_start(12)
        self._thread_title.set_margin_top(8)
        self._thread_title.set_margin_bottom(8)
        # Channel actions (region scope, remove) were only on a right-click of
        # the channel row: unreachable from the keyboard.  The header button
        # opens the same actions for the open channel.
        self._channel_menu = Gtk.MenuButton.new()
        self._channel_menu.set_icon_name("view-more-symbolic")
        self._channel_menu.set_tooltip_text("Channel actions")
        self._channel_menu.update_property([Gtk.AccessibleProperty.LABEL], ["Channel actions"])
        self._channel_menu.set_margin_end(8)
        menu_popover = Gtk.Popover.new()
        menu_popover.connect("show", self._fill_channel_menu)
        self._channel_menu.set_popover(menu_popover)
        thread_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        thread_header.append(self._thread_title)
        thread_header.append(self._channel_menu)
        self._chat_panel.append(thread_header)

        # Scrolled window for messages
        self._scroll = Gtk.ScrolledWindow.new()
        self._scroll.set_vexpand(True)
        self._scroll.set_hexpand(True)
        self._scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._scroll.set_propagate_natural_width(False)

        self._scroll_overlay = Gtk.Overlay.new()
        self._scroll_overlay.set_child(self._scroll)
        self._scroll_overlay.set_vexpand(True)
        self._scroll_overlay.set_hexpand(True)
        self._chat_panel.append(self._scroll_overlay)

        self._scroll_bottom_btn = Gtk.Button.new_from_icon_name("go-down-symbolic")
        self._scroll_bottom_btn.add_css_class("scroll-to-bottom-btn")
        self._scroll_bottom_btn.add_css_class("circular")
        self._scroll_bottom_btn.set_halign(Gtk.Align.END)
        self._scroll_bottom_btn.set_valign(Gtk.Align.END)
        self._scroll_bottom_btn.set_margin_end(16)
        self._scroll_bottom_btn.set_margin_bottom(16)
        self._scroll_bottom_btn.set_visible(False)
        self._scroll_bottom_btn.set_tooltip_text("Jump to latest messages")
        self._scroll_bottom_btn.connect("clicked", self._on_scroll_to_bottom_clicked)
        self._scroll_overlay.add_overlay(self._scroll_bottom_btn)

        self._is_at_bottom = True
        self._follow_id = 0  # a pending _follow_to_end
        adjustment = self._scroll.get_vadjustment()
        adjustment.connect("value-changed", self._on_scroll_value_changed)
        adjustment.connect("changed", self._on_scroll_extent_changed)

        self._message_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._message_box.set_margin_start(12)
        self._message_box.set_margin_end(12)
        self._message_box.set_margin_top(8)
        self._message_box.set_margin_bottom(8)
        self._scroll.set_child(self._message_box)

        # Arrow key navigation between message bubbles
        msg_key_ctrl = Gtk.EventControllerKey.new()
        msg_key_ctrl.connect("key-pressed", self._on_message_key)
        self._scroll.add_controller(msg_key_ctrl)

        split.append(self._chat_panel)
        self._details_revealer = Gtk.Revealer()
        self._details_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_LEFT)
        self._details_revealer.set_transition_duration(200)
        self._details = PacketDetails(service, layout, self._on_close_details)
        self._details.set_hexpand(False)
        self._details.set_size_request(max(288, layout.content_width // 4), -1)
        self._details_box = self._details.content
        self._details_revealer.set_child(self._details)
        split.append(self._details_revealer)

        # Compose area - inside chat panel at bottom
        compose = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        compose.add_css_class("composer-box")
        compose.set_margin_start(12)
        compose.set_margin_end(12)
        compose.set_margin_top(8)
        compose.set_margin_bottom(8)
        # Emoji picker button (popover created lazily to avoid Pango emoji
        # font lookup which crashes in headless / Nix environments)
        emoji_btn = Gtk.MenuButton.new()
        emoji_btn.set_icon_name("face-smile-symbolic")
        emoji_btn.set_tooltip_text("Insert emoji")
        emoji_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Insert emoji"])
        emoji_btn.add_css_class("flat")
        emoji_btn.connect("notify::active", self._ensure_emoji_chooser)
        self._emoji_btn = emoji_btn
        compose.append(emoji_btn)

        self._entry = Gtk.Entry.new()
        self._entry.set_placeholder_text("Type message and press Send")
        self._entry.set_hexpand(True)
        self._entry.connect("activate", self._on_send)
        compose.append(self._entry)

        self._send_button = Gtk.Button.new_with_label("Send")
        self._send_button.connect("clicked", self._on_send)
        compose.append(self._send_button)
        self._chat_panel.append(compose)

        self._send_status = Gtk.Label(label="")
        self._send_status.add_css_class("panel-muted")
        self._send_status.set_halign(Gtk.Align.START)
        self._send_status.set_margin_start(12)
        self._send_status.set_margin_bottom(4)
        self._chat_panel.append(self._send_status)

        self._pending_read = False
        self.connect("map", self._on_thread_visible)
        self._reload_channels()
        self._refresh_compose_state()
        self._event_store.connect("events-available", lambda _store: self._poll_messages())

    def _poll_messages(self) -> bool:
        """Check for new messages/channels and refresh if changed."""
        channels = self._service.list_channels()
        ids = {channel.channel_id for channel in channels}
        if not ids.issuperset(self._unread_labels):
            self._reload_channels()
        else:
            # Insert newly received DMs without disturbing selection, scroll
            # position or an open packet drawer in the current thread.
            if len(ids) > len(self._unread_labels):
                self._populate_channels(channels, additions_only=True)
            for channel in channels:
                self._update_channel_unread_display(channel.channel_id, channel.unread_count)
            messages = self._service.list_messages_for_channel(self._selected_channel_id, limit=100)
            new_messages = messages_after(messages, self._last_message_id)
            if new_messages is None:
                # The last shown message left the window (cleared, pruned, or
                # more new messages than the window holds): rebuild.
                self._reload_messages()
            elif new_messages:
                self._finish_history()
                # Append only the new messages instead of full rebuild
                # Remove the "no messages" placeholder if it was showing
                if self._last_message_id is None:
                    clear_children(self._message_box)
                peers = self._service.list_peers()
                for message in new_messages:
                    msg_date = to_local(message.created_at).strftime("%Y-%m-%d")
                    if self._last_message_date and msg_date != self._last_message_date:
                        self._message_box.append(DaySeparator(msg_date))
                    self._last_message_date = msg_date
                    self._message_box.append(
                        MessageBubble(message, self._service, self._on_message_clicked, peers=peers)
                    )
                self._last_message_id = new_messages[-1].message_id
                if self._is_at_bottom:
                    self._mark_read_when_visible()
        self._refresh_compose_state()
        return True

    def _scroll_to_bottom(self) -> bool:
        adj = self._scroll.get_vadjustment()
        adj.set_value(adj.get_upper() - adj.get_page_size())
        return False  # GLib.SOURCE_REMOVE

    def _scroll_to_widget(self, widget: Gtk.Widget, _clock: Gdk.FrameClock) -> bool:
        allocation = widget.get_allocation()
        if allocation.height <= 0:
            return True  # Wait for the next mapped frame to allocate the bubble.
        adj = self._scroll.get_vadjustment()
        adj.set_value(max(0, allocation.y - 20))
        return False

    def _on_scroll_value_changed(self, adj: Gtk.Adjustment) -> None:
        self._set_at_bottom(adj.get_value() >= adj.get_upper() - adj.get_page_size() - 50)

    def _on_scroll_extent_changed(self, _adj: Gtk.Adjustment) -> None:
        """Stay on the newest message while the view was there.

        New bubbles change the scroll range only when the next frame lays them
        out.  Scrolling to the end from an idle callback queued with the new
        bubbles could run before that, so it stopped at the old end, with the
        newest message just below.  The range changes during the layout,
        where moving the view is lost (the adjustment says "at the end", the
        messages stay where they were), so the scroll follows in an idle, at
        a priority above redraws, which can hold a default idle back for
        over a second."""
        if self._is_at_bottom and not self._follow_id:
            self._follow_id = GLib.idle_add(self._follow_to_end, priority=GLib.PRIORITY_HIGH_IDLE)

    def _follow_to_end(self) -> bool:
        self._follow_id = 0
        if self._is_at_bottom:  # not scrolled away (or to an unread message) since
            self._scroll_to_bottom()
        return False

    def _set_at_bottom(self, at_bottom: bool) -> None:
        if at_bottom != self._is_at_bottom:
            self._is_at_bottom = at_bottom
            self._scroll_bottom_btn.set_visible(not at_bottom)

    def _on_scroll_to_bottom_clicked(self, _button: Gtk.Button) -> None:
        logger.debug("UI: scroll to bottom clicked")
        self._scroll_to_bottom()
        self._service.mark_channel_read(self._selected_channel_id)
        self._update_channel_unread_display(self._selected_channel_id, 0)

    def _ensure_emoji_chooser(self, btn: Gtk.MenuButton, _pspec: object) -> None:
        """Lazily create the EmojiChooser on first activation."""
        if not btn.get_active() or btn.get_popover() is not None:
            return
        chooser = Gtk.EmojiChooser.new()
        chooser.connect("emoji-picked", self._on_emoji_picked)
        btn.set_popover(chooser)
        chooser.popup()

    def _on_emoji_picked(self, _chooser: Gtk.EmojiChooser, emoji: str) -> None:
        """Insert the chosen emoji at the cursor position in the entry."""
        logger.debug("UI: emoji picked: %s", emoji)
        pos = self._entry.get_position()
        self._entry.insert_text(emoji, pos)
        self._entry.set_position(pos + len(emoji))
        self._entry.grab_focus()

    def _refresh_compose_state(self) -> None:
        """Enable/disable compose area based on connection status."""
        connected = self._service.get_status().connected
        if not connected and self._entry.get_sensitive():
            root = self.get_root()
            focus = root.get_focus() if root else None
            if focus is not None and focus.is_ancestor(self._entry):
                # An insensitive GtkText can no longer receive focus-out.
                root.set_focus(None)
        self._entry.set_sensitive(connected)
        self._send_button.set_sensitive(connected and not self._sending)
        self._emoji_btn.set_sensitive(connected)
        if connected:
            self._entry.set_placeholder_text("Type message and press Send")
        else:
            self._entry.set_placeholder_text("Connect to radio to send messages")

    def _reload_channels(self) -> None:
        clear_listbox(self._channel_list)
        self._unread_labels.clear()
        channels = self._service.list_channels()
        if not channels:
            channels = [Channel(channel_id="public", display_name="#public")]
        self._populate_channels(channels, additions_only=False)

    def _populate_channels(self, channels: list[Channel], *, additions_only: bool) -> None:
        selected_row: Gtk.ListBoxRow | None = None
        for index, channel in enumerate(channels):
            if channel.channel_id in self._unread_labels:
                continue
            row = Gtk.ListBoxRow.new()
            row.add_css_class("side-list-row")
            setattr(row, "channel_id", channel.channel_id)
            setattr(row, "search_text", f"{channel.display_name} {channel.peer_name or ''}")

            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            body.set_margin_top(8)
            body.set_margin_bottom(8)
            body.set_margin_start(10)
            body.set_margin_end(10)

            title = Gtk.Label(label=channel.display_name)
            title.set_halign(Gtk.Align.START)
            body.append(title)

            meta = Gtk.Label(label=f"{channel.unread_count} unread")
            meta.add_css_class("panel-muted")
            meta.set_halign(Gtk.Align.START)
            body.append(meta)
            self._unread_labels[channel.channel_id] = (meta, channel.unread_count)

            row.set_child(body)

            # Right-click gesture for channel removal (not on #public)
            if channel.channel_id != "public":
                gesture = Gtk.GestureClick.new()
                gesture.set_button(Gdk.BUTTON_SECONDARY)
                gesture.connect("pressed", self._on_channel_right_click)
                row.add_controller(gesture)

            self._channel_list.insert(row, index)

            if channel.channel_id == self._selected_channel_id:
                selected_row = row
            if selected_row is None and index == 0:
                selected_row = row

        if selected_row is not None and not additions_only:
            self._channel_list.select_row(selected_row)

    def _reload_messages(self) -> None:
        if self._history_id:
            GLib.source_remove(self._history_id)
            self._history_id = 0
            self._history = None
        clear_children(self._message_box)

        # Hide details when reloading
        self.close_active_detail()

        # Capture unread count before it gets reset
        channels = self._service.list_channels()
        unread_count = 0
        for ch in channels:
            if ch.channel_id == self._selected_channel_id:
                unread_count = ch.unread_count
                break

        messages = self._service.list_messages_for_channel(self._selected_channel_id, limit=100)
        self._last_message_id = messages[-1].message_id if messages else None

        if not messages:
            self._last_message_date = None
            self._message_box.append(EmptyState("No messages in this channel yet.", vexpand=True))
            self._set_at_bottom(True)  # follow from the first message
            return

        # Yield between batches while preloading in the background. A user
        # opening the thread or an arriving message needs the complete history.
        self._history = self._build_history(messages, unread_count)
        if self.get_mapped():
            self._finish_history()
        elif self._history_batch():
            self._history_id = GLib.idle_add(self._history_batch, priority=GLib.PRIORITY_LOW)

    def _history_batch(self) -> bool:
        if self._history is not None and next(self._history, False):
            return True
        self._history = None
        self._history_id = 0
        return False

    def _finish_history(self) -> None:
        if self._history_id:
            GLib.source_remove(self._history_id)
        while self._history_batch():
            pass

    def _build_history(self, messages: list[Message], unread_count: int) -> Iterator[bool]:
        first_unread_widget: Gtk.Widget | None = None
        first_unread_idx = len(messages) - unread_count if 0 < unread_count < len(messages) else -1

        today = GLib.DateTime.new_now_local().format("%Y-%m-%d")
        prev_date: str | None = None
        peers = self._service.list_peers()
        sender_cache: dict[str, Peer | None] = {}
        for idx, message in enumerate(messages):
            if idx and idx % 12 == 0:
                yield True
            msg_date = to_local(message.created_at).strftime("%Y-%m-%d")
            if msg_date != prev_date and not (prev_date is None and msg_date == today):
                self._message_box.append(DaySeparator(msg_date))
            prev_date = msg_date
            bubble = MessageBubble(
                message,
                self._service,
                self._on_message_clicked,
                peers=peers,
                sender_cache=sender_cache,
            )
            self._message_box.append(bubble)
            if idx == first_unread_idx:
                first_unread_widget = bubble
        self._last_message_date = prev_date

        # Open at the first unread message, else at the newest, and follow
        # new messages from there (also when the last channel was scrolled up)
        self._set_at_bottom(first_unread_widget is None)
        if first_unread_widget is not None:
            # The bubble owns the callback. Removing it cancels its frame work.
            first_unread_widget.add_tick_callback(self._scroll_to_widget)
        else:
            GLib.idle_add(self._scroll_to_bottom)

    def _on_message_clicked(self, button: Gtk.Button, message: Message) -> None:
        """Show message details when clicked."""
        logger.debug("UI: message clicked id=%s", message.message_id)
        if self._selected_bubble is button:
            self.close_active_detail()
            return
        if self._selected_bubble:
            self._selected_bubble.remove_css_class("inspected")
        self._selected_bubble = button
        button.add_css_class("inspected")
        self._show_message_details(message)
        self._details_revealer.set_reveal_child(True)

    def _show_message_details(self, message: Message) -> None:
        """Populate the details panel for a message."""
        packet = message_packet(message)
        if packet is not None:
            self._details.render(packet)
        else:
            self._details.reset()
            self._show_saved_details(message)

        actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        actions.set_margin_top(8)
        # Answer someone from a channel (or a room) directly.  Not in their
        # own DM thread, nor for a sender the radio couldn't name.
        sender = message.sender_id
        if not message.is_outgoing and sender not in ("", "Unknown", self._dm_peer_name()):
            peers = self._service.list_peers()
            contact = sender_contact(message, peers)
            if contact is not None:
                dm_btn = Gtk.Button.new_with_label(f"Message {contact.display_name}")
                dm_btn.get_child().set_ellipsize(Pango.EllipsizeMode.END)
                dm_btn.get_child().set_max_width_chars(22)
                dm_btn.connect("clicked", self._on_message_sender_clicked, contact.display_name)
                actions.append(dm_btn)
            elif not any(p.display_name == sender for p in peers):  # not a repeater either
                hint = Gtk.Label(label=f"{sender} can't be messaged until their advert is heard")
                hint.add_css_class("panel-muted")
                hint.set_wrap(True)
                hint.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                hint.set_max_width_chars(24)
                hint.set_xalign(0)
                actions.append(hint)

        if actions.get_first_child():
            self._details_box.append(actions)

    def _show_saved_details(self, message: Message) -> None:
        """Older messages can outlive their packets."""
        note = Gtk.Label(
            label="Packet unavailable · saved message details",
            xalign=0,
            wrap=True,
            max_width_chars=24,
        )
        note.add_css_class("panel-muted")
        self._details_box.append(note)
        # Header with sender and time
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        sender = Gtk.Label(label=message.sender_id)
        sender.add_css_class("message-detail-sender")
        sender.set_halign(Gtk.Align.START)
        sender.set_hexpand(True)
        sender.set_ellipsize(Pango.EllipsizeMode.END)
        sender.set_max_width_chars(14)
        header.append(sender)

        time_label = Gtk.Label(label=to_local(message.created_at).strftime("%I:%M %p"))
        time_label.add_css_class("panel-muted")
        header.append(time_label)
        self._details_box.append(header)

        # Message preview (with @mention markup)
        peers = self._service.list_peers()
        markup = parse_mentions(message.body, peers)
        preview = Gtk.Label()
        preview.set_markup(markup)
        preview.add_css_class("message-body")
        preview.add_css_class("panel-muted")
        preview.set_halign(Gtk.Align.START)
        preview.set_wrap(True)
        preview.set_max_width_chars(24)
        preview.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        preview.connect("activate-link", self._on_mention_clicked)
        self._details_box.append(preview)

        # Details section
        details_header = Gtk.Label(label="Details")
        details_header.add_css_class("message-detail-header")
        details_header.set_halign(Gtk.Align.START)
        details_header.set_margin_top(8)
        self._details_box.append(details_header)

        # Route / Hops
        if message.is_outgoing:
            self._details_box.append(DetailRow("Hops:", "Sent"))
        elif message.path_hops:
            route_label = Gtk.Label(label="Route:")
            route_label.add_css_class("detail-label")
            route_label.set_halign(Gtk.Align.START)
            self._details_box.append(route_label)

            all_peers = self._service.list_peers()
            sender_name = message.sender_id
            sender_peer = find_peer_for_hop(all_peers, sender_name)
            sender_prefix = (sender_name or "??")[:2].upper()
            self_key = self._service.get_self_public_key()
            self_prefix = (self_key or "")[:2].upper() or "Me"
            self_name = self._service.get_status().node_id

            path = PathVisualization(
                hops=message.path_hops,
                peers=all_peers,
                arrow="\u2190",
                start=(self_prefix, self_name, None, STYLE_SELF),
                end=(sender_prefix, sender_name, sender_peer, STYLE_DEFAULT),
            )
            path.set_margin_top(4)
            self._details_box.append(path)
        elif message.path_len == 0:
            self._details_box.append(DetailRow("Hops:", "No recorded hops"))
        else:
            hops_text = f"{message.path_len} hop{'s' if message.path_len != 1 else ''}"
            self._details_box.append(DetailRow("Hops:", hops_text))

        # Time
        time_label = "Sent:" if message.is_outgoing else "Received:"
        time_value = to_local(message.created_at).strftime("%b %d, %Y at %I:%M %p")
        self._details_box.append(DetailRow(time_label, time_value))

        # SNR (only for incoming)
        if not message.is_outgoing and message.snr is not None:
            quality = snr_to_quality(message.snr)
            self._details_box.append(DetailRow("SNR:", f"{message.snr:.1f} dB ({quality})"))

        # RSSI (only for incoming)
        if not message.is_outgoing and message.rssi is not None:
            self._details_box.append(DetailRow("RSSI:", f"{message.rssi} dBm"))

    def _dm_peer_name(self) -> str | None:
        """The peer of the open thread if it is a DM (or room) thread."""
        for channel in self._service.list_channels():
            if channel.channel_id == self._selected_channel_id:
                return channel.peer_name if channel.kind == "dm" else None
        return None

    def _on_message_sender_clicked(self, _button: Gtk.Button, peer_name: str) -> None:
        logger.debug("UI: message sender clicked peer=%s", peer_name)
        self.select_dm(peer_name)
        self._focus_later(self._entry)

    def _on_mention_clicked(self, _label: Gtk.Label, uri: str) -> bool:
        """Handle clicks on @mention links — navigate to the peer."""
        logger.debug("UI: mention clicked uri=%s", uri)
        if not uri.startswith("mention:"):
            return False
        peer_id = uri[len("mention:") :]
        navigate(self, "peers", ("select_peer", peer_id))
        return True

    def close_active_detail(self) -> bool:
        """Close the details panel if open. Returns True if something was closed."""
        if self._details_revealer.get_reveal_child():
            self._details_revealer.set_reveal_child(False)
            if self._selected_bubble:
                self._selected_bubble.remove_css_class("inspected")
                self._selected_bubble = None
            return True
        return False

    # -- Channel search --------------------------------------------------------

    def start_search(self) -> None:
        self._channel_search.start()

    def _on_channel_search_changed(self, query: str) -> None:
        self._channel_query = query
        self._channel_list.invalidate_filter()

    def _first_channel_match(self) -> Gtk.ListBoxRow | None:
        i = 0
        while (row := self._channel_list.get_row_at_index(i)) is not None:
            if row.get_child_visible():
                return row
            i += 1
        return None

    def _focus_first_channel_match(self) -> None:
        row = self._first_channel_match()
        if row is not None:
            row.grab_focus()

    def _select_first_channel_match(self) -> None:
        row = self._first_channel_match()
        if row is not None:
            self._channel_list.select_row(row)
            row.grab_focus()

    def get_default_focus(self) -> Gtk.Widget:
        """Return the widget that should receive focus when this view is shown."""
        return self._entry

    def _on_close_details(self, _button: Gtk.Button) -> None:
        logger.debug("UI: close message details")
        self.close_active_detail()

    def _on_message_key(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        """Navigate between message bubbles with Up/Down arrows."""
        if keyval not in (Gdk.KEY_Up, Gdk.KEY_Down):
            return False

        # Find the currently focused bubble
        focus = self.get_root()
        if focus is not None:
            focus = focus.get_focus()
        if focus is None:
            return False

        # Walk up to the MessageBubble container (the Gtk.Box subclass)
        current = (
            focus.get_ancestor(MessageBubble) if not isinstance(focus, MessageBubble) else focus
        )
        if current is None:
            # No bubble focused — focus the first/last one
            child = (
                self._message_box.get_last_child()
                if keyval == Gdk.KEY_Up
                else self._message_box.get_first_child()
            )
            while child is not None:
                if isinstance(child, MessageBubble):
                    # Focus the button inside the bubble
                    btn = child.get_first_child()
                    while btn is not None:
                        if isinstance(btn, Gtk.Button):
                            btn.grab_focus()
                            return True
                        btn = btn.get_next_sibling()
                child = (
                    child.get_next_sibling() if keyval == Gdk.KEY_Down else child.get_prev_sibling()
                )
            return False

        # Move to next/previous bubble
        sibling = current.get_prev_sibling() if keyval == Gdk.KEY_Up else current.get_next_sibling()
        while sibling is not None:
            if isinstance(sibling, MessageBubble):
                btn = sibling.get_first_child()
                while btn is not None:
                    if isinstance(btn, Gtk.Button):
                        btn.grab_focus()
                        return True
                    btn = btn.get_next_sibling()
            sibling = (
                sibling.get_prev_sibling() if keyval == Gdk.KEY_Up else sibling.get_next_sibling()
            )
        return False

    def _on_channel_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        channel_id = getattr(row, "channel_id", None)
        if not channel_id:
            return
        logger.debug("UI: channel selected channel_id=%s", channel_id)
        self._selected_channel_id = channel_id
        self._update_thread_title(channel_id)
        self._reload_messages()
        self._mark_read_when_visible()

    def _on_thread_visible(self, _view: Gtk.Widget) -> None:
        self._finish_history()
        if self._pending_read:
            self._mark_read_when_visible()

    def _mark_read_when_visible(self) -> None:
        # Preloading a hidden tab must not clear unread counts.
        self._pending_read = not self.get_mapped()
        if self._pending_read:
            return
        self._service.mark_channel_read(self._selected_channel_id)
        self._update_channel_unread_display(self._selected_channel_id, 0)

    def _update_channel_unread_display(self, channel_id: str, count: int) -> None:
        """Update the unread label in the sidebar without rebuilding the channel list."""
        current = self._unread_labels.get(channel_id)
        if current is not None and current[1] != count:
            label = current[0]
            label.set_text(f"{count} unread")
            self._unread_labels[channel_id] = (label, count)

    def _build_channel_actions(self, popover: Gtk.Popover, channel_id: str) -> bool:
        """Put the actions for ``channel_id`` into ``popover``; False if none apply."""
        channel = next(
            (c for c in self._service.list_channels() if c.channel_id == channel_id), None
        )
        is_group = channel is not None and channel.kind == "group"
        can_remove = channel_id != "public"
        if not is_group and not can_remove:
            return False

        action_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        popover.set_child(action_box)

        if is_group:
            scope_btn = Gtk.Button.new_with_label("Set region scope")
            scope_btn.add_css_class("flat")
            scope_btn.connect("clicked", self._on_set_region_scope_clicked, channel_id, popover)
            action_box.append(scope_btn)

        if can_remove:
            remove_btn = Gtk.Button.new_with_label("Remove channel")
            remove_btn.add_css_class("flat")
            remove_btn.connect("clicked", self._on_remove_channel_clicked, channel_id, popover)
            action_box.append(remove_btn)
        return True

    def _fill_channel_menu(self, popover: Gtk.Popover) -> None:
        """Header menu: the actions for the channel that is open right now."""
        if not self._build_channel_actions(popover, self._selected_channel_id):
            popover.set_child(Gtk.Label(label="No actions for this channel", margin_top=8))

    def _on_channel_right_click(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
    ) -> None:
        """Show context menu on right-click for channel actions."""
        row = gesture.get_widget()
        channel_id = getattr(row, "channel_id", None)
        logger.debug("UI: channel right-click channel_id=%s", channel_id)
        if not channel_id:
            return

        popover = Gtk.Popover.new()
        if not self._build_channel_actions(popover, channel_id):
            return

        popover.set_parent(row)
        popover.set_position(Gtk.PositionType.RIGHT)
        popover.set_pointing_to(Gdk.Rectangle())
        # A fresh popover per right-click: detach it once closed, or every
        # right-click left one more popover parented to the row.
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def _on_remove_channel_clicked(
        self, _button: Gtk.Button, channel_id: str, popover: Gtk.Popover
    ) -> None:
        """Show confirmation dialog before removing a channel."""
        logger.debug("UI: remove channel clicked channel_id=%s", channel_id)
        popover.popdown()

        display_name = self._get_channel_display_name(channel_id)
        body = "This will remove the channel and all its messages. This cannot be undone."
        if self._service.is_private_channel(channel_id):
            body = (
                "This will remove the channel, all its messages and its key. To rejoin "
                "you will need the key again. This cannot be undone."
            )
        dialog = build_alert_dialog(self.get_root(), f"Remove {display_name}?", body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Remove")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_remove_confirmed, channel_id)
        present_dialog(dialog, self.get_root())

    def _on_remove_confirmed(
        self, _dialog: Adw.AlertDialog, response: str, channel_id: str
    ) -> None:
        """Handle confirmation dialog response."""
        logger.debug("UI: remove confirmed response=%s channel_id=%s", response, channel_id)
        if response != "remove":
            return
        if self._service.remove_channel(channel_id):
            # Switch to #public if we removed the currently selected channel
            if self._selected_channel_id == channel_id:
                self._selected_channel_id = "public"
            self._reload_channels()

    def _on_set_region_scope_clicked(
        self, _button: Gtk.Button, channel_id: str, popover: Gtk.Popover
    ) -> None:
        """Show a dialog to set or clear the region scope for a channel."""
        logger.debug("UI: set region scope clicked channel_id=%s", channel_id)
        popover.popdown()

        display_name = self._get_channel_display_name(channel_id)
        current = self._service.get_channel_region_scope(channel_id) or ""
        dialog = build_alert_dialog(
            self.get_root(),
            "Region scope",
            f"{display_name}\n\n"
            "Repeaters that filter by region only forward messages with a "
            "matching scope. Leave empty to use the default scope from Settings.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("set", "Set")
        dialog.set_response_appearance("set", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("set")
        dialog.set_close_response("cancel")

        entry = Gtk.Entry.new()
        entry.set_placeholder_text("#region")
        entry.set_text(current)
        entry.set_hexpand(True)
        entry.set_margin_start(12)
        entry.set_margin_end(12)
        entry.set_margin_top(8)
        entry.set_margin_bottom(8)
        entry.connect("activate", lambda _e: activate_dialog_response(dialog, "set"))

        dialog.set_extra_child(entry)
        dialog.connect("response", self._on_region_scope_response, channel_id, entry)
        present_dialog(dialog, self.get_root())
        entry.grab_focus()

    def _on_region_scope_response(
        self, _dialog: Adw.AlertDialog, response: str, channel_id: str, entry: Gtk.Entry
    ) -> None:
        if response != "set":
            return
        text = entry.get_text().strip()
        logger.debug("UI: region scope set channel_id=%s scope=%s", channel_id, text or None)
        try:
            self._service.set_channel_region_scope(channel_id, text or None)
        except ValueError as exc:
            # Nothing is persisted: a scope the radio cannot hash would break
            # every send on this channel.
            logger.warning("Invalid region scope %r: %s", text, exc)
            error = build_alert_dialog(self.get_root(), "Invalid region scope", str(exc))
            error.add_response("ok", "OK")
            error.set_default_response("ok")
            error.set_close_response("ok")
            present_dialog(error, self.get_root())

    def _on_new_dm_clicked(self, _button: Gtk.Button) -> None:
        """Pick a contact by typing part of its name, and open the DM thread."""
        logger.debug("UI: new message clicked")
        dialog = build_alert_dialog(
            self.get_root(),
            "New Message",
            "Contacts appear here once their advert has been heard: a direct "
            "message needs the recipient's public key, and only an advert carries it.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("open", "Open")
        dialog.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("open")
        dialog.set_close_response("cancel")

        entry = Gtk.Entry.new()
        entry.set_placeholder_text("Name or key")
        entry.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY, "system-search-symbolic")
        entry.set_margin_start(12)
        entry.set_margin_end(12)
        entry.set_margin_top(8)

        results = Gtk.ListBox.new()
        results.set_selection_mode(Gtk.SelectionMode.SINGLE)
        placeholder = Gtk.Label(label="")
        placeholder.add_css_class("panel-muted")
        placeholder.set_wrap(True)
        placeholder.set_margin_top(12)
        results.set_placeholder(placeholder)
        results.connect("row-activated", self._on_dm_candidate_activated, dialog)

        scroll = Gtk.ScrolledWindow.new()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(200)
        scroll.set_margin_start(12)
        scroll.set_margin_end(12)
        scroll.set_margin_bottom(8)
        scroll.set_child(results)

        # The arrow keys move through the list while typing goes on in the entry.
        keys = Gtk.EventControllerKey.new()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_dm_search_key, results, scroll)
        entry.add_controller(keys)
        entry.connect("changed", self._fill_dm_candidates, results, placeholder, dialog)
        entry.connect("activate", self._on_dm_search_activate, results, dialog)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(entry)
        box.append(scroll)
        dialog.set_extra_child(box)
        dialog.connect("response", self._on_new_dm_response, results)
        self._fill_dm_candidates(entry, results, placeholder, dialog)
        present_dialog(dialog, self.get_root())
        entry.grab_focus()

    def _fill_dm_candidates(
        self,
        entry: Gtk.Entry,
        results: Gtk.ListBox,
        placeholder: Gtk.Label,
        dialog: Adw.AlertDialog,
    ) -> None:
        clear_listbox(results)
        peers = self._service.list_peers()
        candidates = dm_candidates(peers, entry.get_text(), self._service.get_self_public_key())
        for peer in candidates:
            results.append(_dm_candidate_row(peer))
        if entry.get_text().strip():
            placeholder.set_text("No contact matches")
        else:
            placeholder.set_text("No contacts heard yet")
        first = results.get_row_at_index(0)
        if first is not None:
            results.select_row(first)
        dialog.set_response_enabled("open", first is not None)

    def _on_dm_search_key(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
        results: Gtk.ListBox,
        scroll: Gtk.ScrolledWindow,
    ) -> bool:
        if keyval not in (Gdk.KEY_Up, Gdk.KEY_Down):
            return False
        row = results.get_selected_row()
        index = row.get_index() if row is not None else -1
        index += 1 if keyval == Gdk.KEY_Down else -1
        target = results.get_row_at_index(max(index, 0))
        if target is not None:
            results.select_row(target)
            ok, bounds = target.compute_bounds(results)
            if ok:  # keep it in view (focus stays in the entry, which would not scroll)
                adj = scroll.get_vadjustment()
                top, bottom = bounds.get_y(), bounds.get_y() + bounds.get_height()
                if top < adj.get_value():
                    adj.set_value(top)
                elif bottom > adj.get_value() + adj.get_page_size():
                    adj.set_value(bottom - adj.get_page_size())
        return True

    def _on_dm_search_activate(
        self, _entry: Gtk.Entry, results: Gtk.ListBox, dialog: Adw.AlertDialog
    ) -> None:
        if results.get_selected_row() is not None:
            activate_dialog_response(dialog, "open")

    def _on_dm_candidate_activated(
        self, results: Gtk.ListBox, row: Gtk.ListBoxRow, dialog: Adw.AlertDialog
    ) -> None:
        results.select_row(row)
        activate_dialog_response(dialog, "open")

    def _on_new_dm_response(
        self, _dialog: Adw.AlertDialog, response: str, results: Gtk.ListBox
    ) -> None:
        peer = getattr(results.get_selected_row(), "peer", None)
        if response != "open" or peer is None:
            return
        logger.debug("UI: new message to peer=%s", peer.display_name)
        self.select_dm(peer.display_name)
        self._focus_later(self._entry)  # once the dialog has handed focus back

    def _focus_later(self, widget: Gtk.Widget) -> None:
        GLib.idle_add(lambda: widget.grab_focus() and False)

    def _on_add_channel_clicked(self, _button: Gtk.Button) -> None:
        """Show a dialog to add a hashtag channel by name, optionally with a
        private secret key (issue #101)."""
        logger.debug("UI: add channel clicked")
        dialog = build_alert_dialog(
            self.get_root(),
            "Add Channel",
            "Leave the key empty for a public hashtag channel, or paste the "
            "channel's 32-character secret to join a private one.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("add", "Add")
        dialog.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("add")
        dialog.set_close_response("cancel")

        entry = Gtk.Entry.new()
        entry.set_placeholder_text("channel-name")

        prefix = Gtk.Label(label="#")
        prefix.add_css_class("panel-muted")

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        row.set_margin_start(12)
        row.set_margin_end(12)
        row.set_margin_top(8)
        row.set_margin_bottom(8)
        row.append(prefix)
        row.append(entry)
        entry.set_hexpand(True)
        entry.connect("activate", lambda _e: activate_dialog_response(dialog, "add"))

        secret_entry = Gtk.Entry.new()
        secret_entry.set_placeholder_text("secret key (optional)")
        secret_entry.set_visibility(False)
        secret_entry.set_input_purpose(Gtk.InputPurpose.PASSWORD)
        secret_entry.set_margin_start(12)
        secret_entry.set_margin_end(12)
        secret_entry.set_margin_bottom(8)
        secret_entry.connect("activate", lambda _e: activate_dialog_response(dialog, "add"))

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        box.append(row)
        box.append(secret_entry)

        dialog.set_extra_child(box)
        dialog.connect("response", self._on_add_channel_response, entry, secret_entry)
        present_dialog(dialog, self.get_root())
        entry.grab_focus()

    def _on_add_channel_response(
        self,
        _dialog: Adw.AlertDialog,
        response: str,
        entry: Gtk.Entry,
        secret_entry: Gtk.Entry,
    ) -> None:
        if response != "add":
            return
        raw = entry.get_text().strip().lstrip("#").strip()
        if not raw:
            return
        channel_id = raw.lower()
        display_name = f"#{channel_id}"
        secret = secret_entry.get_text().strip()
        try:
            if secret:
                # Private channel: store the supplied PSK verbatim (issue #101).
                self._service.import_channel(channel_id, display_name, secret)
            else:
                self._service.ensure_channel(channel_id, display_name)
        except ValueError as exc:  # a bad secret, or a name kept for DMs
            logger.warning("Could not add channel: %s", exc)
            error = build_alert_dialog(self.get_root(), "Could not add channel", str(exc))
            error.add_response("ok", "OK")
            error.set_default_response("ok")
            error.set_close_response("ok")
            present_dialog(error, self.get_root())
            return
        self._selected_channel_id = channel_id
        self._reload_channels()

    def _get_channel_display_name(self, channel_id: str) -> str:
        """Return the display name for a channel, falling back to channel_id."""
        channels = self._service.list_channels()
        for ch in channels:
            if ch.channel_id == channel_id:
                return ch.display_name
        return channel_id

    def _update_thread_title(self, channel_id: str) -> None:
        self._thread_title.set_text(self._get_channel_display_name(channel_id))

    def _on_send(self, *_args: object) -> None:
        body = self._entry.get_text().strip()
        logger.debug(
            "UI: send clicked channel=%s body_len=%d", self._selected_channel_id, len(body)
        )
        if not body:
            self._send_status.set_text("Enter a message before sending.")
            return
        if self._sending:
            return
        channel_id = self._selected_channel_id
        display = self._get_channel_display_name(channel_id)
        # A DM waits for its ACK, with retries: up to ~30 s.  Sending on the GTK
        # thread froze the whole UI for that long.
        self._sending = True
        self._send_button.set_sensitive(False)
        self._send_status.set_text(f"Sending to {display}...")

        def work() -> None:
            try:
                message = self._service.send_message(peer_id=channel_id, body=body)
            except Exception as exc:  # noqa: BLE001
                logger.error("Send failed: %s", exc)
                GLib.idle_add(self._on_send_done, body, display, None, str(exc))
                return
            GLib.idle_add(self._on_send_done, body, display, message, None)

        threading.Thread(target=work, daemon=True).start()

    def _on_send_done(
        self, body: str, display: str, message: Message | None, error: str | None
    ) -> bool:
        self._sending = False
        self._refresh_compose_state()
        if message is None:
            self._send_status.set_text(f"Send failed: {error}")  # the text stays in the entry
            return False
        if self._entry.get_text().strip() == body:
            self._entry.set_text("")
        self._send_status.set_text(send_status_text(display, message.delivered))
        self._poll_messages()
        return False

    def select_dm(self, peer_name: str) -> None:
        """Open the DM thread with a peer (from the Peers and Map views)."""
        self.select_channel(self._service.ensure_dm_channel(peer_name).channel_id)

    def select_channel(self, channel_id: str) -> None:
        """Select a channel programmatically (for direct messaging from peers view)."""
        # Ensure the channel exists in the service before trying to select it
        channel = self._service.ensure_channel(channel_id)

        # Use the normalized channel_id (lowercase for DMs)
        self._selected_channel_id = channel.channel_id

        # Reload channels to include the newly-ensured channel, then select it
        self._reload_channels()


def _dm_candidate_row(peer: Peer) -> Gtk.ListBoxRow:
    """A contact in the New Message list: name, key prefix and when last heard
    (the key tells apart contacts with the same name)."""
    row = Gtk.ListBoxRow.new()
    setattr(row, "peer", peer)
    row.update_property([Gtk.AccessibleProperty.LABEL], [peer.display_name])
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    body.set_margin_top(6)
    body.set_margin_bottom(6)
    body.set_margin_start(8)
    body.set_margin_end(8)
    name = Gtk.Label(label=("\u2605 " if peer.is_favorite else "") + peer.display_name)
    name.set_halign(Gtk.Align.START)
    name.set_ellipsize(Pango.EllipsizeMode.END)
    body.append(name)
    key = (peer.public_key or "")[:8]
    meta = Gtk.Label(label=f"{key} \u00b7 {seen_text(peer)}" if key else seen_text(peer))
    meta.add_css_class("panel-muted")
    meta.add_css_class("peer-meta")
    meta.set_halign(Gtk.Align.START)
    body.append(meta)
    row.set_child(body)
    return row
