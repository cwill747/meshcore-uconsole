"""Keyboard activation of dialog responses across libadwaita versions (#117)."""

from __future__ import annotations

import importlib
import sys
import types

import pytest


def _compat(monkeypatch: pytest.MonkeyPatch):
    try:
        from meshcore_console.ui_gtk import compat

        return compat
    except ModuleNotFoundError:
        # The unit suite can run on a machine without PyGObject; stub the
        # minimal ``gi`` surface compat.py imports at module load.
        gi = types.ModuleType("gi")
        gi.require_version = lambda *_args: None
        repo = types.ModuleType("gi.repository")
        repo.Adw = types.SimpleNamespace(Toast=object)
        repo.Gio = types.SimpleNamespace()
        repo.GLib = types.SimpleNamespace(markup_escape_text=lambda text, _n: text)
        repo.Gtk = types.SimpleNamespace()
        gi.repository = repo
        monkeypatch.setitem(sys.modules, "gi", gi)
        monkeypatch.setitem(sys.modules, "gi.repository", repo)
        module = importlib.import_module("meshcore_console.ui_gtk.compat")
        monkeypatch.setitem(sys.modules, "meshcore_console.ui_gtk.compat", module)
        return module


class FakeAlertDialog:
    """The Adw.AlertDialog surface compat.py uses (libadwaita >= 1.5)."""

    def __init__(self) -> None:
        self.responses: list[str] = []
        self.close_response = "close"
        self.close_calls = 0

    def set_close_response(self, response: str) -> None:
        self.close_response = response

    def close(self) -> None:
        self.close_calls += 1
        # Adw.AlertDialog emits "response" with close-response when closed.
        self.responses.append(self.close_response)


class FakeMessageDialog:
    """The Adw.MessageDialog surface compat.py uses (libadwaita 1.2)."""

    def __init__(self) -> None:
        self.responses: list[str] = []
        self.destroy_calls = 0

    def response(self, response: str) -> None:
        self.responses.append(response)

    def destroy(self) -> None:
        self.destroy_calls += 1


def test_enter_activates_alert_dialog_response_and_closes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compat = _compat(monkeypatch)
    monkeypatch.setattr(compat, "HAS_ALERT_DIALOG", True)
    dialog = FakeAlertDialog()

    compat.activate_dialog_response(dialog, "open")

    assert dialog.responses == ["open"]
    assert dialog.close_calls == 1


def test_message_dialog_fallback_emits_response_and_destroys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compat = _compat(monkeypatch)
    monkeypatch.setattr(compat, "HAS_ALERT_DIALOG", False)
    dialog = FakeMessageDialog()

    compat.activate_dialog_response(dialog, "set")

    assert dialog.responses == ["set"]
    assert dialog.destroy_calls == 1
