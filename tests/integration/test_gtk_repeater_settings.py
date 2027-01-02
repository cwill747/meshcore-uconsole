"""The repeater Settings form in GTK, against the mock repeater."""

import gi
import pytest

gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from meshcore_console.meshcore import repeater_settings as rs
from meshcore_console.mock import MockMeshcoreClient
from meshcore_console.ui_gtk.views.repeater_tabs import SettingsTab

pytestmark = pytest.mark.skipif(Gdk.Display.get_default() is None, reason="needs GTK display")


class InlineJobs:
    """RepeaterJobs without the thread: ``done`` still runs from the main loop,
    after the tab has disabled its buttons."""

    def run(self, work, done) -> bool:
        result = work()
        GLib.idle_add(lambda: done(result, None) or False)
        return True


@pytest.fixture
def form():
    Adw.init()
    service = MockMeshcoreClient()
    service.login_to_repeater("Relay", "pw")
    tab = SettingsTab(service, InlineJobs())
    start = tab._start

    def start_and_finish(*args) -> bool:
        started = start(*args)
        while GLib.MainContext.default().iteration(False):
            pass
        return started

    tab._start = start_and_finish
    tab.set_repeater("Relay", service.get_repeater_login_state("Relay"))
    groups = {g.title: g for g in tab._groups}
    return service, tab, groups


def field(group, key):
    return next(f for f in group.fields if f.setting.key == key)


def test_gps_group_loads_and_applies(form) -> None:
    service, tab, groups = form
    gps = groups[rs.GPS]
    assert not gps.extra.get_visible()
    tab.load_group(gps)
    assert gps.extra.get_visible() and field(gps, "gps").widget.get_active()
    assert "sats" in field(gps, "gps").result.get_text()

    advert = field(gps, "gps.advert")
    advert.widget.set_selected(advert.setting.choices.index("share"))
    tab.apply_group(gps)
    assert service.send_repeater_command("Relay", "gps advert")["response_text"] == "> share"
    assert advert.change() is None


def test_a_repeater_without_gps_says_so(form) -> None:
    service, tab, groups = form
    service._mock_repeater_gps = None
    tab.load_group(groups[rs.GPS])
    assert not groups[rs.GPS].extra.get_visible()
    assert not field(groups[rs.GPS], "gps").widget.get_visible()
    assert "no GPS" in groups[rs.GPS].note.get_text()


def test_every_field_has_a_hint(form) -> None:
    _service, _tab, groups = form
    for group in groups.values():
        for f in group.fields:
            assert f.setting.help in f.widget.get_tooltip_text()
            hint = f.info.get_popover().get_child()
            assert hint.measure(Gtk.Orientation.HORIZONTAL, -1).natural < 500


def test_a_typed_password_never_reaches_another_repeater(form) -> None:
    service, tab, groups = form
    access = groups[rs.ACCESS]
    tab.load_group(access)
    field(access, "ro.password").widget.set_text("for-relay")
    service.login_to_repeater("Other", "pw")
    tab.set_repeater("Other", service.get_repeater_login_state("Other"))
    tab.load_group(access)
    tab.apply_group(access)
    assert field(access, "ro.password").widget.get_text() == ""
    assert service._mock_repeater_settings["ro.password"] == ""


def drop(service, monkeypatch, lost: str, *, executed: bool) -> list[str]:
    """Lose the reply to ``lost``, whether or not the repeater carried it out."""
    real, sent = service.send_repeater_command, []

    def send(peer: str, command: str) -> dict:
        sent.append(command)
        if command == lost:
            if executed:
                real(peer, command)
            return {"success": False, "reason": "Command response timeout"}
        return real(peer, command)

    monkeypatch.setattr(service, "send_repeater_command", send)
    return sent


