"""`meshcore-console repeater`: a repeater's command line over the radio."""

from __future__ import annotations

import io
import sys

import pytest

from meshcore_console import repeater_cli
from meshcore_console.core.models import Peer
from meshcore_console.main import main
from meshcore_console.platform.conflicts import (
    Conflict,
    ConflictError,
    ConflictReport,
    ConflictType,
)


def peer(name: str, *, repeater: bool = True, key: str | None = "aa" * 32) -> Peer:
    return Peer(peer_id=name, display_name=name, public_key=key, is_repeater=repeater)


class FakeClient:
    """The parts of MeshcoreClient the CLI uses, recording the calls."""

    def __init__(self) -> None:
        self.peers = [
            peer("Relay 2"),
            peer("Relay 3"),
            peer("Hill Top"),
            peer("Bob", repeater=False),
        ]
        self.saved: str | None = "hunter2"
        self.login = {"success": True, "is_admin": True}
        self.replies: dict[str, object] = {
            "get advert.interval": "120",
            "set tx 99": "Error: range",
        }
        self.events: list[list[dict]] = []
        self.connect_error: Exception | None = None
        self.calls: list[str] = []

    def list_peers(self) -> list[Peer]:
        return self.peers

    def get_saved_repeater_password(self, _name: str) -> str | None:
        return self.saved

    def connect(self) -> None:
        self.calls.append("connect")
        if self.connect_error:
            raise self.connect_error

    def login_to_repeater(self, name: str, password: str) -> dict:
        self.calls.append(f"login {name} {password}")
        return self.login

    def send_repeater_command(self, _name: str, command: str) -> dict:
        self.calls.append(command)
        reply = self.replies.get(command)
        if isinstance(reply, BaseException):
            raise reply
        return {
            "success": reply is not None,
            "response_text": reply,
            "reason": "Command response timeout",
        }

    def poll_events(self) -> list[dict]:
        self.calls.append("poll")
        return self.events.pop(0) if self.events else []

    def logout_from_repeater(self, _name: str) -> None:
        self.calls.append("logout")

    def disconnect(self) -> None:
        self.calls.append("disconnect")

    @property
    def radio_calls(self) -> list[str]:
        return [call for call in self.calls if call != "poll"]


@pytest.fixture
def client(monkeypatch) -> FakeClient:
    fake = FakeClient()
    monkeypatch.setattr(repeater_cli, "_make_client", lambda: fake)
    monkeypatch.setattr(
        "meshcore_console.meshcore.logging_setup.configure_logging", lambda _l: None
    )
    return fake


def run(monkeypatch, *argv: str, typed: str = "") -> int:
    monkeypatch.setattr(sys, "argv", ["meshcore-console", "repeater", *argv])
    monkeypatch.setattr(sys, "stdin", io.StringIO(typed))
    return main()


def test_one_command_prints_only_the_reply(client, monkeypatch, capsys) -> None:
    assert run(monkeypatch, "Relay 2", "get advert.interval") == 0
    assert capsys.readouterr().out == "120\n"
    assert client.radio_calls == [
        "connect",
        "login Relay 2 hunter2",
        "get advert.interval",
        "logout",
        "disconnect",
    ]
    # messages heard meanwhile were already ACKed: store them before the radio stops
    assert client.calls.index("poll") < client.calls.index("disconnect")
    assert client.calls[-2:] == ["poll", "disconnect"]


def test_command_words_need_no_quotes(client, monkeypatch) -> None:
    client.replies["set lon -1.5"] = "OK"
    assert run(monkeypatch, "Relay 2", "set", "lon", "-1.5") == 0


def test_a_refused_or_unanswered_command_fails(client, monkeypatch, capsys) -> None:
    assert run(monkeypatch, "Relay 2", "set tx 99") == 1
    assert "Error: range" in capsys.readouterr().out
    assert run(monkeypatch, "Relay 2", "set af 1") == 1
    assert "may still have" in capsys.readouterr().err
    client.replies["ver"] = TimeoutError()
    assert run(monkeypatch, "Relay 2", "ver") == 1
    assert client.calls[-1] == "disconnect"


def test_session_runs_until_exit(client, monkeypatch, capsys) -> None:
    client.events = [
        [{"type": "repeater_command_response", "data": {"late": True, "response_text": "old"}}]
    ]
    typed = "\nget advert.interval\nset tx 99\nexit\nreboot\n"
    assert run(monkeypatch, "Relay 2", typed=typed) == 0
    out = capsys.readouterr().out
    assert "120\n" in out and "Error: range" in out and "(late reply) old" in out
    assert "reboot" not in client.calls and client.radio_calls[-2:] == ["logout", "disconnect"]


def test_session_ends_with_its_input(client, monkeypatch) -> None:
    assert run(monkeypatch, "Relay 2", typed="get advert.interval\n") == 0
    assert client.calls[-1] == "disconnect"


def test_ctrl_c_still_logs_out_and_frees_the_radio(client, monkeypatch) -> None:
    client.replies["ver"] = KeyboardInterrupt()
    assert run(monkeypatch, "Relay 2", "ver") == 130
    assert client.radio_calls[-2:] == ["logout", "disconnect"]


@pytest.mark.parametrize(
    ("typed", "found"),
    [("Relay 2", "Relay 2"), ("relay 2", "Relay 2"), ("hill", "Hill Top")],
)
def test_finds_the_repeater(typed, found) -> None:
    assert repeater_cli.find_repeater(FakeClient().peers, typed).display_name == found


def test_unclear_names_never_touch_the_radio(client, monkeypatch, capsys) -> None:
    for name, hint in (("relay", "Relay 3"), ("nowhere", "No repeater"), ("Bob", "No repeater")):
        assert run(monkeypatch, name, "ver") == 1
        assert hint in capsys.readouterr().err
    client.peers = [peer("Relay 2", key=None)]
    assert run(monkeypatch, "Relay 2", "ver") == 1
    assert client.calls == []


def test_password_is_asked_for_when_none_is_saved(client, monkeypatch) -> None:
    client.saved = None
    client.replies["ver"] = "v1"
    assert run(monkeypatch, "Relay 2", "ver", typed="secret\n") == 0
    assert "login Relay 2 secret" in client.calls

    client.saved = "outdated"
    assert run(monkeypatch, "Relay 2", "--ask-password", "ver", typed="new\n") == 0
    assert "login Relay 2 new" in client.calls


def test_failed_login(client, monkeypatch, capsys) -> None:
    client.login = {"success": False, "reason": "Login response timeout"}
    assert run(monkeypatch, "Relay 2", "ver") == 1
    err = capsys.readouterr().err
    assert "Login response timeout" in err and "--ask-password" in err and "hunter2" not in err
    assert client.radio_calls == ["connect", "login Relay 2 hunter2", "disconnect"]


def test_radio_in_use(client, monkeypatch, capsys) -> None:
    busy = Conflict(ConflictType.GPIO_PIN, "GPIO pin 26 is busy", "", "")
    client.connect_error = ConflictError(ConflictReport([busy]))
    assert run(monkeypatch, "Relay 2", "ver") == 1
    err = capsys.readouterr().err
    assert "GPIO pin 26 is busy" in err and "close it" in err


def test_text_from_the_air_cannot_drive_the_terminal(client, monkeypatch, capsys) -> None:
    client.replies["ver"] = "a\x1b[2Jb\nc"
    assert run(monkeypatch, "Relay 2", "ver") == 0
    assert capsys.readouterr().out == "a\\x1b[2Jb\nc\n"
