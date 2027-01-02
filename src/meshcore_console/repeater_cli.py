"""``meshcore-console repeater``: a repeater's command line over the radio."""

from __future__ import annotations

import argparse
import re
import signal
import sys
from typing import TYPE_CHECKING

from meshcore_console.core.enums import EventType
from meshcore_console.core.models import Peer
from meshcore_console.core.search import text_matches
from meshcore_console.meshcore.repeater_privacy import PASSWORD_WRITE, mask_echo

if TYPE_CHECKING:
    from meshcore_console.meshcore.client import MeshcoreClient

# How firmware says no; it has no common form for it.
REFUSAL = re.compile(
    r"\?\?|unknown|\(?err\b|error|can't |invalid |no custom var|gps (provider|toggle) not found"
    r"|(board|bridge) not supported|null$",
    re.IGNORECASE,
)
SETS_PASSWORD = re.compile(r"(password|set (guest|ro)\.password) +\S")


class CliError(Exception):
    """A problem to explain to the user in one message."""


def register(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    parser = sub.add_parser(
        "repeater",
        help="Log in to a repeater and use its command line",
        description="Log in to a repeater over the radio. Without a command, opens a session "
        "that ends with 'exit'. Uses the password saved in the app, or asks for it.",
    )
    parser.add_argument("name", help="Repeater name, or a part of it that fits only one")
    parser.add_argument("repeater_command", nargs="*", metavar="command", help="Run this and exit")
    parser.add_argument(
        "--ask-password", action="store_true", help="Ask even if a password is saved"
    )
    parser.add_argument("--debug", action="store_true", help="Enable verbose debug logs")


def printable(text: str) -> str:
    """Names and replies come from the air: keep them from driving the terminal."""
    return "".join(
        ch if ch.isprintable() or ch == "\n" else ch.encode("unicode_escape").decode("ascii")
        for ch in text.replace("\r\n", "\n")
    )


def _status(text: str) -> None:
    """Progress and problems go to stderr, so stdout holds only replies."""
    try:
        print(printable(text), file=sys.stderr, flush=True)
    except OSError:  # the terminal is gone; the cleanup must go on
        pass


def find_repeater(peers: list[Peer], name: str) -> Peer:
    """The repeater called ``name``, or the only one whose name contains it."""
    if not name.strip():
        raise CliError("Which repeater? The name is empty.")
    repeaters = [peer for peer in peers if peer.is_repeater and peer.public_key]
    for matches in (
        [p for p in repeaters if p.display_name == name],
        [p for p in repeaters if p.display_name.casefold() == name.casefold()],
        [p for p in repeaters if text_matches(name, p.display_name)],
    ):
        if len(matches) == 1:
            return matches[0]
        if matches:
            names = ", ".join(sorted(p.display_name for p in matches))
            raise CliError(f"Several repeaters match {name!r}: {names}")
    raise CliError(f"No repeater called {name!r}. The app must have heard its advert first.")


def _make_client() -> MeshcoreClient:
    from meshcore_console.meshcore.client import MeshcoreClient

    return MeshcoreClient()


def _store_events(client: MeshcoreClient) -> None:
    """Save what was heard meanwhile, as the app does.  Direct messages are
    acknowledged on arrival, so one left in the queue would be lost."""
    while events := client.poll_events():
        for event in events:
            data = event.get("data") or {}
            if event.get("type") == EventType.REPEATER_COMMAND_RESPONSE and data.get("late"):
                # stdout is for the reply that was asked for
                _status(
                    f"(late reply from {data.get('peer_name')}) "
                    f"{mask_echo(data.get('response_text') or '')}"
                )


def _send(client: MeshcoreClient, peer: Peer, command: str) -> bool:
    """Send one command and print its reply. False if refused or unanswered."""
    if "\0" in command:  # sent only up to there, which is another command
        _status("error: the command contains a NUL character.")
        return False
    words = command.split()
    if len(words) > 1 and words[0].startswith("region") and words[1] == "load":
        # The repeater would take every later command for a region, until an
        # empty one, which cannot be sent over the radio.
        _status("error: 'region load' works only on the repeater's serial console.")
        return False
    try:
        # The name changes if the repeater's advert brings a new one.
        result = client.send_repeater_command(peer.display_name, command)
    except ValueError as exc:  # too long for a packet: nothing was sent
        _status(f"error: {exc}")
        return False
    except TimeoutError:
        result = {"success": False, "reason": "Command response timeout"}
    _store_events(client)
    if not result.get("success"):
        _status(f"No reply: {result.get('reason')}. The command may still have taken effect.")
        return False
    reply = result.get("response_text") or ""
    print(printable(mask_echo(reply)), flush=True)
    return REFUSAL.match(reply) is None


def _trimmed(line: str) -> str:
    """A command without the spaces around it, but for those of a new password.
    Without a password, firmware would take the space for an empty one."""
    line = line.lstrip()
    return line if SETS_PASSWORD.match(line) else line.rstrip()


def _session(client: MeshcoreClient, peer: Peer) -> None:
    try:
        import readline
    except ImportError:
        history = None
    else:
        history = readline
    _status("Type a command, or 'exit' to leave.")
    while True:
        try:
            previous = history.get_current_history_length() if history else 0
            command = _trimmed(input(f"{printable(peer.display_name)}> "))
            if (
                history
                and PASSWORD_WRITE.match(command)
                and history.get_current_history_length() > previous
            ):
                history.remove_history_item(previous)
        except EOFError:
            print()
            return
        if command in ("exit", "quit"):
            return
        if command:
            _send(client, peer, command)


def _login(client: MeshcoreClient, name: str, password: str) -> bool:
    """Log in; True with admin rights."""
    try:
        result = client.login_to_repeater(name, password)
    except TimeoutError:
        result = {"success": False, "reason": "Login response timeout"}
    if not result.get("success"):
        raise CliError(
            f"Could not log in to {name}: {result.get('reason')}. Repeaters don't answer a wrong "
            "password: use --ask-password to enter another, or try again closer to it."
        )
    return bool(result.get("is_admin"))


def _on_kill(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)  # through the cleanup in run()


def run(args: argparse.Namespace) -> int:
    from meshcore_console.meshcore.logging_setup import configure_logging
    from meshcore_console.platform.conflicts import ConflictError
    from meshcore_console.radio_cli import read_secret

    # Radio chatter would land in the middle of the prompt; the log file has it.
    configure_logging("DEBUG" if args.debug else "ERROR")
    client = _make_client()
    try:
        peer = find_repeater(client.list_peers(), args.name)
        name = peer.display_name
        password = None if args.ask_password else client.get_saved_repeater_password(name)
        if password is None:
            password = read_secret(f"Password for {printable(name)}: ", strip=False)
    except CliError as exc:
        _status(f"error: {exc}")
        return 1

    logged_in = False
    previous = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    signal.signal(signal.SIGTERM, _on_kill)
    if previous[signal.SIGHUP] is not signal.SIG_IGN:  # nohup; else a lost SSH connection
        signal.signal(signal.SIGHUP, _on_kill)
    try:
        _status("Starting the radio...")
        client.connect()
        _status(f"Logging in to {name}...")
        is_admin = _login(client, name, password)
        logged_in = True
        if not is_admin:
            raise CliError(
                "This password gives no admin rights, and repeaters answer commands only from "
                "admins. Use --ask-password to enter the admin password."
            )
        _status(f"Logged in to {name}.")
        command = _trimmed(" ".join(args.repeater_command))
        if command:
            return 0 if _send(client, peer, command) else 1
        _session(client, peer)
        return 0
    except ConflictError as exc:
        _status(f"error: {exc}\nIf the MeshCore app is open, close it first.")
        return 1
    except CliError as exc:
        _status(f"error: {exc}")
        return 1
    finally:
        # A second Ctrl+C must not leave the radio's pins held.
        for signum in previous:
            signal.signal(signum, signal.SIG_IGN)
        try:
            if logged_in:
                client.logout_from_repeater(peer.display_name)
        finally:
            try:
                try:
                    _store_events(client)  # some need the radio's identity
                finally:
                    client.disconnect()
                _store_events(client)
            finally:
                for signum, handler in previous.items():
                    signal.signal(signum, handler)
