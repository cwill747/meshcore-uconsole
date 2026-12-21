"""Identify a packet's scope from locally configured names, including stored RX."""

from __future__ import annotations

from collections.abc import Iterable

from .region import normalize_region_scope, region_transport_key


def matching_regions(
    header: int | None, payload_hex: str, code: int, regions: Iterable[str | None]
) -> list[str]:
    """Compare the first transport code against known scopes for this payload.

    The code is only 16 bits. Return every match rather than guessing when
    two regions collide. No path or decrypted text enters the calculation.
    """
    from openhop_core.protocol.packet import Packet
    from openhop_core.protocol.transport_keys import calc_transport_code

    if header is None or not payload_hex or not code:
        return []
    packet = Packet()
    packet.header = header
    try:
        packet.payload = bytearray.fromhex(payload_hex)
    except ValueError:
        return []
    packet.payload_len = len(packet.payload)

    names: set[str] = set()
    for region in regions:
        try:
            name = normalize_region_scope(region)
        except ValueError:
            continue  # Older settings can contain invalid names.
        if name:
            names.add(name)
    return sorted(
        name for name in names if calc_transport_code(region_transport_key(name), packet) == code
    )
