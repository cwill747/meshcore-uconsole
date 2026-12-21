"""SQLite database connection and migration system."""

from __future__ import annotations

import hashlib
import logging
import sqlite3

from .channel_db import PUBLIC_CHANNEL_SECRET
from .paths import db_path, make_private

logger = logging.getLogger(__name__)

SCHEMA_V1 = """\
CREATE TABLE schema_version (
    version INTEGER NOT NULL
);

INSERT INTO schema_version (version) VALUES (1);

CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE channels (
    channel_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    unread_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE channel_secrets (
    name TEXT PRIMARY KEY,
    secret TEXT NOT NULL
);

CREATE TABLE peers (
    peer_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    signal_quality INTEGER,
    public_key TEXT,
    last_advert_time TEXT,
    last_path TEXT,
    is_repeater INTEGER NOT NULL DEFAULT 0,
    rssi INTEGER,
    snr REAL,
    latitude REAL,
    longitude REAL,
    location_updated TEXT
);

CREATE TABLE messages (
    message_id TEXT PRIMARY KEY,
    sender_id TEXT NOT NULL,
    body TEXT NOT NULL,
    channel_id TEXT NOT NULL DEFAULT 'public',
    created_at TEXT NOT NULL,
    is_outgoing INTEGER NOT NULL DEFAULT 0,
    path_len INTEGER NOT NULL DEFAULT 0,
    snr REAL,
    rssi INTEGER
);

CREATE TABLE packets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    data TEXT NOT NULL
);
"""

