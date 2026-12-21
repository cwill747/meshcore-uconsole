"""DM threads and group channels can't be confused for each other."""

from __future__ import annotations

import sqlite3

from meshcore_console.core.enums import EventType
from meshcore_console.meshcore import db as db_mod
from meshcore_console.meshcore.db import open_db


def _client(tmp_path, monkeypatch):
    from meshcore_console.meshcore import client as client_mod
    from meshcore_console.meshcore.client import MeshcoreClient
    from meshcore_console.meshcore.config import runtime_config_from_settings
    from meshcore_console.meshcore.settings import MeshcoreSettings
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
    sent: list[tuple[str, str]] = []

    async def send_text(*, peer_name, message, public_key=None):
        sent.append(("dm", peer_name))
        return {"success": True}

    async def send_group_text(*, channel_name, message, region_scope=None):
        sent.append(("group", channel_name))
        return {"success": True}

    monkeypatch.setattr(client._session, "send_text", send_text, raising=False)
    monkeypatch.setattr(client._session, "send_group_text", send_group_text, raising=False)
    return client, sent


def dm_from(name: str, text: str) -> dict:
    return {
        "type": EventType.MESH_MESSAGE_NEW,
        "data": {"sender_name": name, "message_text": text, "message_id": text},
    }


def test_dm_from_a_name_that_is_also_a_channel_stays_private(tmp_path, monkeypatch) -> None:
    client, sent = _client(tmp_path, monkeypatch)
    client.ensure_channel("test", "#test")  # group #test
    client._process_message_event(dm_from("Test", "psst")["data"], EventType.MESH_MESSAGE_NEW)

    assert [m.body for m in client.list_messages_for_channel("test")] == []
    assert [m.body for m in client.list_messages_for_channel("dm:test")] == ["psst"]

    client.send_message("dm:test", "reply")  # replying in the DM thread
    assert sent == [("dm", "Test")]


def test_messaging_a_node_named_public_is_a_dm(tmp_path, monkeypatch) -> None:
    client, sent = _client(tmp_path, monkeypatch)
    thread = client.ensure_dm_channel("Public")
    client.send_message(thread.channel_id, "hi")
    assert thread.channel_id == "dm:public" and sent == [("dm", "Public")]
    assert client._channels["public"].kind == "group"


