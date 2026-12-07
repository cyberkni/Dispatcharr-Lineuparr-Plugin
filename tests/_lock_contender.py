"""Worker for the multi-process lock test, importable in a fresh (spawned) interpreter."""
import logging
import os
import random
import time

import tests.conftest  # noqa: F401  installs the Django stubs before the plugin imports
from Lineuparr import plugin as plugin_module
from Lineuparr.plugin import Plugin


def contend(lock_path, log_path, rounds, seed):
    """Take and release the lock `rounds` times, logging when it was held. Exit 3 if stuck."""
    plugin_module.storage.operation_lock_files = lambda cfg: [lock_path]
    Plugin.OPERATION_LOCK_HEARTBEAT_SECONDS = 0.003
    logger = logging.getLogger("contender")
    rng = random.Random(seed)
    p = Plugin()
    deadline = time.monotonic() + 20
    for _ in range(rounds):
        while not p._acquire_lock(logger):
            if time.monotonic() > deadline:
                os._exit(3)  # the lock never came free: one was left behind
            time.sleep(rng.uniform(0, 0.002))
        start = time.monotonic()
        time.sleep(rng.uniform(0, 0.004))
        end = time.monotonic()
        p._release_lock(logger)
        with open(log_path, "a") as f:
            f.write(f"{start} {end}\n")
