"""Check startup in a fresh interpreter, independent of pytest collection order."""

import subprocess
import sys


def test_gui_startup_leaves_driver_and_secondary_tabs_unloaded(tmp_path):
    import os

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from meshcore_console.meshcore.client import MeshcoreClient
from meshcore_console.ui_gtk.views import AnalyzerView
client = MeshcoreClient()
assert not client.get_status().connected
assert "openhop_core" not in sys.modules
assert "meshcore_console.ui_gtk.views.messages" not in sys.modules
from meshcore_console.ui_gtk.views import MessagesView
assert MessagesView.__name__ == "MessagesView"
""",
        ],
        env={**os.environ, "XDG_STATE_HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path)},
        check=True,
    )
