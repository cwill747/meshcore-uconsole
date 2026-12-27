"""Remote repeater settings: firmware CLI replies, validation, batching."""

from __future__ import annotations

import pytest

from meshcore_console.meshcore import repeater_settings as rs


def test_get_replies_from_firmware() -> None:
    assert rs.parse_get_reply("> 869.618,62.5,8,8") == "869.618,62.5,8,8"
    assert rs.parse_get_reply("> ") == ""  # e.g. an empty guest password
    assert rs.parse_get_reply("??: loop.detect") is rs.UNSUPPORTED  # v1.16, unknown key
    assert rs.parse_get_reply("> unknown") is rs.UNSUPPORTED
    assert rs.parse_get_reply("OK") is None  # a late reply to an earlier set
    assert rs.parse_get_reply(None) is None


def test_set_replies_from_firmware() -> None:
    for ok in ("OK", "OK - reboot to apply", "(OK - stats reset)"):
        assert rs.set_succeeded(ok)
    for bad in (
        "Error: interval range is 3-168 hours",
        "Error, bad chars",
        "unknown config: x",
        "",
    ):
        assert not rs.set_succeeded(bad)


@pytest.mark.parametrize(
    ("key", "text", "sent"),
    [
        ("lat", " 51.3397 ", "51.3397"),
        ("lon", "-0.5", "-0.5"),
        ("advert.interval", "0", "0"),
        ("advert.interval", "120", "120"),
        ("flood.advert.interval", "168", "168"),
        ("radio", "869.618, 62.5, 8, 8", "869.618,62.5,8,8"),
        ("owner.info", "Erik\nLeipzig", "Erik|Leipzig"),
        ("repeat", "off", "off"),
        ("txdelay", "0.50", "0.5"),
        ("guest.password", "", ""),
    ],
)
def test_valid_values_are_sent_as_firmware_expects(key: str, text: str, sent: str) -> None:
    assert rs.validate(rs.BY_KEY[key], text) == sent


@pytest.mark.parametrize(
    ("key", "text"),
    [
        ("lat", "91"),
        ("lon", "east"),
        ("advert.interval", "30"),  # firmware: 60-240 or 0
        ("flood.advert.interval", "2"),  # firmware: 3-168 or 0
        ("flood.max", "65"),
        ("radio", "869.618,62.5,13,8"),
        ("radio", "869.618,62.5,8"),
        ("name", "a,b"),
        ("name", ""),
        ("name", "x" * 32),
        ("repeat", "yes"),
        ("loop.detect", "aggressive"),
    ],
)
def test_values_firmware_would_refuse_are_refused(key: str, text: str) -> None:
    with pytest.raises(ValueError):
        rs.validate(rs.BY_KEY[key], text)


def test_admin_password_command() -> None:
    assert rs.admin_password_command("s3cret") == "password s3cret"
    for bad in ("", "x" * 16, " lead"):
        with pytest.raises(ValueError):
            rs.admin_password_command(bad)


def test_display_value_shows_owner_info_line_breaks() -> None:
    assert rs.display_value(rs.BY_KEY["owner.info"], "Erik|Leipzig") == "Erik\nLeipzig"


def _runner(replies: dict[str, str | None]):
    sent: list[str] = []

    def run(command: str) -> dict:
        sent.append(command)
        text = replies[command]
        return {"success": text is not None, "response_text": text}

    return run, sent


def test_read_skips_unsupported_keys_and_stops_at_a_silent_one() -> None:
    run, sent = _runner(
        {
            "get name": "> DF9ES_Home",
            "get loop.detect": "??: loop.detect",
            "get repeat": None,
            "get tx": "> 22",
        }
    )
    result = rs.read_settings(run, ["name", "loop.detect", "repeat", "tx"])

    assert result.values == {"name": "DF9ES_Home"}
    assert result.unsupported == ["loop.detect"]
    assert result.failed == "repeat"
    assert sent == ["get name", "get loop.detect", "get repeat"]  # tx never asked


def test_apply_reports_each_key_and_stops_after_no_reply() -> None:
    run, sent = _runner(
        {
            "set lat 51.3397": "OK",
            "set flood.advert.interval 2": "Error: interval range is 3-168 hours",
            "set lon 12.3731": None,
            "advert": "OK - Advert sent",
        }
    )
    results = rs.apply_settings(
        run,
        [
            ("set lat 51.3397", "lat"),
            ("set flood.advert.interval 2", "flood.advert.interval"),
            ("set lon 12.3731", "lon"),
            ("advert", "advert"),
        ],
    )

    assert [(r.key, r.ok) for r in results] == [
        ("lat", True),
        ("flood.advert.interval", False),
        ("lon", False),
    ]
    assert "advert" not in sent


