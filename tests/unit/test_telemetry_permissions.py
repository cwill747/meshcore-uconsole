"""Exercise actual Cayenne payloads and upgrade behavior for telemetry privacy."""

from __future__ import annotations

import pytest

from meshcore_console.meshcore.cayenne_lpp import encode_telemetry
from meshcore_console.meshcore.config import runtime_config_from_settings
from meshcore_console.meshcore.contact_book import Contact
from meshcore_console.meshcore.db import open_db
from meshcore_console.meshcore.session import OpenHopCoreSession
from meshcore_console.meshcore.settings import MeshcoreSettings
from meshcore_console.meshcore.settings_store import SettingsStore


@pytest.mark.parametrize(
    "allow,favorites,share,access",
    [
        (False, False, True, "off"),
        (True, True, True, "favorites"),
        (True, False, True, "all"),
        (True, False, False, "off"),
    ],
)
def test_old_database_preserves_location_audience(tmp_path, allow, favorites, share, access):
    conn = open_db(str(tmp_path / "legacy.db"))
    store = SettingsStore(conn)
    store.save_value("allow_telemetry", str(allow))
    store.save_value("telemetry_favorites_only", str(favorites))
    store.save_value("share_position", str(share))
    settings = store.load()
    assert settings.telemetry_location == access
    settings.share_position = not share
    store.save(settings)
    assert store.load().telemetry_location == access
    store.save_value("telemetry_location", "invalid")
    assert store.load().telemetry_location == "off"
    conn.close()


def test_legacy_invalid_audience_never_opens_location_to_everyone(tmp_path):
    conn = open_db(str(tmp_path / "legacy.db"))
    store = SettingsStore(conn)
    store.save_value("share_position", "True")
    store.save_value("allow_telemetry", "True")
    assert store.load().telemetry_location == "off"
    store.save_value("telemetry_favorites_only", "broken")
    settings = store.load()
    assert not settings.allow_telemetry
    assert settings.telemetry_location == "off"
    conn.close()


@pytest.fixture
def session():
    return OpenHopCoreSession(runtime_config_from_settings(MeshcoreSettings()))


CONTACT = Contact(name="peer", public_key="12" * 32)
BATTERY = encode_telemetry(1, voltage=4.1)
BOTH = encode_telemetry(1, voltage=4.1, lat=1.25, lon=-12.5)


@pytest.mark.parametrize(
    "base,location,favorite,mask,expected",
    [
        ("off", "all", True, 0, None),
        ("favorites", "all", False, 0, None),
        ("favorites", "all", True, 0, BOTH),
        ("favorites", "all", None, 0, None),
        ("all", "favorites", None, 0, BATTERY),
        ("all", "favorites", False, 0, BATTERY),
        ("all", "favorites", True, 0, BOTH),
        ("all", "off", True, 0, BATTERY),
        ("all", "invalid", True, 0, BATTERY),
        ("all", "all", False, 0, BOTH),
        ("all", "all", False, 1, None),
        ("all", "all", False, 2, BATTERY),
        ("all", "all", True, 3, None),
    ],
)
def test_reply_permissions_and_request_mask(session, base, location, favorite, mask, expected):
    session.set_telemetry_data_fn(
        lambda: {
            "allow": base != "off",
            "favorites_only": base == "favorites",
            "location_access": location,
            "lat": 1.25,
            "lon": -12.5,
            "voltage": 4.1,
        }
    )
    if favorite is not None:
        session.set_is_favorite_fn(lambda key: key == CONTACT.public_key and favorite)
    reply = session._build_telemetry_handler()
    assert reply(CONTACT, 0, bytes([mask])) == expected
    assert reply(None, 0, b"") is None


def test_no_reply_without_permitted_sensor_data(session):
    session.set_telemetry_data_fn(lambda: {"allow": True, "location_access": "off"})
    assert session._build_telemetry_handler()(CONTACT, 0, b"") is None
