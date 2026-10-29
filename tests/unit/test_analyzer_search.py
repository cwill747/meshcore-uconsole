"""What the analyzer's search and type filter keep."""

from __future__ import annotations

from meshcore_console.core.enums import AnalyzerFilter
from meshcore_console.ui_gtk.views.analyzer import PacketRecord, packet_matches, type_matches


def _record(**kw) -> PacketRecord:
    base = dict(
        timestamp="09:41:08.68",
        date="2026-10-29",
        packet_type="GRP_TXT",
        node="Berlin Mitte+",
        content="#berlin: hallo",
        rssi=-80,
        snr=5.0,
        packet_id="p1",
        raw_hex="",
        payload_text="",
        route_type="FLOOD",
        path_len=2,
        path_hops=["13", "A1"],
        packet_hash="9F3A1C0B",
    )
    base.update(kw)
    return PacketRecord(**base)


def test_search_finds_node_text_hash_and_hop() -> None:
    r = _record()
    for q in ("mitte", "HALLO", "9f3a", "13", "a1", ""):
        assert packet_matches(r, q), q
    assert not packet_matches(r, "kreuzberg")
    assert not packet_matches(_record(packet_hash="FF"), "3")  # a hop matches from its start


def test_type_filter() -> None:
    assert type_matches("GRP_TXT", AnalyzerFilter.ALL)
    assert type_matches("PATH", AnalyzerFilter("PATH"))
    assert type_matches("TRACE", AnalyzerFilter("PATH"))
    assert not type_matches("ADVERT", AnalyzerFilter("PATH"))