def test_only_changed_values_are_sent() -> None:
    lat, radio = rs.BY_KEY["lat"], rs.BY_KEY["radio"]
    assert rs.changed_value(lat, "51.339700", "51.3397") is None  # same number
    assert rs.changed_value(lat, "51.3397", "51.34") == "51.34"
    assert rs.changed_value(radio, "869.618,62.500,8,8", "869.618,62.5,8,8") is None
    assert rs.changed_value(lat, None, "51.0") is None  # never read: never sent
    assert rs.changed_value(rs.BY_KEY["loop.detect"], "aggressive", "") is None
    with pytest.raises(ValueError):
        rs.changed_value(lat, "51.3", "north")


def test_secrets_are_write_only() -> None:
    guest = rs.BY_KEY["guest.password"]
    assert rs.changed_value(guest, None, "") is None
    assert rs.changed_value(guest, None, "hunter2") == "hunter2"


def test_every_setting_explains_itself() -> None:
    for setting in rs.SETTINGS:
        assert len(setting.help) > 20, setting.key


# GPS replies as firmware v1.16-v1.18 and v1.19 word them
OLD_FIX, OLD_NO_FIX = "on, active, fix, 9 sats", "on, active, no fix, 0 sats"
NEW_FIX, NEW_NO_FIX = (
    "> on, waiting, 9 sats 2h ago, periodic (3600s)",
    "> on, active, no fix, continuous",
)


@pytest.mark.parametrize(
    ("key", "reply", "value"),
    [
        ("gps", OLD_FIX, "on"),
        ("gps", NEW_NO_FIX, "on"),
        ("gps", "off", "off"),
        ("gps", "> off, continuous", "off"),
        ("gps", "gps provider not found", rs.UNSUPPORTED),
        ("gps", "Error, gps provider not found", rs.UNSUPPORTED),
        ("gps", "Unknown command", rs.UNSUPPORTED),
        ("gps", "Can't find GPS", rs.UNSUPPORTED),  # to v1.18
        ("gps", "on, deactivated, no fix, 0 sats", "off"),  # powered, but switched off
        ("gps.advert", "> prefs", "prefs"),
        ("gps.period", "> 0 (continuous)", "0"),
        ("gps.period", "> 3600", "3600"),
        ("gps.period", OLD_FIX, rs.UNSUPPORTED),  # before v1.19: the plain status
        ("gps.period", "off", rs.UNSUPPORTED),
        ("powersaving", "on", "on"),
        ("powersaving", "Unknown command", rs.UNSUPPORTED),
        ("dutycycle", "> 50.0%", "50.0"),
        ("dutycycle", "??: dutycycle", rs.UNSUPPORTED),
        ("gps", None, None),
        ("powersaving", None, None),
    ],
)
def test_settings_with_their_own_replies(key: str, reply: str | None, value: object) -> None:
    assert rs.parse_value(rs.BY_KEY[key], reply) == value


def test_settings_with_their_own_commands() -> None:
    commands = [
        rs.set_command(rs.BY_KEY[key], value)
        for key, value in (
            ("gps", "on"),
            ("gps.advert", "share"),
            ("gps.period", "3600"),
            ("powersaving", "off"),
            ("radio.rxgain", "off"),
        )
    ]
    assert commands == [
        "gps on",
        "gps advert share",
        "gps period 3600",
        "powersaving off",
        "set radio.rxgain off",
    ]


def test_without_gps_nothing_else_about_gps_is_asked() -> None:
    run, sent = _runner({"gps": "Can't find GPS"})
    result = rs.read_settings(run, ["gps", "gps.advert", "gps.period"])
    assert result.unsupported == ["gps", "gps.advert", "gps.period"]
    assert sent == ["gps"]


def test_gps_status_is_kept_for_display() -> None:
    run, _ = _runner({"gps": NEW_NO_FIX})
    result = rs.read_settings(run, ["gps"])
    assert result.values == {"gps": "on"}
    assert result.details == {"gps": "on, active, no fix, continuous"}