def test_an_unconfirmed_switch_is_sent_again(form, monkeypatch) -> None:
    """Period saved (GPS on), "gps off" lost: going back to On must still count."""
    service, tab, groups = form
    gps = groups[rs.GPS]
    tab.load_group(gps)
    sent = drop(service, monkeypatch, "gps off", executed=False)
    field(gps, "gps.period").widget.set_selected(2)
    switch = field(gps, "gps").widget
    switch.set_active(False)
    tab.apply_group(gps)
    assert sent == ["gps period 3600", "gps off"]
    switch.set_active(True)
    tab.apply_group(gps)
    assert sent[2:] == ["gps on"]
    tab.apply_group(gps)
    assert len(sent) == 3  # confirmed: nothing left to send


def test_a_lost_interval_reply_leaves_gps_as_shown(form, monkeypatch) -> None:
    """The interval was saved and turned GPS on, but its reply was lost."""
    service, tab, groups = form
    service.send_repeater_command("Relay", "gps off")
    gps = groups[rs.GPS]
    tab.load_group(gps)
    sent = drop(service, monkeypatch, "gps period 3600", executed=True)
    field(gps, "gps.period").widget.set_selected(2)
    tab.apply_group(gps)
    assert service._mock_repeater_gps[""] == "on"
    monkeypatch.undo()
    tab.apply_group(gps)
    assert sent == ["gps period 3600"]
    assert not field(gps, "gps").widget.get_active()
    assert service._mock_repeater_gps[""] == "off"


def test_the_repeaters_gps_position_is_filled_in_not_sent(form, monkeypatch) -> None:
    service, tab, groups = form
    identity = groups[rs.IDENTITY]
    sent = drop(service, monkeypatch, "", executed=False)
    tab._use_remote_position()
    assert sent == [] and "Load first" in identity.note.get_text()

    tab.load_group(identity)
    sent.clear()
    tab._use_remote_position()
    assert sent == ["gps fix"]
    assert [field(identity, k).widget.get_text() for k in ("lat", "lon")] == [
        "51.340512",
        "12.374820",
    ]
    tab._advert_check.set_active(False)
    tab.apply_group(identity)
    assert sent[1:] == ["set lat 51.340512", "set lon 12.37482"]


def test_a_position_half_sent_can_be_finished_or_undone(form, monkeypatch) -> None:
    service, tab, groups = form
    identity = groups[rs.IDENTITY]
    tab.load_group(identity)
    lat, lon = field(identity, "lat"), field(identity, "lon")
    old = lat.widget.get_text(), lon.widget.get_text()
    sent = drop(service, monkeypatch, "set lon 12.37482", executed=True)
    tab._use_remote_position()
    tab.apply_group(identity)
    assert "advert" not in sent  # not with half a position
    assert (lat.change(), lon.change()) == (None, "12.37482")
    lat.widget.set_text(old[0])
    lon.widget.set_text(old[1])
    assert (lat.change(), lon.change()) == old


def test_no_position_leaves_the_fields_alone(form, monkeypatch) -> None:
    service, tab, groups = form
    identity = groups[rs.IDENTITY]
    tab.load_group(identity)
    old = field(identity, "lat").widget.get_text()
    drop(service, monkeypatch, "gps fix", executed=False)
    tab._use_remote_position()
    assert field(identity, "lat").widget.get_text() == old
    assert "No reply" in identity.note.get_text()


def test_a_position_typed_while_waiting_for_gps_is_kept(form, monkeypatch) -> None:
    service, tab, groups = form
    identity = groups[rs.IDENTITY]
    tab.load_group(identity)
    lat, lon = field(identity, "lat").widget, field(identity, "lon").widget
    old_lon = lon.get_text()

    def slow(peer: str, command: str) -> dict:
        lat.set_text("48.1")
        return {"success": True, "response_text": "> Fix (9 sat): 51.340512, 12.374820"}

    monkeypatch.setattr(service, "send_repeater_command", slow)
    tab._use_remote_position()
    assert (lat.get_text(), lon.get_text()) == ("48.1", old_lon)
    assert "kept" in identity.note.get_text()


