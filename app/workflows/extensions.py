"""Load only deployment-installed modules. Never evaluate graph content as code."""

import importlib
import os
import threading


_loaded = False
_lock = threading.Lock()


def load_extensions():
    global _loaded
    if not _loaded:
        with _lock:
            if not _loaded:
                for path in os.environ.get("CHAOXI_WORKFLOW_EXTENSIONS", "").split(","):
                    if path.strip():
                        importlib.import_module(path.strip())
                _loaded = True