def test_airtime_factor_only_where_duty_cycle_is_missing() -> None:
    run, sent = _runner({"get dutycycle": "> 50.0%"})
    assert rs.read_settings(run, ["dutycycle", "af"]).unsupported == ["af"]
    assert sent == ["get dutycycle"]
    run, _ = _runner({"get dutycycle": "??: dutycycle", "get af": "> 1.0"})
    assert rs.read_settings(run, ["dutycycle", "af"]).values == {"af": "1.0"}


@pytest.mark.parametrize(
    ("version", "supported"),
    [
        ("v1.18.0 (Build: 15-Oct-2026)", False),
        ("v1.19.0 (Build: 3-Dec-2026)", True),
        ("v2.0.0", True),
        ("my build", False),
    ],
)
def test_read_only_password_needs_v1_19_and_is_never_read(version: str, supported: bool) -> None:
    run, sent = _runner({"ver": version})
    result = rs.read_settings(run, ["ro.password"])
    assert (result.unsupported == []) is supported
    assert sent == ["ver"]  # not "get ro.password": the reply is the password


def test_power_saving_answers_with_its_state() -> None:
    for value, reply, ok in (
        ("on", "on - Immediate effect", True),
        ("on", "Board not supported", False),
        ("off", "off", True),
        ("on", "off", False),
    ):
        run, _ = _runner({f"powersaving {value}": reply})
        assert rs.apply_settings(run, [(f"powersaving {value}", "powersaving")])[0].ok is ok


def test_gps_switch_is_sent_last() -> None:
    """Setting an update interval also turns GPS on in firmware."""
    changes = [("gps off", "gps"), ("gps period 0", "gps.period")]
    assert rs.in_sending_order(changes) == changes[::-1]


@pytest.mark.parametrize("status", [OLD_NO_FIX, NEW_NO_FIX, "off", "> off, continuous", None])
def test_gps_position_is_not_saved_without_a_fix(status: str | None) -> None:
    run, sent = _runner({"gps": status})
    assert rs.save_gps_position(run).position is None
    assert sent == ["gps"]


def test_a_value_left_alone_never_blocks_apply() -> None:
    """Firmware reports values it would refuse: 255 = "same as flood.max"."""
    assert rs.changed_value(rs.BY_KEY["flood.max.unscoped"], "255", "255") is None
    assert rs.changed_value(rs.BY_KEY["advert.interval"], "2", "2") is None


def test_hiding_the_position_works_without_gps() -> None:
    """v1.19 has the policy on every board, "gps advert" only on GPS boards."""
    keys = ["gps", "gps.advert", "advert.loc", "gps.period"]
    run, _ = _runner({"gps": "Error, gps provider not found", "get advert.loc": "> prefs"})
    assert rs.read_settings(run, keys).values == {"advert.loc": "prefs"}
    run, sent = _runner({"gps": "off", "gps advert": "> none", "gps period": "> 0 (continuous)"})
    assert "advert.loc" in rs.read_settings(run, keys).unsupported
    assert "get advert.loc" not in sent


@pytest.mark.parametrize("text", ["nan", "inf", "-inf"])
def test_only_finite_numbers_are_sent(text: str) -> None:
    for setting in rs.SETTINGS:
        if setting.kind in ("int", "float"):
            with pytest.raises(ValueError):
                rs.validate(setting, text)


def test_duty_cycle_stays_where_every_radio_profile_can_still_answer() -> None:
    assert rs.validate(rs.BY_KEY["dutycycle"], "10") == "10"
    for key, value in (("dutycycle", "9"), ("af", "9.5")):
        with pytest.raises(ValueError):
            rs.validate(rs.BY_KEY[key], value)


def test_a_blank_password_is_refused_not_sent_as_empty() -> None:
    """v1.19 takes "set ro.password " for turning read-only logins off."""
    for key in ("ro.password", "guest.password"):
        for text in ("   ", " lead", "trail "):
            with pytest.raises(ValueError):
                rs.changed_value(rs.BY_KEY[key], None, text)


def test_a_lost_connection_counts_as_no_reply() -> None:
    def run(command: str) -> dict:
        if command == "gps period 900":
            return {"success": True, "response_text": "OK"}
        raise TimeoutError

    changes = [("gps period 900", "gps.period"), ("gps off", "gps")]
    results = rs.apply_settings(run, changes)
    assert [(r.key, r.ok, r.answered) for r in results] == [
        ("gps.period", True, True),
        ("gps", False, False),
    ]


