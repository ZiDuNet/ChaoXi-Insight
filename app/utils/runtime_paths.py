"""Resolve writable runtime paths from the environment.

The appliance ships with ``config.json`` next to the source.  Container and
systemd deployments keep that file on a persistent volume instead, so all
callers must resolve it through one helper rather than hard-coding
``BASE_DIR/config.json``.
"""
import os
from pathlib import Path


def resolve_config_path(base_dir=None, environ=None):
    """Return the active config file path.

    ``CHAOXI_CONFIG_PATH`` wins when set.  Relative values are resolved from
    the project directory so ``CHAOXI_CONFIG_PATH=config.json`` keeps its
    historical meaning.
    """
    env = os.environ if environ is None else environ
    base = Path(base_dir or os.getcwd())
    configured = str(env.get("CHAOXI_CONFIG_PATH") or "").strip()
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            path = base / path
        return str(path.resolve())
    return str((base / "config.json").resolve())


def resolve_settings_path(base_dir=None, environ=None):
    """Return the active ``settings.json`` path."""
    env = os.environ if environ is None else environ
    base = Path(base_dir or os.getcwd())
    configured = str(env.get("CHAOXI_SETTINGS_PATH") or "").strip()
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            path = base / path
        return str(path.resolve())
    return str((base / "settings.json").resolve())
