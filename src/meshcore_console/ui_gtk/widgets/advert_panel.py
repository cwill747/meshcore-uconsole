"""Manual and session-only scheduled adverts from the transmit popover."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from meshcore_console.core.services import MeshcoreService
from meshcore_console.meshcore.adverts import AdvertOptions, AdvertSchedule

logger = logging.getLogger(__name__)


def _combo(*labels: str) -> Gtk.ComboBoxText:
    combo = Gtk.ComboBoxText()
    for label in labels:
        combo.append_text(label)
    combo.set_active(0)
    return combo


class AdvertPanel(Gtk.Box):
    def __init__(self, service: MeshcoreService, notify: Callable[[str], None]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._service = service
        self._notify = notify
        self._timer = 0
        self._busy = False
        self._grid = Gtk.Grid(column_spacing=10, row_spacing=4)
        self.append(self._grid)
        self._route = _combo("Flood", "Direct (zero hop)")
        self._width = _combo("Radio default", "1 byte", "2 bytes", "3 bytes")
        self._scope = _combo("Radio default", "Unscoped", "Named region")
        self._region = Gtk.Entry(placeholder_text="#region")
        self._region.set_max_length(64)
        self._position = Gtk.CheckButton(label="Include position")
        self._position.set_tooltip_text("Requires Share Position in Settings")
        self._interval = Gtk.SpinButton.new_with_range(1, 1440, 1)
        self._interval.set_value(60)
        self._duration = Gtk.SpinButton.new_with_range(1, 1440, 1)
        self._duration.set_value(480)
        for row, (text, widget) in enumerate(
            (
                ("Route", self._route),
                ("Path per hop", self._width),
                ("Scope", self._scope),
                ("", self._region),
                ("", self._position),
                ("Every (min)", self._interval),
                ("Run for (min)", self._duration),
            )
        ):
            if text:
                label = Gtk.Label(label=text, xalign=0)
                label.set_mnemonic_widget(widget)
                self._grid.attach(label, 0, row, 1, 1)
            self._grid.attach(widget, 1, row, 1, 1)
        self._scope.connect("changed", self._refresh)
        self._route.connect("changed", self._refresh)
        self.connect("map", self._refresh)

        actions = Gtk.Box(spacing=6, homogeneous=True)
        self._send = Gtk.Button(label="Send once")
        self._send.connect("clicked", self._start, False)
        actions.append(self._send)
        self._repeat = Gtk.Button(label="Start schedule")
        self._repeat.connect("clicked", self._start, True)
        actions.append(self._repeat)
        self.append(actions)
        self._status = Gtk.Label(label="Starts now. Stops on disconnect.")
        self.append(self._status)
        self._last = Gtk.Label()
        self._last.set_ellipsize(Pango.EllipsizeMode.END)
        self._last.set_max_width_chars(36)
        self.append(self._last)
        self._refresh()

    def _refresh(self, *_args: object) -> None:
        flood = self._route.get_active() == 0
        self._width.set_sensitive(flood)
        self._scope.set_sensitive(flood)
        self._region.set_visible(flood and self._scope.get_active() == 2)
        allowed = self._service.get_settings().share_position
        self._position.set_sensitive(allowed)
        if not allowed:
            self._position.set_active(False)
        self._grid.set_sensitive(not self._timer and not self._busy)
        self._send.set_sensitive(not self._timer and not self._busy)
        self._repeat.set_sensitive(bool(self._timer) or not self._busy)
        self._repeat.set_label("Stop schedule" if self._timer else "Start schedule")

    def _options(self) -> AdvertOptions:
        settings = self._service.get_settings()
        region = None
        width = 1
        if self._route.get_active() == 0:
            width = self._width.get_active() or settings.path_hash_mode + 1
            if self._scope.get_active() == 0:
                region = settings.flood_region or None
            elif self._scope.get_active() == 2:
                region = self._region.get_text()
        return AdvertOptions(width, region, self._position.get_active() and settings.share_position)

    def stop(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
            self._status.set_text("Schedule stopped")
            self._refresh()

    def _start(self, _button: Gtk.Button, repeat: bool) -> None:
        if self._timer:
            self.stop()
            return
        try:
            options = self._options()
        except ValueError as exc:
            self._notify(str(exc))
            return
        route = "flood" if self._route.get_active() == 0 else "direct"
        if repeat:
            now = time.monotonic()
            interval = self._interval.get_value_as_int() * 60
            end = now + self._duration.get_value_as_int() * 60
            schedule = AdvertSchedule(interval, now + interval, end)
            self._timer = GLib.timeout_add_seconds(1, self._tick, schedule, route, options)
            self._status.set_text(f"Active · every {interval // 60} min")
        self._transmit(route, options)

    def _tick(self, schedule: AdvertSchedule, route: str, options: AdvertOptions) -> bool:
        now = time.monotonic()
        if now >= schedule.end or not self._service.get_status().connected:
            self._timer = 0
            self._status.set_text("Schedule ended")
            self._refresh()
            return False
        if schedule.take_due(now) and not self._busy:
            self._transmit(route, options)
        return True

    def _transmit(self, route: str, options: AdvertOptions) -> None:
        self._busy = True
        self._refresh()

        def worker() -> None:
            try:
                result = self._service.send_advert(route_type=route, options=options)
                if not result["success"]:
                    raise RuntimeError("Radio did not confirm transmission")
                detail = "Direct"
                if route == "flood":
                    detail = f"{options.region or 'Unscoped'} · {options.path_bytes} B/hop"
                meta = result.get("tx_metadata")
                if isinstance(meta, dict) and "airtime_ms" in meta:
                    detail += f" · {meta['airtime_ms']:.0f} ms"
                text = f"{time.strftime('%H:%M:%S')} · {detail}"
                logger.info("Advert sent: %s", text)
                GLib.idle_add(self._done, text, None)
            except Exception as exc:
                logger.exception("Advert failed")
                GLib.idle_add(self._done, "", str(exc) or type(exc).__name__)

        threading.Thread(target=worker, daemon=True).start()

    def _done(self, text: str, error: str | None) -> bool:
        self._busy = False
        self._refresh()
        if error:
            self._notify(f"Advert failed: {error}")
        else:
            self._last.set_text(text)
            self._last.set_tooltip_text(text)
            self._notify(f"Advert sent · {text}")
        return False
