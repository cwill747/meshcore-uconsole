"""Controls for adding new contacts from verified adverts."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from meshcore_console.meshcore.discovery import NODE_TYPE_LABELS
from meshcore_console.meshcore.settings import MeshcoreSettings


class ContactSettings(Gtk.Box):
    def __init__(self) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add_css_class("panel-card")
        title = Gtk.Label(label="Contacts", xalign=0)
        title.add_css_class("panel-title")
        self.append(title)
        self.auto = Gtk.CheckButton(label="Automatically add new contacts from adverts")
        self.append(self.auto)
        filters = Gtk.Grid(row_spacing=6, column_spacing=12)
        self.append(filters)
        filters.set_sensitive(False)
        self.auto.connect("toggled", lambda button: filters.set_sensitive(button.get_active()))
        self.types = {}
        for i, (kind, label) in enumerate({**NODE_TYPE_LABELS, 0: "Other"}.items()):
            button = Gtk.CheckButton(label=label)
            self.types[kind] = button
            filters.attach(button, i % 3, i // 3, 1, 1)
        filters.attach(Gtk.Label(label="Max hops", xalign=0), 0, 2, 1, 1)
        self.hops = Gtk.ComboBoxText()
        self.hops.append("-1", "Unlimited")
        self.hops.append("0", "Direct only")
        for count in range(1, 64):
            self.hops.append(str(count), str(count))
        self.hops.update_property([Gtk.AccessibleProperty.LABEL], ["Maximum hops"])
        filters.attach(self.hops, 1, 2, 2, 1)
        self.replace = Gtk.CheckButton(label="Replace oldest eligible contact when full")
        self.append(self.replace)
        note = Gtk.Label(
            label="Review skipped adverts under Contacts → Pending. Favorites, contacts with "
            "DMs and logged-in repeaters are kept.",
            xalign=0,
            wrap=True,
            max_width_chars=46,
        )
        note.add_css_class("panel-muted")
        self.append(note)

    def load(self, settings: MeshcoreSettings) -> None:
        self.auto.set_active(settings.auto_add_contacts)
        for kind, button in self.types.items():
            button.set_active(bool(settings.auto_add_types & (1 << kind)))
        self.hops.set_active_id(str(settings.auto_add_max_hops))
        self.replace.set_active(settings.replace_oldest_contact)

    def collect(self, settings: MeshcoreSettings) -> None:
        settings.auto_add_contacts = self.auto.get_active()
        settings.auto_add_types = sum(1 << k for k, b in self.types.items() if b.get_active())
        settings.auto_add_max_hops = int(self.hops.get_active_id() or "-1")
        settings.replace_oldest_contact = self.replace.get_active()
