"""Remote repeater management: binary requests and their replies."""

from __future__ import annotations

import asyncio
import struct

import pytest
from openhop_core.node.node import MeshNode
from openhop_core.protocol import CryptoUtils, Identity, Packet
from openhop_core.protocol.constants import PAYLOAD_TYPE_RESPONSE
from openhop_core.protocol.identity import LocalIdentity
from openhop_core.protocol.packet_builder import PacketBuilder

from meshcore_console.meshcore.config import runtime_config_from_settings
from meshcore_console.meshcore.contact_book import Contact
from meshcore_console.meshcore.db import open_db
from meshcore_console.meshcore.session import OpenHopCoreSession
from meshcore_console.meshcore.settings import MeshcoreSettings


class FakeRadio:
    def set_rx_callback(self, callback) -> None:
        self.callback = callback

    async def send(self, raw: bytes) -> dict:
        return {"ok": True}

    def get_last_rssi(self) -> int:
        return -50

    def get_last_snr(self) -> float:
        return 5.0


def neighbours_page(total: int, entries: list[tuple[bytes, int, int]]) -> bytes:
    """Firmware layout: total(2) + count(2) + [prefix(6) + secs_ago(4) + snr*4(1)]..."""
    body = b"".join(
        p + struct.pack("<I", secs) + struct.pack("<b", snr4) for p, secs, snr4 in entries
    )
    return struct.pack("<HH", total, len(entries)) + body


def test_session_gets_the_whole_reply_through_openhops_handler(monkeypatch) -> None:
    """A full neighbours page is 125 bytes: through openhop_core's parsed path
    it would be taken for a status reply and cut to 56."""
    session = OpenHopCoreSession(runtime_config_from_settings(MeshcoreSettings()))
    me, repeater = LocalIdentity(), LocalIdentity()
    node = MeshNode(FakeRadio(), me, config={"node": {"name": "me"}}, contacts=session.contact_book)
    session._node, session._identity = node, me
    node.dispatcher.protocol_response_handler.set_binary_response_callback(
        session._on_binary_response
    )
    session.contact_book.add_contact(
        Contact(
            name="Hilltop", public_key=repeater.get_public_key().hex(), out_path=[], out_path_len=0
        )
    )
    page = neighbours_page(11, [(bytes([i]) * 6, 30 * i, 4 * i) for i in range(11)])
    handler = node.dispatcher._handler_instances[PAYLOAD_TYPE_RESPONSE]
    secret = Identity(me.get_public_key()).calc_shared_secret(repeater.get_private_key())
    seen: list[int] = []

    async def send_packet(pkt, wait_for_ack=False, **_kw) -> bool:
        # what the repeater does: decrypt, reflect the timestamp as the tag, reply
        plain = CryptoUtils.mac_then_decrypt(secret[:16], secret, bytes(pkt.payload[2:]))
        seen.append(plain[4])
        reply = PacketBuilder.create_datagram(
            PAYLOAD_TYPE_RESPONSE, Identity(me.get_public_key()), repeater, secret, plain[:4] + page
        )
        received = Packet()
        received.read_from(reply.write_to())
        asyncio.get_running_loop().create_task(handler(received))
        return True

    monkeypatch.setattr(node.dispatcher, "send_packet", send_packet)

    data = asyncio.run(session.repeater_request("Hilltop", 0x06, b"\x00\x0b\x00\x00\x00\x06"))

    assert seen == [0x06] and session._raw_waiters == {}
    # whole page, plus the zero padding of the last AES block (as from firmware)
    assert data[: len(page)] == page and not data[len(page) :].strip(b"\x00")


def test_request_timestamps_strictly_increase() -> None:
    session = OpenHopCoreSession(runtime_config_from_settings(MeshcoreSettings()))
    stamps = [session.next_request_timestamp() for _ in range(5)]
    assert stamps == sorted(set(stamps))


def test_login_probes_direct_only_after_timeout(monkeypatch) -> None:
    from meshcore_console.meshcore import session as session_mod

    session = OpenHopCoreSession(runtime_config_from_settings(MeshcoreSettings()))
    session._node = object()
    contact = Contact(name="test-peer", public_key="aa" * 32)
    session.contact_book.add_contact(contact)
    attempts = []

    async def send_login(**kwargs):
        assert kwargs["contact"] is contact
        attempts.append(kwargs.get("direct", False))
        if len(attempts) == 1:
            return {"success": False, "reason": "Login response timeout"}
        return {"success": True}

    monkeypatch.setattr(session_mod, "send_login", send_login)
    assert asyncio.run(session.send_repeater_login("test-peer", "test"))["success"]
    assert attempts == [False, True]
    assert contact.out_path_len == 0


