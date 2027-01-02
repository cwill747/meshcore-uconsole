"""Repeater operations against openhop_core 1.1.3's handler API.

Login, CLI and telemetry once called handler methods that openhop_core 1.1
no longer has (set_login_callback, set_command_response_callback, a 2-arg
set_response_callback), so every one raised before transmitting.  These tests
pin the real signatures and drive each operation through fakes that only offer
those methods.
"""

from __future__ import annotations

import pytest
import asyncio
import inspect
import struct

from openhop_core.node.handlers.login_response import LoginResponseHandler
from openhop_core.node.handlers.protocol_response import ProtocolResponseHandler
from openhop_core.node.handlers.text import TextMessageHandler
from openhop_core.protocol.identity import LocalIdentity

from meshcore_console.meshcore.contact_book import Contact, ContactBook
from meshcore_console.meshcore.discovery import decode_owner_reply
from meshcore_console.meshcore.operations import (
    next_cli_tag,
    request_owner_info,
    request_telemetry,
    send_login,
    send_logout,
    send_repeater_command,
    strip_cli_tag,
)


def params(fn) -> list[str]:
    return list(inspect.signature(fn).parameters)[1:]  # drop self


def test_handler_api_is_what_operations_calls() -> None:
    assert params(ProtocolResponseHandler.set_response_callback) == [
        "contact_pubkey",
        "request_tag",
        "callback",
    ]
    assert params(ProtocolResponseHandler.clear_response_callback) == [
        "contact_pubkey",
        "request_tag",
    ]
    assert params(LoginResponseHandler.register_login_callback) == ["pubkey", "callback"]
    assert params(LoginResponseHandler.remove_login_callback) == ["pubkey", "callback"]
    assert params(TextMessageHandler.register_command_response) == ["pubkey", "callback"]
    assert params(TextMessageHandler.unregister_command_response) == ["pubkey", "callback"]
    for gone in ("set_login_callback", "set_command_response_callback"):
        assert not hasattr(LoginResponseHandler, gone)
        assert not hasattr(TextMessageHandler, gone)


class FakeResponseHandler:
    def __init__(self, parsed: dict | None) -> None:
        self.parsed = parsed
        self.waiters: dict[tuple[bytes, int], object] = {}
        self.registered: list[tuple[bytes, int]] = []

    def set_response_callback(self, contact_pubkey, request_tag, callback) -> None:
        self.waiters[(bytes(contact_pubkey), request_tag)] = callback
        self.registered.append((bytes(contact_pubkey), request_tag))

    def clear_response_callback(self, contact_pubkey, request_tag) -> None:
        self.waiters.pop((bytes(contact_pubkey), request_tag), None)

    def reply(self) -> None:
        if self.parsed is not None:
            for callback in list(self.waiters.values()):
                callback(True, "reply", self.parsed)


class FakeLoginHandler:
    def __init__(self, succeed: bool) -> None:
        self.succeed = succeed
        self.pending: dict[bytes, object] = {}
        self.passwords: dict[int, str] = {}

    def register_login_callback(self, pubkey, callback) -> None:
        self.pending[bytes(pubkey)] = callback

    def remove_login_callback(self, pubkey, callback) -> None:
        if self.pending.get(bytes(pubkey)) is callback:
            del self.pending[bytes(pubkey)]

    def store_login_password(self, dest_hash, password) -> None:
        self.passwords[dest_hash] = password

    def clear_login_password(self, dest_hash) -> None:
        self.passwords.pop(dest_hash, None)

    def reply(self) -> None:
        if self.succeed:
            for callback in list(self.pending.values()):
                callback(True, {"is_admin": True, "keep_alive_interval": 0})


class FakeTextHandler:
    """CLI replies the way openhop_core's TextMessageHandler hands them out:
    one waiter per key, removed before it is called; a reply with no waiter
    is delivered as a message (``delivered``)."""

    def __init__(self, contact: Contact, replies: tuple[str, ...] = ("v1.18.0",)) -> None:
        self.contact = contact
        self.replies = list(replies)
        self.pending: dict[bytes, object] = {}
        self.delivered: list[str] = []

    def register_command_response(self, pubkey, callback) -> None:
        self.pending[bytes(pubkey)] = callback

    def unregister_command_response(self, pubkey, callback) -> None:
        if self.pending.get(bytes(pubkey)) is callback:
            del self.pending[bytes(pubkey)]

    def reply(self) -> None:
        for text in self.replies:
            key = bytes.fromhex(self.contact.public_key)
            callback = self.pending.pop(key, None)
            if callback is None:
                self.delivered.append(text)
            else:
                callback(text, self.contact)


