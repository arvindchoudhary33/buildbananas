"""The systemd user units that start bananad when a front end first connects.

Written by `bananad install`, so `ExecStart=` runs this install's Python, and the
daemon gets the `PATH` and folders of the shell that installed it: the user
manager's own `PATH` has no `claude`.
"""

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values

from buildbananas.bananad.protocol import SOCKET_NAME
from buildbananas.bananad.server import config_folder

SOCKET_UNIT = "bananad.socket"
SERVICE_UNIT = "bananad.service"
PASSED_ENV = ("PATH", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")


def quoted(value: str, *, command: bool = False) -> str:
    """One item, quoted for systemd.syntax(7): no specifier, and in a command no
    variable, is expanded in it."""
    value = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if command:
        value = value.replace("$", "$$")
    return f'"{value}"'


def socket_unit() -> str:
    return f"""[Unit]
Description=buildbananas service socket

[Socket]
ListenStream=%t/buildbananas/{SOCKET_NAME}
SocketMode=0600
DirectoryMode=0700

[Install]
WantedBy=sockets.target
"""


def service_unit(python: str, env: Mapping[str, str]) -> str:
    passed = "".join(
        f"Environment={quoted(f'{name}={env[name]}')}\n"
        for name in PASSED_ENV
        if env.get(name)
    )
    return f"""[Unit]
Description=buildbananas service for front ends
Requires={SOCKET_UNIT}
After={SOCKET_UNIT}

[Service]
Type=exec
ExecStart={quoted(python, command=True)} -m buildbananas.bananad
{passed}Restart=on-failure
"""


def units_folder(env: Mapping[str, str]) -> Path:
    config = env.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config) / "systemd" / "user"


def write_units(env: Mapping[str, str], python: str) -> Path:
    folder = units_folder(env)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / SOCKET_UNIT).write_text(socket_unit(), encoding="utf-8")
    (folder / SERVICE_UNIT).write_text(service_unit(python, env), encoding="utf-8")
    return folder


def systemctl(*args: str) -> None:
    subprocess.run(["systemctl", "--user", *args], check=True)


def install() -> None:
    try:
        folder = write_units(os.environ, sys.executable)
        systemctl("daemon-reload")
        systemctl("enable", "--now", SOCKET_UNIT)
    except (OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"bananad install: {error}")
    print(f"Installed {SOCKET_UNIT} and {SERVICE_UNIT} in {folder}")
    env_file = config_folder(os.environ) / "env"
    if not dotenv_values(env_file).get("LINEAR_API_KEY"):
        print(f"Set LINEAR_API_KEY in {env_file}: bananad reads it from there")
    running = subprocess.run(
        ["systemctl", "--user", "is-active", "--quiet", SERVICE_UNIT], check=False
    )
    if running.returncode == 0:
        print(
            "bananad is running the old units, and any open chat: "
            "systemctl --user restart bananad when you are ready"
        )