def test_migration_moves_existing_dm_threads(tmp_path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(str(path))
    for version in db_mod.MIGRATIONS[:8]:
        for stmt in version:
            conn.execute(stmt)
    db_mod._backfill_channel_secrets(conn)
    db_mod._add_region_scope_column(conn)
    conn.execute("UPDATE schema_version SET version = 8")
    conn.execute(
        "INSERT INTO channels (channel_id, display_name, unread_count, peer_name, kind) "
        "VALUES ('bob', 'Bob', 0, 'Bob', 'dm')"
    )
    conn.execute(
        "INSERT INTO messages (message_id, sender_id, body, channel_id, created_at) "
        "VALUES ('m1', 'Bob', 'hi', 'bob', '2026-10-27T20:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    conn = open_db(str(path))
    assert conn.execute("SELECT channel_id FROM channels WHERE kind = 'dm'").fetchall() == [
        ("dm:bob",)
    ]
    assert conn.execute("SELECT channel_id FROM messages").fetchall() == [("dm:bob",)]
    conn.close()


def test_send_reports_delivery_and_refuses_untransmitted_posts(tmp_path, monkeypatch) -> None:
    import pytest

    client, _sent = _client(tmp_path, monkeypatch)

    async def no_ack(*, peer_name, message):
        return {"success": False, "attempts": 3}

    async def not_transmitted(*, channel_name, message, region_scope=None):
        return {"success": False}

    monkeypatch.setattr(client._session, "send_text", no_ack, raising=False)
    monkeypatch.setattr(client._session, "send_group_text", not_transmitted, raising=False)

    message = client.send_message(client.ensure_dm_channel("Bob").channel_id, "hi")
    assert message.delivered is False

    with pytest.raises(RuntimeError):
        client.send_message("public", "hello all")
    assert [m.body for m in client.list_messages_for_channel("public")] == []


def test_send_status_text() -> None:
    from meshcore_console.ui_gtk.views.messages import send_status_text

    assert send_status_text("Bob", True) == "Delivered to Bob"
    assert send_status_text("Bob", False) == "Sent to Bob, but no acknowledgement came back"
    assert send_status_text("#ops", None) == "Sent to #ops"


def test_identical_dms_minutes_apart_both_show_retries_do_not(tmp_path, monkeypatch) -> None:
    client, _sent = _client(tmp_path, monkeypatch)
    bob = "bb" * 32

    def dm(ts: int) -> dict:
        return {
            "sender_name": "Bob",
            "contact_pubkey": bob,
            "message_text": "ok",
            "timestamp": ts,
            "message_id": "rx_1761595000_5ab3c1f2",  # openhop's 1000 s bucket id
        }

    client._process_message_event(dm(1_761_595_000), EventType.MESH_MESSAGE_NEW)
    client._process_message_event(dm(1_761_595_000), EventType.MESH_MESSAGE_NEW)  # retry
    client._process_message_event(dm(1_761_595_600), EventType.MESH_MESSAGE_NEW)  # 10 min later

    assert [m.body for m in client.list_messages_for_channel("dm:" + bob)] == ["ok", "ok"]


def test_messages_pair_with_their_own_packet(tmp_path, monkeypatch) -> None:
    client, _sent = _client(tmp_path, monkeypatch)
    monkeypatch.setattr(client._packet_store, "update_by_hash", lambda *a, **k: None)

    def packet(hash16: str, snr: float) -> dict:
        return {
            "type": EventType.PACKET,
            "data": {"payload_type_name": "GRP_TXT", "packet_hash": hash16, "snr": snr},
        }

    echo = packet("AAAAAAAAAAAAAAAA", -12.0)  # our own post, echoed by a repeater
    real = packet("BBBBBBBBBBBBBBBB", 7.0)
    decoded = {
        "type": EventType.MESH_CHANNEL_MESSAGE_NEW,
        "data": {
            "sender_name": "Bob",
            "channel_name": "public",
            "message_text": "hi",
            "message_id": "BBBBBBBBBBBBBBBB",
            "packet_hash": "BBBBBBBBBBBBBBBB" + "C" * 48,
        },
    }
    client._enrich_sender_names([echo, real, decoded])

    client._process_event_for_peers(decoded)
    saved = client._message_store.get_all()[-1]
    assert saved.packet_data["packet_hash"] == "BBBBBBBBBBBBBBBB"
    assert decoded["data"]["snr"] == 7.0  # not the echo's -12
    assert real["data"]["payload_text"] == "hi" and "payload_text" not in echo["data"]
    assert list(client._unenriched_grp) == [echo["data"]]


def test_late_cli_reply_goes_to_admin_not_a_dm_thread(tmp_path, monkeypatch) -> None:
    client, _sent = _client(tmp_path, monkeypatch)
    reply = {"sender_name": "Bergblick", "message_text": "q7|v1.18.0", "txt_type": 1}
    client._process_message_event(reply, EventType.MESH_MESSAGE_NEW)

    assert client.list_messages_for_channel("dm:bergblick") == []
    late = [e for e in client._event_buffer if e["type"] == EventType.REPEATER_COMMAND_RESPONSE]
    assert late[0]["data"] == {"peer_name": "Bergblick", "late": True, "response_text": "v1.18.0"}


def test_room_post_shows_its_author(tmp_path, monkeypatch) -> None:
    client, _sent = _client(tmp_path, monkeypatch)
    client._process_event_for_peers(
        {
            "type": EventType.MESH_NODE_DISCOVERED,
            "data": {"name": "Alice", "public_key": "a1b2c3d4" + "00" * 28, "advert_timestamp": 1},
        }
    )
    post = {
        "sender_name": "Leipzig Room",
        "message_text": "hello room",
        "txt_type": 2,
        "sender_prefix": "a1b2c3d4",
    }
    client._process_message_event(post, EventType.MESH_MESSAGE_NEW)
    unknown = dict(post, message_text="who?", sender_prefix="99887766")
    client._process_message_event(unknown, EventType.MESH_MESSAGE_NEW)

    thread = client.list_messages_for_channel("dm:leipzig room")
    assert [(m.sender_id, m.body) for m in thread] == [
        ("Alice", "hello room"),
        ("99887766", "who?"),
    ]


def test_a_busy_channel_does_not_push_out_dms(tmp_path, monkeypatch) -> None:
    from meshcore_console.meshcore import client as client_mod
    from meshcore_console.meshcore import state_store

    monkeypatch.setattr(state_store, "MAX_MESSAGES", 5)
    monkeypatch.setattr(client_mod, "MAX_MESSAGES", 5)
    client, _sent = _client(tmp_path, monkeypatch)
    dm = {"sender_name": "Bob", "message_text": "private", "message_id": "dm1"}
    client._process_message_event(dm, EventType.MESH_MESSAGE_NEW)
    for i in range(20):
        post = {"sender_name": "X", "channel_name": "public", "message_text": f"p{i}"}
        client._process_message_event(dict(post, message_id=f"p{i}"), "")

    assert [m.body for m in client.list_messages_for_channel("dm:bob")] == ["private"]
    assert len(client.list_messages_for_channel("public", limit=100)) == 5
    rows = dict(client._db.execute("SELECT channel_id, COUNT(*) FROM messages GROUP BY channel_id"))
    assert rows == {"dm:bob": 1, "public": 5}


SECRET = "00112233445566778899aabbccddeeff"


def test_no_group_can_take_a_dm_threads_id(tmp_path, monkeypatch) -> None:
    import pytest

    from meshcore_console.mock.client import MockMeshcoreClient

    client, sent = _client(tmp_path, monkeypatch)
    for name in ("dm:bob", "#DM:Bob", " dm:bob "):
        with pytest.raises(ValueError, match="direct messages"):
            client.import_channel(name, name, SECRET)
        with pytest.raises(ValueError, match="direct messages"):
            client._channel_secrets.add_channel(name, SECRET)  # radio_cli's way in
    with pytest.raises(ValueError, match="direct messages"):
        client.ensure_channel("dm:bob", "#dm:bob")  # "+ Add Channel" without a key
    with pytest.raises(ValueError, match="direct messages"):
        MockMeshcoreClient().import_channel("dm:bob", "#dm:bob", SECRET)
    assert client._channel_secrets.resolve_name("dm:bob") is None
    assert "dm:bob" not in client._channels

    client.send_message(client.ensure_dm_channel("Bob").channel_id, "private")
    assert sent == [("dm", "Bob")]


def test_a_group_stored_under_a_dm_id_is_ignored(tmp_path, monkeypatch) -> None:
    # stored before such names were refused
    conn = open_db(str(tmp_path / "test.db"))
    conn.execute("INSERT INTO channel_secrets (name, secret) VALUES ('dm:bob', ?)", (SECRET,))
    conn.execute(
        "INSERT INTO channels (channel_id, display_name, unread_count, kind) "
        "VALUES ('dm:bob', '#dm:bob', 0, 'group')"
    )
    conn.commit()
    conn.close()

    client, sent = _client(tmp_path, monkeypatch)
    assert "dm:bob" not in client._channels
    assert "dm:bob" not in [c["name"] for c in client._channel_secrets.get_channels()]
    group_post = {"sender_name": "Eve", "channel_name": "dm:bob", "message_text": "x"}
    client._process_message_event(dict(group_post, message_id="g1"), "")
    assert client.list_messages_for_channel("dm:bob") == []

    thread = client.ensure_dm_channel("Bob")
    client.send_message(thread.channel_id, "private")
    assert thread.kind == "dm" and sent == [("dm", "Bob")]


def _advert(name: str, key: str, ts: int) -> dict:
    return {
        "type": EventType.MESH_NODE_DISCOVERED,
        "data": {"name": name, "public_key": key, "contact_type": 1, "advert_timestamp": ts},
    }


def _dm(name: str, key: str, text: str) -> dict:
    return {"sender_name": name, "contact_pubkey": key, "message_text": text, "message_id": text}


def test_a_renamed_peer_keeps_one_conversation(tmp_path, monkeypatch) -> None:
    client, sent = _client(tmp_path, monkeypatch)
    key = "aa" * 32
    client._process_event_for_peers(_advert("Alice", key, 1))
    thread = client.ensure_dm_channel("Alice")
    client.send_message(thread.channel_id, "hi Alice")

    client._process_event_for_peers(_advert("Bob", key, 2))  # same key, new name
    client._process_message_event(_dm("Bob", key, "it's Bob now"), EventType.MESH_MESSAGE_NEW)
    client.send_message(client.ensure_dm_channel("Bob").channel_id, "hi Bob")

    dms = [(c.channel_id, c.display_name) for c in client.list_channels() if c.kind == "dm"]
    assert dms == [("dm:" + key, "Bob")]
    bodies = [m.body for m in client.list_messages_for_channel("dm:" + key)]
    assert bodies == ["hi Alice", "it's Bob now", "hi Bob"]
    assert sent == [("dm", "Alice"), ("dm", "Bob")]


def test_names_differing_in_case_are_two_conversations(tmp_path, monkeypatch) -> None:
    client, sent = _client(tmp_path, monkeypatch)
    bob, other = "bb" * 32, "cc" * 32
    client._process_event_for_peers(_advert("Bob", bob, 1))
    client._process_event_for_peers(_advert("bob", other, 2))
    client._process_message_event(_dm("Bob", bob, "from Bob"), EventType.MESH_MESSAGE_NEW)
    client._process_message_event(_dm("bob", other, "from bob"), EventType.MESH_MESSAGE_NEW)

    assert [m.body for m in client.list_messages_for_channel("dm:" + bob)] == ["from Bob"]
    assert [m.body for m in client.list_messages_for_channel("dm:" + other)] == ["from bob"]
    client.send_message("dm:" + bob, "reply")
    assert sent == [("dm", "Bob")]


def test_migration_keys_dm_threads_and_merges_split_ones(tmp_path) -> None:
    path = tmp_path / "old.db"
    conn = open_db(str(path))
    conn.execute("UPDATE schema_version SET version = 10")
    key = "aa" * 32
    conn.execute(
        "INSERT INTO peers (peer_id, display_name, public_key) VALUES (?, 'Bob', ?)",
        (key[:16], key.upper()),
    )
    threads = [("dm:alice", "Bob", 1), ("dm:bob", "Bob", 2), ("dm:carol", "Carol", 0)]
    for channel_id, peer_name, unread in threads:  # Alice renamed to Bob split hers
        conn.execute(
            "INSERT INTO channels (channel_id, display_name, unread_count, peer_name, kind) "
            "VALUES (?, ?, ?, ?, 'dm')",
            (channel_id, peer_name, unread, peer_name),
        )
        conn.execute(
            "INSERT INTO messages (message_id, sender_id, body, channel_id, created_at) "
            "VALUES (?, ?, ?, ?, '2026-10-30T20:00:00+00:00')",
            (channel_id, peer_name, channel_id, channel_id),
        )
    conn.commit()
    conn.close()

    conn = open_db(str(path))
    rows = conn.execute(
        "SELECT channel_id, unread_count FROM channels WHERE kind = 'dm' ORDER BY channel_id"
    ).fetchall()
    assert rows == [("dm:" + key, 3), ("dm:carol", 0)]  # Carol: no known key
    messages = dict(conn.execute("SELECT message_id, channel_id FROM messages"))
    assert messages == {"dm:alice": "dm:" + key, "dm:bob": "dm:" + key, "dm:carol": "dm:carol"}
    conn.close()


def test_starting_a_dm_by_key_survives_name_reuse(tmp_path, monkeypatch) -> None:
    """Send Message resolved the peer by its key; by the time the thread is
    opened its old name may be another node's.  With the key the thread is
    still the chosen node's, created by the service and sent to under the
    node's current name."""
    client, sent = _client(tmp_path, monkeypatch)
    key_a, key_b = "aa" * 32, "bb" * 32
    client._process_event_for_peers(_advert("Alice", key_a, 1))
    client._process_event_for_peers(_advert("Robert", key_a, 2))  # A renamed
    client._process_event_for_peers(_advert("Alice", key_b, 3))  # B took the name
    names = {p.public_key: p.display_name for p in client.list_peers()}
    assert names == {key_a: "Robert", key_b: "Alice"}

    # The UI still holds A as "Alice" (the row was built before the rename)
    thread = client.ensure_dm_channel("Alice", public_key=key_a)
    assert thread.channel_id == "dm:" + key_a and thread.kind == "dm"
    assert thread.channel_id in [c.channel_id for c in client.list_channels()]
    assert client.ensure_dm_channel("Robert", public_key=key_a) is thread  # one thread

    client.send_message(thread.channel_id, "for A")
    assert sent == [("dm", "Robert")]  # A, under its current name

    # By name alone, "Alice" is now B: what passing the key prevents
    assert client.ensure_dm_channel("Alice").channel_id == "dm:" + key_b