def test_the_age_of_a_filled_in_position_outlives_a_failed_retry(form, monkeypatch) -> None:
    service, tab, groups = form
    identity = groups[rs.IDENTITY]
    tab.load_group(identity)
    replies = [
        {"success": True, "response_text": "> Fix 2h ago (9 sat): 51.300000, 12.300000"},
        {"success": False, "reason": "Command response timeout"},
    ]
    monkeypatch.setattr(service, "send_repeater_command", lambda *_: replies.pop(0))
    tab._use_remote_position()
    tab._use_remote_position()
    assert field(identity, "lat").widget.get_text() == "51.300000"
    assert "2h ago" in field(identity, "lat").result.get_text()
    assert "No reply" in identity.note.get_text()


@pytest.mark.parametrize("key", ["lat", "lon"])
def test_the_gps_label_goes_when_the_position_is_replaced(form, key) -> None:
    _service, tab, groups = form
    identity = groups[rs.IDENTITY]
    tab.load_group(identity)
    tab._use_remote_position()
    label = field(identity, "lat").result
    assert "from GPS" in label.get_text()
    field(identity, key).widget.set_text("48.1")
    assert label.get_text() == ""


def answer(service, monkeypatch, replies: dict[str, str]) -> list[str]:
    """Give these replies to these commands; returns all commands but the reads."""
    real, sent = service.send_repeater_command, []

    def send(peer: str, command: str) -> dict:
        if command in replies:
            return {"success": True, "response_text": replies[command]}
        if command != "ver" and not command.startswith("get "):
            sent.append(command)
        return real(peer, command)

    monkeypatch.setattr(service, "send_repeater_command", send)
    return sent


def test_receive_gain_of_a_radio_without_it_is_not_sent(form, monkeypatch) -> None:
    """Firmware v1.16 on SX1276 takes "get radio.rxgain" for "get radio"."""
    service, tab, groups = form
    radio = groups[rs.RADIO]
    sent = answer(service, monkeypatch, {"get radio.rxgain": "> 869.618,62.5,8,8"})
    tab.load_group(radio)
    assert not field(radio, "radio.rxgain").widget.get_visible()
    field(radio, "tx").widget.set_text("17")
    tab.apply_group(radio)
    assert sent == ["set tx 17"]


@pytest.mark.parametrize(
    "reply",
    ["> 869.618,62.5,8,8", "> ", ">", "", "OK", "> ON", "> 1", "> -1", "> nan", "> on, x", "> a|b"],
)
@pytest.mark.parametrize("setting", rs.SETTINGS, ids=lambda s: s.key)
def test_an_odd_reply_is_never_taken_for_an_edit(form, monkeypatch, setting, reply) -> None:
    service, tab, groups = form
    group = groups[setting.group]
    read = setting.get_command or f"get {setting.key}"
    answer(service, monkeypatch, {read: reply})
    tab.load_group(group)
    for f in group.fields:
        assert f.change() is None, f.setting.key


def test_an_interval_this_app_does_not_list_is_kept(form, monkeypatch) -> None:
    service, tab, groups = form
    service.send_repeater_command("Relay", "gps period 600")
    gps = groups[rs.GPS]
    tab.load_group(gps)
    period, advert = field(gps, "gps.period"), field(gps, "gps.advert")
    assert period.widget.get_selected_item().get_string() == "600"
    sent = drop(service, monkeypatch, "gps period 3600", executed=False)
    advert.widget.set_selected(advert.setting.choices.index("share"))
    tab.apply_group(gps)
    assert sent == ["gps advert share"]
    # picking another one, losing the reply and going back sends it again
    unlisted = period.widget.get_selected()
    period.widget.set_selected(period.setting.choices.index("3600"))
    tab.apply_group(gps)
    period.widget.set_selected(unlisted)
    tab.apply_group(gps)
    assert sent[1:3] == ["gps period 3600", "gps period 600"]
    tab.load_group(gps)
    assert period.text() == "600" and period.change() is None


