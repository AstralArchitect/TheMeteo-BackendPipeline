#!/usr/bin/env python3
"""Pont léger Desktop GNOME (systemd --user, aucun privilège).

Interroge uniquement org.gnome.Mutter.IdleMonitor.GetIdletime via D-Bus de session
et publie `{ "idle_seconds": ..., "ts": ... }` dans `/run/themeteo/desktop/idle.json`
(permissions 0640, lisible par le groupe `themeteo`).
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

IDLE_PATH = Path(os.environ.get("THEMETEO_DESKTOP_IDLE_PATH", "/run/themeteo/desktop/idle.json"))
POLL_INTERVAL_SEC = 2.0


def _query_mutter_idle_seconds() -> Optional[float]:
    env = os.environ.copy()
    if "DBUS_SESSION_BUS_ADDRESS" not in env:
        bus_path = f"/run/user/{os.getuid()}/bus"
        if os.path.exists(bus_path):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"

    try:
        res = subprocess.run(
            [
                "gdbus",
                "call",
                "--session",
                "--dest",
                "org.gnome.Mutter.IdleMonitor",
                "--object-path",
                "/org/gnome/Mutter/IdleMonitor/Core",
                "--method",
                "org.gnome.Mutter.IdleMonitor.GetIdletime",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            env=env,
        )
    except Exception:
        return None

    if res.returncode == 0 and "uint64" in res.stdout:
        try:
            ms_val = int(res.stdout.split("uint64")[1].replace(")", "").replace(",", "").strip())
            return round(ms_val / 1000.0, 2)
        except ValueError:
            return None
    return None


def _write_idle_file(path: Path, idle_sec: float) -> None:
    payload = {
        "idle_seconds": round(max(0.0, idle_sec), 2),
        "ts": time.time(),
    }
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    tmp.replace(path)
    try:
        os.chmod(path, 0o640)
    except OSError:
        pass


def main() -> int:
    if not shutil.which("gdbus"):
        return 0

    # Test initial : sort proprement si aucune session GNOME Mutter n'est active
    first_val = _query_mutter_idle_seconds()
    if first_val is None:
        return 0

    if not IDLE_PATH.parent.is_dir():
        return 0

    running = True

    def _stop(_sig, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    try:
        _write_idle_file(IDLE_PATH, first_val)
    except OSError:
        return 1

    while running:
        time.sleep(POLL_INTERVAL_SEC)
        if not running:
            break
        val = _query_mutter_idle_seconds()
        if val is None:
            continue
        try:
            _write_idle_file(IDLE_PATH, val)
        except OSError:
            pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