def _login_on_a_fake_clock(monkeypatch, now: list[float]):
    """A session whose clock is ``now[0]``; sleeping advances it.  Returns the
    session and the stamps its logins got (openhop_core stamps a login with
    the wall clock when it builds the packet)."""
    from types import SimpleNamespace

    from meshcore_console.meshcore import session as session_mod

    monkeypatch.setattr(session_mod, "time", SimpleNamespace(time=lambda: now[0]))
    real_sleep = asyncio.sleep

    async def sleep(delay: float) -> None:
        now[0] += delay
        await real_sleep(0)

    monkeypatch.setattr(session_mod.asyncio, "sleep", sleep)
    login_stamps: list[int] = []

    async def send_login(**_kw):
        login_stamps.append(int(now[0]))
        return {"success": True}

    monkeypatch.setattr(session_mod, "send_login", send_login)
    session = OpenHopCoreSession(runtime_config_from_settings(MeshcoreSettings()))
    session._node = object()
    return session, login_stamps


def test_a_request_right_after_login_is_stamped_above_it(monkeypatch) -> None:
    # The first Overview refresh follows the login within the same second:
    # with its own stamp equal to the login's, the repeater dropped it.
    session, login_stamps = _login_on_a_fake_clock(monkeypatch, [1_000_000.25])
    asyncio.run(session.send_repeater_login("Bergblick", "pw"))
    assert login_stamps == [1_000_000]
    assert session.next_request_timestamp() == 1_000_001


def test_login_waits_until_the_clock_passes_the_stamps_handed_out(monkeypatch) -> None:
    now = [1_000_000.25]
    session, login_stamps = _login_on_a_fake_clock(monkeypatch, now)
    burst = [session.next_request_timestamp() for _ in range(3)]
    assert burst == [1_000_000, 1_000_001, 1_000_002]  # ahead of the wall clock
    asyncio.run(session.send_repeater_login("Bergblick", "pw"))
    assert login_stamps == [1_000_003]  # newer than every request: not a replay
    assert session.next_request_timestamp() == 1_000_004


def test_login_does_not_wait_out_a_clock_stepped_back(monkeypatch) -> None:
    now = [1_000_000.25]
    session, login_stamps = _login_on_a_fake_clock(monkeypatch, now)
    session.next_request_timestamp()
    now[0] -= 3600
    asyncio.run(session.send_repeater_login("Bergblick", "pw"))
    assert login_stamps == [996_400]


def _client(tmp_path, monkeypatch, replies: dict[int, list[bytes]]):
    from meshcore_console.meshcore import client as client_mod
    from meshcore_console.meshcore.client import MeshcoreClient
    from meshcore_console.mock import MockOpenHopCoreSession

    db_conn = open_db(str(tmp_path / "test.db"))
    monkeypatch.setattr(client_mod, "open_db", lambda *a, **k: db_conn)
    client = MeshcoreClient(
        session=MockOpenHopCoreSession(runtime_config_from_settings(MeshcoreSettings())),
        require_openhop=False,
    )
    from meshcore_console.meshcore.contact_book import ContactBook

    monkeypatch.setattr(client._session, "contact_book", ContactBook(), raising=False)
    client._connected = True
    requests: list[tuple[int, bytes]] = []

    async def repeater_request(peer_name, req_type, data=b"", timeout=10.0):
        requests.append((req_type, data))
        return replies[req_type].pop(0)

    monkeypatch.setattr(client._session, "repeater_request", repeater_request, raising=False)
    from meshcore_console.core.models import RepeaterLoginState

    for name in ("Bergblick", "DF9ES_Home"):
        client._repeater_sessions[name] = RepeaterLoginState(peer_name=name, is_admin=True)
    return client, requests


def test_nothing_goes_to_a_repeater_without_a_login(tmp_path, monkeypatch) -> None:
    # A disconnect ends every login; Settings may still be sending a batch.
    client, requests = _client(tmp_path, monkeypatch, {})
    sent: list[str] = []

    async def send_repeater_cli(peer_name, command, timeout=15.0, tag=None):
        sent.append(command)
        return {"success": True, "response_text": "OK"}

    monkeypatch.setattr(client._session, "send_repeater_cli", send_repeater_cli, raising=False)
    client._repeater_sessions.clear()

    result = client.send_repeater_command("Bergblick", "set af 2")
    assert result["success"] is False and result["reason"] == "Not logged in"
    assert client.get_repeater_status("Bergblick") is None
    assert sent == [] and requests == []


