"""Scope labels from the same wire fields available in saved packet events."""

import json
from unittest.mock import Mock

import pytest
from openhop_core.protocol.identity import LocalIdentity
from openhop_core.protocol.packet_builder import PacketBuilder

from meshcore_console.core.models import Channel
from meshcore_console.core.services import MeshcoreService
from meshcore_console.meshcore.packet_codec import packet_to_dict
from meshcore_console.meshcore.region import apply_region_scope
from meshcore_console.ui_gtk.views.analyzer import AnalyzerView, scope_text


def record(route="flood", scope="#local"):
    packet = PacketBuilder.create_self_advert(LocalIdentity(), "test", route_type=route)
    if scope:
        apply_region_scope(packet, scope)
    event = json.loads(json.dumps({"type": "packet", "data": packet_to_dict(packet)}))
    view = Mock(spec=AnalyzerView)
    view._parse_event_timestamp.return_value = ("12:00", "2026-12-21")
    return AnalyzerView._event_to_record(view, event)


@pytest.fixture
def service():
    client = Mock(spec=MeshcoreService)
    client.get_settings.return_value.flood_region = ""
    client.list_channels.return_value = [Channel("public", "#public")]
    client.get_channel_region_scope.return_value = None
    return client


def test_resolve_saved_packet_against_current_settings(service):
    packet = record()
    assert scope_text(packet, service) == "Unknown region"
    service.get_settings.return_value.flood_region = "#local"
    assert scope_text(packet, service) == "#local (local match)"
    service.get_channel_region_scope.return_value = "local"
    assert scope_text(packet, service) == "#local (local match)"
    service.get_settings.return_value.flood_region = "invalid♥"
    assert scope_text(packet, service) == "#local (local match)"
    packet.raw_hex = "invalid"
    assert scope_text(packet, service) == "Unknown region"


def test_scope_only_on_applicable_routes(service):
    assert scope_text(record(scope=None), service) == "Unscoped"
    assert scope_text(record("direct", None), service) is None
    packet = record()
    packet.transport_codes = [0, 1234]
    assert scope_text(packet, service) == "Unscoped (wildcard)"
    packet.transport_codes = None
    assert scope_text(packet, service) == "Unknown"
    service.list_channels.assert_not_called()


def test_colliding_region_codes_are_ambiguous(service, monkeypatch):
    packet = record()
    service.get_settings.return_value.flood_region = "#one"
    service.get_channel_region_scope.return_value = "#two"
    monkeypatch.setattr(
        "openhop_core.protocol.transport_keys.calc_transport_code",
        lambda key, pkt: packet.transport_codes[0],
    )
    assert scope_text(packet, service) == "Multiple matches (#one, #two)"