def test_an_unconfirmed_text_can_be_cleared_again(form, monkeypatch) -> None:
    service, tab, groups = form
    service.send_repeater_command("Relay", "set owner.info ")
    tab._advert_check.set_active(False)
    identity = groups[rs.IDENTITY]
    tab.load_group(identity)
    info = field(identity, "owner.info")
    assert info.loaded == ""
    drop(service, monkeypatch, "set owner.info new", executed=True)
    info.widget.get_buffer().set_text("new")
    tab.apply_group(identity)
    info.widget.get_buffer().set_text("")
    tab.apply_group(identity)
    assert service._mock_repeater_settings["owner.info"] == ""


def test_what_is_edited_during_a_reload_is_kept(form, monkeypatch) -> None:
    service, tab, groups = form
    repeating = groups[rs.REPEATING]
    tab.load_group(repeating)
    hops, loop = field(repeating, "flood.max"), field(repeating, "loop.detect")
    service.send_repeater_command("Relay", "set flood.max 20")
    service.send_repeater_command("Relay", "set loop.detect strict")
    real = service.send_repeater_command

    def slow(peer: str, command: str) -> dict:
        hops.widget.set_text("7")
        return real(peer, command)

    monkeypatch.setattr(service, "send_repeater_command", slow)
    tab.load_group(repeating)
    assert (hops.text(), hops.loaded, hops.change()) == ("7", "20", "7")
    assert (loop.text(), loop.change()) == ("strict", None)


def test_a_password_typed_while_another_is_sent_is_kept(form, monkeypatch) -> None:
    service, tab, groups = form
    access = groups[rs.ACCESS]
    tab.load_group(access)
    guest = field(access, "guest.password").widget
    real = service.send_repeater_command

    def slow(peer: str, command: str) -> dict:
        for entry in (guest, tab._pw1, tab._pw2):
            entry.set_text("second")
        return real(peer, command)

    guest.set_text("first")
    monkeypatch.setattr(service, "send_repeater_command", slow)
    tab.apply_group(access)
    assert service._mock_repeater_settings["guest.password"] == "first"
    assert guest.get_text() == "second"
    guest.set_text("")
    monkeypatch.setattr(tab, "_confirm", lambda _heading, _body, _verb, then: then())
    monkeypatch.setattr(
        service,
        "send_repeater_command",
        lambda peer, command: (
            slow(peer, command)
            and {"success": True, "response_text": "password now: " + command.split(" ", 1)[1]}
        ),
    )
    tab._pw1.set_text("first")
    tab._pw2.set_text("first")
    tab._change_admin_password()
    assert (tab._pw1.get_text(), tab._pw2.get_text()) == ("second", "second")


def test_a_setting_the_radio_refuses_is_sent_once(form, monkeypatch) -> None:
    """From v1.17 "get radio.rxgain" answers on/off on radios without it, too."""
    service, tab, groups = form
    radio = groups[rs.RADIO]
    tab._confirm = lambda _heading, _body, _verb, then: then()
    sent = answer(service, monkeypatch, {"get radio.rxgain": "> off"})
    tab.load_group(radio)
    gain, tx = field(radio, "radio.rxgain"), field(radio, "tx")
    sent = answer(service, monkeypatch, {"set radio.rxgain on": "Error: unsupported"})
    gain.widget.set_active(True)
    tab.apply_group(radio)
    assert gain.result.get_text() == "Error: unsupported"
    assert not gain.widget.get_sensitive() and not gain.widget.get_active()

    later = answer(service, monkeypatch, {"get radio.rxgain": "> on"})  # it stored that
    tab.load_group(radio)
    assert gain.result.get_text() == "Error: unsupported"
    assert not gain.widget.get_sensitive() and gain.widget.get_active()
    tx.widget.set_text("10")
    tab.apply_group(radio)
    assert later == ["set tx 10"] and sent == ["set tx 10"]

    tab.set_repeater(None, None)
    assert gain.widget.get_sensitive()  # the next repeater may have it