def test_replies_to_earlier_commands_reach_the_console_as_late(tmp_path, monkeypatch) -> None:
    from meshcore_console.core.enums import EventType

    client, _requests = _client(tmp_path, monkeypatch, {})

    async def send_repeater_cli(peer_name, command, timeout=15.0, tag=None):
        return {"success": True, "response_text": "> 1.0", "stray_replies": ["OK"]}

    monkeypatch.setattr(client._session, "send_repeater_cli", send_repeater_cli, raising=False)
    result = client.send_repeater_command("Bergblick", "get af")

    assert result["response_text"] == "> 1.0"
    shown = [
        e["data"] for e in client._event_buffer if e["type"] == EventType.REPEATER_COMMAND_RESPONSE
    ]
    assert shown[0] == {"peer_name": "Bergblick", "late": True, "response_text": "OK"}
    assert shown[1]["response_text"] == "> 1.0" and "late" not in shown[1]


def test_neighbours_are_fetched_page_by_page(tmp_path, monkeypatch) -> None:
    first = [(bytes([0xA0 + i]) * 6, 10 * i, 8) for i in range(11)]
    pages = [neighbours_page(13, first), neighbours_page(13, [(b"\x13" * 6, 600, -12)] * 2)]
    client, requests = _client(tmp_path, monkeypatch, {0x06: pages})

    neighbours = client.get_repeater_neighbours("Bergblick")

    assert len(neighbours) == 13
    # request data: version, count, offset (u16), order, key prefix length, random
    assert [r[1][2:4] for r in requests] == [b"\x00\x00", b"\x0b\x00"]  # offsets 0, 11
    # names are the tabs' job (they change as adverts arrive), not the fetch's
    assert neighbours[-1] == {"pubkey": "13" * 6, "secs_ago": 600, "snr": -3.0}


def test_owner_info_uses_console_on_legacy_firmware(tmp_path, monkeypatch) -> None:
    from openhop_core.companion.constants import BinaryReqType

    client, requests = _client(tmp_path, monkeypatch, {BinaryReqType.OWNER_INFO: [None]})
    replies = {"ver": "v1.11.0", "get owner.info": "> example"}
    monkeypatch.setattr(
        client,
        "send_repeater_command",
        lambda peer, command: {"success": True, "response_text": replies[command]},
    )
    result = client.get_repeater_owner_info("Bergblick")
    assert result == {"version": "v1.11.0", "owner_info": "example", "name": "Bergblick"}
    assert requests == [(BinaryReqType.OWNER_INFO, b"")]


def test_status_owner_and_access_list_decode(tmp_path, monkeypatch) -> None:
    status = struct.pack(
        "<HHhhIIIIIIIIHhHHI",
        4012,
        0,
        -112,
        -71,
        18234,
        6110,
        1834,
        277200,
        1,
        2,
        3,
        4,
        0,
        29,
        1,
        2,
        9,
    )
    acl = bytes.fromhex("46a5a5adaf41") + b"\x03" + bytes.fromhex("a1b2c3d4e5f6") + b"\x00"
    replies = {
        0x01: [status],
        0x07: [b"v1.16.0-07a3ca9\nDF9ES_Home\nErik|Leipzig\x00\x00\x00"],  # + AES padding
        0x05: [acl],
    }
    client, _requests = _client(tmp_path, monkeypatch, replies)

    s = client.get_repeater_status("DF9ES_Home")
    assert (s["bat"], s["noise_floor"], s["uptime"], s["last_snr"]) == (4012, -112, 277200, 7.25)
    assert client.get_repeater_owner_info("DF9ES_Home") == {
        "version": "v1.16.0-07a3ca9",
        "name": "DF9ES_Home",
        "owner_info": "Erik|Leipzig",
    }
    roles = [(e["key"], e["role"]) for e in client.get_repeater_access_list("DF9ES_Home")]
    assert roles == [("46a5a5adaf41", "admin"), ("a1b2c3d4e5f6", "guest")]


def test_status_retries_one_missed_reply(tmp_path, monkeypatch):
    client, requests = _client(tmp_path, monkeypatch, {1: [None, None]})
    assert client.get_repeater_status("Bergblick") is None
    assert requests == [(1, b""), (1, b"")]


def test_only_read_only_cli_commands_retry_after_timeout(tmp_path, monkeypatch):
    client, _ = _client(tmp_path, monkeypatch, {})
    calls = []

    async def send(peer_name, command, tag=None):
        calls.append(command)
        if len(calls) == 2:
            return {"success": True, "response_text": "> on"}
        return {"success": False, "reason": "Command response timeout", "stray_replies": ["old"]}

    monkeypatch.setattr(client._session, "send_repeater_cli", send, raising=False)
    result = client.send_repeater_command("Bergblick", "get repeat")
    assert result["response_text"] == "> on" and result["stray_replies"] == ["old"]
    client.send_repeater_command("Bergblick", "set repeat off")
    assert calls == ["get repeat", "get repeat", "set repeat off"]


