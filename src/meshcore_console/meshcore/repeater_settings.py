"""Remote repeater settings over the CLI: what can be set, and how to talk about it.

A MeshCore repeater has no "dump all settings" request: every setting is one
``get <key>`` / ``set <key> <value>`` CLI round trip (admin login only), about
2-3 s each to a direct neighbour.  This module is the pure part: the schema
(keys, types and the limits firmware v1.16-v1.18 enforces), reply parsing and
command building.  Keys a repeater's firmware doesn't know answer with
something other than ``> value``; the UI hides those instead of keeping a
per-version table.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Callable

IDENTITY = "Identity & location"
GPS = "GPS"
ADVERTS = "Adverts"
REPEATING = "Repeating"
TIMING = "Timing"
RADIO = "Radio"
POWER = "Power"
ACCESS = "Access"
GROUPS = (IDENTITY, GPS, ADVERTS, REPEATING, TIMING, RADIO, POWER, ACCESS)

NAME_FORBIDDEN = "[]\\:,?*"  # firmware isValidName()


@dataclass(frozen=True)
class RepeaterSetting:
    key: str  # CLI key: "get <key>" / "set <key> <value>"
    label: str
    group: str
    kind: str  # "text" | "int" | "float" | "onoff" | "choice" | "radio" | "secret"
    help: str  # shown by the "?" next to the setting; from MeshCore's docs/cli_commands.md
    unit: str = ""
    minimum: float | None = None
    maximum: float | None = None
    zero_is_off: bool = False  # 0 is accepted outside [minimum, maximum]
    choices: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()  # what the form shows for each choice
    max_len: int = 0
    reboot: bool = False  # takes effect after a reboot
    dangerous: bool = False  # a wrong value can make the repeater unreachable
    get_command: str = ""  # if not "get <key>"
    set_prefix: str = ""  # if not "set <key>"
    echoes_value: bool = False  # a successful set answers with the value, not "OK"
    requires: str = ""  # not asked for when this key is unsupported
    instead_of: str = ""  # only for firmware that lacks this key
    min_version: tuple[int, int] = (0, 0)


SETTINGS: tuple[RepeaterSetting, ...] = (
    RepeaterSetting(
        "name",
        "Name",
        IDENTITY,
        "text",
        help="The name others see. Adverts have room for 23 bytes when they include a "
        "position, 31 without; an emoji takes several. Longer names are cut off.",
        max_len=31,
    ),
    RepeaterSetting(
        "lat",
        "Latitude",
        IDENTITY,
        "float",
        help="The saved position, in degrees. Adverts send it unless GPS > Location in "
        "adverts says otherwise.",
        minimum=-90,
        maximum=90,
    ),
    RepeaterSetting(
        "lon",
        "Longitude",
        IDENTITY,
        "float",
        help="The saved position, in degrees. West is negative.",
        minimum=-180,
        maximum=180,
    ),
    RepeaterSetting(
        "owner.info",
        "Owner info",
        IDENTITY,
        "text",
        help="Free text, e.g. contact details, for anyone who asks the repeater. "
        "Line breaks are kept.",
        max_len=119,
    ),
    RepeaterSetting(
        "gps",
        "GPS",
        GPS,
        "onoff",
        help="Turns the repeater's GPS receiver on or off. It uses extra battery while on.",
        get_command="gps",
        set_prefix="gps",
    ),
    RepeaterSetting(
        "gps.advert",
        "Location in adverts",
        GPS,
        "choice",
        help="Which position adverts carry: none, the last one from GPS, or the latitude and "
        "longitude saved under Identity & location. Anyone who hears an advert can read it. "
        "Default: saved position.",
        choices=("none", "share", "prefs"),
        labels=("None", "Last GPS position", "Saved position"),
        get_command="gps advert",
        set_prefix="gps advert",
        requires="gps",
    ),
    RepeaterSetting(
        "advert.loc",
        "Location in adverts",
        GPS,
        "choice",
        help="Whether adverts carry the latitude and longitude saved under Identity & "
        "location. Anyone who hears an advert can read it. Default: saved position.",
        choices=("none", "prefs"),
        labels=("None", "Saved position"),
        instead_of="gps.advert",  # v1.19 has it on boards without GPS too
    ),
    RepeaterSetting(
        "gps.period",
        "Update position",
        GPS,
        "choice",
        help="How often GPS looks for a position. Between updates it sleeps, which saves "
        "battery. Changing this also turns GPS on. Firmware 1.19 or newer.",
        choices=("0", "900", "3600", "21600", "86400"),
        labels=("Continuously", "Every 15 minutes", "Every hour", "Every 6 hours", "Every day"),
        get_command="gps period",
        set_prefix="gps period",
        requires="gps",
    ),
    RepeaterSetting(
        "advert.interval",
        "Local advert every",
        ADVERTS,
        "int",
        help="How often the repeater announces itself to direct neighbours only (zero hop). "
        "60-240 minutes, 0 = off.",
        unit="min",
        minimum=60,
        maximum=240,
        zero_is_off=True,
    ),
    RepeaterSetting(
        "flood.advert.interval",
        "Flood advert every",
        ADVERTS,
        "int",
        help="How often the repeater announces itself across the whole mesh. Repeaters "
        "pass it on up to their hop limits, so keep it rare. 3-168 hours, 0 = off. Default: 47.",
        unit="h",
        minimum=3,
        maximum=168,
        zero_is_off=True,
    ),
    RepeaterSetting(
        "repeat",
        "Repeat packets",
        REPEATING,
        "onoff",
        help="Passes on other nodes' packets. Off, it no longer extends the mesh. Default: on.",
    ),
    RepeaterSetting(
        "flood.max",
        "Max flood hops",
        REPEATING,
        "int",
        help="Flood packets that already travelled this many hops are not passed on. Default: 64.",
        unit="hops",
        minimum=0,
        maximum=64,
    ),
    RepeaterSetting(
        "flood.max.advert",
        "Max flood hops (adverts)",
        REPEATING,
        "int",
        help="The same limit for adverts only. Lower keeps distant nodes' adverts from using "
        "up airtime. Default: 8.",
        unit="hops",
        minimum=0,
        maximum=64,
    ),
    RepeaterSetting(
        "flood.max.unscoped",
        "Max flood hops (unscoped)",
        REPEATING,
        "int",
        help="The same limit for packets sent without a region. A low value such as 3 keeps "
        "them local. 255 means it was never set and follows Max flood hops.",
        unit="hops",
        minimum=0,
        maximum=64,
    ),
    RepeaterSetting(
        "loop.detect",
        "Loop detection",
        REPEATING,
        "choice",
        help="Drops flood packets that already passed through this repeater, which stops "
        "packet storms from a faulty node. With 1-byte hashes, minimal drops a packet at "
        "the 4th sighting and strict at the first; longer hashes drop sooner. Default: "
        "minimal since firmware 1.18, off before.",
        choices=("off", "minimal", "moderate", "strict"),
    ),
    RepeaterSetting(
        "path.hash.mode",
        "Path hash size",
        REPEATING,
        "choice",
        help="How many bytes identify each hop in this repeater's own adverts. Longer means "
        "fewer mix-ups but fewer hops, and firmware before 1.14 drops 2 and 3 bytes. It does "
        "not change which packets are passed on. Default: 1 byte.",
        choices=("0", "1", "2"),
        labels=("1 byte (up to 63 hops)", "2 bytes (up to 32 hops)", "3 bytes (up to 21 hops)"),
    ),
    RepeaterSetting(
        "multi.acks",
        "Multiple ACKs",
        REPEATING,
        "choice",
        help="Sends extra delivery confirmations, so fewer get lost, for a little more "
        "airtime. Default: off.",
        choices=("0", "1"),
        labels=("Off", "On"),
    ),
    RepeaterSetting(
        "dutycycle",
        "Duty cycle limit",
        TIMING,
        "float",
        help="The largest share of time the repeater may transmit. 100 = no limit. Some "
        "regions set a legal limit, such as 10 % on many EU channels. Less than 10 can stop "
        "a repeater on a slow radio setting from answering, and is left to the Console tab. "
        "Default: 50.",
        unit="%",
        minimum=10,
        maximum=100,
    ),
    RepeaterSetting(
        "af",
        "Airtime factor",
        TIMING,
        "float",
        help="The older form of the duty cycle limit: after sending, stay silent this many "
        "times as long. 1 = about 50 %, 9 = about 10 %. Default: 1.",
        minimum=0,
        maximum=9,
        instead_of="dutycycle",
    ),
    RepeaterSetting(
        "rxdelay",
        "RX delay base",
        TIMING,
        "float",
        help="Experimental. Holds back flood packets that arrived with a weak signal, so "
        "repeaters that heard them well go first. 0-20, 0 = off. Default: 0.",
        minimum=0,
        maximum=20,
    ),
    RepeaterSetting(
        "txdelay",
        "Flood TX delay factor",
        TIMING,
        "float",
        help="Scales the random wait before passing on a flood packet, so nearby repeaters "
        "don't all send at once. Higher means fewer collisions but slower delivery. "
        "0-2. Default: 0.5.",
        minimum=0,
        maximum=2,
    ),
    RepeaterSetting(
        "direct.txdelay",
        "Direct TX delay factor",
        TIMING,
        "float",
        help="The same random wait for packets that follow a known route. Fewer repeaters "
        "compete for those, so it can be lower. 0-2. Default: 0.3.",
        minimum=0,
        maximum=2,
    ),
    RepeaterSetting(
        "radio",
        "Frequency, bandwidth, SF, CR",
        RADIO,
        "radio",
        help="MHz,kHz,SF,CR e.g. 869.618,62.5,8,8 (EU/UK Narrow). Must match the rest of the "
        "mesh, or the repeater can't be reached. Takes effect after a reboot. Follow your "
        "local radio rules.",
        reboot=True,
        dangerous=True,
    ),
    RepeaterSetting(
        "tx",
        "TX power",
        RADIO,
        "int",
        help="Transmit power of the radio chip. Boards with an amplifier send more than this. "
        "Follow your local radio rules.",
        unit="dBm",
        minimum=-9,
        maximum=30,
    ),
    RepeaterSetting(
        "radio.rxgain",
        "Boosted receive",
        RADIO,
        "onoff",
        help="Makes the receiver more sensitive, so it hears weaker nodes, for slightly more "
        "battery use. Default: on, but it can be off after an update from old firmware.",
    ),
    RepeaterSetting(
        "powersaving",
        "Power saving",
        POWER,
        "onoff",
        help="Lets the repeater sleep between transmissions, for battery or solar power. Not "
        "every board supports it. Default: off.",
        get_command="powersaving",
        set_prefix="powersaving",
        echoes_value=True,
    ),
    RepeaterSetting(
        "guest.password",
        "Guest password",
        ACCESS,
        "secret",
        help="For guests, who can see the repeater's status but change nothing. Until one is "
        "set, guests need no password. Up to 15 characters, fewer with accents or emoji; leave empty to keep the current "
        "one.",
        max_len=15,
    ),
    RepeaterSetting(
        "ro.password",
        "Read-only password",
        ACCESS,
        "secret",
        help="Lets someone see more than a guest, but change nothing. Must differ from the "
        "other passwords, up to 15 characters. Leave empty to keep the current one; to turn it off, send "
        "'set ro.password' from the Console tab. Firmware 1.19 or newer.",
        max_len=15,
        min_version=(1, 19),
    ),
)

BY_KEY = {s.key: s for s in SETTINGS}


UNSUPPORTED = object()  # parse_get_reply(): the firmware doesn't know the key


def parse_get_reply(reply: str | None) -> str | object | None:
    """The value from a ``get`` reply ("> 869.618,62.5,8,8"); UNSUPPORTED when
    the firmware doesn't know the key ("??: key", "> unknown", an error); None
    for anything else."""
    if reply is None:
        return None
    if reply.startswith(">"):
        value = reply[1:].strip()
        return UNSUPPORTED if value == "unknown" else value
    if reply.startswith(("??", "unknown", "Unknown", "Err", "ERR")):
        return UNSUPPORTED
    return None


def parse_value(setting: RepeaterSetting, reply: str | None) -> str | object | None:
    """parse_get_reply() for ``setting``, some of which have replies of their own."""
    if reply is None:
        return None
    if setting.key in ("gps", "powersaving"):
        # "on, active, fix, 9 sats" (to v1.18), "> on, active, no fix, continuous" (v1.19)
        state, _, more = reply.removeprefix("> ").partition(",")
        if state in ("on", "off"):
            # to v1.18, "on, deactivated": powered, but the setting is off
            return "off" if more.strip().startswith("deactivated") else state
        missing = "not found" in reply or reply == "Can't find GPS"
        return UNSUPPORTED if missing else parse_get_reply(reply)
    if setting.key == "gps.period":
        # firmware before v1.19 takes this for "gps" and answers with the status
        match = re.match(r"> (\d+)", reply)
        return match[1] if match else UNSUPPORTED
    value = parse_get_reply(reply)
    if setting.key == "dutycycle" and isinstance(value, str):
        return value.rstrip("%")
    return value


def set_succeeded(reply: str | None) -> bool:
    """Firmware answers a successful ``set`` with "OK", "OK - reboot to apply",
    "OK - repeat is now ON", ...; errors start with "Error"/"ERROR"/"unknown"."""
    return bool(reply) and reply.lstrip("(").upper().startswith("OK")


def display_value(setting: RepeaterSetting, value: str) -> str:
    """A ``get`` value as the form shows it (owner info keeps line breaks as "|")."""
    return value.replace("|", "\n") if setting.key == "owner.info" else value


def validate(setting: RepeaterSetting, text: str) -> str:
    """The value to send for ``text``, or ValueError with a message for the form."""
    if setting.kind == "secret" and text != text.strip():
        raise ValueError("No leading or trailing spaces")
    text = text.strip() if setting.kind != "text" else text
    if setting.kind == "text":
        value = text.replace("\n", "|") if setting.key == "owner.info" else text.strip()
        if setting.key == "name":
            if not value:
                raise ValueError("Name can't be empty")
            bad = sorted({c for c in value if c in NAME_FORBIDDEN})
            if bad:
                raise ValueError(f"Name can't contain {' '.join(bad)}")
        if setting.max_len and len(value.encode()) > setting.max_len:
            raise ValueError(f"At most {setting.max_len} bytes")
        return value
    if setting.kind == "secret":
        if setting.max_len and len(text.encode()) > setting.max_len:
            raise ValueError(f"At most {setting.max_len} characters (fewer with accents or emoji)")
        return text
    if setting.kind == "onoff":
        if text not in ("on", "off"):
            raise ValueError("on or off")
        return text
    if setting.kind == "choice":
        if text not in setting.choices:
            raise ValueError("One of " + ", ".join(setting.choices))
        return text
    if setting.kind == "radio":
        return _validate_radio(text)
    number = _number(setting, text)
    return str(int(number)) if setting.kind == "int" else _float_text(number)


def changed_value(setting: RepeaterSetting, loaded: str | None, text: str) -> str | None:
    """What to send for a form field showing ``text``: None if it equals the
    value read from the repeater (or nothing was read); ValueError if invalid.
    A secret is never read back: any text in its field is a change."""
    if setting.kind == "secret":
        return validate(setting, text) if text else None
    if loaded is None or text == display_value(setting, loaded):
        return None  # firmware may report a value it would refuse, e.g. 255 hops
    if setting.kind == "choice" and not text:
        return None  # the repeater has a value this app doesn't list; left alone
    value = validate(setting, text)
    if setting.kind in ("float", "radio"):
        try:  # compare as the app would send it, not as firmware printed it
            loaded = validate(setting, loaded)
        except ValueError:
            pass
    return None if value == loaded else value


def set_command(setting: RepeaterSetting, value: str) -> str:
    return f"{setting.set_prefix or 'set ' + setting.key} {value}"


def in_sending_order(changes: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """``(command, key)`` pairs with the GPS switch last: setting an update
    interval turns GPS on, which would undo switching it off."""
    return sorted(changes, key=lambda change: change[1] == "gps")


# A CLI round trip: command -> the client's result dict ("success",
# "response_text"); MeshcoreService.send_repeater_command bound to a repeater.
RunCommand = Callable[[str], dict]


@dataclass
class ReadResult:
    values: dict[str, str] = field(default_factory=dict)
    unsupported: list[str] = field(default_factory=list)
    details: dict[str, str] = field(default_factory=dict)  # more than the value, to show
    failed: str | None = None  # the key reading stopped at (no or odd reply)


def read_settings(run: RunCommand, keys: list[str]) -> ReadResult:
    """Ask for each key in turn, except where another reply already rules it out.

    Stops at the first key without a usable reply: the repeater is out of
    reach or busy, and every further key would wait out its own timeout."""
    result = ReadResult()

    def ask(command: str) -> str | None:
        reply = run(command)
        return reply.get("response_text") if reply.get("success") else None

    for key in keys:
        setting = BY_KEY[key]
        if setting.requires in result.unsupported or setting.instead_of in result.values:
            result.unsupported.append(key)
            continue
        if setting.min_version > (0, 0):
            version = ask("ver")
            if version is None:
                result.failed = key
                break
            if _version(version) < setting.min_version:
                result.unsupported.append(key)
                continue
        if setting.kind == "secret":
            continue  # the reply would be the password
        text = ask(setting.get_command or f"get {key}")
        value = parse_value(setting, text)
        if value is UNSUPPORTED:
            result.unsupported.append(key)
        elif value is None:
            result.failed = key
            break
        else:
            result.values[key] = str(value)
            if key == "gps" and text:
                result.details[key] = text.removeprefix("> ")
    return result


def _version(reply: str) -> tuple[int, int]:
    """(1, 19) from "v1.19.0 (Build: ...)"; (0, 0) for a build that doesn't say."""
    match = re.search(r"v(\d+)\.(\d+)", reply)
    return (int(match[1]), int(match[2])) if match else (0, 0)


