"""Exercise the real dispatcher and serialized packets without a radio."""

from types import SimpleNamespace

import pytest
from openhop_core.node.dispatcher import Dispatcher
from openhop_core.protocol.constants import (
    ROUTE_TYPE_DIRECT,
    ROUTE_TYPE_FLOOD,
    ROUTE_TYPE_TRANSPORT_FLOOD,
)
from openhop_core.protocol.identity import LocalIdentity
from openhop_core.protocol.packet import Packet
from openhop_core.protocol.transport_keys import calc_transport_code

from meshcore_console.meshcore.adverts import AdvertOptions, AdvertSchedule
from meshcore_console.meshcore.operations import send_advert
from meshcore_console.meshcore.region import region_transport_key


class Capture:
    async def send(self, raw):
        self.packet = Packet()
        assert self.packet.read_from(raw)
        return {"airtime_ms": 123}


@pytest.mark.parametrize("width", [1, 2, 3])
@pytest.mark.parametrize("region", [None, "local"])
async def test_advert_options_are_packet_local(width, region):
    radio = Capture()
    dispatcher = Dispatcher(radio)
    dispatcher.default_flood_transport_key = region_transport_key("#other")
    dispatcher.set_default_path_hash_mode(width % 3)

    async def send(options, route="flood"):
        result = await send_advert(
            node=SimpleNamespace(dispatcher=dispatcher),
            identity=LocalIdentity(),
            default_name="test",
            emit=lambda _: None,
            logger=lambda _: None,
            route_type=route,
            options=options,
        )
        assert result["success"]
        assert result["tx_metadata"]["airtime_ms"] == 123
        return radio.packet

    options = AdvertOptions(width, region)
    packet = await send(options)
    assert packet.get_path_hash_size() == width
    if region:
        assert packet.get_route_type() == ROUTE_TYPE_TRANSPORT_FLOOD
        assert packet.transport_codes[0] == calc_transport_code(
            region_transport_key("#local"), packet
        )
    else:
        assert packet.get_route_type() == ROUTE_TYPE_FLOOD

    packet = await send(options, "direct")
    assert packet.get_route_type() == ROUTE_TYPE_DIRECT
    packet = await send(None)
    assert packet.get_path_hash_size() == width % 3 + 1
    assert packet.transport_codes[0] == calc_transport_code(region_transport_key("#other"), packet)


def test_bad_scope_does_not_fall_back_to_plain_flood():
    with pytest.raises(ValueError):
        AdvertOptions(1, " # ")
    with pytest.raises(ValueError):
        AdvertOptions(4, None)


def test_schedule_keeps_cadence_and_skips_missed_slots():
    schedule = AdvertSchedule(interval=60, next_due=100, end=400)
    assert not schedule.take_due(99)
    assert schedule.take_due(100)
    assert not schedule.take_due(100)
    assert schedule.take_due(335)
    assert schedule.next_due == 340
    assert not schedule.take_due(335)
    assert schedule.take_due(340)
    assert not schedule.take_due(400)
