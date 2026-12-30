#!/usr/bin/env python3
"""Helper système minimal (ExecStartPre=+) pour frequencyconf.

Applique `chown root:themeteo-power` + `chmod 0664` UNIQUEMENT sur les fichiers sysfs
en liste blanche nécessaires au pilotage CPUFreq / Intel RAPL / ACPI / hwmon,
et `chown root:themeteo-rapl` + `chmod 0440` sur `energy_uj` (lecture seule).
"""

import glob
import grp
import os
import sys
from typing import List, Tuple

POWER_GROUP = "themeteo-power"
RAPL_GROUP = "themeteo-rapl"

POWER_SYSFS_PATTERNS: Tuple[str, ...] = (
    "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_max_freq",
    "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/energy_performance_preference",
    "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpb",
    "/sys/devices/system/cpu/cpufreq/boost",
    "/sys/devices/system/cpu/intel_pstate/no_turbo",
    "/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw",
    "/sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw",
    "/sys/firmware/acpi/platform_profile",
    "/sys/class/hwmon/hwmon*/power1_cap",
)

RAPL_READONLY_PATTERNS: Tuple[str, ...] = (
    "/sys/class/powercap/intel-rapl:0/energy_uj",
)


def _lookup_gid(group_name: str) -> int:
    return grp.getgrnam(group_name).gr_gid


def _apply_perms(patterns: Tuple[str, ...], gid: int, mode: int) -> int:
    changed = 0
    seen: List[str] = []
    for pattern in patterns:
        for path in sorted(glob.glob(pattern)):
            if path in seen or not os.path.isfile(path):
                continue
            seen.append(path)
            try:
                os.chown(path, 0, gid)
                os.chmod(path, mode)
                changed += 1
            except OSError:
                pass
    return changed


def main() -> int:
    try:
        power_gid = _lookup_gid(POWER_GROUP)
    except KeyError:
        sys.stderr.write(f"[prepare_cpu_power_sysfs] Groupe introuvable : {POWER_GROUP}\n")
        return 0

    _apply_perms(POWER_SYSFS_PATTERNS, power_gid, 0o664)

    try:
        rapl_gid = _lookup_gid(RAPL_GROUP)
        _apply_perms(RAPL_READONLY_PATTERNS, rapl_gid, 0o440)
    except KeyError:
        pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
