"""`meshcore-console repeater`: a repeater's command line over the radio."""

from __future__ import annotations

import io
import signal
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
    # messages were already ACKed, also those that come in while the radio stops
    assert client.calls[-2:] == ["disconnect", "poll"]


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
    assert client.radio_calls[-1] == "disconnect"


def test_session_runs_until_exit(client, monkeypatch, capsys) -> None:
    client.events = [
        [
            {
                "type": "repeater_command_response",
                "data": {"late": True, "peer_name": "Hill Top", "response_text": "old"},
            }
        ]
    ]
    typed = "\nget advert.interval\nset tx 99\nexit\nreboot\n"
    assert run(monkeypatch, "Relay 2", typed=typed) == 0
    out, err = capsys.readouterr()
    assert "(late reply from Hill Top) old" in err
    assert "120\n" in out and "Error: range" in out and "old" not in out
    assert "reboot" not in client.calls and client.radio_calls[-2:] == ["logout", "disconnect"]


def test_session_ends_with_its_input(client, monkeypatch) -> None:
    assert run(monkeypatch, "Relay 2", typed="get advert.interval\n") == 0
    assert client.radio_calls[-1] == "disconnect"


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


@pytest.mark.parametrize(
    "reply",
    [
        "??: nope",
        "Unknown command",
        "unknown config: x",
        "Err - bad params",
        "(ERR: clock cannot go backwards)",
        "can't find custom var",
        "Can't find GPS",
        "gps provider not found",
        "gps toggle not found",
        "Invalid extra SF config",
        "Board not supported",
        "null",
    ],
)
def test_firmware_refusals_fail(client, monkeypatch, reply) -> None:
    client.replies["x"] = reply
    assert run(monkeypatch, "Relay 2", "x") == 1


@pytest.mark.parametrize(
    "reply", ["OK", "ok", "> off", "off", "(OK - stats reset)", "> Errol", "> null"]
)
def test_other_replies_succeed(client, monkeypatch, reply) -> None:
    client.replies["x"] = reply
    assert run(monkeypatch, "Relay 2", "x") == 0


def test_a_changed_password_is_not_shown(client, monkeypatch, capsys) -> None:
    client.replies["password s3cret"] = "password now: s3cret"
    assert run(monkeypatch, "Relay 2", "password s3cret") == 0
    out, err = capsys.readouterr()
    assert "password now: ***" in out and "s3cret" not in out + err


def test_session_excludes_passwords_from_readline_history(client, monkeypatch):
    from types import SimpleNamespace

    history = ["ver"]
    readline = SimpleNamespace(
        get_current_history_length=lambda: len(history), remove_history_item=history.pop
    )
    monkeypatch.setitem(sys.modules, "readline", readline)
    commands = iter(["set ro.password sample phrase", "get advert.interval", "exit"])

    def typed(prompt):
        history.append(next(commands))
        return history[-1]

    monkeypatch.setattr("builtins.input", typed)
    assert run(monkeypatch, "Relay 2") == 0
    assert history == ["ver", "get advert.interval", "exit"]


def test_a_refused_password_is_masked_on_stdout_and_stderr(client, monkeypatch, capsys):
    reply = "unknown config: ro.password sample phrase"
    client.replies["set ro.password sample phrase"] = reply
    late = {"late": True, "peer_name": "Relay 2", "response_text": reply}
    client.events = [[{"type": "repeater_command_response", "data": late}]]
    assert run(monkeypatch, "Relay 2", "set ro.password sample phrase") == 1
    out, err = capsys.readouterr()
    assert out == "unknown config: ro.password ***\n"
    assert "(late reply from Relay 2) unknown config: ro.password ***" in err
    assert "sample phrase" not in out + err


@pytest.mark.parametrize("command", ["region load", " region  load x", "region load\0", "ver\0x"])
def test_region_load_and_cut_off_commands_are_never_sent(
    client, monkeypatch, capsys, command
) -> None:
    """It would leave the repeater taking every later command for a region."""
    assert run(monkeypatch, "Relay 2", typed=f"{command}\n") == 0
    assert client.radio_calls == ["connect", "login Relay 2 hunter2", "logout", "disconnect"]
    assert "error: " in capsys.readouterr().err
    assert run(monkeypatch, "Relay 2", *command.split()) == 1


def test_a_command_too_long_to_send_leaves_the_session_open(client, monkeypatch, capsys) -> None:
    client.replies["long"] = ValueError("text too long")  # as openhop_core's packet builder
    assert run(monkeypatch, "Relay 2", typed="long\nget advert.interval\n") == 0
    out, err = capsys.readouterr()
    assert "120\n" in out and "text too long" in err
    assert run(monkeypatch, "Relay 2", "long") == 1