class FakeDispatcher:
    def __init__(self, handlers: list, fail: bool = False) -> None:
        self.handlers = handlers
        self.fail = fail
        self.sent: list = []

    async def send_packet(self, packet, wait_for_ack=False, **_kw) -> bool:
        if self.fail:
            raise OSError("radio gone")
        self.sent.append(packet)
        for handler in self.handlers:
            handler.reply()
        return True


class FakeNode:
    def __init__(self, contact: Contact) -> None:
        self.identity = LocalIdentity()
        self.contacts = ContactBook()
        self.contacts.add_contact(contact)


def repeater_contact() -> tuple[Contact, bytes]:
    key = LocalIdentity().get_public_key()
    return Contact(name="Bergblick", public_key=key.hex(), out_path=[], out_path_len=0), key


def run(coro):
    return asyncio.run(coro)


def test_telemetry_waits_on_pubkey_and_reflected_tag() -> None:
    contact, key = repeater_contact()
    node = FakeNode(contact)
    rh = FakeResponseHandler({"type": "telemetry", "sensors": []})
    node.dispatcher = FakeDispatcher([rh])
    node.dispatcher.protocol_response_handler = rh

    result = run(request_telemetry(node=node, contact_name="Bergblick", timeout=1))

    assert result["success"] is True
    assert rh.registered[0][0] == key
    assert rh.waiters == {}  # cleared


def test_login_registers_by_pubkey_and_always_clears_the_password() -> None:
    contact, key = repeater_contact()
    node = FakeNode(contact)
    lh = FakeLoginHandler(succeed=True)
    node.dispatcher = FakeDispatcher([lh])
    node.dispatcher.login_response_handler = lh

    result = run(send_login(node=node, peer_name="Bergblick", password="pw", timeout=1))
    assert result["success"] is True and result["is_admin"] is True
    assert lh.pending == {} and lh.passwords == {}

    lh_fail = FakeLoginHandler(succeed=False)
    node.dispatcher = FakeDispatcher([lh_fail], fail=True)
    node.dispatcher.login_response_handler = lh_fail
    try:
        run(send_login(node=node, peer_name="Bergblick", password="pw", timeout=1))
    except OSError:
        pass
    assert lh_fail.pending == {} and lh_fail.passwords == {}  # no leaked password
    assert key[0] not in lh_fail.passwords


def cli_node(*replies: str) -> tuple[FakeNode, FakeTextHandler]:
    contact, _key = repeater_contact()
    node = FakeNode(contact)
    th = FakeTextHandler(contact, replies)
    node.dispatcher = FakeDispatcher([th])
    node.dispatcher.text_message_handler = th
    return node, th


def sent_texts(monkeypatch) -> list[str]:
    """The text of each CLI command built, before encryption."""
    from openhop_core.protocol.packet_builder import PacketBuilder

    texts: list[str] = []
    build = PacketBuilder.create_text_message

    def create_text_message(**kw):
        texts.append(kw["message"])
        return build(**kw)

    monkeypatch.setattr(PacketBuilder, "create_text_message", staticmethod(create_text_message))
    return texts


def test_cli_command_registers_by_pubkey(monkeypatch) -> None:
    node, th = cli_node("a1|v1.18.0")
    texts = sent_texts(monkeypatch)

    result = run(
        send_repeater_command(node=node, peer_name="Bergblick", command="ver", timeout=1, tag="a1")
    )

    assert texts == ["a1|ver"]  # the repeater reflects "a1|" in its reply
    assert result["success"] is True and result["response_text"] == "v1.18.0"
    assert result["stray_replies"] == []
    assert th.pending == {}


