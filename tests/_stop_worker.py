"""Worker for the cross-process stop test, importable in a fresh (spawned) interpreter."""
import os
import time

import tests.conftest  # noqa: F401  installs the Django stubs before the plugin imports
from Lineuparr.plugin import Plugin, PluginConfig


def run_until_stopped(lock_file, ready_path, seconds):
    """Start an operation and loop the way the matching loops do. Exit 0 if stopped, 2 if not."""
    PluginConfig.OPERATION_LOCK_FILE = lock_file
    p = Plugin()
    p._stop_event.clear()  # what starting an operation does
    with open(ready_path, "w") as f:
        f.write("running")
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if p._stop_event.is_set():
            os._exit(0)
        time.sleep(0.01)
    os._exit(2)
