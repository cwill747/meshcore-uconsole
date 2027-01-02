"""Exercise both live log handlers with synthetic repeater coordinates."""

import subprocess
import sys

from meshcore_console.meshcore.logging_setup import log_file


def test_repeater_coordinates_stay_out_of_console_and_file() -> None:
    # Configure the real root logger without disturbing pytest's own handlers.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import logging
from meshcore_console.meshcore.logging_setup import configure_logging, set_stderr_level

configure_logging()
dispatcher = logging.getLogger("Dispatcher")
# The console filter edits records in place. Mute it on the second pass
# so the file handler has to redact the original replies on its own.
for level in ("INFO", "ERROR"):
    set_stderr_level(level)
    dispatcher.info("TX 108 bytes")
    for reply in (
        "a1|> 51.340512",  # get lat
        "a2|> -12.374820",  # get lon
        "a3|> Fix (9 sat): 51.340512, -12.374820",  # gps fix
    ):
        dispatcher.info("Received TXT_MSG: %s", reply)
        dispatcher.info("Command response captured from Hill: %s", reply)
""",
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    for output, passes in ((result.stderr, 1), (log_file().read_text(), 2)):
        assert "51.340512" not in output and "12.374820" not in output
        assert output.count("Received TXT_MSG: (text withheld)") == 3 * passes
        assert output.count("Command response captured from Hill: (text withheld)") == 3 * passes
        assert output.count("[Dispatcher] TX 108 bytes") == passes
