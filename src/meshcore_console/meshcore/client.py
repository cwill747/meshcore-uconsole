from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import concurrent.futures
import logging
import secrets
import re
import threading
from collections import deque
from itertools import chain, count
from datetime import UTC, datetime
from typing import Callable
from uuid import uuid4

from meshcore_console.meshcore.adverts import AdvertOptions
from meshcore_console.core.map_view import decode_view, encode_view, valid_coordinates
from meshcore_console.core.enums import EventType, PayloadType
from meshcore_console.core.models import (
    DM_PREFIX,
    Channel,
    DeviceStatus,
    GpsState,
    Message,
    Peer,
    RepeaterLoginState,
    dm_channel_id,
    dm_thread_key,
    is_dm_channel_id,
)
from meshcore_console.core.radio import rssi_to_signal_percent
from meshcore_console.core.services import MeshcoreService
from meshcore_console.core.types import MeshEventDict, SendResultDict
from meshcore_console.meshcore.channel_db import (
    ChannelDatabase,
    check_channel_name,
    derive_channel_secret,
    normalize_channel_name,
    normalize_channel_secret,
)
from meshcore_console.meshcore.region import normalize_region_scope
from meshcore_console.meshcore.repeater_privacy import (
    history_reply,
    mask_command,
    mask_password_error,
)
from meshcore_console.meshcore.config import runtime_config_from_settings
from meshcore_console.meshcore.db import open_db
from meshcore_console.meshcore.discovery import (
    DISCOVER_WINDOW_S,
    is_placeholder_for,
    placeholder_name,
)
from meshcore_console.meshcore.logging_setup import install_radio_error_handler
from meshcore_console.meshcore.operations import strip_cli_tag
from meshcore_console.meshcore.text import repair_utf8
from meshcore_console.meshcore.packet_store import PacketStore
from meshcore_console.meshcore.repeater_store import RepeaterPasswordStore
from meshcore_console.meshcore.session import OpenHopCoreSession
from meshcore_console.meshcore.settings import MeshcoreSettings
from meshcore_console.meshcore.settings_store import SettingsStore
from meshcore_console.meshcore.state_store import (
    MAX_MESSAGES,
    MessageStore,
    PeerStore,
    UIChannelStore,
)
from meshcore_console.platform.gps import GpsProvider, create_gps_provider

logger = logging.getLogger(__name__)

_ROUTING_FIELDS = ("path_hops", "path_len", "snr", "rssi")


def _take_matching_packet(queue: deque[dict], handler_data: dict) -> dict | None:
    """Remove and return the queued packet event this decoded message came from.

    Matched by packet hash: packet events carry its first 16 hex chars, message
    events the full hash.  Pairing by arrival order instead gave a message the
    SNR, RSSI and path of whatever packet was oldest in the queue (our own
    echoes, duplicates, other channels' traffic), and wrote the message's text
    into that packet's analyzer row.
    """
    full = handler_data.get("packet_hash") or handler_data.get("message_id")
    if not full:
        return None
    key = str(full)[:16].upper()
    for packet in queue:
        if str(packet.get("packet_hash", ""))[:16].upper() == key:
            queue.remove(packet)
            return packet
    return None


def _propagate_routing_fields(packet_data: dict, handler_data: dict) -> None:
    handler_data["packet_data"] = dict(packet_data)
    for key in _ROUTING_FIELDS:
        val = packet_data.get(key)
        if val is not None and handler_data.get(key) is None:
            handler_data[key] = list(val) if isinstance(val, list) else val


# MeshCore TXT_MSG types (flags >> 2)
TXT_TYPE_CLI_DATA = 1  # a CLI command or reply
TXT_TYPE_SIGNED_PLAIN = 2  # room-server post: 4-byte author key prefix + text

# Upper bound for a blocking radio call without its own timeout (a DM waits for
# listen-before-talk, airtime and the ACK).
RUN_ASYNC_CAP_S = 60.0
CONNECT_TIMEOUT_S = 30.0
# Three DM attempts, each: listen-before-talk (up to 4 s), airtime, 5 s ACK wait.
DM_SEND_TIMEOUT_S = 45.0
MAX_PEERS = 500
MAX_PENDING_CONTACTS = 100
MAP_VIEW_KEY = "ui.map_view"  # settings-table row: the map's last view
# Repeater neighbour lists: firmware fills at most 130 bytes of entries per
# reply (key prefix + 4-byte age + 1-byte SNR each).
NEIGHBOUR_KEY_PREFIX = 6
NEIGHBOURS_PER_PAGE = 130 // (NEIGHBOUR_KEY_PREFIX + 5)
NEIGHBOUR_PAGES_MAX = 10
ACL_ROLES = {0: "guest", 1: "read-only", 2: "read-write", 3: "admin"}  # PERM_ACL_*


def dm_message_id(data: dict) -> str | None:
    """A stable id for a received DM: sender key, exact sender timestamp, text."""
    pubkey, timestamp = data.get("contact_pubkey"), data.get("timestamp")
    text = data.get("message_text") or data.get("payload_text") or data.get("text")
    if not pubkey or timestamp is None or text is None:
        return None
    digest = hashlib.sha256(f"{pubkey}:{timestamp}:{text}".encode()).hexdigest()[:16]
    return f"dm_{digest}"


def hop_count(path_len: int | None) -> int:
    """Hops from openhop_core's encoded path length byte.

    Bits 6-7 hold the hash size and bits 0-5 the hop count; direct messages
    report 0xFF ("unknown"), which the details panel showed as "255 hops".
    """
    if not path_len or path_len == 0xFF:
        return 0
    return int(path_len) & 0x3F


def hops_from_path(path: bytes | None, path_len_encoded: int | None) -> list[str]:
    """Hop hashes (hex) from a packet path; the path length byte carries the
    hash size in bits 6-7 (size - 1) and the hop count in bits 0-5."""
    if not path or not path_len_encoded:
        return []
    size = (path_len_encoded >> 6) + 1
    count = path_len_encoded & 0x3F
    return [
        path[i * size : (i + 1) * size].hex() for i in range(count) if (i + 1) * size <= len(path)
    ]


async def _no_system_exit(coro: object) -> object:
    """openhop_core calls sys.exit() on fatal GPIO errors.  Raised inside a task
    that would stop the whole event loop thread; turn it into an error instead."""
    try:
        return await coro  # type: ignore[misc]
    except SystemExit as exc:
        raise RuntimeError(f"Radio hardware error (exit code {exc.code})") from exc