def test_a_late_reply_does_not_complete_the_next_command() -> None:
    # "set af 2" timed out; its "OK" arrives while "get af" waits
    node, th = cli_node("k3|OK", "a1|> 1.0")

    result = run(
        send_repeater_command(
            node=node, peer_name="Bergblick", command="get af", timeout=1, tag="a1"
        )
    )

    assert result["success"] is True and result["response_text"] == "> 1.0"
    assert result["stray_replies"] == ["OK"]
    assert th.pending == {} and th.delivered == []


def test_only_a_late_reply_times_the_command_out() -> None:
    node, th = cli_node("k3|OK")

    result = run(
        send_repeater_command(
            node=node, peer_name="Bergblick", command="set af 2", timeout=0.2, tag="a1"
        )
    )

    assert result["success"] is False and result["response_text"] is None
    assert result["stray_replies"] == ["OK"]
    assert th.pending == {}  # the re-armed waiter is gone too


def test_a_one_character_command_goes_untagged(monkeypatch) -> None:
    # firmware strips "xy|" only when 2+ characters follow it
    node, _th = cli_node("Unknown command")
    texts = sent_texts(monkeypatch)

    result = run(
        send_repeater_command(node=node, peer_name="Bergblick", command="?", timeout=1, tag="a1")
    )

    assert texts == ["?"]
    assert result["response_text"] == "Unknown command"


def test_cli_tags_change_per_command_and_strip_off() -> None:
    tags = [next_cli_tag() for _ in range(3)]
    assert len(set(tags)) == 3
    assert all(len(t) == 2 and t.isalnum() and t == t.lower() for t in tags)
    assert strip_cli_tag(f"{tags[0]}|OK") == "OK"
    assert strip_cli_tag("> 869.618") == "> 869.618"


def test_logout_is_local_only() -> None:
    contact, _key = repeater_contact()
    node = FakeNode(contact)
    node.dispatcher = FakeDispatcher([])
    assert run(send_logout(node=node, peer_name="Bergblick"))["success"] is True
    assert node.dispatcher.sent == []


def owner_reply(name: bytes, owner: bytes = b"Erik") -> bytes:
    return struct.pack("<II", 1234, 5678) + name + b"\n" + owner


def test_owner_query_is_a_direct_anon_request() -> None:
    contact, key = repeater_contact()
    node = FakeNode(contact)
    rh = FakeResponseHandler({"type": "binary", "hex": owner_reply(b"Bergblick").hex()})
    node.dispatcher = FakeDispatcher([rh])
    node.dispatcher.protocol_response_handler = rh

    parsed = run(request_owner_info(node=node, contact=contact, timeout=1))

    assert decode_owner_reply(parsed) == ("Bergblick", "Erik")
    assert node.dispatcher.sent[0].is_route_direct()  # firmware answers direct only
    assert rh.registered[0][0] == key and rh.waiters == {}


def test_owner_query_times_out_to_none() -> None:
    contact, _key = repeater_contact()
    node = FakeNode(contact)
    rh = FakeResponseHandler(None)
    node.dispatcher = FakeDispatcher([rh])
    node.dispatcher.protocol_response_handler = rh
    assert run(request_owner_info(node=node, contact=contact, timeout=0.05)) is None
    assert rh.waiters == {}


def test_decode_owner_reply_wherever_openhop_put_the_bytes() -> None:
    data = owner_reply("Bergblick Süd".encode())
    assert decode_owner_reply({"type": "binary", "hex": data.hex()}) == ("Bergblick Süd", "Erik")
    assert decode_owner_reply({"type": "telemetry", "raw_bytes": data[4:]})[0] == "Bergblick Süd"
    assert decode_owner_reply({"type": "binary", "hex": owner_reply(b"", b"").hex()}) is None
    assert decode_owner_reply({"type": "binary", "hex": owner_reply(b"x" * 40).hex()}) is None
    assert decode_owner_reply({}) is None


def test_dm_floods_while_the_route_is_unknown() -> None:
    from meshcore_console.meshcore.operations import send_text

    contact, _key = repeater_contact()
    contact.out_path_len = -1  # no route learned yet
    node = FakeNode(contact)
    node.dispatcher = FakeDispatcher([])
    run(send_text(node=node, peer_name="Bergblick", message="hi"))
    assert not node.dispatcher.sent[0].is_route_direct()

    contact.out_path_len = 0  # direct neighbour
    run(send_text(node=node, peer_name="Bergblick", message="hi"))
    assert node.dispatcher.sent[1].is_route_direct()


