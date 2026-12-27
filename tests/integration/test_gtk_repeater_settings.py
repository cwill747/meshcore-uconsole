"""The repeater Settings form in GTK, against the mock repeater."""

import gi
import pytest

gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk

from meshcore_console.meshcore import repeater_settings as rs
from meshcore_console.mock import MockMeshcoreClient
from meshcore_console.ui_gtk.views.repeater_tabs import SettingsTab

pytestmark = pytest.mark.skipif(Gdk.Display.get_default() is None, reason="needs GTK display")


class InlineJobs:
    """RepeaterJobs without the thread."""

    def run(self, work, done) -> bool:
        done(work(), None)
        return True


@pytest.fixture
def form():
    Adw.init()
    service = MockMeshcoreClient()
    service.login_to_repeater("Relay", "pw")
    tab = SettingsTab(service, InlineJobs())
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


def test_saving_the_gps_position_updates_the_loaded_identity(form) -> None:
    _service, tab, groups = form
    tab.load_group(groups[rs.IDENTITY])
    tab.load_group(groups[rs.GPS])
    before = field(groups[rs.IDENTITY], "lat").widget.get_text()
    tab._save_gps_position()
    lat = field(groups[rs.IDENTITY], "lat")
    assert lat.widget.get_text() != before and lat.change() is None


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
