"""Packet drill-down never infers a route from the message text or current radio settings."""

from types import SimpleNamespace

import pytest
from openhop_core.protocol.constants import PAYLOAD_TYPE_GRP_TXT, ROUTE_TYPE_FLOOD
from openhop_core.protocol.packet import Packet

from meshcore_console.core.models import Message
from meshcore_console.meshcore.db import _migrate, open_db
from meshcore_console.meshcore.event_bridge import attach_dispatcher_callbacks
from meshcore_console.meshcore.operations import send_group_text
from meshcore_console.meshcore.packet_codec import packet_to_dict
from meshcore_console.meshcore.packet_store import PacketStore
from meshcore_console.meshcore.region import apply_region_scope
from meshcore_console.meshcore.state_store import MessageStore
from meshcore_console.ui_gtk.views.analyzer import scope_text
from meshcore_console.ui_gtk.views.messages import message_packet


def group_packet():
    packet = Packet()
    packet.header = (PAYLOAD_TYPE_GRP_TXT << 2) | ROUTE_TYPE_FLOOD
    packet.payload = bytearray(range(40))
    packet.payload_len = len(packet.payload)
    packet.path_len = 0x82
    packet.path = bytearray.fromhex("112233DDEEFF")
    apply_region_scope(packet, "#local")
    return packet


async def test_packet_fields_survive_message_reload_and_packet_pruning(tmp_path):
    packet = group_packet()
    events = []
    dispatcher = SimpleNamespace()
    dispatcher.set_raw_packet_callback = lambda fn: setattr(dispatcher, "receive", fn)
    attach_dispatcher_callbacks(
        node=SimpleNamespace(dispatcher=dispatcher), emit=events.append, logger=lambda _: None
    )
    await dispatcher.receive(packet, packet.write_to())
    conn = open_db(str(tmp_path / "messages.db"))
    PacketStore(conn).append(events[0])
    store = MessageStore(conn)
    store.append(Message("dm_1", "Bob", "hello", packet_data=events[0]["data"]))
    PacketStore(conn).clear()
    record = message_packet(store.get_all()[0])
    assert record.payload_text == "hello"
    assert record.wire_hex == packet.write_to().hex()
    assert record.raw_hex == packet.get_payload().hex()
    assert record.path_hops == ["112233", "DDEEFF"]
    assert record.path_hash_size == 3
    service = SimpleNamespace(
        list_channels=lambda: [], get_settings=lambda: SimpleNamespace(flood_region="#local")
    )
    assert scope_text(record, service) == "#local (local match)"


@pytest.mark.parametrize("copies,match", [(0, False), (1, True), (2, False)])
def test_history_backfill_needs_unique_group_hash_and_route(tmp_path, copies, match):
    conn = open_db(str(tmp_path / "old.db"))
    data = packet_to_dict(group_packet())
    MessageStore(conn).append(
        Message(data["packet_hash"], "Bob", "hello", path_hops=data["path_hops"])
    )
    MessageStore(conn).append(Message("dm_1", "Bob", "hello"))
    for _ in range(copies):
        PacketStore(conn).append({"type": "packet", "data": data})
    conn.execute("ALTER TABLE messages DROP COLUMN packet_data")
    conn.execute("UPDATE schema_version SET version=11")
    conn.commit()
    _migrate(conn)
    saved, other = MessageStore(conn).get_all()
    assert (message_packet(saved) is not None) == match
    assert message_packet(other) is None


async def test_tx_uses_dispatched_frame_and_no_fake_signal(monkeypatch):
    from openhop_core.protocol.packet_builder import PacketBuilder

    p = group_packet()
    monkeypatch.setattr(PacketBuilder, "create_group_datagram", lambda **kw: p)

    async def send(packet, wait_for_ack):
        packet.path_len = 0x40
        packet.path = bytearray()
        return True

    node = SimpleNamespace(
        dispatcher=SimpleNamespace(send_packet=send),
        channel_db=SimpleNamespace(get_channels=lambda: []),
        identity=None,
        node_name="Ada",
    )
    result = await send_group_text(node=node, channel_name="local", message="hello")
    r = message_packet(
        Message("1", "Ada", "hello", is_outgoing=True, packet_data=result["packet_data"])
    )
    assert r.outgoing and r.path_hash_size == 2 and r.path_len == 0
    assert r.wire_hex == p.write_to().hex()
    assert r.snr is None and r.rssi is None