def test_a_name_that_reads_unknown_is_still_a_name(form, monkeypatch) -> None:
    service, tab, groups = form
    identity = groups[rs.IDENTITY]
    answer(service, monkeypatch, {"get name": "> unknown", "get owner.info": "> unknown"})
    tab.load_group(identity)
    for key in ("name", "owner.info"):
        assert field(identity, key).widget.get_visible()
        assert field(identity, key).text() == "unknown"


def test_a_setting_that_reads_again_is_shown_again(form, monkeypatch) -> None:
    service, tab, groups = form
    repeating = groups[rs.REPEATING]
    loop = field(repeating, "loop.detect")
    answer(service, monkeypatch, {"get loop.detect": "Error"})
    tab.load_group(repeating)
    assert not loop.widget.get_visible()
    answer(service, monkeypatch, {"get loop.detect": "> strict"})
    tab.load_group(repeating)
    assert loop.widget.get_visible() and loop.text() == "strict"


@pytest.mark.parametrize("reply", ["Board not supported", "Bridge not supported"])
def test_power_saving_a_board_refuses_is_sent_once(form, monkeypatch, reply) -> None:
    service, tab, groups = form
    power = groups[rs.POWER]
    sent = answer(service, monkeypatch, {"powersaving": "off"})
    tab.load_group(power)
    saving = field(power, "powersaving")
    sent = []
    monkeypatch.setattr(
        service,
        "send_repeater_command",
        lambda _peer, command: sent.append(command) or {"success": True, "response_text": reply},
    )
    saving.widget.set_active(True)
    tab.apply_group(power)
    tab.apply_group(power)
    assert sent == ["powersaving on"]
    assert saving.result.get_text() == reply and not saving.widget.get_active()


def test_the_age_of_a_gps_position_stays_until_it_is_sent(form, monkeypatch) -> None:
    service, tab, groups = form
    identity = groups[rs.IDENTITY]
    tab._advert_check.set_active(False)
    tab.load_group(identity)
    answer(service, monkeypatch, {"gps fix": "> Fix 10h ago (9 sat): 12.500000, 34.500000"})
    tab._use_remote_position()
    lat, name = field(identity, "lat"), field(identity, "name")
    good = name.text()
    name.widget.set_text("a:b")
    tab.apply_group(identity)
    assert lat.result.get_text() == "Filled in from GPS, 10h ago"
    name.widget.set_text(good + "2")
    lost = drop(service, monkeypatch, f"set name {good}2", executed=False)
    tab.apply_group(identity)
    assert lost == [f"set name {good}2"]  # the position is still to be sent
    assert lat.result.get_text() == "Filled in from GPS, 10h ago"
    tab._use_remote_position()
    assert "10h ago" in identity.note.get_text()
    lat.widget.set_text("13")  # now it is no longer the GPS position
    assert lat.result.get_text() == "" and identity.note.get_text() == ""


def test_a_password_field_hidden_once_is_shown_when_supported(form, monkeypatch) -> None:
    service, tab, groups = form
    access = groups[rs.ACCESS]
    ro = field(access, "ro.password")
    answer(service, monkeypatch, {"ver": "v1.18.0"})
    tab.load_group(access)
    assert not ro.widget.get_visible()
    answer(service, monkeypatch, {"ver": "v1.19.0"})
    tab.load_group(access)
    assert ro.widget.get_visible()


def test_a_failed_load_shows_nothing_of_the_last_repeater(form, monkeypatch) -> None:
    service, tab, groups = form
    identity = groups[rs.IDENTITY]
    tab.load_group(identity)
    lat = field(identity, "lat")
    lat.widget.set_text("12.345")
    service.login_to_repeater("Hill", "pw")
    tab.set_repeater("Hill", service.get_repeater_login_state("Hill"))
    drop(service, monkeypatch, "get lat", executed=False)
    tab.load_group(identity)
    assert field(identity, "name").widget.get_visible()  # read before the failure
    assert not lat.widget.get_visible() and lat.text() == ""
