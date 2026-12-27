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
    run, sent = _runner({"gps": "gps provider not found"})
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


@pytest.mark.parametrize("status", [OLD_FIX, NEW_FIX])
def test_gps_position_is_saved_and_read_back(status: str) -> None:
    run, _ = _runner(
        {"gps": status, "gps setloc": "ok", "get lat": "> 51.3397", "get lon": "> 12.3731"}
    )
    note, position = rs.save_gps_position(run)
    assert position == ("51.3397", "12.3731")
    assert "51.3397" in note


@pytest.mark.parametrize("status", [OLD_NO_FIX, NEW_NO_FIX, "off", "> off, continuous", None])
def test_gps_position_is_not_saved_without_a_fix(status: str | None) -> None:
    run, sent = _runner({"gps": status})
    assert rs.save_gps_position(run)[1] is None
    assert sent == ["gps"]


def test_a_value_left_alone_never_blocks_apply() -> None:
    """Firmware reports values it would refuse: 255 = "same as flood.max"."""
    assert rs.changed_value(rs.BY_KEY["flood.max.unscoped"], "255", "255") is None
    assert rs.changed_value(rs.BY_KEY["advert.interval"], "2", "2") is None
