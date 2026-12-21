"""Advanced local controls, separate from remote repeater settings."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GObject, Gtk

from meshcore_console.meshcore.radio_tuning import CAD_SYMBOLS, validate_repeat_frequency
from meshcore_console.meshcore.settings import MeshcoreSettings


class RadioTuningPanel(Gtk.Expander):
    def __init__(self) -> None:
        super().__init__(label="Advanced radio tuning")
        grid = Gtk.Grid(row_spacing=8, column_spacing=12, margin_top=8)
        self.set_child(grid)

        def row(index: int, title: str, widget: Gtk.Widget, help_text: str) -> None:
            label = Gtk.Label(label=title, xalign=0, hexpand=True)
            label.set_mnemonic_widget(widget)
            widget.set_halign(Gtk.Align.END)
            label.set_tooltip_text(help_text)
            widget.set_tooltip_text(help_text)
            grid.attach(label, 0, index, 1, 1)
            grid.attach(widget, 1, index, 1, 1)

        self.boost = Gtk.Switch()
        row(0, "Boost RX gain", self.boost, "Turn off for the SX1262 power-saving gain.")
        self.acks = Gtk.Switch()
        row(1, "Multiple ACKs", self.acks, "Send an extra acknowledgment for routed direct texts.")
        self.rx = Gtk.SpinButton.new_with_range(0, 20, 0.1)
        row(2, "RX delay base", self.rx, "Delay weaker flood packets. Zero disables the delay.")
        self.symbols = Gtk.ComboBoxText.new()
        for count in CAD_SYMBOLS:
            self.symbols.append(str(count), str(count))
        row(3, "CAD symbols", self.symbols, "Symbols sampled for channel activity before sending.")
        self.custom = Gtk.Switch()
        row(
            4,
            "Custom CAD thresholds",
            self.custom,
            "Off uses the driver's spreading-factor defaults.",
        )
        self.peak = Gtk.SpinButton.new_with_range(0, 255, 1)
        self.minimum = Gtk.SpinButton.new_with_range(0, 255, 1)
        row(5, "CAD peak", self.peak, "SX1262 cadDetPeak (0–255).")
        row(6, "CAD minimum", self.minimum, "SX1262 cadDetMin (0–255).")
        self.repeat = Gtk.Switch()
        row(7, "Client repeat", self.repeat, "Automatically retransmit other nodes’ traffic.")
        self.airtime = Gtk.SpinButton.new_with_range(1, 99, 0.1)
        row(
            8,
            "Airtime factor",
            self.airtime,
            "TX budget while repeating is 100 / (1 + factor) percent.",
        )
        for switch, widget in (
            (self.custom, self.peak),
            (self.custom, self.minimum),
            (self.repeat, self.airtime),
        ):
            switch.bind_property("active", widget, "sensitive", GObject.BindingFlags.SYNC_CREATE)
        note = Gtk.Label(
            label="Client repeat forwards traffic on 433, 869.495 or 918 MHz only. Check your local rules before enabling.",
            wrap=True,
            max_width_chars=36,
            xalign=0,
        )
        note.add_css_class("dim-label")
        grid.attach(note, 0, 9, 2, 1)

    def load(self, settings: MeshcoreSettings) -> None:
        self.boost.set_active(settings.rx_boosted_gain)
        self.acks.set_active(settings.multi_acks)
        self.rx.set_value(settings.rx_delay_base)
        if not self.symbols.set_active_id(str(settings.cad_symbols)):
            self.symbols.set_active_id("2")
        self.custom.set_active(settings.custom_cad)
        self.peak.set_value(settings.cad_peak)
        self.minimum.set_value(settings.cad_min)
        self.repeat.set_active(settings.client_repeat)
        self.airtime.set_value(settings.airtime_factor)

    def collect(self, settings: MeshcoreSettings, *, allow_partial: bool) -> None:
        settings.rx_boosted_gain = self.boost.get_active()
        settings.multi_acks = self.acks.get_active()
        settings.rx_delay_base = self.rx.get_value()
        settings.cad_symbols = int(self.symbols.get_active_id() or "2")
        settings.custom_cad = self.custom.get_active()
        settings.cad_peak = self.peak.get_value_as_int()
        settings.cad_min = self.minimum.get_value_as_int()
        settings.client_repeat = self.repeat.get_active()
        settings.airtime_factor = self.airtime.get_value()
        if settings.client_repeat and not allow_partial:
            validate_repeat_frequency(settings.frequency)
