from __future__ import annotations

import os
import sys


def main() -> int:
    # Everything the app writes is private: identity seed, database (channel
    # secrets, repeater passwords, messages), logs and log exports.
    os.umask(0o077)
    if len(sys.argv) == 1:
        from meshcore_console.app import run

        return run()

    import argparse
    import asyncio
    import importlib.metadata
    import traceback

    parser = argparse.ArgumentParser(
        prog="meshcore-console",
        description="MeshCore console — GUI and headless CLI",
    )
    try:
        _version = importlib.metadata.version("meshcore-uconsole")
    except importlib.metadata.PackageNotFoundError:
        _version = "dev"
    parser.add_argument(
        "--version",
        action="version",
        version=_version,
    )

    sub = parser.add_subparsers(dest="command")

    from meshcore_console.radio_cli import register_subcommands

    register_subcommands(sub)

    args = parser.parse_args()

    if args.command is None:
        from meshcore_console.app import run

        return run()

    from meshcore_console import repeater_cli
    from meshcore_console.radio_cli import _async_main

    # The repeater command prints only the repeater's replies to stdout.
    out = sys.stderr if args.command == "repeater" else sys.stdout
    try:
        if args.command == "repeater":
            # Not under asyncio.run(): it turns Ctrl+C into a task cancellation,
            # which a prompt waiting for input never sees.
            return repeater_cli.run(args)
        return asyncio.run(_async_main(args))
    except TimeoutError:
        print(
            "error: startup timed out. Run with --debug to see the last startup stage; "
            "common causes are SPI pin mismatch or radio not responding.",
            file=out,
        )
        return 1
    except Exception as exc:  # noqa: BLE001
        if getattr(args, "debug", False):
            print(f"[debug] error: {exc}", file=out)
            traceback.print_exc()
        else:
            print(f"error: {exc}", file=out)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