@dataclass
class SavedPosition:
    note: str  # what to tell the user
    position: tuple[str, str] | None = None  # read back from the repeater
    fix_age: str = ""  # not saved, because the position is this old
    unconfirmed: bool = False  # sent, but not read back: the old one may be gone


def _minutes(age: str) -> int:
    """ "12m" / "2h" as minutes; nothing accepted is less than any of them."""
    return int(age[:-1]) * (60 if age[-1] == "h" else 1) if age else -1


def save_gps_position(send: RunCommand, accepted_age: str = "") -> SavedPosition:
    """Make the repeater's GPS position its saved one, if it has a current one or
    one no older than ``accepted_age``, the ``fix_age`` the user has agreed to.

    "gps setloc" alone won't do: it saves a copy that firmware refreshes at an
    interval, 0,0 until the first time, and answers OK either way."""

    def ask(command: str) -> str | None:
        try:
            reply = send(command)
        except (TimeoutError, RuntimeError):  # a write may have gone through
            return None
        return reply.get("response_text") if reply.get("success") else None

    def saved_now() -> tuple[str, str] | None:
        values = [parse_get_reply(ask(f"get {key}")) for key in ("lat", "lon")]
        lat, lon = (v if isinstance(v, str) else None for v in values)
        return (lat, lon) if lat and lon else None

    def write(position: tuple[str, str]) -> bool:
        return all(set_succeeded(ask(f"set {k} {v}")) for k, v in zip(("lat", "lon"), position))

    lost = SavedPosition("Not confirmed; Load Identity & location to check.", unconfirmed=True)
    status = ask("gps")
    if status is None:
        return SavedPosition("No reply; nothing was saved.")
    if parse_value(BY_KEY["gps"], status) != "on":
        return SavedPosition("GPS is off; nothing was saved.")
    if "no fix" in status or "sats" not in status:
        return SavedPosition("GPS has no position yet; nothing was saved.")
    age = re.search(r"sats (\d+[mh]) ago", status)  # v1.19; before, only a current fix counts
    if age and _minutes(age[1]) > _minutes(accepted_age):
        return SavedPosition("Nothing was saved.", fix_age=age[1])

    if status.startswith("> "):  # v1.19 tells the receiver's own position
        fix = re.search(r": (-?\d+\.\d+), (-?\d+\.\d+)$", ask("gps fix") or "")
        if fix is None:
            return SavedPosition("GPS did not report a position; nothing was saved.")
        position = (fix[1], fix[2])
        if not write(position):
            return lost
        saved = saved_now()
        if saved is None or not _same_place(saved, position):
            return lost
    else:
        before = saved_now()
        if before is None:
            return SavedPosition("No reply; nothing was saved.")
        if not set_succeeded(ask("gps setloc")):
            return lost
        saved = saved_now()
        if saved is None:
            return lost
        if _same_place(saved, ("0", "0")):
            if not write(before):
                return lost
            return SavedPosition("GPS has no position yet; the saved one was kept.")
    return SavedPosition(f"Saved position: {', '.join(saved)}", saved)


