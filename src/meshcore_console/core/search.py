"""What the search bars match: nodes by name or key, channels by name."""

from __future__ import annotations

from meshcore_console.core.models import Peer


def peer_matches(peer: Peer, query: str) -> bool:
    """True if ``query`` is part of the peer's name (case-insensitive) or the
    start of its public key.

    The key prefix makes the hex ids the mesh shows elsewhere searchable: a
    path hop such as "13" lists every node whose key starts with 13, and a
    neighbour's 6-byte prefix finds that neighbour."""
    q = query.strip().casefold()
    if not q:
        return True
    return q in peer.display_name.casefold() or (peer.public_key or "").casefold().startswith(q)


def text_matches(query: str, *texts: str | None) -> bool:
    """True if ``query`` is part of any of ``texts`` (case-insensitive)."""
    q = query.strip().casefold()
    return not q or any(q in t.casefold() for t in texts if t)


def best_matches(peers: list[Peer], query: str) -> list[Peer]:
    """The peers matching ``query``, best first: names starting with the query,
    then favourites, then the most recently heard."""
    q = query.strip().casefold()

    def heard(peer: Peer) -> float:
        return peer.last_advert_time.timestamp() if peer.last_advert_time else 0.0

    return sorted(
        (p for p in peers if peer_matches(p, q)),
        key=lambda p: (not p.display_name.casefold().startswith(q), not p.is_favorite, -heard(p)),
    )