# Each migration takes the database from version N to N+1.
# Index 0 = v0 -> v1 (initial schema creation).
MIGRATIONS: list[tuple[str, ...]] = [
    tuple(stmt.strip() for stmt in SCHEMA_V1.split(";") if stmt.strip()),
    # v1 -> v2: add peer_name column to channels for original-case contact names
    ("ALTER TABLE channels ADD COLUMN peer_name TEXT",),
    # v2 -> v3: add path_hops column to messages for route visualization
    ("ALTER TABLE messages ADD COLUMN path_hops TEXT",),
    # v3 -> v4: add is_favorite column to peers for user-pinned contacts/repeaters
    ("ALTER TABLE peers ADD COLUMN is_favorite INTEGER NOT NULL DEFAULT 0",),
    # v4 -> v5: add kind column to channels ("group" or "dm")
    (
        "ALTER TABLE channels ADD COLUMN kind TEXT NOT NULL DEFAULT 'group'",
        # Backfill: channels with a peer_name are DM channels
        "UPDATE channels SET kind = 'dm' WHERE peer_name IS NOT NULL",
    ),
    # v5 -> v6: add repeater_passwords table
    (
        """CREATE TABLE IF NOT EXISTS repeater_passwords (
            peer_name TEXT PRIMARY KEY,
            password TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
    ),
    # v6 -> v7: backfill channel_secrets for group channels added before the
    # fix for issue #81. The secret is sha256("#" + name)[:32], which cannot be
    # expressed in SQL, so the work happens in _backfill_channel_secrets();
    # this entry exists only to bump the schema version.
    (),
    # v7 -> v8: add region_scope column to channel_secrets for per-channel
    # region scoping (issue #90). NULL means "use the app default scope".
    # The ALTER runs in _add_region_scope_column() so it stays idempotent
    # when schema_version is behind the actual schema.
    (),
    # v8 -> v9: DM threads move to their own id namespace ("dm:<name>"); they
    # used to share ids with group channels of the same name.
    (
        "UPDATE messages SET channel_id = 'dm:' || channel_id WHERE channel_id IN "
        "(SELECT channel_id FROM channels WHERE kind = 'dm' AND channel_id NOT LIKE 'dm:%')",
        "UPDATE channels SET channel_id = 'dm:' || channel_id "
        "WHERE kind = 'dm' AND channel_id NOT LIKE 'dm:%'",
    ),
    # v9 -> v10: saved repeater passwords are bound to the repeater's public
    # key instead of its name.  The table is rebuilt in
    # _bind_repeater_passwords_to_keys() so it stays idempotent when
    # schema_version is behind the actual schema.
    (),
    # v10 -> v11: DM threads are keyed by the peer's public key ("dm:<key>")
    # instead of its name; the move happens in _key_dm_threads().
    (),
    # v11 -> v12: keep the associated frame as long as its message.
    (),
]


def _add_message_packets(conn: sqlite3.Connection) -> None:
    if "packet_data" not in {row[1] for row in conn.execute("PRAGMA table_info(messages)")}:
        conn.execute("ALTER TABLE messages ADD COLUMN packet_data TEXT")
    # Only received group messages used the packet hash as their stable ID.
    # Never pair messages by text, sender or proximity in the feed. A repeated
    # frame can have a different route, so require the saved path to agree.
    conn.execute("""
        WITH frames AS (
            SELECT upper(json_extract(data, '$.data.packet_hash')) AS hash,
                   json_extract(data, '$.data') AS packet
            FROM packets
            WHERE json_valid(data) AND json_extract(data, '$.type') = 'packet'
              AND json_extract(data, '$.data.payload_type_name') = 'GRP_TXT'
        )
        UPDATE messages AS m SET packet_data = f.packet
        FROM (
            SELECT hash, packet, coalesce(json_extract(packet, '$.path_hops'), '[]') AS hops
            FROM frames GROUP BY hash, hops HAVING count(*) = 1
        ) AS f
        WHERE m.is_outgoing = 0 AND m.channel_id NOT LIKE 'dm:%'
          AND m.packet_data IS NULL AND length(m.message_id) = 16 AND m.message_id NOT GLOB '*[^a-fA-F0-9]*'
          AND upper(m.message_id) = f.hash
          AND json(coalesce(m.path_hops, '[]')) = f.hops
    """)


def _get_version(conn: sqlite3.Connection) -> int:
    """Return the current schema version, or 0 if no schema_version table."""
    try:
        row = conn.execute("SELECT version FROM schema_version").fetchone()
        return row[0] if row else 0
    except sqlite3.OperationalError:
        return 0


def _backfill_channel_secrets(conn: sqlite3.Connection) -> None:
    """Derive missing secrets for group channels (issue #81).

    Hashtag channels added before the fix have a row in `channels` but none in
    `channel_secrets`, so sending to them failed with "not in provided
    channels_config". Derive the secret for any such channel.

    Public is special: its secret is a fixed constant shared by all MeshCore
    devices, *not* the derived sha256("#Public")[:32]. It is normally seeded by
    ChannelDatabase.__init__, but that runs after open_db() -> _migrate(), so we
    cannot assume it is present yet. Seed it here and exclude it from derivation;
    otherwise the backfill would mint a bogus derived secret for #public and
    break decryption on the default channel.

    Idempotent: channels that already have a secret (matched case-insensitively)
    are left untouched.
    """
    # Seed Public up-front so it is never treated as an orphan needing derivation.
    conn.execute(
        "INSERT OR IGNORE INTO channel_secrets (name, secret) VALUES (?, ?)",
        ("Public", PUBLIC_CHANNEL_SECRET),
    )

    # LOWER() on both sides: SQLite binds COLLATE NOCASE to a column, not to an
    # expression like LTRIM(...), so relying on it here would silently compare
    # case-sensitively.
    rows = conn.execute(
        """SELECT c.channel_id, c.display_name FROM channels c
           WHERE c.kind = 'group'
             AND LOWER(c.channel_id) != 'public'
             AND NOT EXISTS (
                 SELECT 1 FROM channel_secrets s
                 WHERE LOWER(s.name) = LOWER(c.channel_id)
                    OR LOWER(s.name) = LOWER(LTRIM(c.display_name, '#'))
             )"""
    ).fetchall()
    for channel_id, display_name in rows:
        # Lowercase: the derived secret is keyed on the lowercased name (see
        # derive_channel_secret), so the stored name must match, or peers using
        # the same channel would end up with a different key.
        name = ((display_name or "").lstrip("#") or channel_id).strip().lower()
        secret = hashlib.sha256(f"#{name}".encode()).hexdigest()[:32]
        conn.execute(
            "INSERT OR IGNORE INTO channel_secrets (name, secret) VALUES (?, ?)",
            (name, secret),
        )
        logger.info("Backfilled channel secret for #%s (issue #81)", name)


def _add_region_scope_column(conn: sqlite3.Connection) -> None:
    """Add channel_secrets.region_scope if it is missing (issue #90)."""
    columns = [row[1] for row in conn.execute("PRAGMA table_info(channel_secrets)")]
    if "region_scope" not in columns:
        conn.execute("ALTER TABLE channel_secrets ADD COLUMN region_scope TEXT")


def _bind_repeater_passwords_to_keys(conn: sqlite3.Connection) -> None:
    """Key repeater_passwords by public key instead of peer name.

    A name is advertised by whoever holds a key, so a password saved under a
    name was offered to any key that later took the name.  Each password moves
    to the key of the one peer of its name; one whose name no peer (or more
    than one) has is dropped, as there is no telling whose it was.
    """
    columns = [row[1] for row in conn.execute("PRAGMA table_info(repeater_passwords)")]
    if "peer_name" not in columns:
        return
    conn.execute(
        """CREATE TABLE repeater_passwords_by_key (
            public_key TEXT PRIMARY KEY,
            password TEXT NOT NULL,
            created_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """INSERT OR IGNORE INTO repeater_passwords_by_key (public_key, password, created_at)
           SELECT LOWER(p.public_key), r.password, r.created_at
           FROM repeater_passwords r JOIN peers p ON p.display_name = r.peer_name
           WHERE p.public_key IS NOT NULL AND p.public_key != ''
             AND (SELECT COUNT(*) FROM peers q WHERE q.display_name = r.peer_name) = 1"""
    )
    (before,) = conn.execute("SELECT COUNT(*) FROM repeater_passwords").fetchone()
    (after,) = conn.execute("SELECT COUNT(*) FROM repeater_passwords_by_key").fetchone()
    if dropped := before - after:
        logger.info("Dropped %d saved repeater password(s) of no single known key", dropped)
    conn.execute("DROP TABLE repeater_passwords")
    conn.execute("ALTER TABLE repeater_passwords_by_key RENAME TO repeater_passwords")


def _key_dm_threads(conn: sqlite3.Connection) -> None:
    """Move DM threads from name ids ("dm:bob") to key ids ("dm:<public key>").

    A name id split a renamed peer's conversation in two and gave "Bob" and
    "bob" one thread.  A thread moves to the key of the one peer with its
    peer_name; threads that land on one key (a renamed peer's old and new
    thread) are merged.  A thread of no single known key keeps its name id.
    Idempotent: a thread already on its key is left alone.
    """
    keys: dict[str, set[str]] = {}
    for name, key in conn.execute(
        "SELECT display_name, LOWER(public_key) FROM peers "
        "WHERE public_key IS NOT NULL AND public_key != ''"
    ):
        keys.setdefault(name, set()).add(key)
    threads = conn.execute(
        "SELECT channel_id, unread_count, peer_name FROM channels WHERE kind = 'dm'"
    ).fetchall()
    for channel_id, unread, peer_name in threads:
        found = keys.get(peer_name or "", set())
        if len(found) != 1:
            continue
        new_id = "dm:" + next(iter(found))
        if new_id == channel_id:
            continue
        conn.execute(
            "UPDATE messages SET channel_id = ? WHERE channel_id = ?", (new_id, channel_id)
        )
        merged = conn.execute(
            "SELECT unread_count FROM channels WHERE channel_id = ?", (new_id,)
        ).fetchone()
        if merged is None:
            conn.execute(
                "UPDATE channels SET channel_id = ? WHERE channel_id = ?", (new_id, channel_id)
            )
        else:
            conn.execute(
                "UPDATE channels SET unread_count = ? WHERE channel_id = ?",
                (merged[0] + unread, new_id),
            )
            conn.execute("DELETE FROM channels WHERE channel_id = ?", (channel_id,))


def _migrate(conn: sqlite3.Connection) -> None:
    """Run any outstanding migrations."""
    current = _get_version(conn)
    target = len(MIGRATIONS)
    if current >= target:
        return
    logger.info("Migrating database from v%d to v%d", current, target)
    # One transaction for the whole upgrade (SQLite DDL is transactional).
    # Python's sqlite3 runs DDL outside its implicit transactions, so each
    # ALTER used to commit on its own while the version was bumped only at the
    # end: an interrupted upgrade (power loss on a battery handheld) left
    # columns that the next start's ALTER rejected as duplicates, forever.
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Another opener may have finished the upgrade while we waited for the lock.
        current = _get_version(conn)
        if current >= target:
            conn.rollback()
            return
        for version_index in range(current, target):
            for stmt in MIGRATIONS[version_index]:
                conn.execute(stmt)
        # Data backfills run after all DDL so the columns they read (e.g.
        # channels.kind, added in v5) are guaranteed to exist.
        if current < 7:
            _backfill_channel_secrets(conn)
        if current < 8:
            _add_region_scope_column(conn)
        if current < 10:
            _bind_repeater_passwords_to_keys(conn)
        if current < 11:
            _key_dm_threads(conn)
        if current < 12:
            _add_message_packets(conn)
        conn.execute("UPDATE schema_version SET version = ?", (target,))
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def open_db(path: str | None = None) -> sqlite3.Connection:
    """Open (and migrate if needed) the application database."""
    db = db_path() if path is None else __import__("pathlib").Path(path)
    db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # check_same_thread=False is required because openhop_core reads the
    # channel_secrets table from the meshcore-aio thread while the connection
    # is created on the main thread.  WAL mode makes concurrent access safe.
    conn = sqlite3.connect(str(db), check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    make_private(db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"))
    _migrate(conn)
    return conn