@pytest.mark.parametrize(
    ("command", "reply", "shown"),
    [
        ("set ro.password hunter2", "OK", ("set ro.password ***", "OK")),
        ("set guest.password a b", "OK", ("set guest.password ***", "OK")),
        ("get ro.password", "> hunter2", ("get ro.password", "***")),
        ("password hunter2", "password now: hunter2", ("password ***", "***")),
        ("get lat", "> 51.3", ("get lat", "> 51.3")),
        ("set ro.password hunter2", None, ("set ro.password ***", None)),
    ],
)
def test_passwords_stay_out_of_events(command: str, reply: str | None, shown: tuple) -> None:
    assert rs.redact(command, reply) == shown


class FakeRepeater:
    """A repeater's GPS commands. ``cache`` is what "gps setloc" copies: firmware
    fills it from the receiver at an interval, so it can lag behind the fix."""

    def __init__(self, status: str, cache: tuple[str, str] = ("51.3", "12.3")) -> None:
        self.status, self.cache = status, cache
        self.saved = {"lat": "48.1", "lon": "11.5"}
        self.sent: list[str] = []
        self.lost = ""

    def __call__(self, command: str) -> dict:
        self.sent.append(command)
        if command == self.lost:
            raise TimeoutError
        verb, _, rest = command.partition(" ")
        if command == "gps":
            reply = self.status
        elif command == "gps fix":
            reply = "> Fix 2h ago (9 sat): 51.300000, 12.300000"
        elif command == "gps setloc":
            self.saved = dict(zip(("lat", "lon"), self.cache, strict=True))
            reply = "ok"
        elif verb == "set":
            key, value = rest.split(" ")
            self.saved[key] = value
            reply = "OK"
        else:
            reply = f"> {self.saved[rest]}"
        return {"success": True, "response_text": reply}


NEW_FRESH = "> on, active, 9 sats 5s ago, continuous"


@pytest.mark.parametrize("status", [OLD_FIX, NEW_FRESH])
def test_gps_position_is_saved_and_read_back(status: str) -> None:
    repeater = FakeRepeater(status)
    saved = rs.save_gps_position(repeater)
    assert [float(v) for v in saved.position] == [51.3, 12.3]
    assert [float(v) for v in repeater.saved.values()] == [51.3, 12.3]


@pytest.mark.parametrize("status", [OLD_FIX, NEW_FRESH])
def test_a_position_not_ready_yet_never_replaces_the_saved_one(status: str) -> None:
    repeater = FakeRepeater(status, cache=("0.0", "0.0"))
    saved = rs.save_gps_position(repeater)
    if status == OLD_FIX:  # put back
        assert repeater.saved == {"lat": "48.1", "lon": "11.5"}
        assert (saved.position, saved.unconfirmed) == (None, False)
        repeater = FakeRepeater(status, cache=("0.0", "0.0"))
        repeater.lost = "set lon 11.5"
        assert rs.save_gps_position(repeater).unconfirmed
    else:  # taken from the receiver, not from the cache
        assert "gps setloc" not in repeater.sent
        assert float(repeater.saved["lat"]) == 51.3


def test_an_old_gps_position_is_saved_only_when_accepted() -> None:
    repeater = FakeRepeater(NEW_FIX)
    saved = rs.save_gps_position(repeater)
    assert (saved.position, saved.fix_age, repeater.sent) == (None, "2h", ["gps"])
    assert rs.save_gps_position(repeater, accepted_age="2h").position is not None
    # the question stayed open meanwhile: ask again about the older position
    assert rs.save_gps_position(repeater, accepted_age="59m").fix_age == "2h"


@pytest.mark.parametrize(
    ("status", "lost", "unconfirmed"),
    [
        (OLD_FIX, "gps", False),
        (OLD_FIX, "gps setloc", True),
        (NEW_FRESH, "gps fix", False),  # nothing written yet
        (NEW_FRESH, "set lat 51.300000", True),
        (NEW_FRESH, "set lon 12.300000", True),
        (NEW_FRESH, "get lon", True),
    ],
)
def test_a_connection_lost_while_saving_the_position(status, lost, unconfirmed) -> None:
    repeater = FakeRepeater(status)
    repeater.lost = lost
    saved = rs.save_gps_position(repeater)
    assert (saved.position, saved.unconfirmed) == (None, unconfirmed)


def test_an_endless_number_is_out_of_range_not_a_crash() -> None:
    with pytest.raises(ValueError):
        rs.validate(rs.BY_KEY["tx"], "9" * 310)
