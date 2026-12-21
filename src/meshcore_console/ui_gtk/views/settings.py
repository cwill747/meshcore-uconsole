from __future__ import annotations

import logging

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import GLib, Gtk

from meshcore_console.core.services import MeshcoreService
from meshcore_console.meshcore.config import hardware_env_overrides, parse_pin_list
from meshcore_console.meshcore.logging_setup import (
    VALID_LEVELS,
    export_logs_to_path,
    get_rf_noise_counts,
    set_stderr_level,
)
from meshcore_console.meshcore.region import normalize_region_scope
from meshcore_console.meshcore.settings import (
    MeshcoreSettings,
    apply_hardware_preset,
    apply_preset,
)
from meshcore_console.ui_gtk.compat import choose_save_path
from meshcore_console.ui_gtk.views.contact_settings import ContactSettings
from meshcore_console.ui_gtk.widgets.qr_dialog import QrCodeDialog

logger = logging.getLogger(__name__)


def _abbreviate_key(key: str | None) -> str:
    """Abbreviate a public key for display."""
    if not key:
        return "Not available"
    if len(key) <= 16:
        return key
    return f"{key[:8]}...{key[-8:]}"


def parse_coordinate(text: str, key: str, limit: float) -> float:
    """A fixed-position coordinate from the settings form.

    Empty means "no fixed position" (0.0, which the app treats as unset) and an
    explicit 0 is a valid value: the old ``parsed or current`` kept the previous
    position in both cases, so a fixed position, once entered, could not be
    removed and kept going out in adverts.
    """
    text = text.strip()
    if not text:
        return 0.0
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"{key} must be a number") from exc
    if not -limit <= value <= limit:
        raise ValueError(f"{key} must be between -{limit:g} and {limit:g}")
    return value