def test_gps_and_power_reads_retry_but_their_writes_do_not(tmp_path, monkeypatch) -> None:
    client, _ = _client(tmp_path, monkeypatch, {})
    calls: list[str] = []

    async def send(peer_name, command, tag=None):
        calls.append(command)
        return {"success": False, "reason": "Command response timeout"}

    monkeypatch.setattr(client._session, "send_repeater_cli", send, raising=False)
    reads = ["gps", "gps advert", "gps period", "gps fix", "powersaving"]
    writes = ["gps on", "gps advert none", "gps period 0", "powersaving on", "gps setloc"]
    for command in reads + writes:
        client.send_repeater_command("Bergblick", command)
    assert calls == [c for c in reads for _ in range(2)] + writes


def test_a_password_change_leaves_no_password_in_the_events(tmp_path, monkeypatch) -> None:
    client, _ = _client(tmp_path, monkeypatch, {})
    sent: list[str] = []

    async def send(peer_name, command, tag=None):
        sent.append(command)
        reply = "password now: hunter2"
        return {"success": True, "response_text": reply, "stray_replies": [reply]}

    monkeypatch.setattr(client._session, "send_repeater_cli", send, raising=False)
    for command in ("password hunter2", "set ro.password hunter2"):
        result = client.send_repeater_command("Bergblick", command)
        assert result["response_text"] == "password now: hunter2"  # Settings checks it
    assert sent == ["password hunter2", "set ro.password hunter2"]
    assert "hunter2" not in repr(client._event_buffer)


@pytest.mark.parametrize(
    ("reply", "shown"),
    [
        ("password now: hunter2", "***"),
        ("unknown config: ro.password hunter2", "unknown config: ro.password ***"),
    ],
)
def test_a_password_echo_that_arrives_late_is_hidden(tmp_path, monkeypatch, reply, shown) -> None:
    client, _ = _client(tmp_path, monkeypatch, {})
    data = {"peer_name": "Bergblick", "txt_type": 1, "message_text": f"a1|{reply}"}
    late = [{"type": "mesh.message.new", "data": data}]
    monkeypatch.setattr(client._session, "drain_events", lambda max_items: late, raising=False)
    events = client.poll_events()  # what the Analyzer and the console get
    late.clear()
    events += client.poll_events()
    assert [e["data"]["response_text"] for e in events if e["data"].get("late")] == [shown]
    assert "hunter2" not in repr(events) + repr(client._event_history)


def test_a_slow_answer_to_the_first_try_completes_the_second(tmp_path, monkeypatch) -> None:
    client, _ = _client(tmp_path, monkeypatch, {})
    tags: list[str | None] = []

    async def send(peer_name, command, tag=None):
        tags.append(tag)
        return {"success": False, "reason": "Command response timeout"}

    monkeypatch.setattr(client._session, "send_repeater_cli", send, raising=False)
    client.send_repeater_command("Bergblick", "gps fix")
    client.send_repeater_command("Bergblick", "ver")
    first, again, other, _again = tags
    assert first and first == again != other


def test_mock_mode_keeps_passwords_out_of_the_events_too() -> None:
    from meshcore_console.mock import MockMeshcoreClient

    client = MockMeshcoreClient()
    client.login_to_repeater("Relay", "pw")
    client.send_repeater_command("Relay", "set ro.password hunter2")
    assert client._mock_repeater_settings["ro.password"] == "hunter2"
    client.send_repeater_command("Relay", "set  guest.password  hunter2")
    client.send_repeater_command("Relay", "password hunter2")
    assert "hunter2" not in repr(client.poll_events())


def test_the_client_tags_a_password_read_as_one(tmp_path, monkeypatch) -> None:
    from meshcore_console.meshcore.operations import strip_cli_tag

    client, _ = _client(tmp_path, monkeypatch, {})
    tags: list[str] = []

    async def send(peer_name, command, tag=None):
        tags.append(tag)
        return {"success": True, "response_text": "> x"}

    monkeypatch.setattr(client._session, "send_repeater_cli", send, raising=False)
    client.send_repeater_command("Bergblick", "get guest.password")
    client.send_repeater_command("Bergblick", "get af")
    assert [strip_cli_tag(f"{t}|> x") for t in tags] == ["***", "> x"]
