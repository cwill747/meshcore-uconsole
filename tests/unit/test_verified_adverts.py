"""Peers come only from verified adverts, and replays don't roll them back."""

from __future__ import annotations

from meshcore_console.core.enums import EventType
from meshcore_console.meshcore.client import hops_from_path
from meshcore_console.meshcore.db import open_db

KEY = "13ab5c7e" + "11" * 28


def _client(tmp_path, monkeypatch):
    from meshcore_console.meshcore import client as client_mod
    from meshcore_console.meshcore.client import MeshcoreClient
    from meshcore_console.meshcore.config import runtime_config_from_settings
    from meshcore_console.meshcore.settings import MeshcoreSettings
    from meshcore_console.mock import MockOpenHopCoreSession

    db_conn = open_db(str(tmp_path / "test.db"))
    monkeypatch.setattr(client_mod, "open_db", lambda *a, **k: db_conn)
    return MeshcoreClient(
        session=MockOpenHopCoreSession(runtime_config_from_settings(MeshcoreSettings())),
        require_openhop=False,
    )


def verified(name: str, ts: int, lat: float = 0.0) -> dict:
    return {
        "type": EventType.MESH_NODE_DISCOVERED,
        "data": {
            "name": name,
            "public_key": KEY,
            "contact_type": 2,
            "lat": lat,
            "lon": 13.4 if lat else 0.0,
            "advert_timestamp": ts,
            "inbound_path": bytes.fromhex("13"),
            "path_len_encoded": 1,
            "rssi": -40,
            "snr": 9.0,
        },
    }