def test_commands_need_an_admin_login(client, monkeypatch, capsys) -> None:
    """Repeaters leave everybody else's commands unanswered."""
    client.login = {"success": True, "is_admin": False}
    assert run(monkeypatch, "Relay 2", "ver") == 1
    assert "--ask-password" in capsys.readouterr().err
    assert "ver" not in client.calls and client.radio_calls[-2:] == ["logout", "disconnect"]


def test_a_renamed_repeater_keeps_its_session(client, monkeypatch) -> None:
    def rename() -> list[dict]:
        client.peers[0].display_name = "New name"  # as MeshcoreClient does on an advert
        return []

    names = []
    send = client.send_repeater_command
    monkeypatch.setattr(client, "poll_events", rename)
    monkeypatch.setattr(
        client, "send_repeater_command", lambda n, c: (names.append(n), send(n, c))[1]
    )
    assert run(monkeypatch, "Relay 2", typed="get advert.interval\nget advert.interval\n") == 0
    assert names == ["Relay 2", "New name"]


@pytest.mark.parametrize("name", ["", "  "])
def test_an_empty_name_matches_nothing(client, monkeypatch, name) -> None:
    client.peers = [peer("Relay 2")]
    assert run(monkeypatch, name, "ver") == 1
    assert client.calls == []


def test_the_radio_is_freed_when_logging_out_fails(client, monkeypatch) -> None:
    def fail(_name: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(client, "logout_from_repeater", fail)
    assert run(monkeypatch, "Relay 2", "get advert.interval") == 1
    assert "disconnect" in client.calls


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_kill_or_lost_terminal_frees_the_radio(client, monkeypatch, name) -> None:
    signum = getattr(signal, name)
    before = signal.getsignal(signum)
    monkeypatch.setattr(client, "send_repeater_command", lambda *_: signal.raise_signal(signum))
    with pytest.raises(SystemExit) as exit_info:
        run(monkeypatch, "Relay 2", "ver")
    assert exit_info.value.code == 128 + signum
    assert client.radio_calls[-2:] == ["logout", "disconnect"]
    assert signal.getsignal(signum) is before


def test_nohup_is_respected(client, monkeypatch) -> None:
    seen = []
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        monkeypatch.setattr(client, "connect", lambda: seen.append(signal.getsignal(signal.SIGHUP)))
        run(monkeypatch, "Relay 2", "ver")
    finally:
        signal.signal(signal.SIGHUP, before)
    assert seen == [signal.SIG_IGN]


def test_messages_are_stored_without_a_terminal(client, monkeypatch) -> None:
    class Gone(io.StringIO):
        def write(self, _text: str) -> int:
            raise OSError("Input/output error")

    late = {"late": True, "peer_name": "Hill Top", "response_text": "old"}
    client.events = [[{"type": "repeater_command_response", "data": late}], [{"type": "x"}]]
    monkeypatch.setattr(sys, "stderr", Gone())
    repeater_cli._store_events(client)
    assert client.events == []


def test_spaces_belong_to_a_password(client, monkeypatch) -> None:
    client.saved = None
    client.replies = {"password new ": "password now: new ", "ver": "v1"}
    typed = " old \n  password new \n ver \n exit \n"
    assert run(monkeypatch, "Relay 2", typed=typed) == 0
    assert client.radio_calls[1:4] == ["login Relay 2  old ", "password new ", "ver"]


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        ("password ", "password"),  # firmware would take it for an empty password
        ("password    ", "password"),
        ("set guest.password ", "set guest.password"),
        ("set guest.password g ", "set guest.password g "),
        ("set ro.password  r", "set ro.password  r"),
        ("set owner.info ask for the password ", "set owner.info ask for the password"),
        ("  get password ", "get password"),
    ],
)
def test_only_a_real_password_keeps_its_spaces(client, monkeypatch, typed, sent) -> None:
    run(monkeypatch, "Relay 2", typed=f"{typed}\n")
    run(monkeypatch, "Relay 2", typed)
    assert [call for call in client.radio_calls if "password" in call] == [sent, sent]


def test_unexpected_errors_stay_out_of_stdout(client, monkeypatch, capsys) -> None:
    client.connect_error = RuntimeError("no radio")
    assert run(monkeypatch, "Relay 2", "ver") == 1
    out, err = capsys.readouterr()
    assert out == "" and "no radio" in err


def test_messages_are_stored_before_and_after_the_disconnect(client, monkeypatch) -> None:
    typed = "exit\n"
    assert run(monkeypatch, "Relay 2", typed=typed) == 0
    assert client.calls[-4:] == ["logout", "poll", "disconnect", "poll"]


def test_a_failing_store_still_frees_the_radio(client, monkeypatch) -> None:
    def fail() -> list[dict]:
        raise RuntimeError("disk full")

    monkeypatch.setattr(client, "poll_events", fail)
    assert run(monkeypatch, "Relay 2", typed="exit\n") == 1
    assert client.calls[-1] == "disconnect"