def _same_place(a: tuple[str, str], b: tuple[str, str]) -> bool:
    """Within some 10 m: firmware rounds what it stores."""
    try:
        return all(abs(float(x) - float(y)) < 1e-4 for x, y in zip(a, b))
    except ValueError:
        return False


def redact(command: str, reply: str | None) -> tuple[str, str | None]:
    """A command and its reply without any password, for the event history."""
    secret = re.match(r"\s*(password|set (?:guest|ro)\.password)\s", command)
    if secret:
        command = f"{secret[1]} ***"
    if reply is not None and (
        reply.startswith("password now") or re.match(r"\s*get (guest|ro)\.password", command)
    ):
        reply = "***"
    return command, reply


@dataclass
class ApplyResult:
    key: str
    ok: bool
    reply: str  # the repeater's reply, or why there is none
    answered: bool = True  # False: it may or may not have been carried out


def apply_settings(run: RunCommand, changes: list[tuple[str, str]]) -> list[ApplyResult]:
    """Send ``(command, key)`` pairs in turn; stops after the first one without
    a reply: no further change goes out while the repeater doesn't answer."""
    results: list[ApplyResult] = []
    for command, key in changes:
        try:
            reply = run(command)
        except (TimeoutError, RuntimeError):  # keep what the earlier ones answered
            reply = {}
        text = reply.get("response_text") if reply.get("success") else None
        if text is None:
            results.append(ApplyResult(key, False, "No reply; Apply sends it again", False))
            break
        setting = BY_KEY.get(key)
        if setting is not None and setting.echoes_value:  # "on - Immediate effect"
            ok = text.lower().startswith(command.rsplit(" ", 1)[1])
        else:
            ok = set_succeeded(text)
        results.append(ApplyResult(key, ok, text))
    return results


