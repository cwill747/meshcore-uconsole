from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import sys
from typing import Any

from meshcore_console import repeater_cli
from meshcore_console.meshcore.config import RuntimeRadioConfig, runtime_config_from_settings
from meshcore_console.meshcore.session import OpenHopCoreSession


def _add_global_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--node-name", default=None, help="Mesh node name (default: the saved one)")
    p.add_argument(
        "--debug",
        dest="debug",
        action="store_true",
        help="Enable verbose debug logs",
    )
    p.add_argument(
        "--start-timeout",
        type=float,
        default=20.0,
        help="Fail startup if mesh node does not start within N seconds",
    )


def register_subcommands(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register all CLI subcommands on an existing subparsers action."""
    doctor = sub.add_parser("doctor", help="Check host prerequisites for openhop_core radio access")
    _add_global_args(doctor)

    listen = sub.add_parser("listen", help="Start node and print incoming events")
    _add_global_args(listen)
    listen.add_argument(
        "--duration", type=int, default=0, help="Stop after N seconds (0 = until Ctrl+C)"
    )

    send = sub.add_parser("send", help="Start node and send a text message")
    _add_global_args(send)
    send.add_argument("--peer", required=True, help="Peer name in meshcore contacts")
    send.add_argument("--message", required=True, help="Text body to send")

    advert = sub.add_parser("advert", help="Start node and send an advert packet")
    _add_global_args(advert)
    advert.add_argument(
        "--name", default=None, help="Advert display name (defaults to --node-name)"
    )
    advert.add_argument("--lat", type=float, default=0.0, help="Advert latitude")
    advert.add_argument("--lon", type=float, default=0.0, help="Advert longitude")
    advert.add_argument(
        "--route-type",
        choices=["flood", "direct"],
        default="flood",
        help="Advert routing type",
    )

    import_ch = sub.add_parser("import-channel", help="Import a channel by name and secret key")
    import_ch.add_argument("--name", required=True, help="Channel display name (e.g. 'Emergency')")
    import_ch.add_argument(
        "--secret",
        help="Channel secret key (hex). Leave it out to be asked for it (or pipe it on "
        "stdin): a key on the command line lands in shell history and /proc.",
    )

    repeater_cli.register(sub)

    export = sub.add_parser("export-logs", help="Export application logs for bug reports")
    export.add_argument(
        "-o",
        "--output",
        default=None,
        help="Write logs to file (default: stdout)",
    )


def load_saved_runtime_config(node_name: str | None = None) -> RuntimeRadioConfig:
    """The saved settings with the environment on top, exactly what the GTK app
    uses.  listen/send/advert used built-in defaults instead (910.525 MHz, SF7,
    gpiochip 0, node name "uconsole-node") while using the node's real identity,
    so an `advert` could rename the node mesh-wide on the wrong frequency."""
    from meshcore_console.meshcore.db import open_db
    from meshcore_console.meshcore.settings_store import SettingsStore

    conn = open_db()
    try:
        settings = SettingsStore(conn).load()
    finally:
        conn.close()
    if node_name:
        settings.node_name = node_name
    return runtime_config_from_settings(settings)


def _doctor_hardware_config() -> Any:
    """Return the hardware config that the radio will actually use.

    This is the persisted configuration with the environment applied on top,
    the same combination that ``runtime_config_from_settings`` gives the GTK
    app, so ``doctor`` never reports a chip that the radio will not open.
    """
    from meshcore_console.meshcore.config import (
        load_hardware_config_from_env,
        runtime_config_from_settings,
    )

    try:
        from meshcore_console.meshcore.db import open_db
        from meshcore_console.meshcore.settings_store import SettingsStore

        conn = open_db()
        try:
            settings = SettingsStore(conn).load()
        finally:
            conn.close()
        hardware = runtime_config_from_settings(settings).hardware
        if hardware is not None:
            return hardware
    except Exception:  # noqa: BLE001
        pass
    return load_hardware_config_from_env()


def _doctor() -> int:
    from meshcore_console.meshcore.config import hardware_env_overrides
    from meshcore_console.platform.conflicts import available_gpio_chips

    hardware = _doctor_hardware_config()

    checks: list[tuple[str, bool, str]] = []
    checks.append(("linux", os.uname().sysname == "Linux", "Expected Linux host"))
    checks.append(
        (
            "spidev",
            os.path.exists("/dev/spidev1.0"),
            "Expected SPI1 device /dev/spidev1.0 — ensure dtoverlay=spi1-1cs is in /boot/firmware/config.txt",
        )
    )

    overrides = hardware_env_overrides()
    chip_source = " (from MESHCORE_GPIO_CHIP)" if "gpio_chip" in overrides else ""
    chip_path = f"/dev/gpiochip{hardware.gpio_chip}"
    if os.path.exists(chip_path):
        gpiochip_detail = f"Expected GPIO chip {chip_path}{chip_source}"
    else:
        found = available_gpio_chips()
        available = ", ".join(str(c) for c in found) if found else "none"
        gpiochip_detail = (
            f"Configured GPIO chip {chip_path}{chip_source} not found — available: {available}. "
            f"Set it in Settings > Hardware or via MESHCORE_GPIO_CHIP "
            f"(CM5/Pi 5 kernels usually put the 40-pin header on 15, not 0)."
        )
    checks.append(("gpiochip", os.path.exists(chip_path), gpiochip_detail))

    try:
        import openhop_core  # noqa: F401

        checks.append(("openhop_core", True, "Python module import succeeded"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("openhop_core", False, f"Import failed: {exc}"))

    ok = True
    for name, passed, detail in checks:
        label = "OK" if passed else "FAIL"
        print(f"[{label}] {name}: {detail}")
        if not passed:
            ok = False
    return 0 if ok else 1


def _debug(enabled: bool, message: str) -> None:
    if enabled:
        logging.getLogger(__name__).debug("%s", message)


async def _run_listen(
    session: OpenHopCoreSession, duration: int, debug: bool, start_timeout: float
) -> int:
    _debug(debug, "starting mesh node")
    await asyncio.wait_for(session.start(), timeout=start_timeout)
    _debug(debug, "mesh node started")
    print(json.dumps({"status": "started", **session.status()}))
    _debug(debug, "waiting for events")

    async def print_events() -> None:
        async for event in session.listen_events():
            print(json.dumps(event, default=str))

    try:
        if duration > 0:
            # A deadline, not a check after each event: on a quiet channel the
            # loop never woke up, so --duration never ended the listen.
            try:
                await asyncio.wait_for(print_events(), timeout=duration)
            except asyncio.TimeoutError:
                _debug(debug, "listen duration reached, stopping")
        else:
            await print_events()
    finally:
        _debug(debug, "stopping mesh node")
        await session.stop()
        _debug(debug, "mesh node stopped")
    return 0


async def _run_send(
    session: OpenHopCoreSession,
    peer: str,
    message: str,
    debug: bool,
    start_timeout: float,
) -> int:
    _debug(debug, "starting mesh node")
    await asyncio.wait_for(session.start(), timeout=start_timeout)
    _debug(debug, "mesh node started")
    try:
        _debug(debug, f"sending message to peer={peer}")
        response: Any = await session.send_text(peer_name=peer, message=message)
        acknowledged = bool(response["success"])
        print(
            json.dumps(
                {
                    "status": "sent" if acknowledged else "unacknowledged",
                    "peer": peer,
                    "message": message,
                    "acknowledged": acknowledged,
                    "attempts": response["attempts"],
                    "response": {k: v for k, v in response.items() if k != "packet_data"},
                }
            )
        )
        return 0 if acknowledged else 1
    finally:
        _debug(debug, "stopping mesh node")
        await session.stop()
        _debug(debug, "mesh node stopped")


async def _run_advert(
    session: OpenHopCoreSession,
    *,
    name: str | None,
    lat: float,
    lon: float,
    route_type: str,
    debug: bool,
    start_timeout: float,
) -> int:
    _debug(debug, "starting mesh node")
    await asyncio.wait_for(session.start(), timeout=start_timeout)
    _debug(debug, "mesh node started")
    try:
        _debug(debug, f"sending advert name={name or '<node-name>'} route={route_type}")
        result = await session.send_advert(name=name, lat=lat, lon=lon, route_type=route_type)
        print(
            json.dumps(
                {
                    "status": "advert_sent",
                    "success": bool(result.get("success")),
                    "name": name or session.config.node_name,
                    "lat": lat,
                    "lon": lon,
                    "route_type": route_type,
                    "tx_metadata": result.get("tx_metadata"),
                    "dispatcher_result": result.get("dispatcher_result"),
                }
            )
        )
        if not result.get("success"):
            return 1
    finally:
        _debug(debug, "stopping mesh node")
        await session.stop()
        _debug(debug, "mesh node stopped")
    return 0


def seed_contacts(session: OpenHopCoreSession) -> None:
    """Load the known peers into the session's contact book, as the GTK client
    does on connect; `send` otherwise failed with "Contact not found" for
    every peer."""
    from meshcore_console.meshcore.db import open_db
    from meshcore_console.meshcore.state_store import PeerStore

    conn = open_db()
    try:
        peers = PeerStore(conn).get_all()
    finally:
        conn.close()
    for peer in peers.values():
        if peer.public_key:
            session.contact_book.add_contact(
                {"name": peer.display_name, "public_key": peer.public_key}
            )


def read_secret(prompt: str = "Channel secret (hex): ", *, strip: bool = True) -> str:
    """A secret from a hidden prompt, or from stdin when it is piped."""
    if sys.stdin.isatty():
        secret = getpass.getpass(prompt)
    else:
        secret = sys.stdin.readline().rstrip("\r\n")
    return secret.strip() if strip else secret


def _import_channel(name: str, secret: str) -> int:
    from meshcore_console.core.models import Channel
    from meshcore_console.meshcore.channel_db import (
        ChannelDatabase,
        normalize_channel_secret,
    )
    from meshcore_console.meshcore.db import open_db
    from meshcore_console.meshcore.state_store import UIChannelStore

    conn = open_db()
    channel_db = ChannelDatabase(conn)
    try:
        channel_db.add_channel(name, normalize_channel_secret(secret))
    except ValueError as exc:  # a bad secret, or a name kept for DMs
        print(json.dumps({"status": "error", "error": str(exc)}))
        conn.close()
        return 1
    # Also create the UI channel entry so it appears in the channel list
    channel_id = name.lower()
    channel_store = UIChannelStore(conn)
    if channel_store.get(channel_id) is None:
        channel_store.add_or_update(
            Channel(
                channel_id=channel_id,
                display_name=f"#{name}",
                unread_count=0,
                kind="group",
            )
        )
    conn.close()
    print(json.dumps({"status": "imported", "name": name}))
    return 0


def _export_logs(output: str | None) -> int:
    from meshcore_console.meshcore.logging_setup import export_logs_to_path, export_logs_to_stdout

    if output:
        export_logs_to_path(output)
        print(f"Logs written to {output}")
    else:
        export_logs_to_stdout()
    return 0


async def _async_main(args: argparse.Namespace) -> int:
    if args.command == "export-logs":
        return _export_logs(args.output)

    from meshcore_console.meshcore.logging_setup import configure_logging

    configure_logging("DEBUG" if getattr(args, "debug", False) else "INFO")
    if args.command == "import-channel":
        return _import_channel(args.name, args.secret or read_secret())

    _debug(args.debug, f"command={args.command} node_name={args.node_name}")
    if args.command == "doctor":
        _debug(args.debug, "running doctor checks")
        return _doctor()

    config = load_saved_runtime_config(node_name=args.node_name)
    session = OpenHopCoreSession(config)

    if args.command == "listen":
        return await _run_listen(session, args.duration, args.debug, args.start_timeout)
    if args.command == "send":
        seed_contacts(session)
        return await _run_send(session, args.peer, args.message, args.debug, args.start_timeout)
    if args.command == "advert":
        return await _run_advert(
            session,
            name=args.name,
            lat=args.lat,
            lon=args.lon,
            route_type=args.route_type,
            debug=args.debug,
            start_timeout=args.start_timeout,
        )
    raise RuntimeError(f"Unsupported command: {args.command}")