async def _cancel_pending_tasks() -> None:
    current = asyncio.current_task()
    tasks = [task for task in asyncio.all_tasks() if task is not current]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class MeshcoreClient(MeshcoreService):
    """openhop_core-backed adapter for the UI layer."""

    def __init__(
        self,
        node_name: str = "uconsole-node",
        session: OpenHopCoreSession | None = None,
        *,
        require_openhop: bool = True,
        settings_store: SettingsStore | None = None,
        packet_store: PacketStore | None = None,
        message_store: MessageStore | None = None,
        peer_store: PeerStore | None = None,
        channel_store: UIChannelStore | None = None,
        gps_provider: GpsProvider | None = None,
    ) -> None:
        self._connected = False
        self._connect_lock = threading.RLock()
        self._pending_contacts: dict[str, MeshEventDict] = {}
        self._advert_timestamps: dict[str, int] = {}  # newest advert per public key
        self._event_notify: Callable[[], None] | None = None
        # deque: worker threads append while the GTK thread drains it
        self._event_buffer: deque[MeshEventDict] = deque()
        self._event_history: list[MeshEventDict] = []
        # Cross-batch queues for enriching packet events with handler data.
        # The raw packet callback fires before handler decryption, so these
        # hold packet data dicts until the corresponding handler event arrives.
        self._unenriched_grp: deque[dict] = deque(maxlen=20)
        self._unenriched_txt: deque[dict] = deque(maxlen=20)
        self._db = open_db()
        self._settings_store = settings_store or SettingsStore(self._db)
        self._packet_store = packet_store or PacketStore(self._db)
        self._message_store = message_store or MessageStore(self._db)
        self._peer_store = peer_store or PeerStore(self._db)
        self._channel_store = channel_store or UIChannelStore(self._db)
        self._repeater_password_store = RepeaterPasswordStore(self._db)
        self._channel_secrets = ChannelDatabase(self._db)
        self._repeater_sessions: dict[str, RepeaterLoginState] = {}
        # Load persisted state
        self._messages: list[Message] = self._message_store.get_all()
        self._channels: dict[str, Channel] = self._load_channels()
        self._peers: dict[str, Peer] = self._peer_store.get_all()
        self._sync_channel_secrets_to_ui()
        self._settings = self._settings_store.load()
        if node_name != "uconsole-node":
            self._settings.node_name = node_name
        # Built after the settings load so the configured gps_device takes effect.
        self._gps_provider_injected = gps_provider is not None
        self._gps_provider = gps_provider or create_gps_provider(
            serial_port=self._settings.gps_device
        )
        self._session = session if session is not None else self._new_session()
        self._config = runtime_config_from_settings(self._settings)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None

        # Importing the full driver belongs on the connection worker.
        self._openhop_available = (
            not require_openhop or importlib.util.find_spec("openhop_core") is not None
        )

        self._radio_error_handler = install_radio_error_handler(self._on_radio_error)

    def _load_channels(self) -> dict[str, Channel]:
        """The stored channels whose kind matches their id's namespace.

        A group stored under a DM thread's id ("dm:bob", before such names were
        refused) would capture that thread, so it is left out (and kept in the
        database).
        """
        channels = {}
        for channel_id, channel in self._channel_store.get_all().items():
            if (channel.kind == "dm") == is_dm_channel_id(channel_id):
                channels[channel_id] = channel
            else:
                logger.warning(
                    "Ignoring stored %s channel %r: id of the other kind", channel.kind, channel_id
                )
        return channels

    def _sync_channel_secrets_to_ui(self) -> None:
        """Ensure every channel secret has a corresponding UI channel entry."""
        for row in self._channel_secrets.get_channels():
            original_name = row["name"]  # Preserve original case for openhop_core
            channel_id = original_name.lower()
            if channel_id not in self._channels:
                channel = Channel(
                    channel_id=channel_id,
                    display_name=f"#{original_name}",
                    unread_count=0,
                )
                self._channels[channel_id] = channel
                self._channel_store.add_or_update(channel)

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """Start a persistent event loop in a background thread if needed."""
        if self._loop is not None and self._loop.is_running():
            return self._loop
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True, name="meshcore-aio")
        thread.start()
        self._loop = loop
        self._loop_thread = thread
        return loop

    def _run_async(self, coro: object, *, timeout: float | None = None) -> object:
        """Submit a coroutine to the persistent loop and block for its result.

        The wait always ends: ``timeout`` (or RUN_ASYNC_CAP_S) is also enforced
        on this side, because a ``wait_for`` inside the loop never fires once
        the loop has been stopped by a disconnect.
        """
        loop = self._ensure_loop()
        if timeout is not None:
            coro = asyncio.wait_for(coro, timeout=timeout)  # type: ignore[arg-type]
        future = asyncio.run_coroutine_threadsafe(_no_system_exit(coro), loop)  # type: ignore[arg-type]
        deadline = (timeout + 5.0) if timeout is not None else RUN_ASYNC_CAP_S
        try:
            return future.result(timeout=deadline)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise TimeoutError(f"radio operation did not finish within {deadline:.0f}s") from exc
        except concurrent.futures.CancelledError as exc:
            raise RuntimeError("cancelled: the radio was disconnected") from exc
        except BaseException:  # Ctrl+C in a command-line tool
            future.cancel()
            raise

    def _shutdown_loop(self) -> None:
        """Cancel pending work, stop the persistent event loop and join the thread.

        Cancelling first resolves the futures callers are blocked on; stopping
        the loop with tasks still pending left those callers waiting forever
        (Discover "still listening", Admin busy, Telemetry "Requesting...").
        """
        if self._loop is not None and self._loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(_cancel_pending_tasks(), self._loop).result(
                    timeout=3.0
                )
            except Exception:  # noqa: BLE001
                pass  # best effort; stopping the loop below still happens
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=3.0)
        if self._loop is not None:
            self._loop.close()
        self._loop = None
        self._loop_thread = None

    def connect(self) -> None:
        # Serialised: Send, Advert, Discover and Admin connect implicitly from
        # worker threads, and two concurrent starts initialised the radio twice.
        with self._connect_lock:
            self._connect_locked()

    def _connect_locked(self) -> None:
        if not self._openhop_available:
            raise RuntimeError(
                "openhop_core is not installed. Run in mock mode or install openhop_core."
            )
        runtime_connected = bool(self._session.status().get("connected"))
        if self._connected and runtime_connected:
            return
        if self._connected and not runtime_connected:
            self._connected = False

        # Pre-flight: detect conflicting services / busy hardware before
        # touching openhop_core (which calls sys.exit on GPIO failures).
        from meshcore_console.platform.conflicts import ConflictError, run_preflight_checks

        hardware = self._config.hardware
        if hardware is not None:
            report = run_preflight_checks(hardware)
            if report.has_conflicts:
                raise ConflictError(report)

        try:
            # (a sys.exit() from openhop_core's GPIO code arrives as RuntimeError,
            # see _no_system_exit).  The timeout covers start()'s own radio.begin()
            # retries (2 + 4 + 6 s of back-off plus four init attempts).
            self._run_async(self._session.start(), timeout=CONNECT_TIMEOUT_S)
        except BaseException:  # also Ctrl+C: the pins are held already
            # Recover from partial startup with a clean session for the next
            # attempt, releasing the GPIO lines/SPI the failed one may hold.
            failed, self._session = self._session, self._new_session()
            self._connected = False
            try:
                self._run_async(failed.stop(), timeout=10.0)
            except Exception:  # noqa: BLE001
                pass
            failed.close()
            raise
        self._connected = True
        self._session.set_is_favorite_fn(self._is_peer_favorite)
        self._session.set_telemetry_data_fn(self._get_local_telemetry)
        self._seed_contact_book()
        self._gps_provider.start()
        self._append_event(
            {"type": EventType.SESSION_CONNECTED, "data": {"node_name": self._settings.node_name}}
        )

    def disconnect(self) -> None:
        with self._connect_lock:
            self._disconnect_locked()

    def _disconnect_locked(self) -> None:
        runtime_connected = bool(self._session.status().get("connected"))
        if self._connected or runtime_connected:
            try:
                self._run_async(self._session.stop(), timeout=10.0)
            except (TimeoutError, RuntimeError):
                pass
            finally:
                # Always rotate to a fresh session after disconnect to avoid stale IRQ state.
                old, self._session = self._session, self._new_session()
                self._shutdown_loop()
                # What came in meanwhile was acknowledged: poll_events() stores it.
                while events := old.drain_events(max_items=1000):
                    self._event_buffer.extend(events)
                old.close()
        self._connected = False
        self._repeater_sessions.clear()
        self._gps_provider.stop()
        self._append_event(
            {
                "type": EventType.SESSION_DISCONNECTED,
                "data": {"node_name": self._settings.node_name},
            }
        )

    def get_status(self) -> DeviceStatus:
        runtime = self._session.status()
        return DeviceStatus(
            node_id=runtime["node_name"],
            connected=self._connected,
            rssi=None,
            battery_percent=None,
            last_seen=datetime.now(UTC),
        )

    def list_peers(self) -> list[Peer]:
        return sorted(self._peers.values(), key=lambda p: p.display_name)

    def list_messages(self, limit: int = 50) -> list[Message]:
        return self._messages[-limit:]

    def list_channels(self) -> list[Channel]:
        if not self._channels:
            channel = Channel(channel_id="public", display_name="#public", unread_count=0)
            self._channels["public"] = channel
            self._channel_store.add_or_update(channel)
        return sorted(self._channels.values(), key=lambda c: c.display_name.lower())

    def _dm_thread_id(self, peer_name: str, public_key: str | None = None) -> str:
        """The id of the DM thread with a peer: by its key, given or the named peer's."""
        if not public_key:
            peer = self._peers.get(peer_name)
            public_key = peer.public_key if peer is not None else None
        return dm_channel_id(peer_name, public_key)

    def ensure_dm_channel(self, peer_name: str, public_key: str | None = None) -> Channel:
        """The DM thread with a peer, created if necessary.

        By ``public_key`` when given: the name may since have passed to
        another node.  Otherwise by the key of the peer now called
        ``peer_name``, or by the name for a peer without a known key."""
        if public_key:
            # Label the thread with the key's current name if known.
            peer_name = self._peer_name_for_key(public_key) or peer_name
        channel_id = self._dm_thread_id(peer_name, public_key)
        channel = self._channels.get(channel_id)
        if channel is None:
            channel = Channel(
                channel_id=channel_id,
                display_name=peer_name,
                unread_count=0,
                peer_name=peer_name,
                kind="dm",
            )
            self._channels[channel_id] = channel
            self._channel_store.add_or_update(channel)
        return channel

    def ensure_channel(self, channel_id: str, display_name: str | None = None) -> Channel:
        """Ensure a channel exists, creating it if necessary."""
        if channel_id in self._channels:
            return self._channels[channel_id]
        if channel_id.startswith(DM_PREFIX):
            if display_name is not None and display_name.startswith("#"):
                check_channel_name(display_name)  # a group name in the DM namespace
            key = dm_thread_key(channel_id)
            if key is not None:
                # Bound to a key: stay that node's thread, even if the given
                # name is somebody else's by now (or the key isn't known)
                name = self._peer_name_for_key(key) or display_name or key
                return self.ensure_dm_channel(name, public_key=key)
            rest = channel_id[len(DM_PREFIX) :]  # a name
            return self.ensure_dm_channel(display_name or self._peer_name_for_key(rest) or rest)
        is_group = (
            channel_id == "public"
            or channel_id.startswith("#")
            or (display_name is not None and display_name.startswith("#"))
        )
        if not is_group:
            return self.ensure_dm_channel(channel_id)  # a bare peer name
        channel = Channel(
            channel_id=channel_id,
            display_name=display_name or f"#{channel_id}",
            unread_count=0,
            kind="group",
        )
        self._channels[channel_id] = channel
        self._channel_store.add_or_update(channel)
        # Hashtag channels need a row in channel_secrets or openhop_core cannot
        # encrypt for them at send time and cannot match them at receive
        # time (issue #81).
        self._ensure_channel_secret(channel)
        return channel

    def import_channel(self, channel_id: str, display_name: str, secret: str) -> Channel:
        """Create a private channel with an explicit PSK (issue #101).

        Unlike ``ensure_channel``, which derives the deterministic hashtag
        secret, this stores the caller-supplied key verbatim so the channel is
        only readable by nodes holding the same secret. The secret is validated
        and normalized (32 hex chars) before anything is written.
        """
        clean_secret = normalize_channel_secret(secret)
        name = normalize_channel_name(display_name or channel_id)
        if not name:
            raise ValueError("Channel name is required")
        if name == "public":
            # The Public channel's shared secret is fixed by the MeshCore spec;
            # overwriting it would silently split the network for this node.
            raise ValueError("The Public channel secret cannot be replaced")
        check_channel_name(name)  # before anything is written
        # The secrets table's primary key is case-sensitive while lookups are
        # not, so re-importing a channel stored under a different casing (e.g.
        # 'Emergency' via the CLI) must update that row instead of inserting a
        # second one the sender may never pick.
        stored_name = self._channel_secrets.resolve_name(name) or name
        self._channel_secrets.add_channel(stored_name, clean_secret)
        channel = Channel(
            channel_id=name,
            display_name=f"#{name}",
            unread_count=0,
            kind="group",
        )
        self._channels[name] = channel
        self._channel_store.add_or_update(channel)
        return channel

    def _ensure_channel_secret(self, channel: Channel) -> str:
        """Ensure a group channel has a secret, and return its on-the-wire name."""
        name = channel.display_name.lstrip("#") or channel.channel_id
        self._channel_secrets.ensure_channel_secret(name)
        # openhop_core matches channels_config by exact name, so send with the name
        # as stored ("Public"), not the UI display name ("#public").
        return self._channel_secrets.resolve_name(name) or name

    def list_messages_for_channel(self, channel_id: str, limit: int = 50) -> list[Message]:
        filtered = [m for m in self._messages if m.channel_id == channel_id]
        return filtered[-limit:]

    def remove_channel(self, channel_id: str) -> bool:
        """Remove a channel and its messages. Returns False if channel cannot be removed."""
        if channel_id == "public":
            return False
        removed = self._channels.pop(channel_id, None)
        if removed is not None and removed.kind == "group":
            # The secret goes too, imported (private) ones included: a kept
            # secret kept the channel decrypting, and it came back at the next
            # start and with the next message.  The confirmation dialog says the
            # key is deleted (see is_private_channel).
            name = removed.display_name.lstrip("#") or removed.channel_id
            self._channel_secrets.remove_channel(name)
        self._messages = [m for m in self._messages if m.channel_id != channel_id]
        self._channel_store.remove(channel_id)
        self._message_store.remove_for_channel(channel_id)
        return True

    def is_private_channel(self, channel_id: str) -> bool:
        """True for a group channel joined with its own key (not derived from
        its name), which cannot be re-derived once removed."""
        channel = self._channels.get(channel_id)
        if channel is None or channel.kind != "group" or channel_id == "public":
            return False
        row = self._channel_secrets.get_channel(channel.display_name.lstrip("#") or channel_id)
        return row is not None and row["secret"] != derive_channel_secret(row["name"])

    def mark_channel_read(self, channel_id: str) -> None:
        if channel_id in self._channels:
            self._channels[channel_id].unread_count = 0
            self._channel_store.reset_unread(channel_id)

    def get_channel_region_scope(self, channel_id: str) -> str | None:
        """Return the region scope for a group channel, or None if unset."""
        channel = self._channels.get(channel_id)
        if channel is None or channel.kind != "group":
            return None
        name = channel.display_name.lstrip("#") or channel.channel_id
        return self._channel_secrets.get_region_scope(name)

    def set_channel_region_scope(self, channel_id: str, scope: str | None) -> None:
        """Set or clear the region scope for a group channel."""
        channel = self._channels.get(channel_id)
        if channel is None or channel.kind != "group":
            return
        name = self._ensure_channel_secret(channel)
        self._channel_secrets.set_region_scope(name, normalize_region_scope(scope))

    def send_message(self, peer_id: str, body: str) -> Message:
        if not self._connected:
            self.connect()

        # ``peer_id`` is a channel id ("public", "ops", "dm:bob"); a bare peer
        # name means that peer's DM thread, never a group that shares the name.
        channel = self._channels.get(peer_id) or self.ensure_channel(peer_id)
        channel_id = channel.channel_id
        # The id decides, not the stored kind: a DM thread's id never broadcasts.
        is_group = not is_dm_channel_id(channel_id)

        if is_group:
            # Ensure a secret exists and resolve the name openhop_core knows the
            # channel by. Done on every send, not just for newly created
            # channels, so a channel that predates issue #81 is repaired too.
            channel_name = self._ensure_channel_secret(self._channels[channel_id])
            region_scope = self._channel_secrets.get_region_scope(channel_name)
            result = self._run_async(
                self._session.send_group_text(
                    channel_name=channel_name, message=body, region_scope=region_scope
                )
            )
            if isinstance(result, dict) and result.get("success") is False:
                raise RuntimeError("the radio did not transmit the message")
            delivered = None  # channel messages are not acknowledged
        else:
            # Use the original-case peer name from the channel so openhop_core
            # can find the contact in the contact book (case-sensitive lookup).
            resolved_name = channel.peer_name or channel.display_name
            # A thread bound to a key goes to that key's contact, resolved when
            # the packet is built: never to whoever holds the name by then.
            # Name-only threads keep sending by name.
            key = dm_thread_key(channel_id)
            by_key = {"public_key": key} if key else {}
            result = self._run_async(
                self._session.send_text(peer_name=resolved_name, message=body, **by_key),
                timeout=DM_SEND_TIMEOUT_S,
            )
            acked = result.get("success") if isinstance(result, dict) else None
            delivered = None if acked is None else bool(acked)
        message = Message(
            message_id=str(uuid4()),
            sender_id=self._settings.node_name,
            body=body,
            channel_id=channel_id,
            created_at=datetime.now(UTC),
            is_outgoing=True,
            delivered=delivered,
            packet_data=result.get("packet_data") if isinstance(result, dict) else None,
        )
        self._remember_message(message)
        self._append_event(
            {
                "type": EventType.MESSAGE_SENT,
                "data": {
                    "peer_id": peer_id,
                    "channel_id": channel_id,
                    "body": body,
                    "at": message.created_at.isoformat(),
                },
            }
        )
        return message

    def send_advert(
        self,
        name: str | None = None,
        *,
        route_type: str = "flood",
        options: AdvertOptions | None = None,
    ) -> SendResultDict:
        if not self._connected:
            if options is not None:
                raise RuntimeError("Radio disconnected")
            self.connect()
        lat, lon = 0.0, 0.0
        if self._settings.share_position and (options is None or options.include_position):
            pos = self._resolve_position()
            if pos:
                lat, lon = pos
        result = self._run_async(
            self._session.send_advert(
                name=name, lat=lat, lon=lon, route_type=route_type, options=options
            )
        )
        self._append_event(
            {
                "type": EventType.ADVERT_SENT,
                "data": {
                    "name": name or self._settings.node_name,
                    "route_type": route_type,
                    "success": bool(result.get("success")),
                    "tx_metadata": result.get("tx_metadata"),
                },
            }
        )
        return result

    def discover_nodes(self) -> list[dict]:
        """Zero-hop discover; each answer becomes a peer, under a placeholder name
        until its advert names it.  Returns the answers, each with its peer ``name``."""
        if not self._connected:
            self.connect()
        results = self._run_async(self._session.discover_nodes(), timeout=DISCOVER_WINDOW_S + 10)
        # snapshot: the GTK thread mutates _peers while this runs on a worker
        key_of = {name: (p.public_key or "").lower() for name, p in list(self._peers.items())}
        name_of = {key: name for name, key in key_of.items() if key}
        for result in results:
            key = result["pub_key"]
            current = name_of.get(key)
            name = current or placeholder_name(result["node_type"], key)
            if current is None or is_placeholder_for(current, key):
                # a discover answer has no name; the node tells us when asked
                real = self._run_async(self._session.request_owner_name(key), timeout=15)
                if real and key_of.get(real, key) == key:  # never take another key's name
                    name = real
            result["name"] = name
            self._append_event(
                {
                    "type": EventType.MESH_NODE_DISCOVERED,
                    "data": {
                        "name": result["name"],
                        "peer_id": key[:16],  # what its adverts carry as sender_id
                        "public_key": key,
                        "contact_type": result["node_type"],
                        "snr": result["snr_here"],
                        "rssi": result["rssi"],
                        "path_hops": [],
                        "direct_route": True,  # it answered zero-hop: a direct neighbour
                    },
                }
            )
        return results

    def _remember_message(self, message: Message) -> None:
        """Keep a message in memory and the database, at most MAX_MESSAGES per
        channel in both (the in-memory list used to grow without bound)."""
        self._messages.append(message)
        self._message_store.append(message)
        same = [m for m in self._messages if m.channel_id == message.channel_id]
        if len(same) > MAX_MESSAGES:
            drop = {id(m) for m in same[: len(same) - MAX_MESSAGES]}
            self._messages = [m for m in self._messages if id(m) not in drop]

    def _name_for_key_prefix(self, prefix_hex: str) -> str:
        """The peer whose key starts with ``prefix_hex``, else the prefix itself."""
        prefix = prefix_hex.lower()
        if prefix:
            for name, peer in list(self._peers.items()):
                if peer.public_key and peer.public_key.lower().startswith(prefix):
                    return name
        return prefix or "unknown author"

    def _peer_name_for_key(self, public_key: str) -> str | None:
        key = public_key.lower()
        for name, peer in self._peers.items():
            if peer.public_key and peer.public_key.lower() == key:
                return name
        return None

    def _claim_name(self, public_key: str, name: str) -> str:
        """The peer name to use for a verified advert of ``name`` by ``public_key``.

        A name belongs to the first key seen with it.  Another key advertising
        the same name gets a distinct name (``Alice (9f3a1c)``) instead of taking
        over the contact: before, any node could advertise "Alice" with its own
        key and receive the user's DMs to Alice (and a repeater's saved admin
        password).  A known key advertising a new name is renamed in place, so a
        renamed node (or a discovery placeholder) stays one peer.

        A distinct name can be taken too (a node may advertise "Alice (9f3a1c)"
        itself), so longer key prefixes are tried until a name is free or this
        key's own.
        """
        key = public_key.lower()
        current = self._peer_name_for_key(key)

        def is_free(candidate: str) -> bool:
            holder = self._peers.get(candidate)
            if holder is None:
                return True
            if holder.public_key:
                return holder.public_key.lower() == key
            return current is None  # a keyless peer is taken over by a new key only

        candidates = chain(
            [name],
            (f"{name} ({key[:width]})" for width in range(6, len(key) + 1, 2)),
            (f"{name} ({key}) {n}" for n in count(2)),
        )
        name = next(c for c in candidates if is_free(c))
        if current is not None and current != name:
            self._rename_peer(current, name)
        return name

    def pending_contacts(self) -> dict[str, str]:
        return {key: data["name"] for key, data in reversed(self._pending_contacts.items())}

    def add_pending_contact(self, public_key: str) -> bool:
        """Approve only adverts we have already received from the verified handler."""
        data = self._pending_contacts.get(public_key)
        if data is None:
            return False
        self._process_advert_event(data, approved=True)
        return self._peer_name_for_key(public_key) is not None

    def _hold_contact(self, key: str, name: str, data: MeshEventDict) -> None:
        # Bound untrusted key churn independently of the saved peer table.
        self._pending_contacts.pop(key, None)
        if len(self._pending_contacts) >= MAX_PENDING_CONTACTS:
            del self._pending_contacts[next(iter(self._pending_contacts))]
        self._pending_contacts[key] = {**data, "name": name}

    def _make_room_for_peer(self) -> bool:
        """Keep the peer list bounded, like firmware's fixed contact table.

        Valid keys cost nothing to generate, so signed adverts from throwaway
        keys could otherwise grow the list (and the database) without limit,
        and every inbound DM is tried against each contact sharing its 1-byte
        hash.  The least recently heard peer goes first; favourites, peers with
        a DM thread and logged-in repeaters are kept.
        """
        if len(self._peers) < MAX_PEERS:
            return True
        if not self._settings.replace_oldest_contact:
            return False
        dm_peers = {c.peer_name for c in self._channels.values() if c.kind == "dm"}
        candidates = [
            (name, peer)
            for name, peer in self._peers.items()
            if not peer.is_favorite and name not in dm_peers and name not in self._repeater_sessions
        ]
        if not candidates:
            return False
        name, peer = min(
            candidates,
            key=lambda item: item[1].last_advert_time or datetime.min.replace(tzinfo=UTC),
        )
        del self._peers[name]
        self._peer_store.remove(peer.peer_id)
        if peer.public_key:
            self._advert_timestamps.pop(peer.public_key, None)
            if self._connected:
                self._session.contact_book.remove_key(peer.public_key)
        return True

    def _rename_peer(self, old: str, new: str) -> None:
        """Move a peer and everything keyed by its name (contact, login session)
        to a new name and relabel its DM thread; the peer_id, and so the DB row,
        favourite and history, stay the same, and the DM thread and a saved
        password are bound to the key."""
        if new in self._peers:  # _claim_name picks a free name
            raise ValueError(f"cannot rename {old!r}: {new!r} is another peer")
        peer = self._peers.pop(old)
        peer.display_name = new
        self._peers[new] = peer
        self._peer_store.add_or_update(peer)
        if self._connected:  # the contact book exists only on a live session
            contact = self._session.contact_book.get_by_name(old)
            if contact is not None:
                contact.name = new
        if old in self._repeater_sessions:
            self._repeater_sessions[new] = self._repeater_sessions.pop(old)
        for channel in self._channels.values():
            if channel.kind == "dm" and channel.peer_name == old:
                channel.peer_name = new
                if channel.display_name == old:
                    channel.display_name = new
                self._channel_store.add_or_update(channel)

    def poll_events(self, limit: int = 50) -> list[MeshEventDict]:
        events: list[MeshEventDict] = []
        try:
            drained = self._session.drain_events(max_items=limit)
            if isinstance(drained, list):
                events.extend(drained)
        except (RuntimeError, OSError) as exc:
            logger.debug("drain_events error: %s", exc)
        while self._event_buffer:  # popleft is atomic; extend()+clear() lost appends
            events.append(self._event_buffer.popleft())

        # Enrich packet events with sender names before processing/persisting
        self._enrich_sender_names(events)

        for event in events:
            # Without a waiter a late CLI reply arrives as a text message.
            # Sanitize it before the event reaches history or the Analyzer.
            data = event.get("data")
            if isinstance(data, dict) and data.get("txt_type") == TXT_TYPE_CLI_DATA:
                for key in ("message_text", "payload_text", "text"):
                    if data.get(key):
                        reply = strip_cli_tag(str(data[key]))
                        shown = history_reply("", reply)
                        if shown != reply or shown == "***":
                            data[key] = shown
            self._append_history(event)
            # One bad event (a sqlite3.Error from a locked or full database, a
            # malformed field) must not take the rest of the batch with it:
            # those events were already drained and would be lost, messages too.
            try:
                self._process_event_for_peers(event)
                # Persist packet events to state storage.  Only "packet": every
                # frame also arrives as "raw_packet", which the analyzer ignores,
                # so storing both halved the kept history and doubled the writes.
                if event.get("type") == EventType.PACKET:
                    self._packet_store.append(event)
            except Exception:  # noqa: BLE001
                logger.exception("could not process %s event", event.get("type"))

        # Every event here was drained and processed: hand all of them to the
        # UI (``limit`` only bounds the drain), or a burst loses its oldest ones.
        return events

    def _build_peer_lookup(self) -> dict[str, str]:
        """Build a reverse lookup from peer_id/pubkey to display_name."""
        lookup: dict[str, str] = {}
        for peer in self._peers.values():
            if peer.peer_id:
                lookup[peer.peer_id] = peer.display_name
            if peer.public_key:
                lookup[peer.public_key] = peer.display_name
                # Also index by truncated key (sender_id is often first 16 hex chars)
                if len(peer.public_key) > 16:
                    lookup[peer.public_key[:16]] = peer.display_name
        return lookup

    def _enrich_sender_names(self, events: list[MeshEventDict]) -> None:
        """Best-effort enrichment of packet events for the analyzer display.

        openhop_core's raw packet callback fires *before* handler processing, so
        ``packet`` events often lack sender_name (and GRP_TXT/TXT_MSG lack
        channel_name / payload_text).  We try two strategies:

        1. Peer-registry lookup — matches sender_id / sender_pubkey to a
           known peer display name.
        2. Handler-event correlation — when a handler event
           (mesh.channel.message.new / mesh.message.new) arrives (possibly in
           a later poll batch), we propagate its fields back to the packet
           event.  The unenriched queues persist across batches so the
           correlation works even when the handler event is drained separately.

        This is best-effort for display only — message routing uses handler
        events directly (see _process_event_for_peers).
        """
        peer_lookup = self._build_peer_lookup()

        for event in events:
            event_type = event.get("type", "")
            data = event.get("data")
            if not isinstance(data, dict):
                continue

            if event_type in (EventType.PACKET, EventType.RAW_PACKET):
                if not data.get("sender_name"):
                    resolved = self._resolve_sender_from_peers(data, peer_lookup)
                    if resolved:
                        data["sender_name"] = resolved

                # Only queue "packet" events (not "raw_packet") for handler
                # correlation — both are emitted per packet, but we only need
                # one enriched copy.
                if event_type == EventType.PACKET:
                    payload_type = data.get("payload_type_name", "")
                    if payload_type == PayloadType.GRP_TXT:
                        self._unenriched_grp.append(data)
                    elif payload_type == PayloadType.TXT_MSG:
                        self._unenriched_txt.append(data)

            elif event_type == EventType.MESH_CHANNEL_MESSAGE_NEW:
                target = _take_matching_packet(self._unenriched_grp, data)
                if target is not None:
                    updates: dict[str, str] = {}
                    sender = data.get("sender_name") or data.get("peer_name")
                    if sender and not target.get("sender_name"):
                        target["sender_name"] = repair_utf8(str(sender))
                        updates["sender_name"] = target["sender_name"]
                    channel = data.get("channel_name")
                    if channel:
                        target["channel_name"] = str(channel)
                        updates["channel_name"] = target["channel_name"]
                    msg_text = data.get("message_text")
                    if msg_text and not target.get("payload_text"):
                        target["payload_text"] = str(msg_text)
                        updates["payload_text"] = target["payload_text"]
                    if updates:
                        packet_hash = target.get("packet_hash")
                        if packet_hash:
                            self._packet_store.update_by_hash(packet_hash, updates)
                    _propagate_routing_fields(target, data)

            elif event_type == EventType.MESH_MESSAGE_NEW:
                target = _take_matching_packet(self._unenriched_txt, data)
                if target is not None:
                    sender = data.get("sender_name") or data.get("peer_name")
                    if sender:
                        target["sender_name"] = repair_utf8(str(sender))
                        packet_hash = target.get("packet_hash")
                        if packet_hash:
                            self._packet_store.update_by_hash(
                                packet_hash, {"sender_name": target["sender_name"]}
                            )
                    _propagate_routing_fields(target, data)

    def _enrich_stored_sender_names(self, events: list[MeshEventDict]) -> None:
        """Enrich stored packet events with sender names from the peer registry."""
        peer_lookup = self._build_peer_lookup()
        for event in events:
            data = event.get("data")
            if isinstance(data, dict) and not data.get("sender_name"):
                resolved = self._resolve_sender_from_peers(data, peer_lookup)
                if resolved:
                    data["sender_name"] = resolved

    @staticmethod
    def _resolve_sender_from_peers(data: dict, peer_lookup: dict[str, str]) -> str | None:
        """Try to resolve sender_name from peer lookup using sender_id or sender_pubkey."""
        sender_id = data.get("sender_id")
        if sender_id and sender_id in peer_lookup:
            return peer_lookup[sender_id]
        sender_pubkey = data.get("sender_pubkey")
        if sender_pubkey and sender_pubkey in peer_lookup:
            return peer_lookup[sender_pubkey]
        return None

    def _process_event_for_peers(self, event: MeshEventDict) -> None:
        """Extract peer info from events and update the peers list."""
        event_type = event.get("type", "")
        data = event.get("data")
        if not isinstance(data, dict):
            return

        # raw_packet events are for the analyzer only — skip peer/message processing
        # to avoid double-processing (each packet produces both "packet" and "raw_packet").
        if event_type == EventType.RAW_PACKET:
            return

        # Peers come only from adverts openhop_core has verified (signature,
        # dedupe, own-advert filter) and published as mesh.network.node_discovered,
        # plus the app's own discovery results.  Raw "packet" ADVERT events arrive
        # before any of that: a forged or replayed advert used to rewrite a
        # contact's key, route, position or name.
        if event_type in (
            EventType.CONTACT_RECEIVED,
            EventType.ADVERT_RECEIVED,
            EventType.MESH_CONTACT_NEW,
            EventType.MESH_NODE_DISCOVERED,
        ):
            self._process_advert_event(data)

        # Check for incoming messages.
        # For encrypted types (GRP_TXT, TXT_MSG) the "packet" event arrives
        # before decryption — it has no usable text or channel info.  Only the
        # handler events (mesh.channel.message.new / mesh.message.new) carry
        # the decrypted content, so we route messages exclusively from those.
        if event_type in (EventType.MESH_CHANNEL_MESSAGE_NEW, EventType.MESH_MESSAGE_NEW):
            self._process_message_event(data, event_type=event_type)

    def _process_advert_event(self, data: MeshEventDict, *, approved: bool = False) -> None:
        """Process an advert event and update or create peer."""
        peer_name = (
            data.get("sender_name")
            or data.get("advert_name")
            or data.get("peer_name")
            or data.get("name")
        )
        if not peer_name:
            return
        peer_name = repair_utf8(str(peer_name))

        public_key = data.get("sender_pubkey") or data.get("public_key")
        # node_discovered carries no sender_id; use the same key prefix that
        # packet events call sender_id, so a peer keeps one row and id.
        peer_id = (
            data.get("sender_id")
            or data.get("peer_id")
            or (public_key[:16] if public_key else None)
        )

        # Skip our own advert reflected back through a repeater.
        self_pubkey = self.get_self_public_key()
        if self_pubkey and public_key and self_pubkey.lower() == public_key.lower():
            return

        path_hops = data.get("path_hops") or hops_from_path(
            data.get("inbound_path"), data.get("path_len_encoded")
        )
        rssi_raw = data.get("rssi")
        snr_raw = data.get("snr")

        # Convert to typed values
        rssi: int | None = int(rssi_raw) if rssi_raw is not None else None
        snr: float | None = float(snr_raw) if snr_raw is not None else None

        # Extract GPS coordinates from ADVERT (packet events use advert_lat/lon,
        # NODE_DISCOVERED events use lat/lon).
        advert_lat_raw = (
            data.get("advert_lat") if data.get("advert_lat") is not None else data.get("lat")
        )
        advert_lon_raw = (
            data.get("advert_lon") if data.get("advert_lon") is not None else data.get("lon")
        )
        advert_lat: float | None = float(advert_lat_raw) if advert_lat_raw is not None else None
        advert_lon: float | None = float(advert_lon_raw) if advert_lon_raw is not None else None
        has_location = (
            advert_lat is not None
            and advert_lon is not None
            and (advert_lat != 0.0 or advert_lon != 0.0)
        )

        signal = rssi_to_signal_percent(rssi) if rssi is not None else None

        # Determine repeater status from advert_type (lower nibble of ADVERT flags byte).
        # ADV_TYPE_REPEATER = 2 per openhop_core.
        advert_type = int(data.get("advert_type") or data.get("contact_type") or 0)
        is_repeater = advert_type == 2

        # The signed timestamp protects both saved contacts and pending candidates.
        advert_ts = data.get("advert_timestamp")
        if public_key:
            public_key = public_key.lower()
            pending = self._pending_contacts.get(public_key)
            if advert_ts is not None:
                if advert_ts <= self._advert_timestamps.get(public_key, -1):
                    return
                if pending and advert_ts < (pending.get("advert_timestamp") or 0):
                    return
            # An existing key may rename itself even in manual mode. A new
            # key claiming a saved name must still pass the admission policy.
            if (
                not approved
                and not data.get("direct_route")
                and not self._settings.should_auto_add(advert_type, len(path_hops))
                and not self._peer_name_for_key(public_key)
            ):
                self._hold_contact(public_key, peer_name, data)
                return
            peer_name = self._claim_name(public_key, peer_name)
        elif peer_name not in self._peers and not self._settings.should_auto_add(
            advert_type, len(path_hops)
        ):
            return

        if peer_name not in self._peers and not self._make_room_for_peer():
            if public_key and not data.get("direct_route"):
                self._hold_contact(public_key, peer_name, data)
            return

        # Routes are not taken from adverts.  An advert's path lists the hops
        # from the advertiser to us, but a direct send consumes path[0] as the
        # next hop, so that list points the wrong way; and every copy of an
        # advert overwrote the route openhop_core had learned from a PATH
        # return.  Unknown routes flood (out_path_len -1) and openhop_core learns
        # the real route from the reply.  The only route set here is the
        # zero-hop one of a node that answered our own discover request.
        inbound_path: bytes | None = None
        path_len_encoded: int | None = None
        if data.get("direct_route"):
            inbound_path, path_len_encoded = b"", 0

        if peer_name in self._peers:
            self._update_existing_peer(
                peer_name,
                signal,
                path_hops,
                rssi,
                snr,
                public_key,
                has_location,
                advert_lat,
                advert_lon,
                is_repeater,
                inbound_path=inbound_path,
                path_len_encoded=path_len_encoded,
            )
        else:
            self._create_new_peer(
                peer_name,
                peer_id,
                signal,
                public_key,
                path_hops,
                is_repeater,
                rssi,
                snr,
                has_location,
                advert_lat,
                advert_lon,
                inbound_path=inbound_path,
                path_len_encoded=path_len_encoded,
            )

        if public_key:
            self._pending_contacts.pop(public_key, None)
            if advert_ts is not None:
                self._advert_timestamps[public_key] = advert_ts

    def _update_existing_peer(
        self,
        peer_name: str,
        signal: int | None,
        path_hops: list[str],
        rssi: int | None,
        snr: float | None,
        public_key: str | None,
        has_location: bool,
        advert_lat: float | None,
        advert_lon: float | None,
        is_repeater: bool = False,
        inbound_path: bytes | None = None,
        path_len_encoded: int | None = None,
    ) -> None:
        """Update an existing peer with new advert data."""
        existing = self._peers[peer_name]
        if public_key and existing.public_key and existing.public_key.lower() != public_key.lower():
            # _claim_name gives another key's advert a name of its own
            raise ValueError(f"peer {peer_name!r} belongs to another key")
        existing.signal_quality = signal if signal is not None else existing.signal_quality
        existing.last_advert_time = datetime.now(UTC)
        existing.last_path = path_hops if path_hops else existing.last_path
        existing.rssi = rssi if rssi is not None else existing.rssi
        existing.snr = snr if snr is not None else existing.snr
        existing.is_repeater = is_repeater
        if public_key:
            existing.public_key = public_key
            self._sync_contact_to_book(
                peer_name, public_key, inbound_path=inbound_path, path_len_encoded=path_len_encoded
            )
        if has_location and advert_lat is not None and advert_lon is not None:
            existing.latitude = advert_lat
            existing.longitude = advert_lon
            existing.location_updated = datetime.now(UTC)
        self._peer_store.add_or_update(existing)

    def _create_new_peer(
        self,
        peer_name: str,
        peer_id: str | None,
        signal: int | None,
        public_key: str | None,
        path_hops: list[str],
        is_repeater: bool,
        rssi: int | None,
        snr: float | None,
        has_location: bool,
        advert_lat: float | None,
        advert_lon: float | None,
        inbound_path: bytes | None = None,
        path_len_encoded: int | None = None,
    ) -> None:
        """Create a new peer from advert data."""
        peer = Peer(
            peer_id=peer_id or peer_name,
            display_name=peer_name,
            signal_quality=signal,
            public_key=public_key,
            last_advert_time=datetime.now(UTC),
            last_path=path_hops,
            is_repeater=is_repeater,
            rssi=rssi,
            snr=snr,
            latitude=advert_lat if has_location else None,
            longitude=advert_lon if has_location else None,
            location_updated=datetime.now(UTC) if has_location else None,
        )
        self._peers[peer_name] = peer
        self._peer_store.add_or_update(peer)
        if public_key:
            self._sync_contact_to_book(
                peer_name, public_key, inbound_path=inbound_path, path_len_encoded=path_len_encoded
            )

    def _process_message_event(self, data: MeshEventDict, event_type: str = "") -> None:
        """Process an incoming message event."""
        sender_name = repair_utf8(
            str(data.get("sender_name") or data.get("peer_name") or "Unknown")
        )
        message_text = (
            data.get("payload_text") or data.get("message_text") or data.get("text") or ""
        )
        if not message_text:
            return

        # Direct messages (TXT_MSG) have no channel_name — route to a per-contact channel.
        # Detect via: payload_type_name, EventService event type, or absence of channel_name.
        payload_type_name = data.get("payload_type_name", "")
        is_direct = (
            payload_type_name == PayloadType.TXT_MSG
            or event_type == EventType.MESH_MESSAGE_NEW
            or not data.get("channel_name")
        )
        if is_direct:
            channel_name = self._dm_thread_id(sender_name, data.get("contact_pubkey"))
        else:
            channel_name = data["channel_name"].lower()
        if not is_direct and is_dm_channel_id(channel_name):
            # Only a secret stored before such names were refused can name one.
            logger.warning("Dropping a group message for reserved channel %r", channel_name)
            return
        # Preserve the original-case sender name so we can resolve contacts later.
        peer_display_name = sender_name if is_direct else None

        txt_type = data.get("txt_type") if is_direct else None
        if txt_type == TXT_TYPE_CLI_DATA:
            # A repeater's CLI reply that arrived after its command timed out
            # (in-time replies are caught by the command waiter).  It is not a
            # chat message: hand it to the Admin console instead of a DM thread.
            self._append_event(
                {
                    "type": EventType.REPEATER_COMMAND_RESPONSE,
                    "data": {
                        "peer_name": sender_name,
                        "late": True,
                        "response_text": strip_cli_tag(message_text),
                    },
                }
            )
            return
        author = sender_name
        if txt_type == TXT_TYPE_SIGNED_PLAIN:
            # A room server relays posts signed with the author's 4-byte key
            # prefix: show who wrote it, not the room, in the room's thread.
            author = self._name_for_key_prefix(str(data.get("sender_prefix") or ""))

        # Deduplicate by message_id — handles radio retransmissions of the
        # same packet.  Group messages carry the packet hash.  For DMs,
        # openhop_core's id hashes the sender timestamp rounded down to 1000 s
        # with Python's per-process hash(), so two identical DMs ("ok") within
        # ~16 minutes collapsed into one; key DMs on the exact timestamp instead
        # (a retry repeats the timestamp and text, a new message doesn't).
        msg_id = (
            (dm_message_id(data) if is_direct else None) or data.get("message_id") or str(uuid4())
        )
        existing_ids = {m.message_id for m in self._messages[-100:]}
        if msg_id in existing_ids:
            return

        snr = data.get("snr")
        rssi = data.get("rssi")
        path_len = hop_count(data.get("path_len"))
        path_hops = data.get("path_hops", [])
        message = Message(
            message_id=msg_id,
            sender_id=author,
            body=message_text,
            channel_id=channel_name,
            created_at=datetime.now(UTC),
            is_outgoing=False,
            packet_data=data.get("packet_data"),
            path_len=path_len,
            path_hops=list(path_hops) if path_hops else [],
            snr=float(snr) if snr is not None else None,
            rssi=int(rssi) if rssi is not None else None,
        )
        self._remember_message(message)

        # Ensure channel exists
        if channel_name not in self._channels:
            display = sender_name if is_direct else f"#{channel_name}"
            channel = Channel(
                channel_id=channel_name,
                display_name=display,
                unread_count=1,
                peer_name=peer_display_name,
                kind="dm" if is_direct else "group",
            )
            self._channels[channel_name] = channel
            self._channel_store.add_or_update(channel)
        else:
            self._channels[channel_name].unread_count += 1
            self._channel_store.add_or_update(self._channels[channel_name])

    def list_recent_events(self, limit: int = 50) -> list[MeshEventDict]:
        if limit <= 0:
            return []
        return self._event_history[-limit:]

    def list_stored_packets(self, limit: int = 100) -> list[MeshEventDict]:
        """Return packets from persistent storage."""
        packets = self._packet_store.get_recent(limit)
        self._enrich_stored_sender_names(packets)
        return packets

    def flush_stores(self) -> None:
        """Flush any dirty stores to disk."""
        self._packet_store.flush_if_dirty()
        self._message_store.flush_if_dirty()
        self._peer_store.flush_if_dirty()
        self._channel_store.flush_if_dirty()

    def get_stored_packet_count(self) -> int:
        """Return the number of packets in persistent storage."""
        return len(self._packet_store)

    def get_settings(self) -> MeshcoreSettings:
        return self._settings.clone()

    def update_settings(self, settings: MeshcoreSettings) -> None:
        updated = settings.clone()
        gps_device_changed = updated.gps_device != self._settings.gps_device
        self._settings = updated
        self._settings_store.save(updated)
        self._config = runtime_config_from_settings(self._settings)

        # Rebuild the GPS provider if the device path changed, so the setting
        # takes effect without an app restart. A provider injected by a test or
        # mock is left alone.
        if gps_device_changed and not self._gps_provider_injected:
            self._gps_provider.stop()
            self._gps_provider = create_gps_provider(serial_port=updated.gps_device)
            if self._connected:
                self._gps_provider.start()

        # Prepare a fresh session so the next connect() picks up new config,
        # but do NOT restart the radio here — the user must restart the app
        # for radio-parameter changes to take effect.
        if not self._connected:
            old, self._session = self._session, self._new_session()
            old.close()

        self._append_event(
            {"type": EventType.SETTINGS_UPDATED, "data": {"node_name": updated.node_name}}
        )

    def _resolve_position(self) -> tuple[float, float] | None:
        """Live GPS first, then settings fixed position as fallback."""
        loc = self._gps_provider.get_location()
        if loc and valid_coordinates(loc[0], loc[1]):
            return loc
        lat, lon = self._settings.latitude, self._settings.longitude
        if valid_coordinates(lat, lon):
            return (lat, lon)
        return None

    def get_map_view(self) -> tuple[float, float, float] | None:
        return decode_view(self._settings_store.load_value(MAP_VIEW_KEY))

    def save_map_view(self, lat: float, lon: float, zoom: float) -> None:
        self._settings_store.save_value(MAP_VIEW_KEY, encode_view(lat, lon, zoom))

    def get_device_location(self) -> tuple[float, float] | None:
        """The map may use position regardless of advert or telemetry permissions."""
        return self._resolve_position()

    def _on_radio_error(self, message: str) -> None:
        """Callback from RadioErrorHandler — emit as a UI event."""
        self._append_event({"type": EventType.RADIO_ERROR, "data": {"message": message}})

    def is_mock_mode(self) -> bool:
        return False

    def cycle_mock_gps(self) -> bool:
        """Cycle to next mock GPS position. Returns True if successful."""
        return False

    def poll_gps(self) -> bool:
        """Poll GPS for new data. Call periodically from UI."""
        return self._gps_provider.poll()

    def get_gps_error(self) -> str | None:
        """Get the last GPS error message, if any."""
        return self._gps_provider.get_last_error()

    def has_gps_fix(self) -> bool:
        """Return True if GPS has acquired a satellite fix."""
        return self._gps_provider.has_fix()

    def get_gps_state(self) -> GpsState:
        """From the provider's state and where the position comes from.

        Neither the location (it may be the fixed position from Settings) nor
        the error text (the serial provider reports waiting for a fix as one)
        says on its own whether a receiver is there."""
        available = self._gps_provider.is_available()
        loc = self._gps_provider.get_location()
        live = loc is not None and valid_coordinates(loc[0], loc[1])
        configured = valid_coordinates(self._settings.latitude, self._settings.longitude)
        return GpsState(
            available=available,
            # never a fix from a receiver that is gone
            fix=available and live and self._gps_provider.has_fix(),
            manual=not live and configured,
            satellites_in_view=self._gps_provider.get_satellites_in_view() if available else None,
        )

    def set_favorite(self, peer_id: str, favorite: bool) -> None:
        """Toggle the favorite flag on a peer."""
        for peer in self._peers.values():
            if peer.peer_id == peer_id:
                peer.is_favorite = favorite
                self._peer_store.set_favorite(peer_id, favorite)
                return

    def get_self_public_key(self) -> str | None:
        """Return this node's public key as a hex string, or None if unavailable."""
        return self._session.get_public_key()

    def request_telemetry(self, peer_name: str) -> dict:
        """Request telemetry data from a remote peer."""
        if not self._connected:
            self.connect()
        result = self._run_async(
            self._session.send_telemetry_request(peer_name, timeout=10.0),
            timeout=15.0,
        )
        self._append_event(
            {
                "type": EventType.TELEMETRY_RECEIVED,
                "data": {"peer_name": peer_name, "telemetry": result},
            }
        )
        return result  # type: ignore[return-value]

    # -- Repeater admin --------------------------------------------------------

    def login_to_repeater(
        self, peer_name: str, password: str, *, save_password: bool = False
    ) -> dict:
        if not self._connected:
            self.connect()
        result = self._run_async(
            self._session.send_repeater_login(peer_name, password),
            timeout=30.0,
        )
        if result.get("success"):
            state = RepeaterLoginState(
                peer_name=peer_name,
                is_admin=result.get("is_admin", False),
                is_guest=password == "",
                keep_alive_interval=result.get("keep_alive_interval", 0),
                acl_permissions=result.get("acl_permissions", 0),
                firmware_ver_level=result.get("firmware_ver_level"),
            )
            self._repeater_sessions[peer_name] = state
            key = self._repeater_key(peer_name)
            if save_password and key:
                self._repeater_password_store.save_password(key, password)
        self._append_event(
            {
                "type": EventType.REPEATER_LOGIN,
                "data": {
                    "peer_name": peer_name,
                    "success": result.get("success"),
                    "is_admin": result.get("is_admin", False),
                },
            }
        )
        return result

    def guest_login_to_repeater(self, peer_name: str) -> dict:
        return self.login_to_repeater(peer_name, password="")

    def logout_from_repeater(self, peer_name: str) -> None:
        if self._connected:
            try:
                self._run_async(self._session.send_repeater_logout(peer_name), timeout=5.0)
            except (RuntimeError, TimeoutError):
                pass
        self._repeater_sessions.pop(peer_name, None)
        self._append_event({"type": EventType.REPEATER_LOGOUT, "data": {"peer_name": peer_name}})

    def send_repeater_command(self, peer_name: str, command: str) -> dict:
        shown_command = mask_command(command)
        login = self.get_repeater_login_state(peer_name)
        if login is None:
            # e.g. a disconnect ended the login while Settings sent a batch:
            # connecting again here would send the rest without one.
            return {
                "success": False,
                "repeater": peer_name,
                "command": shown_command,
                "response_text": None,
                "reason": "Not logged in",
            }
        if not self._connected:
            self.connect()
        result = self._run_async(
            self._session.send_repeater_cli(peer_name, command),
            timeout=20.0,
        )
        assert isinstance(result, dict)
        stray = list(result.get("stray_replies", ()))
        # Only repeat recognized read-only commands. A timed-out write may
        # already have taken effect. Each send allocates a new timestamp and tag.
        if (
            result.get("reason") == "Command response timeout"
            and re.fullmatch(r"ver|clock|get [a-zA-Z0-9_.-]+", command.strip())
            and self.get_repeater_login_state(peer_name) is login
        ):
            logger.debug("No reply to tagged read; retrying once under the same login")
            result = self._run_async(
                self._session.send_repeater_cli(peer_name, command), timeout=20.0
            )
            assert isinstance(result, dict)
            stray.extend(result.get("stray_replies", ()))
        # A refusal can contain the proposed password. Keep explicit reads
        # available to the caller, but never put their values into history.
        if result.get("response_text"):
            result["response_text"] = mask_password_error(result["response_text"])
        shown_reply = history_reply(command, result.get("response_text"))
        if "command" in result:
            result["command"] = shown_command
        if stray:
            stray = [history_reply("", text) for text in stray]
            result["stray_replies"] = stray
        for text in stray:
            # replies to earlier commands that came in while this one waited
            self._append_event(
                {
                    "type": EventType.REPEATER_COMMAND_RESPONSE,
                    "data": {"peer_name": peer_name, "late": True, "response_text": text},
                }
            )
        self._append_event(
            {
                "type": EventType.REPEATER_COMMAND_RESPONSE,
                "data": {
                    "peer_name": peer_name,
                    "command": shown_command,
                    "success": result.get("success"),
                    "response_text": shown_reply,
                },
            }
        )
        return result

    # --- remote repeater management (binary requests; needs a login) -------

    def _repeater_request(self, peer_name: str, req_type: int, data: bytes = b"") -> bytes | None:
        if peer_name not in self._repeater_sessions:
            return None  # the repeater answers only a logged-in client
        if not self._connected:
            self.connect()
        return self._run_async(
            self._session.repeater_request(peer_name, req_type, data), timeout=15.0
        )

    def get_repeater_status(self, peer_name: str) -> dict | None:
        """The repeater's counters: battery, uptime, airtime, noise floor, packets."""
        from openhop_core.companion.binary_parsing import parse_binary_response
        from openhop_core.companion.constants import BinaryReqType

        login = self.get_repeater_login_state(peer_name)
        data = self._repeater_request(peer_name, BinaryReqType.STATUS)
        if data is None and login is not None and self.get_repeater_login_state(peer_name) is login:
            logger.debug("No status reply; retrying once under the same login")
            data = self._repeater_request(peer_name, BinaryReqType.STATUS)
        if data is None:
            return None
        key_prefix = self._repeater_key(peer_name)[:12] or "000000000000"
        return parse_binary_response(BinaryReqType.STATUS, data, pubkey_prefix=key_prefix)

    def get_repeater_owner_info(self, peer_name: str) -> dict | None:
        """Firmware version, node name and owner info."""
        from openhop_core.companion.constants import BinaryReqType

        login = self.get_repeater_login_state(peer_name)
        data = self._repeater_request(peer_name, BinaryReqType.OWNER_INFO)
        if data is None:
            # Older firmware can answer the console even without OWNER_INFO.
            if login is None or not login.is_admin:
                return None
            from meshcore_console.meshcore.repeater_settings import parse_get_reply

            info = {"version": "", "name": peer_name, "owner_info": ""}
            for field, command in (("version", "ver"), ("owner_info", "get owner.info")):
                if self.get_repeater_login_state(peer_name) is not login:
                    return None
                reply = self.send_repeater_command(peer_name, command)
                if reply.get("success"):
                    text = reply.get("response_text") or ""
                    value = text.strip() if field == "version" else parse_get_reply(text)
                    if isinstance(value, str):
                        info[field] = value
            return info if info["version"] or info["owner_info"] else None
        # the reply ends in the zero padding of its last AES block
        text = data.rstrip(b"\x00").decode("utf-8", "replace")
        version, name, owner = (text.split("\n", 2) + ["", ""])[:3]
        return {"version": version.strip(), "name": name.strip(), "owner_info": owner.strip()}

    def get_repeater_neighbours(self, peer_name: str) -> list[dict] | None:
        """Every neighbour the repeater has heard, newest first, fetched page by
        page (one reply holds at most 11 entries with 6-byte key prefixes)."""
        from openhop_core.companion.binary_parsing import parse_binary_response
        from openhop_core.companion.constants import BinaryReqType

        neighbours: list[dict] = []
        offset = 0
        for _ in range(NEIGHBOUR_PAGES_MAX):
            request = bytes([0, NEIGHBOURS_PER_PAGE]) + offset.to_bytes(2, "little")
            request += bytes([0, NEIGHBOUR_KEY_PREFIX]) + secrets.token_bytes(4)
            data = self._repeater_request(peer_name, BinaryReqType.NEIGHBOURS, request)
            if data is None:
                return neighbours or None
            page = parse_binary_response(
                BinaryReqType.NEIGHBOURS,
                data,
                context={"pubkey_prefix_length": NEIGHBOUR_KEY_PREFIX},
            )
            neighbours.extend(page.get("neighbours", []))
            offset += page.get("results_count", 0)
            if not page.get("results_count") or offset >= page.get("neighbours_count", 0):
                break
        return neighbours

    def get_repeater_access_list(self, peer_name: str) -> list[dict] | None:
        """Who may log in, by 6-byte key prefix and role (admin login only)."""
        from openhop_core.companion.binary_parsing import parse_binary_response
        from openhop_core.companion.constants import BinaryReqType

        data = self._repeater_request(peer_name, BinaryReqType.ACL, b"\x00\x00")
        if data is None:
            return None
        entries = parse_binary_response(BinaryReqType.ACL, data).get("acl", [])
        return [{"key": e["key"], "role": ACL_ROLES.get(e["perm"] & 3, "guest")} for e in entries]

    def get_repeater_login_state(self, peer_name: str) -> RepeaterLoginState | None:
        return self._repeater_sessions.get(peer_name)

    def list_logged_in_repeaters(self) -> list[str]:
        return list(self._repeater_sessions.keys())

    def _repeater_key(self, peer_name: str) -> str:
        """The key of the peer holding ``peer_name`` now ("" if none).  Saved
        passwords are looked up by it, so a password never follows a name to
        another key."""
        peer = self._peers.get(peer_name)
        return (peer.public_key or "") if peer else ""

    def get_saved_repeater_password(self, peer_name: str) -> str | None:
        key = self._repeater_key(peer_name)
        return self._repeater_password_store.get_password(key) if key else None

    def delete_saved_repeater_password(self, peer_name: str) -> None:
        key = self._repeater_key(peer_name)
        if key:
            self._repeater_password_store.delete_password(key)

    def _get_local_telemetry(self) -> dict:
        """Apply the live sensor permissions before sampling any location."""
        settings = self._settings
        if not settings.allow_telemetry:
            return {"allow": False}
        location = settings.telemetry_location
        pos = self._resolve_position() if location in ("favorites", "all") else None
        return {
            "allow": True,
            "favorites_only": settings.telemetry_favorites_only,
            "location_access": location,
            "lat": pos[0] if pos else None,
            "lon": pos[1] if pos else None,
            "voltage": self._read_battery_voltage(),
        }

    def _is_peer_favorite(self, public_key_hex: str) -> bool:
        key_lower = public_key_hex.lower()
        return any(
            peer.is_favorite
            for peer in self._peers.values()
            if peer.public_key and peer.public_key.lower() == key_lower
        )

    @staticmethod
    def _read_battery_voltage() -> float | None:
        try:
            with open("/sys/class/power_supply/axp20x-battery/voltage_now") as f:
                return int(f.read().strip()) / 1_000_000
        except (FileNotFoundError, ValueError, OSError):
            return None

    def _seed_contact_book(self) -> None:
        """Populate the session's contact book with known peers that have public keys.

        Routes start unknown (DMs flood, openhop_core learns the route from the
        PATH return).  They used to be rebuilt from each peer's stored last
        path, which is the inbound path of an advert: the reverse of a usable
        route, and possibly stale.
        """
        book = self._session.contact_book
        for peer in self._peers.values():
            if peer.public_key:
                book.add_contact({"name": peer.display_name, "public_key": peer.public_key})

    def _sync_contact_to_book(
        self,
        name: str,
        public_key: str,
        inbound_path: bytes | None = None,
        path_len_encoded: int | None = None,
    ) -> None:
        """Add or update a single contact in the session's contact book."""
        if not self._connected:
            return
        book = self._session.contact_book
        book.add_contact({"name": name, "public_key": public_key})
        if path_len_encoded is not None:
            contact = book.get_by_name(name)
            if contact is not None:
                contact.out_path = list(inbound_path or b"")
                contact.out_path_len = path_len_encoded

    def set_event_notify(self, notify_fn: Callable[[], None]) -> None:
        self._event_notify = notify_fn
        self._session.set_event_notify(notify_fn)

    def _append_event(self, event: MeshEventDict) -> None:
        # (history is recorded once, when poll_events() delivers the event)
        self._event_buffer.append(event)
        if self._event_notify is not None:
            try:
                self._event_notify()
            except Exception:  # noqa: BLE001
                pass

    def _append_history(self, event: MeshEventDict) -> None:
        self._event_history.append(event)
        if len(self._event_history) > 500:
            self._event_history = self._event_history[-500:]

    def _new_session(self) -> OpenHopCoreSession:
        runtime = runtime_config_from_settings(self._settings)
        session = OpenHopCoreSession(runtime)
        if self._event_notify is not None:
            session.set_event_notify(self._event_notify)
        return session