class AckAfter:
    """send_packet that ACKs only from the n-th attempt on."""

    def __init__(self, ack_from: int) -> None:
        self.ack_from = ack_from
        self.sent: list = []
        self.crcs: list[int] = []

    async def send_packet(self, packet, wait_for_ack=False, expected_crc=None, **_kw) -> bool:
        self.sent.append(packet)
        self.crcs.append(expected_crc)
        return len(self.sent) >= self.ack_from


def test_dm_retries_then_floods_when_the_direct_route_fails() -> None:
    from meshcore_console.meshcore.operations import send_text

    contact, _key = repeater_contact()  # direct, zero-hop route known
    node = FakeNode(contact)
    node.dispatcher = AckAfter(ack_from=3)

    result = run(send_text(node=node, peer_name="Bergblick", message="hi"))

    assert result["success"] is True and result["attempts"] == 3
    sent = node.dispatcher.sent
    assert sent[0].is_route_direct() and sent[1].is_route_direct()
    assert not sent[2].is_route_direct()  # stale route dropped, last try floods
    assert node.contacts.get_by_name("Bergblick").out_path_len == -1
    assert len(set(node.dispatcher.crcs)) == 3  # each attempt expects its own ACK


def test_dm_reports_no_ack() -> None:
    from meshcore_console.meshcore.operations import send_text

    contact, _key = repeater_contact()
    node = FakeNode(contact)
    node.dispatcher = AckAfter(ack_from=99)
    result = run(send_text(node=node, peer_name="Bergblick", message="hi"))
    assert result == {"success": False, "attempts": 3, "crc": node.dispatcher.crcs[-1]}


@pytest.mark.parametrize("command", ["get guest.password", " get ro.password", "get bridge.secret"])
def test_a_password_that_arrives_late_is_hidden(command) -> None:
    """Its tag says what it is: also after a restart, and no other command has it."""
    secret = next_cli_tag(command)
    others = {next_cli_tag("get af") for _ in range(36 * 36)}
    assert secret not in others and len(others) == 36 * 36
    assert strip_cli_tag(f"{secret}|> hunter2") == "***"
    assert strip_cli_tag(f"{min(others)}|> 1.0") == "> 1.0"

    def send(node, command, **kw):
        return run(
            send_repeater_command(
                node=node, peer_name="Bergblick", command=command, timeout=0.2, **kw
            )
        )

    result = send(cli_node(f"{secret}|> hunter2", "a1|v1.19.0")[0], "ver", tag="a1")
    assert result["response_text"] == "v1.19.0" and result["stray_replies"] == ["***"]
    # a one-character command has no tag to tell its reply by
    result = send(cli_node(f"{secret}|> hunter2", "Unknown command")[0], "?")
    assert result["response_text"] == "Unknown command" and result["stray_replies"] == ["***"]
    # the one who asked in time gets it
    result = send(cli_node(f"{secret}|> hunter2")[0], command, tag=secret)
    assert result["response_text"] == "> hunter2"


def test_one_password_cannot_pass_for_another() -> None:
    first = {next_cli_tag(f"get {key}")[0] for key in ("guest.password", "ro.password", "af")}
    assert len(first) == 3


def test_other_commands_do_not_use_up_the_tags_for_passwords() -> None:
    def read_after_35_others() -> str:
        for _ in range(35):
            next_cli_tag("clock")
        return next_cli_tag("get guest.password")

    assert len({read_after_35_others() for _ in range(36)}) == 36


def test_a_password_read_gets_its_tag_by_default(monkeypatch) -> None:
    texts = sent_texts(monkeypatch)
    for command in ("get guest.password", "get af"):
        run(
            send_repeater_command(
                node=cli_node()[0], peer_name="Bergblick", command=command, timeout=0.05
            )
        )
    assert [strip_cli_tag(t[:3] + "> x") for t in texts] == ["***", "> x"]