class SettingsView(Gtk.Box):
    """Settings view matching official MeshCore app layout."""

    def __init__(self, service: MeshcoreService) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._service = service
        self._status_label = Gtk.Label(label="")
        self._status_label.add_css_class("panel-muted")
        self._status_label.set_halign(Gtk.Align.START)
        self._entries: dict[str, Gtk.Entry] = {}
        self._switches: dict[str, Gtk.Switch] = {}
        self._public_key_label: Gtk.Label | None = None
        self._rf_noise_timer_id = 0

        scroll = Gtk.ScrolledWindow.new()
        scroll.set_vexpand(True)
        scroll.set_hexpand(True)
        self.append(scroll)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        content.set_margin_start(8)
        content.set_margin_end(8)
        content.set_margin_top(8)
        scroll.set_child(content)

        # Two-column layout
        columns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        columns.set_homogeneous(True)
        content.append(columns)

        # Left column: Public Info + Radio
        left_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        left_col.append(self._build_public_info_panel())
        left_col.append(self._build_radio_panel())
        columns.append(left_col)

        # Right column: Hardware (advanced) + Logging
        right_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        right_col.append(self._build_map_panel())
        right_col.append(self._build_hardware_panel())
        right_col.append(self._build_logging_panel())
        self._contacts = ContactSettings()
        right_col.append(self._contacts)
        columns.append(right_col)

        # Actions bar at bottom
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        actions.add_css_class("panel-card")
        self._save_button = Gtk.Button.new_with_label("Save Settings")
        self._save_button.connect("clicked", self._on_save)
        actions.append(self._save_button)

        reload_btn = Gtk.Button.new_with_label("Reload")
        reload_btn.connect("clicked", self._on_reload)
        actions.append(reload_btn)
        actions.append(self._status_label)
        content.append(actions)

        self._load_from_service()

    def _build_public_info_panel(self) -> Gtk.Box:
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        panel.add_css_class("panel-card")

        title = Gtk.Label(label="Public Info")
        title.add_css_class("panel-title")
        title.set_halign(Gtk.Align.START)
        panel.append(title)

        grid = Gtk.Grid()
        grid.set_row_spacing(8)
        grid.set_column_spacing(8)

        # Row 0: Name
        grid.attach(self._grid_label("Name"), 0, 0, 1, 1)
        grid.attach(self._grid_entry("node_name", 18), 1, 0, 2, 1)

        # Row 1: Public Key (display only)
        grid.attach(self._grid_label("Public Key"), 0, 1, 1, 1)
        self._public_key_label = Gtk.Label(label="Loading...")
        self._public_key_label.add_css_class("panel-muted")
        self._public_key_label.set_halign(Gtk.Align.START)
        self._public_key_label.set_selectable(True)
        grid.attach(self._public_key_label, 1, 1, 1, 1)

        qr_btn = Gtk.Button.new_with_label("QR")
        qr_btn.set_tooltip_text("Show QR code")
        qr_btn.connect("clicked", self._on_show_qr)
        grid.attach(qr_btn, 2, 1, 1, 1)

        # Row 2: Latitude / Longitude
        grid.attach(self._grid_label("Latitude"), 0, 2, 1, 1)
        grid.attach(self._grid_entry("latitude", 10), 1, 2, 1, 1)
        grid.attach(self._grid_label("Longitude"), 0, 3, 1, 1)
        grid.attach(self._grid_entry("longitude", 10), 1, 3, 1, 1)

        grid.attach(self._grid_label("Position in adverts"), 0, 4, 1, 1)
        grid.attach(self._grid_switch("share_position"), 1, 4, 1, 1)

        # As in companion firmware, base access gates every telemetry reply.
        def audience(row: int, title: str, all_label: str) -> Gtk.ComboBoxText:
            label = self._grid_label(title)
            combo = Gtk.ComboBoxText()
            combo.append("off", "Off")
            combo.append("favorites", "Favorites only")
            combo.append("all", all_label)
            label.set_mnemonic_widget(combo)
            grid.attach(label, 0, row, 1, 1)
            grid.attach(combo, 1, row, 2, 1)
            return combo

        self._telemetry = audience(5, "Telemetry replies", "All contacts")
        self._telemetry.set_tooltip_text(
            "Allow requests for battery voltage and permitted location."
        )
        self._telemetry_location = audience(6, "Position in replies", "All reply recipients")
        self._telemetry_location.set_tooltip_text(
            "Include live GPS or the fixed position above. Only applies to allowed replies."
        )
        self._telemetry.connect(
            "changed",
            lambda combo: self._telemetry_location.set_sensitive(combo.get_active_id() != "off"),
        )

        # Row 7: Autoconnect
        grid.attach(self._grid_label("Autoconnect"), 0, 7, 1, 1)
        grid.attach(self._grid_switch("autoconnect"), 1, 7, 1, 1)

        # Row 8: GPS serial device (empty = auto-detect ttyS0/ttyAMA0)
        grid.attach(self._grid_label("GPS Device"), 0, 8, 1, 1)
        gps_entry = self._grid_entry("gps_device", 18)
        gps_entry.set_placeholder_text("auto (/dev/ttyS0, /dev/ttyAMA0)")
        gps_entry.set_tooltip_text(
            "Serial port for the GPS module. Leave empty to auto-detect. "
            "CM4 units use /dev/ttyS0, CM5 units use /dev/ttyAMA0."
        )
        grid.attach(gps_entry, 1, 8, 2, 1)

        panel.append(grid)
        return panel

    def _build_map_panel(self) -> Gtk.Box:
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        panel.add_css_class("panel-card")
        title = Gtk.Label(label="Maps", xalign=0)
        title.add_css_class("panel-title")
        panel.append(title)

        grid = Gtk.Grid(row_spacing=8, column_spacing=8)
        panel.append(grid)
        grid.attach(self._grid_label("Downloads"), 0, 0, 1, 1)
        downloads = self._grid_switch("online_map_tiles")
        downloads.set_tooltip_text(
            "Allow online browsing and area downloads. Protomaps receives your IP address "
            "and the locations you request."
        )
        grid.attach(downloads, 1, 0, 1, 1)

        label = self._grid_label("Protomaps key")
        grid.attach(label, 0, 1, 1, 1)
        key = self._grid_entry("protomaps_api_key", 22)
        key.set_visibility(False)
        key.set_input_purpose(Gtk.InputPurpose.PASSWORD)
        key.set_placeholder_text("Enter your API key")
        key.update_property([Gtk.AccessibleProperty.LABEL], [label.get_text()])
        grid.attach(key, 1, 1, 1, 1)

        help_text = Gtk.Label(
            label="Online map uses this key to load missing tiles. "
            "You can download and view saved areas without a key.",
            xalign=0,
            wrap=True,
        )
        grid.attach(help_text, 0, 2, 2, 1)
        label = self._grid_label("Cache (MiB)")
        grid.attach(label, 0, 3, 1, 1)
        self._cache_size = Gtk.SpinButton.new_with_range(0, 2**31 - 1, 1)
        self._cache_size.set_numeric(True)
        self._cache_size.set_halign(Gtk.Align.START)
        self._cache_size.update_property([Gtk.AccessibleProperty.LABEL], [label.get_text()])
        self._cache_size.set_tooltip_text(
            "Maximum disk space for rendered map tiles. Set to 0 to disable."
        )
        grid.attach(self._cache_size, 1, 3, 1, 1)
        return panel

    def _build_radio_panel(self) -> Gtk.Box:
        from meshcore_console.ui_gtk.views.radio_tuning import RadioTuningPanel

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        panel.add_css_class("panel-card")

        title = Gtk.Label(label="Radio Settings")
        title.add_css_class("panel-title")
        title.set_halign(Gtk.Align.START)
        panel.append(title)

        grid = Gtk.Grid()
        grid.set_row_spacing(8)
        grid.set_column_spacing(8)

        # Row 0: Preset
        grid.attach(self._grid_label("Preset"), 0, 0, 1, 1)
        self._preset = Gtk.ComboBoxText.new()
        self._preset.append("meshcore-us", "USA/Canada")
        self._preset.append("meshcore-eu-narrow", "EU/UK Narrow")
        self._preset.append("meshcore-eu", "EU/UK Long Range")
        self._preset.append("custom", "Custom")
        self._preset.set_active_id("meshcore-us")
        self._preset.connect("changed", self._on_preset_changed)
        grid.attach(self._preset, 1, 0, 3, 1)

        # Row 1: Frequency (MHz)
        grid.attach(self._grid_label("Frequency"), 0, 1, 1, 1)
        grid.attach(self._grid_entry("frequency", 10), 1, 1, 1, 1)
        mhz_label = Gtk.Label(label="MHz")
        mhz_label.add_css_class("panel-muted")
        mhz_label.set_halign(Gtk.Align.START)
        grid.attach(mhz_label, 2, 1, 1, 1)

        # Row 2: Bandwidth (kHz)
        grid.attach(self._grid_label("Bandwidth"), 0, 2, 1, 1)
        grid.attach(self._grid_entry("bandwidth", 8), 1, 2, 1, 1)
        khz_label = Gtk.Label(label="kHz")
        khz_label.add_css_class("panel-muted")
        khz_label.set_halign(Gtk.Align.START)
        grid.attach(khz_label, 2, 2, 1, 1)

        # Row 3: Spreading Factor
        grid.attach(self._grid_label("Spreading Factor"), 0, 3, 1, 1)
        grid.attach(self._grid_entry("spreading_factor", 4), 1, 3, 1, 1)

        # Row 4: Coding Rate
        grid.attach(self._grid_label("Coding Rate"), 0, 4, 1, 1)
        grid.attach(self._grid_entry("coding_rate", 4), 1, 4, 1, 1)

        # Row 5: TX Power
        grid.attach(self._grid_label("TX Power"), 0, 5, 1, 1)
        grid.attach(self._grid_entry("tx_power", 4), 1, 5, 1, 1)
        dbm_label = Gtk.Label(label="dBm")
        dbm_label.add_css_class("panel-muted")
        dbm_label.set_halign(Gtk.Align.START)
        grid.attach(dbm_label, 2, 5, 1, 1)

        # Row 6: Preamble Length
        grid.attach(self._grid_label("Preamble"), 0, 6, 1, 1)
        grid.attach(self._grid_entry("preamble_length", 4), 1, 6, 1, 1)

        # Row 7: Path Hash Mode (multi-byte)
        grid.attach(self._grid_label("Path Hash"), 0, 7, 1, 1)
        self._path_hash_combo = Gtk.ComboBoxText.new()
        self._path_hash_combo.append("0", "1-byte (63 hops)")
        self._path_hash_combo.append("1", "2-byte (32 hops)")
        self._path_hash_combo.append("2", "3-byte (21 hops)")
        self._path_hash_combo.set_active_id("0")
        grid.attach(self._path_hash_combo, 1, 7, 3, 1)

        # Row 8: Region scope for outgoing flood packets (issue #90)
        grid.attach(self._grid_label("Region Scope"), 0, 8, 1, 1)
        region_entry = self._grid_entry("flood_region", 14)
        region_entry.set_placeholder_text("unscoped")
        region_entry.set_tooltip_text(
            "Region scope for outgoing flood packets, for example #germany. "
            "Repeaters that filter by region only forward packets with a "
            "matching scope. Leave empty to send unscoped floods."
        )
        grid.attach(region_entry, 1, 8, 2, 1)

        panel.append(grid)
        self._tuning = RadioTuningPanel()
        panel.append(self._tuning)
        return panel

    def _build_hardware_panel(self) -> Gtk.Box:
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        panel.add_css_class("panel-card")
        panel.set_valign(Gtk.Align.START)

        title = Gtk.Label(label="Hardware")
        title.add_css_class("panel-title")
        title.set_halign(Gtk.Align.START)
        panel.append(title)

        # Hardware preset dropdown
        preset_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        preset_label = Gtk.Label(label="Board Preset")
        preset_label.add_css_class("panel-muted")
        preset_box.append(preset_label)
        self._hw_preset = Gtk.ComboBoxText.new()
        self._hw_preset.append("uconsole", "uConsole (AIO)")
        self._hw_preset.append("hg-aiov2", "uConsole HG AIOv2")
        self._hw_preset.append("waveshare", "Waveshare")
        self._hw_preset.append("meshadv-mini", "meshadv-mini")
        self._hw_preset.append("custom", "Custom")
        self._hw_preset.set_active_id("uconsole")
        self._hw_preset.connect("changed", self._on_hw_preset_changed)
        preset_box.append(self._hw_preset)
        panel.append(preset_box)

        subtitle = Gtk.Label(label="SPI and GPIO pin configuration")
        subtitle.add_css_class("panel-muted")
        subtitle.set_halign(Gtk.Align.START)
        panel.append(subtitle)

        grid = Gtk.Grid()
        grid.set_row_spacing(8)
        grid.set_column_spacing(8)

        # SPI Bus row
        grid.attach(self._grid_label("SPI Bus"), 0, 0, 1, 1)
        grid.attach(self._grid_entry("bus_id", 3), 1, 0, 1, 1)
        grid.attach(self._grid_label("CS ID"), 2, 0, 1, 1)
        grid.attach(self._grid_entry("cs_id", 3), 3, 0, 1, 1)
        grid.attach(self._grid_label("CS Pin"), 4, 0, 1, 1)
        grid.attach(self._grid_entry("cs_pin", 3), 5, 0, 1, 1)

        # GPIO Pins row 1
        grid.attach(self._grid_label("Reset"), 0, 1, 1, 1)
        grid.attach(self._grid_entry("reset_pin", 3), 1, 1, 1, 1)
        grid.attach(self._grid_label("Busy"), 2, 1, 1, 1)
        grid.attach(self._grid_entry("busy_pin", 3), 3, 1, 1, 1)
        grid.attach(self._grid_label("IRQ"), 4, 1, 1, 1)
        grid.attach(self._grid_entry("irq_pin", 3), 5, 1, 1, 1)

        # GPIO Pins row 2
        grid.attach(self._grid_label("TXEN"), 0, 2, 1, 1)
        grid.attach(self._grid_entry("txen_pin", 3), 1, 2, 1, 1)
        grid.attach(self._grid_label("RXEN"), 2, 2, 1, 1)
        grid.attach(self._grid_entry("rxen_pin", 3), 3, 2, 1, 1)

        # Mode switches row
        grid.attach(self._grid_label("Waveshare"), 0, 3, 1, 1)
        grid.attach(self._grid_switch("is_waveshare"), 1, 3, 1, 1)
        grid.attach(self._grid_label("DIO2 RF"), 2, 3, 1, 1)
        grid.attach(self._grid_switch("use_dio2_rf"), 3, 3, 1, 1)
        grid.attach(self._grid_label("DIO3 TCXO"), 4, 3, 1, 1)
        grid.attach(self._grid_switch("use_dio3_tcxo"), 5, 3, 1, 1)

        # GPIO chip / backend row — the header is on gpiochip0 for CM4 but
        # gpiochip15 on CM5 and Pi 5 kernels (#85)
        grid.attach(self._grid_label("GPIO Chip"), 0, 4, 1, 1)
        grid.attach(self._grid_entry("gpio_chip", 3), 1, 4, 1, 1)
        grid.attach(self._grid_label("EN Pins"), 2, 4, 1, 1)
        grid.attach(self._grid_entry("en_pins", 7), 3, 4, 1, 1)
        grid.attach(self._grid_label("Poll IRQ"), 4, 4, 1, 1)
        grid.attach(self._grid_switch("use_gpiod_backend"), 5, 4, 1, 1)

        panel.append(grid)

        hint = Gtk.Label(label=self._gpio_chip_hint())
        hint.add_css_class("panel-muted")
        hint.set_halign(Gtk.Align.START)
        hint.set_wrap(True)
        hint.set_max_width_chars(48)
        hint.set_size_request(360, -1)
        panel.append(hint)

        return panel

    @staticmethod
    def _gpio_chip_hint() -> str:
        """Show which GPIO chips this host actually has, to make #85 self-service."""
        from meshcore_console.platform.conflicts import available_gpio_chips

        found = available_gpio_chips()
        available = ", ".join(str(c) for c in found) if found else "none found"
        lines = [
            f"GPIO chips on this host: {available}.",
            "EN Pins is a comma-separated list of pins driven HIGH at init, "
            "blank if unused. The HackerGadgets AIOv2 LoRa enable pin is 27.",
            "Poll IRQ swaps edge interrupts for a polling thread, for kernels "
            "that reject edge requests.",
        ]

        # An env var wins over these fields, so say so. Otherwise an edit here
        # looks like it does nothing (#85).
        overrides = sorted(set(hardware_env_overrides().values()))
        if overrides:
            names = ", ".join(overrides)
            verb = "is" if len(overrides) == 1 else "are"
            lines.append(
                f"Note: {names} {verb} set in the environment. The environment "
                f"overrides the values saved here."
            )
        return " ".join(lines)

    def _build_logging_panel(self) -> Gtk.Box:
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        panel.add_css_class("panel-card")
        panel.set_valign(Gtk.Align.START)

        title = Gtk.Label(label="Logging")
        title.add_css_class("panel-title")
        title.set_halign(Gtk.Align.START)
        panel.append(title)

        grid = Gtk.Grid()
        grid.set_row_spacing(8)
        grid.set_column_spacing(8)

        # Console log level dropdown
        grid.attach(self._grid_label("Console Level"), 0, 0, 1, 1)
        self._log_level_combo = Gtk.ComboBoxText.new()
        for level in VALID_LEVELS:
            self._log_level_combo.append(level, level)
        self._log_level_combo.set_active_id("INFO")
        self._log_level_combo.connect("changed", self._on_log_level_changed)
        grid.attach(self._log_level_combo, 1, 0, 1, 1)

        # Radio warnings are retained in logs and the header status indicator;
        # this controls only the intrusive bottom-of-window toast alerts.
        grid.attach(self._grid_label("Radio Error Toasts"), 0, 1, 1, 1)
        radio_toast_switch = self._grid_switch("show_radio_error_toasts")
        radio_toast_switch.set_tooltip_text("Show radio warnings as popup alerts")
        grid.attach(radio_toast_switch, 1, 1, 1, 1)

        # Reception noise counters. A weak or distant transmitter causes CRC
        # and header errors, so they are reported here, not as radio errors.
        grid.attach(self._grid_label("RX Noise"), 0, 2, 1, 1)
        self._rf_noise_label = Gtk.Label(label="None")
        self._rf_noise_label.add_css_class("panel-muted")
        self._rf_noise_label.set_halign(Gtk.Align.START)
        self._rf_noise_label.set_tooltip_text(
            "CRC and header errors received since start. Weak, distant, or "
            "colliding transmitters cause these. The radio is still healthy."
        )
        grid.attach(self._rf_noise_label, 1, 2, 1, 1)

        # Export logs button
        export_btn = Gtk.Button.new_with_label("Export Logs")
        export_btn.connect("clicked", self._on_export_logs)
        grid.attach(export_btn, 0, 3, 2, 1)

        panel.append(grid)
        panel.connect("map", self._on_logging_panel_map)
        panel.connect("unmap", self._on_logging_panel_unmap)
        return panel

    def _on_logging_panel_map(self, _panel: Gtk.Widget) -> None:
        self._refresh_rf_noise()
        if not self._rf_noise_timer_id:
            self._rf_noise_timer_id = GLib.timeout_add_seconds(2, self._on_rf_noise_tick)

    def _on_logging_panel_unmap(self, _panel: Gtk.Widget) -> None:
        if self._rf_noise_timer_id:
            GLib.source_remove(self._rf_noise_timer_id)
            self._rf_noise_timer_id = 0

    def _on_rf_noise_tick(self) -> bool:
        self._refresh_rf_noise()
        return True  # GLib.SOURCE_CONTINUE

    def _refresh_rf_noise(self) -> None:
        counts = get_rf_noise_counts()
        if not counts:
            self._rf_noise_label.set_text("None")
            return
        self._rf_noise_label.set_text(
            "   ".join(f"{name} {count}" for name, count in sorted(counts.items()))
        )

    def _on_log_level_changed(self, combo: Gtk.ComboBoxText) -> None:
        level = combo.get_active_id()
        logger.debug("UI: log level changed to %s", level)
        if level:
            set_stderr_level(level)

    def _on_export_logs(self, _button: Gtk.Button) -> None:
        logger.debug("UI: export logs button clicked")
        from datetime import datetime, timezone

        ts = datetime.now(tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
        window = self.get_root()
        parent = window if isinstance(window, Gtk.Window) else None
        choose_save_path(
            parent,
            "Export Logs",
            f"meshcore-logs-{ts}.txt",
            ("Text files", "*.txt"),
            self._on_export_path_chosen,
        )

    def _on_export_path_chosen(self, dest: str | None) -> None:
        if not dest:
            return  # user cancelled
        try:
            export_logs_to_path(dest)
            self._status_label.set_text(f"Logs exported to {dest}")
        except Exception as exc:  # noqa: BLE001
            logger.error("Export failed: %s", exc)
            self._status_label.set_text(f"Export failed: {exc}")

    def _grid_label(self, text: str) -> Gtk.Label:
        label = Gtk.Label(label=text)
        label.add_css_class("panel-muted")
        label.set_halign(Gtk.Align.END)
        label.set_valign(Gtk.Align.CENTER)
        return label

    def _grid_entry(self, key: str, width_chars: int) -> Gtk.Entry:
        entry = Gtk.Entry.new()
        entry.set_width_chars(width_chars)
        entry.set_max_width_chars(width_chars)
        entry.set_halign(Gtk.Align.START)
        self._entries[key] = entry
        return entry

    def _grid_switch(self, key: str) -> Gtk.Switch:
        switch = Gtk.Switch.new()
        switch.set_halign(Gtk.Align.START)
        switch.set_valign(Gtk.Align.CENTER)
        self._switches[key] = switch
        return switch

    def get_default_focus(self) -> Gtk.Widget:
        """Return the widget that should receive focus when this view is shown."""
        return self._entries.get("node_name", self)

    def refresh_public_key(self) -> None:
        """Re-read the public key from the service and update the display."""
        public_key = self._service.get_self_public_key()
        if self._public_key_label:
            self._public_key_label.set_text(_abbreviate_key(public_key))

    def _on_show_qr(self, _button: Gtk.Button) -> None:
        logger.debug("UI: show QR button clicked")
        """Show QR code dialog."""
        node_name = self._entries["node_name"].get_text().strip()
        if not node_name:
            node_name = self._service.get_settings().node_name
        public_key = self._service.get_self_public_key()

        window = self.get_root()
        parent = window if isinstance(window, Gtk.Window) else None
        dialog = QrCodeDialog(parent, node_name, public_key)
        dialog.present()

    def _on_preset_changed(self, _combo: Gtk.ComboBoxText) -> None:
        logger.debug("UI: radio preset changed")
        preset = self._preset.get_active_id() or "custom"
        if preset == "custom":
            return
        try:
            current = self._collect_settings(allow_partial=True)
        except ValueError:
            # Fields contain invalid text; fall back to persisted settings
            current = self._service.get_settings()
        updated = apply_preset(current, preset)
        self._set_entry_float("frequency", updated.frequency / 1_000_000)
        self._set_entry_float("bandwidth", updated.bandwidth / 1_000)
        self._set_entry_int("spreading_factor", updated.spreading_factor)
        self._set_entry_int("coding_rate", updated.coding_rate)
        self._set_entry_int("preamble_length", updated.preamble_length)
        self._set_entry_int("tx_power", updated.tx_power)

    def _on_hw_preset_changed(self, _combo: Gtk.ComboBoxText) -> None:
        logger.debug("UI: hardware preset changed")
        preset = self._hw_preset.get_active_id() or "custom"
        if preset == "custom":
            return
        try:
            current = self._collect_settings(allow_partial=True)
        except ValueError:
            current = self._service.get_settings()
        updated = apply_hardware_preset(current, preset)
        for key in (
            "bus_id",
            "cs_id",
            "cs_pin",
            "reset_pin",
            "busy_pin",
            "irq_pin",
            "txen_pin",
            "rxen_pin",
        ):
            self._set_entry_int(key, getattr(updated, key))
        # The enable pin belongs to the board, so the preset owns it too. Write
        # it back to the entry, because _collect_settings reads the entry (#85).
        self._set_entry("en_pins", updated.en_pins)
        self._set_switch("is_waveshare", updated.is_waveshare)
        self._set_switch("use_dio2_rf", updated.use_dio2_rf)
        self._set_switch("use_dio3_tcxo", updated.use_dio3_tcxo)

    def _on_reload(self, _button: Gtk.Button) -> None:
        logger.debug("UI: reload settings button clicked")
        self._load_from_service()
        self._status_label.set_text("Reloaded from persisted settings.")

    def _on_save(self, _button: Gtk.Button) -> None:
        logger.debug("UI: save settings button clicked")
        try:
            settings = self._collect_settings()
        except ValueError as exc:
            logger.warning("Settings validation error: %s", exc)
            self._status_label.set_text(f"Invalid: {exc}")
            return

        try:
            self._service.update_settings(settings)
        except Exception as exc:  # noqa: BLE001
            logger.error("Settings save failed: %s", exc)
            self._status_label.set_text(f"Save failed: {exc}")
            return

        from meshcore_console.platform.browsed_tiles import RenderedTiles

        if RenderedTiles.limit_bytes != settings.render_cache_mib << 20:
            RenderedTiles.configure(settings.render_cache_mib)
        logger.debug("UI: settings saved successfully")
        if self._service.get_status().connected:
            self._status_label.set_text("Saved. Restart the app to apply radio changes.")
        else:
            self._status_label.set_text("Settings saved.")

    def _load_from_service(self) -> None:
        settings = self._service.get_settings()

        # Public Info
        self._set_entry("node_name", settings.node_name)
        self._set_entry_float("latitude", settings.latitude)
        self._set_entry_float("longitude", settings.longitude)
        self._set_switch("share_position", settings.share_position)
        mode = "favorites" if settings.telemetry_favorites_only else "all"
        self._telemetry.set_active_id(mode if settings.allow_telemetry else "off")
        if not self._telemetry_location.set_active_id(settings.telemetry_location):
            self._telemetry_location.set_active_id("off")
        self._set_switch("online_map_tiles", settings.online_map_tiles)
        self._cache_size.set_value(settings.render_cache_mib)
        self._set_entry("protomaps_api_key", settings.protomaps_api_key)
        self._set_switch("autoconnect", settings.autoconnect)
        self._set_entry("gps_device", settings.gps_device)

        # Update public key display
        public_key = self._service.get_self_public_key()
        if self._public_key_label:
            self._public_key_label.set_text(_abbreviate_key(public_key))

        # Radio
        self._preset.set_active_id(settings.radio_preset)
        self._set_entry_float("frequency", settings.frequency / 1_000_000)
        self._set_entry_float("bandwidth", settings.bandwidth / 1_000)
        self._set_entry_int("spreading_factor", settings.spreading_factor)
        self._set_entry_int("coding_rate", settings.coding_rate)
        self._set_entry_int("tx_power", settings.tx_power)
        self._set_entry_int("preamble_length", settings.preamble_length)

        self._path_hash_combo.set_active_id(str(settings.path_hash_mode))
        self._set_entry("flood_region", settings.flood_region)
        self._tuning.load(settings)

        # Hardware
        self._hw_preset.set_active_id(settings.hardware_preset)
        for key in (
            "bus_id",
            "cs_id",
            "cs_pin",
            "reset_pin",
            "busy_pin",
            "irq_pin",
            "txen_pin",
            "rxen_pin",
            "gpio_chip",
        ):
            self._set_entry_int(key, getattr(settings, key))
        self._set_entry("en_pins", settings.en_pins)
        self._set_switch("is_waveshare", settings.is_waveshare)
        self._set_switch("use_dio2_rf", settings.use_dio2_rf)
        self._set_switch("use_dio3_tcxo", settings.use_dio3_tcxo)
        self._set_switch("use_gpiod_backend", settings.use_gpiod_backend)

        # Logging
        self._log_level_combo.set_active_id(settings.log_level)
        self._set_switch("show_radio_error_toasts", settings.show_radio_error_toasts)
        self._contacts.load(settings)

    def _collect_settings(self, allow_partial: bool = False) -> MeshcoreSettings:
        current = self._service.get_settings()
        out = current.clone()

        # Public Info
        out.node_name = self._entries["node_name"].get_text().strip() or current.node_name
        out.latitude = self._parse_coordinate("latitude", 90.0, allow_partial, current.latitude)
        out.longitude = self._parse_coordinate("longitude", 180.0, allow_partial, current.longitude)
        out.share_position = self._switches["share_position"].get_active()
        mode = self._telemetry.get_active_id()
        out.allow_telemetry = mode in ("favorites", "all")
        out.telemetry_favorites_only = mode == "favorites"
        out.telemetry_location = self._telemetry_location.get_active_id() or "off"
        self._cache_size.update()
        out.render_cache_mib = self._cache_size.get_value_as_int()
        out.protomaps_api_key = self._entries["protomaps_api_key"].get_text().strip()
        out.online_map_tiles = self._switches["online_map_tiles"].get_active()
        out.autoconnect = self._switches["autoconnect"].get_active()
        out.gps_device = self._entries["gps_device"].get_text().strip()

        # Radio
        out.radio_preset = self._preset.get_active_id() or "custom"
        freq = self._parse_float("frequency", allow_partial)
        if freq is not None:
            out.frequency = int(freq * 1_000_000)
        bw = self._parse_float("bandwidth", allow_partial)
        if bw is not None:
            out.bandwidth = int(bw * 1_000)

        self._tuning.collect(out, allow_partial=allow_partial)
        path_hash_id = self._path_hash_combo.get_active_id()
        out.path_hash_mode = int(path_hash_id) if path_hash_id else 0

        # Normalizing raises ValueError for a name openhop_core cannot hash,
        # which _on_save reports instead of persisting a scope that would
        # break every send.
        out.flood_region = normalize_region_scope(self._entries["flood_region"].get_text()) or ""

        for key in (
            "spreading_factor",
            "coding_rate",
            "tx_power",
            "preamble_length",
            "bus_id",
            "cs_id",
            "cs_pin",
            "reset_pin",
            "busy_pin",
            "irq_pin",
            "txen_pin",
            "rxen_pin",
            "gpio_chip",
        ):
            val = self._parse_int(key, allow_partial)
            if val is not None:
                setattr(out, key, val)

        # Hardware
        out.hardware_preset = self._hw_preset.get_active_id() or "custom"
        out.is_waveshare = self._switches["is_waveshare"].get_active()
        out.use_dio2_rf = self._switches["use_dio2_rf"].get_active()
        out.use_dio3_tcxo = self._switches["use_dio3_tcxo"].get_active()
        out.use_gpiod_backend = self._switches["use_gpiod_backend"].get_active()
        out.en_pins = ",".join(str(p) for p in parse_pin_list(self._entries["en_pins"].get_text()))

        # Logging
        out.log_level = self._log_level_combo.get_active_id() or "INFO"
        out.show_radio_error_toasts = self._switches["show_radio_error_toasts"].get_active()
        self._contacts.collect(out)

        return out

    def _parse_coordinate(
        self, key: str, limit: float, allow_partial: bool, fallback: float
    ) -> float:
        try:
            return parse_coordinate(self._entries[key].get_text(), key, limit)
        except ValueError:
            if allow_partial:
                return fallback
            raise

    def _parse_float(self, key: str, allow_partial: bool) -> float | None:
        text = self._entries[key].get_text().strip()
        if not text:
            if allow_partial:
                return None
            raise ValueError(f"{key} cannot be empty")
        try:
            return float(text)
        except ValueError as exc:
            raise ValueError(f"{key} must be a number") from exc

    def _parse_int(self, key: str, allow_partial: bool) -> int | None:
        text = self._entries[key].get_text().strip()
        if not text:
            if allow_partial:
                return None
            raise ValueError(f"{key} cannot be empty")
        try:
            return int(text)
        except ValueError as exc:
            raise ValueError(f"{key} must be an integer") from exc

    def _set_entry(self, key: str, value: str) -> None:
        self._entries[key].set_text(value)

    def _set_entry_int(self, key: str, value: int) -> None:
        self._entries[key].set_text(str(value))

    def _set_entry_float(self, key: str, value: float) -> None:
        formatted = f"{value:.6f}".rstrip("0").rstrip(".")
        self._entries[key].set_text(formatted)

    def _set_switch(self, key: str, value: bool) -> None:
        self._switches[key].set_active(bool(value))