def admin_password_command(password: str) -> str:
    """The admin password is changed with the ``password`` command, not ``set``."""
    if not password or len(password.encode()) > 15:
        raise ValueError("1-15 characters")
    if password != password.strip():
        raise ValueError("No leading or trailing spaces")
    return f"password {password}"


def _number(setting: RepeaterSetting, text: str) -> float:
    try:
        number = int(text) if setting.kind == "int" else float(text)
    except ValueError as exc:
        raise ValueError(
            "Must be a whole number" if setting.kind == "int" else "Must be a number"
        ) from exc
    if isinstance(number, float) and not math.isfinite(number):  # NaN passes every range check
        raise ValueError("Must be a number")
    if setting.zero_is_off and number == 0:
        return number
    low, high = setting.minimum, setting.maximum
    if (low is not None and number < low) or (high is not None and number > high):
        span = f"{low:g}-{high:g}" if low is not None and high is not None else ""
        if not span:
            span = f">= {low:g}" if low is not None else f"<= {high:g}"
        raise ValueError(f"Range {span}{' (or 0 = off)' if setting.zero_is_off else ''}")
    return number


def _validate_radio(text: str) -> str:
    """ "freq,bw,sf,cr" within the ranges firmware accepts (set radio)."""
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 4:
        raise ValueError("Four values: MHz,kHz,SF,CR")
    try:
        freq, bw = float(parts[0]), float(parts[1])
        sf, cr = int(parts[2]), int(parts[3])
    except ValueError as exc:
        raise ValueError("Numbers: MHz,kHz,SF,CR") from exc
    if not (150 <= freq <= 2500 and 7 <= bw <= 500 and 5 <= sf <= 12 and 5 <= cr <= 8):
        raise ValueError("150-2500 MHz, 7-500 kHz, SF 5-12, CR 5-8")
    return f"{_float_text(freq)},{_float_text(bw)},{sf},{cr}"


def _float_text(number: float) -> str:
    return f"{number:.6f}".rstrip("0").rstrip(".")
