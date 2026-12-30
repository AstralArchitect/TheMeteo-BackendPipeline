#!/usr/bin/env python3
"""Helper système minimal (ExecStartPre=+) pour themeteo-rtcwake.

Applique `chown root:themeteo-rtcwake` + `chmod 0660` UNIQUEMENT sur :
- `/sys/class/rtc/rtc0/wakealarm`
- `/sys/power/state`
Permet à `themeteo-rtcwake` de programmer l'alarme RTC et suspendre sans root ni sudo.
"""

import grp
import os
import sys
from typing import Tuple

RTCWAKE_GROUP = "themeteo-rtcwake"

RTCWAKE_SYSFS_PATHS: Tuple[str, ...] = (
    "/sys/class/rtc/rtc0/wakealarm",
    "/sys/power/state",
)


def main() -> int:
    try:
        gid = grp.getgrnam(RTCWAKE_GROUP).gr_gid
    except KeyError:
        sys.stderr.write(f"[prepare_rtcwake_sysfs] Groupe introuvable : {RTCWAKE_GROUP}\n")
        return 0

    for path in RTCWAKE_SYSFS_PATHS:
        if not os.path.exists(path):
            continue
        try:
            os.chown(path, 0, gid)
            os.chmod(path, 0o660)
        except OSError:
            pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