def test_unverified_packet_adverts_make_no_peers(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    forged = {
        "type": EventType.PACKET,
        "data": {
            "payload_type_name": "ADVERT",
            "sender_name": "Alice",
            "sender_pubkey": KEY,
            "sender_id": KEY[:16],
        },
    }
    client._process_event_for_peers(forged)
    assert client.list_peers() == []


def test_verified_advert_makes_a_peer_keyed_like_packet_events(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    client._process_event_for_peers(verified("Bergblick", 100))
    (peer,) = client.list_peers()
    assert (peer.display_name, peer.peer_id, peer.public_key) == ("Bergblick", KEY[:16], KEY)
    assert peer.is_repeater and peer.last_path == ["13"]


def test_replayed_advert_is_ignored(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    client._process_event_for_peers(verified("Bergblick", 200, lat=52.5))
    client._process_event_for_peers(verified("Bergblick", 100, lat=48.1))  # older, replayed
    client._process_event_for_peers(verified("Bergblick", 200, lat=48.1))  # same, replayed
    (peer,) = client.list_peers()
    assert peer.latitude == 52.5


def test_hops_from_path() -> None:
    assert hops_from_path(bytes.fromhex("13a7"), 2) == ["13", "a7"]
    assert hops_from_path(bytes.fromhex("13a7c3d4"), (1 << 6) | 2) == ["13a7", "c3d4"]
    assert hops_from_path(b"", 0) == [] and hops_from_path(None, None) == []


def test_adverts_do_not_set_routes_but_discovery_does(tmp_path, monkeypatch) -> None:
    from meshcore_console.meshcore.contact_book import ContactBook

    client = _client(tmp_path, monkeypatch)
    monkeypatch.setattr(client._session, "contact_book", ContactBook(), raising=False)
    client._connected = True

    client._process_event_for_peers(verified("Bergblick", 100))  # heard via hop 13
    contact = client._session.contact_book.get_by_name("Bergblick")
    assert contact.out_path_len == -1  # unknown: DMs flood, openhop learns the route

    client._process_event_for_peers(
        {
            "type": EventType.MESH_NODE_DISCOVERED,
            "data": {"name": "Bergblick", "public_key": KEY, "path_hops": [], "direct_route": True},
        }
    )
    assert contact.out_path_len == 0  # it answered our zero-hop discover


def test_hop_count_from_the_encoded_path_length() -> None:
    from meshcore_console.meshcore.client import hop_count

    assert hop_count(0xFF) == 0  # direct DM: "unknown", was shown as 255 hops
    assert hop_count(3) == 3
    assert hop_count((1 << 6) | 2) == 2  # 2-byte hashes, 2 hops
    assert hop_count(None) == 0 and hop_count(0) == 0


def test_peer_list_is_bounded_and_keeps_what_matters(tmp_path, monkeypatch) -> None:
    from meshcore_console.meshcore import client as client_mod

    monkeypatch.setattr(client_mod, "MAX_PEERS", 3)
    client = _client(tmp_path, monkeypatch)

    def advert(name: str, key: str, ts: int) -> dict:
        event = verified(name, ts)
        event["data"]["public_key"] = key
        return event

    keys = {name: (name[0] * 2) * 32 for name in ("aa", "bb", "cc", "dd", "ee")}
    client._process_event_for_peers(advert("Alpha", keys["aa"], 1))
    client._process_event_for_peers(advert("Bravo", keys["bb"], 2))
    client._process_event_for_peers(advert("Charlie", keys["cc"], 3))
    client.set_favorite(keys["aa"][:16], True)  # oldest, but a favourite
    client.ensure_dm_channel("Bravo")  # has a DM thread

    client._process_event_for_peers(advert("Delta", keys["dd"], 4))
    assert sorted(p.display_name for p in client.list_peers()) == ["Alpha", "Bravo", "Delta"]
    assert client._db.execute("SELECT COUNT(*) FROM peers").fetchone()[0] == 3


def test_routes_are_not_restored_from_stored_advert_paths(tmp_path, monkeypatch) -> None:
    from meshcore_console.meshcore.contact_book import ContactBook

    client = _client(tmp_path, monkeypatch)
    client._process_event_for_peers(verified("Bergblick", 100))  # stored last_path ["13"]
    book = ContactBook()
    monkeypatch.setattr(client._session, "contact_book", book, raising=False)

    client._seed_contact_book()  # what connect() does

    assert book.get_by_name("Bergblick").out_path_len == -1


def _advert(name: str, key: str, ts: int) -> dict:
    event = verified(name, ts)
    event["data"]["public_key"] = key
    return event


def test_a_saved_password_stays_with_its_key_not_its_name(tmp_path, monkeypatch) -> None:
    """Eviction frees a name, and a new key may take it; the repeater's saved
    password must not be offered to that key."""
    from meshcore_console.meshcore import client as client_mod

    monkeypatch.setattr(client_mod, "MAX_PEERS", 2)
    client = _client(tmp_path, monkeypatch)
    hill, thief = "aa" * 32, "ee" * 32
    client._process_event_for_peers(_advert("Hill repeater", hill, 1))
    client._repeater_password_store.save_password(hill, "s3cret")
    client._process_event_for_peers(_advert("Other", "bb" * 32, 2))
    client._process_event_for_peers(_advert("Third", "cc" * 32, 3))  # evicts Hill
    client._process_event_for_peers(_advert("Hill repeater", thief, 4))

    owners = {p.display_name: p.public_key for p in client.list_peers()}
    assert owners["Hill repeater"] == thief
    assert client.get_saved_repeater_password("Hill repeater") is None

    client._process_event_for_peers(_advert("Hill repeater", hill, 5))  # the real one is back
    assert client.get_saved_repeater_password("Hill repeater (aaaaaa)") == "s3cret"


def test_a_password_is_saved_for_the_repeaters_key(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    client._process_event_for_peers(verified("Bergblick", 1))
    client._connected = True

    async def login(peer_name, password):
        return {"success": True, "is_admin": True}

    monkeypatch.setattr(client._session, "send_repeater_login", login, raising=False)
    client.login_to_repeater("Bergblick", "pw", save_password=True)
    assert client._repeater_password_store.list_saved() == [KEY]
    client.delete_saved_repeater_password("Bergblick")
    assert client.get_saved_repeater_password("Bergblick") is None


def test_manual_review_uses_latest_verified_key_and_keeps_packets(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    client._settings.auto_add_contacts = False
    packet = {"type": EventType.PACKET, "data": {"advert_name": "Raw", "sender_pubkey": KEY}}
    client._append_event(packet)
    client.poll_events()
    assert not client.pending_contacts()
    assert any(p["data"].get("advert_name") == "Raw" for p in client.list_stored_packets())
    assert not client.add_pending_contact(KEY)

    client._process_event_for_peers(verified("Bravo", 5))
    client._process_event_for_peers(verified("Replay", 4))
    assert client.pending_contacts() == {KEY: "Bravo"}
    assert not client.list_peers()
    assert not client._advert_timestamps
    assert client.add_pending_contact(KEY)
    assert not client.pending_contacts()
    assert not client.add_pending_contact(KEY)
    client._process_event_for_peers(verified("Charlie", 6))
    assert [p.display_name for p in client.list_peers()] == ["Charlie"]
    assert client._peer_store.get("Charlie").public_key == KEY


def test_auto_add_type_and_hop_filters_round_trip(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    settings = client.get_settings()
    settings.auto_add_types = 1 << 4
    settings.auto_add_max_hops = 1
    settings.replace_oldest_contact = False
    client._settings_store.save(settings)
    client._settings = client._settings_store.load()
    assert client.get_settings() == settings
    for kind in (0, 1, 2, 3, 4):
        evt = _advert(str(kind), f"{kind:02x}" * 32, 1)
        evt["data"].update(contact_type=kind, inbound_path=b"abc", path_len_encoded=0x81)
        client._process_event_for_peers(evt)
    assert [p.display_name for p in client.list_peers()] == ["4"]
    assert len(client.pending_contacts()) == 4
    other = verified("Sensor", 5)
    other["data"].update(contact_type=4, inbound_path=b"abcd", path_len_encoded=0x42)
    client._process_event_for_peers(other)
    assert KEY in client.pending_contacts()
    client._settings.auto_add_max_hops = 0
    other["data"].update(inbound_path=b"", path_len_encoded=0x80, advert_timestamp=6)
    client._process_event_for_peers(other)
    assert KEY not in client.pending_contacts()
    assert client._peer_store.get("Sensor").public_key == KEY


def test_pending_queue_bounded_and_approval_does_not_replace_names(tmp_path, monkeypatch):
    from meshcore_console.meshcore import client as client_mod

    monkeypatch.setattr(client_mod, "MAX_PENDING_CONTACTS", 1)
    client = _client(tmp_path, monkeypatch)
    client._process_event_for_peers(verified("Alice", 1))
    client._settings.auto_add_contacts = False
    client._process_event_for_peers(_advert("Bob", "cc" * 32, 1))
    client._process_event_for_peers(_advert("Alice", "dd" * 32, 2))
    assert not client.add_pending_contact("cc" * 32)
    assert client.add_pending_contact("dd" * 32)
    assert client._peer_store.get("Alice").public_key == KEY
    assert client._peer_store.get("Alice (dddddd)").public_key == "dd" * 32


def test_full_table_declines_without_an_eligible_victim(tmp_path, monkeypatch):
    from meshcore_console.meshcore import client as client_mod

    monkeypatch.setattr(client_mod, "MAX_PEERS", 1)
    client = _client(tmp_path, monkeypatch)
    client._process_event_for_peers(verified("Alice", 1))
    client._settings.replace_oldest_contact = False
    key = "ab" * 32
    client._process_event_for_peers(_advert("Bob", key, 1))
    assert not client.add_pending_contact(key)
    client._settings.replace_oldest_contact = True
    client.set_favorite(KEY[:16], True)
    assert not client.add_pending_contact(key)
    assert len(client.list_peers()) == len(client._peer_store) == 1
    assert key not in client._advert_timestamps
    client.set_favorite(KEY[:16], False)
    assert client.add_pending_contact(key)
    assert [p.display_name for p in client.list_peers()] == ["Bob"]
