from dataclasses import dataclass, field
from datetime import UTC, datetime


# DM threads live in their own channel-id namespace.  They used to share it with
# group channels (both were the lowercased name), so a DM from "Test" landed in
# #test and the reply was broadcast there, and "Message" on a node named
# "Public" posted to the Public channel.
DM_PREFIX = "dm:"


def dm_channel_id(peer_name: str, public_key: str | None = None) -> str:
    """The channel id of the DM thread with a peer.

    Keyed by the peer's public key, which stays with the peer through renames
    and is never shared (names were: "Bob" and "bob" had one thread); by the
    name only for a peer whose key is not known.
    """
    return DM_PREFIX + (public_key or peer_name).lower()


def is_dm_channel_id(channel_id: str) -> bool:
    """True for an id in the DM thread namespace; no group channel has one."""
    return channel_id.startswith(DM_PREFIX)


PUBLIC_KEY_HEX_LEN = 64  # a MeshCore node key: 32 bytes


def is_public_key(value: str | None) -> bool:
    return (
        value is not None
        and len(value) == PUBLIC_KEY_HEX_LEN
        and all(c in "0123456789abcdefABCDEF" for c in value)
    )


def dm_thread_key(channel_id: str) -> str | None:
    """The peer's public key a DM thread is bound to (``dm:<key>``), or None
    for a thread keyed by name (a peer whose key was not known)."""
    if not is_dm_channel_id(channel_id):
        return None
    rest = channel_id[len(DM_PREFIX) :].lower()
    if is_public_key(rest):
        return rest
    return None


@dataclass(slots=True)
class DeviceStatus:
    node_id: str
    connected: bool
    rssi: int | None = None
    battery_percent: int | None = None
    last_seen: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(slots=True)
class Peer:
    peer_id: str
    display_name: str
    signal_quality: int | None = None
    public_key: str | None = None  # Full 64-char hex public key
    last_advert_time: datetime | None = None
    last_path: list[str] = field(default_factory=list)  # Path hops as hex strings
    is_repeater: bool = False  # True if this is a network/repeater node
    rssi: int | None = None
    snr: float | None = None
    latitude: float | None = None
    longitude: float | None = None
    location_updated: datetime | None = None
    is_favorite: bool = False


@dataclass(frozen=True, slots=True)
class GpsState:
    """What the GPS is doing, as the map's status shows it.

    ``fix``: the receiver reports a usable current fix (and a position).
    ``available``: a receiver is configured and reachable; False when there
    is none, or it can't be opened or reached.
    ``manual``: the device position comes from the configured fixed
    location, not from the receiver.
    ``satellites_in_view``: latest reported count, or None without a recent report.
    """

    available: bool
    fix: bool
    manual: bool = False
    satellites_in_view: int | None = None


@dataclass(slots=True)
class Message:
    message_id: str
    sender_id: str
    body: str
    channel_id: str = "public"
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    is_outgoing: bool = False
    path_len: int = 0
    path_hops: list[str] = field(default_factory=list)
    snr: float | None = None
    rssi: int | None = None
    # Outgoing DMs: True once ACKed, False if no ACK came; None otherwise (not stored).
    delivered: bool | None = None
    # Packet fields captured before the rolling analyzer history expires.
    packet_data: dict | None = field(default=None, repr=False)


@dataclass(slots=True)
class RepeaterLoginState:
    peer_name: str
    is_admin: bool = False
    is_guest: bool = False
    keep_alive_interval: int = 0
    acl_permissions: int = 0
    firmware_ver_level: int | None = None
    logged_in_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(slots=True)
class Channel:
    channel_id: str
    display_name: str
    unread_count: int = 0
    peer_name: str | None = None  # Original-case peer name for DM channels
    kind: str = "group"  # "group" or "dm"
