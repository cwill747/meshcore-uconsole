"""``meshcore-console repeater``: a repeater's command line over the radio."""

from __future__ import annotations

import argparse
import signal
import sys
from typing import TYPE_CHECKING

from meshcore_console.core.enums import EventType
from meshcore_console.core.models import Peer
from meshcore_console.core.search import text_matches

if TYPE_CHECKING:
    from meshcore_console.meshcore.client import MeshcoreClient

REFUSALS = ("??", "unknown", "err")  # how firmware starts a refusal, lowercased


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
    print(printable(text), file=sys.stderr, flush=True)


def find_repeater(peers: list[Peer], name: str) -> Peer:
    """The repeater called ``name``, or the only one whose name contains it."""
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
                print(f"(late reply) {printable(data.get('response_text') or '')}")


def _send(client: MeshcoreClient, name: str, command: str) -> bool:
    """Send one command and print its reply. False if refused or unanswered."""
    try:
        result = client.send_repeater_command(name, command)
    except TimeoutError:
        result = {"success": False, "reason": "Command response timeout"}
    _store_events(client)
    if not result.get("success"):
        _status(f"No reply: {result.get('reason')}. The command may still have taken effect.")
        return False
    reply = result.get("response_text") or ""
    print(printable(reply), flush=True)
    return not reply.lower().startswith(REFUSALS)


def _session(client: MeshcoreClient, name: str) -> None:
    try:
        import readline  # noqa: F401  (gives input() editing and history, kept in memory only)
    except ImportError:
        pass
    _status("Type a command, or 'exit' to leave.")
    while True:
        try:
            command = input(f"{printable(name)}> ").strip()
        except EOFError:
            print()
            return
        if command in ("exit", "quit"):
            return
        if command:
            _send(client, name, command)


def _login(client: MeshcoreClient, name: str, password: str) -> None:
    try:
        result = client.login_to_repeater(name, password)
    except TimeoutError:
        result = {"success": False, "reason": "Login response timeout"}
    if not result.get("success"):
        raise CliError(
            f"Could not log in to {name}: {result.get('reason')}. Repeaters don't answer a wrong "
            "password: use --ask-password to enter another, or try again closer to it."
        )
    _status(
        f"Logged in to {name}{' as admin' if result.get('is_admin') else ' without admin rights'}."
    )


def run(args: argparse.Namespace) -> int:
    from meshcore_console.meshcore.logging_setup import configure_logging
    from meshcore_console.platform.conflicts import ConflictError
    from meshcore_console.radio_cli import read_secret

    # Radio chatter would land in the middle of the prompt; the log file has it.
    configure_logging("DEBUG" if args.debug else "ERROR")
    client = _make_client()
    try:
        name = find_repeater(client.list_peers(), args.name).display_name
        password = None if args.ask_password else client.get_saved_repeater_password(name)
        if password is None:
            password = read_secret(f"Password for {printable(name)}: ")
    except CliError as exc:
        _status(f"error: {exc}")
        return 1

    logged_in = False
    try:
        _status("Starting the radio...")
        client.connect()
        _status(f"Logging in to {name}...")
        _login(client, name, password)
        logged_in = True
        command = " ".join(args.repeater_command).strip()
        if command:
            return 0 if _send(client, name, command) else 1
        _session(client, name)
        return 0
    except ConflictError as exc:
        _status(f"error: {exc}\nIf the MeshCore app is open, disconnect or close it first.")
        return 1
    except CliError as exc:
        _status(f"error: {exc}")
        return 1
    finally:
        # A second Ctrl+C must not leave the radio's pins held.
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            if logged_in:
                client.logout_from_repeater(name)
            _store_events(client)
            client.disconnect()
        finally:
            signal.signal(signal.SIGINT, previous)
