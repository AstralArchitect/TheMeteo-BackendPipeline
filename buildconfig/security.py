"""Politique de sécurité et d'isolation multi-utilisateurs TheMeteo (100 % stdlib).

Définit :
- Les comptes système dédiés sans privilèges (un par démon/extension + updater découplé)
- Les groupes de moindre privilège (`themeteo`, `themeteo-power`, `themeteo-rapl`)
- L'arborescence FHS stricte (`/usr/local/lib/themeteo`, `/etc/themeteo`, `/var/lib/themeteo`, `/run/themeteo`)
- Les générateurs de fichiers `systemd` durcis, `tmpfiles.d`, `polkit` et `udev`
- Les assistants de provisionnement système (users, groupes, subuid/subgid, dossiers, nettoyage legacy)
"""

import grp
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

# ==============================================================================
# Identités système (1 user par service + groupes de moindre privilège)
# ==============================================================================
USER_CORE = "themeteo-core"
USER_FREQ = "themeteo-freq"
USER_RTCWAKE = "themeteo-rtcwake"
USER_TELEMETRY = "themeteo-telemetry"
USER_UPDATER = "themeteo-updater"

GROUP_SHARED = "themeteo"
GROUP_POWER = "themeteo-power"
GROUP_RAPL = "themeteo-rapl"

ALL_SYSTEM_USERS: Tuple[str, ...] = (
    USER_CORE,
    USER_FREQ,
    USER_RTCWAKE,
    USER_TELEMETRY,
    USER_UPDATER,
)

ALL_SYSTEM_GROUPS: Tuple[str, ...] = (
    GROUP_SHARED,
    GROUP_POWER,
    GROUP_RAPL,
)

# ==============================================================================
# Arborescence FHS stricte
# ==============================================================================
LIB_DIR = Path("/usr/local/lib/themeteo")
ETC_DIR = Path("/etc/themeteo")
VAR_DIR = Path("/var/lib/themeteo")
RUN_DIR = Path("/run/themeteo")

SYSTEMD_SYSTEM_DIR = Path("/etc/systemd/system")
POLKIT_RULES_PATH = Path("/etc/polkit-1/rules.d/50-themeteo.rules")
TMPFILES_PATH = Path("/etc/tmpfiles.d/themeteo.conf")
UDEV_RULES_PATH = Path("/etc/udev/rules.d/90-themeteo-power.rules")
CTL_SYSTEM_LINK = Path("/usr/local/bin/themeteoctl")
TELEMETRY_CLI_LINK = Path("/usr/local/bin/themeteo-telemetry")

# Configurations (/etc/themeteo)
CORE_CONFIG_PATH = ETC_DIR / "config.json"
CORE_ENV_PATH = ETC_DIR / "core.env"
FREQ_CONFIG_PATH = ETC_DIR / "freq.conf"
RTCWAKE_CONFIG_PATH = ETC_DIR / "rtcwake.conf"
TELEMETRY_CONFIG_PATH = ETC_DIR / "telemetry.conf"
TELEMETRY_PUBLIC_PATH = ETC_DIR / "telemetry.public.json"
UPDATER_CONFIG_PATH = ETC_DIR / "updater.conf"
ALLOWED_SIGNERS_PATH = ETC_DIR / "allowed_signers"

# État volatile (/run/themeteo — sans sticky bit, 1 dossier par user)
RUN_CORE_DIR = RUN_DIR / "core"
RUN_FREQ_DIR = RUN_DIR / "freq"
RUN_FREQ_OVERRIDE_DIR = RUN_DIR / "freq-override"
RUN_RTCWAKE_DIR = RUN_DIR / "rtcwake"
RUN_TELEMETRY_DIR = RUN_DIR / "telemetry"
RUN_TELEMETRY_IPC_DIR = RUN_DIR / "telemetry-ipc"
RUN_UPDATER_DIR = RUN_DIR / "updater"
RUN_DESKTOP_DIR = RUN_DIR / "desktop"

CORE_BUSY_LOCK_PATH = RUN_CORE_DIR / "busy.lock"
FREQ_STATUS_PATH = RUN_FREQ_DIR / "status.json"
FREQ_OVERRIDE_PATH = RUN_FREQ_OVERRIDE_DIR / "override.json"
RTCWAKE_STATUS_PATH = RUN_RTCWAKE_DIR / "status.json"
TELEMETRY_STATUS_PATH = RUN_TELEMETRY_DIR / "status.json"
TELEMETRY_BUSY_LOCK_PATH = RUN_TELEMETRY_DIR / "busy.lock"
TELEMETRY_SOCKET_PATH = RUN_TELEMETRY_IPC_DIR / "events.sock"
UPDATE_REQUEST_PATH = RUN_TELEMETRY_DIR / "update-request.json"
UPDATER_BUSY_LOCK_PATH = RUN_UPDATER_DIR / "busy.lock"
UPDATER_STAGED_PATH = RUN_UPDATER_DIR / "staged.json"
UPDATE_RESULT_PATH = RUN_UPDATER_DIR / "result.json"
DESKTOP_IDLE_PATH = RUN_DESKTOP_DIR / "idle.json"

# Données persistantes (/var/lib/themeteo)
VAR_CORE_DIR = VAR_DIR / "core"
VAR_CORE_STATE_DIR = VAR_CORE_DIR / "state"
VAR_CORE_NUMBA_DIR = VAR_CORE_DIR / "numba_cache"
VAR_CORE_RAM_DISK_DIR = VAR_CORE_DIR / "ram_disk"
VAR_CORE_CONTAINERS_DIR = VAR_CORE_DIR / "containers"
VAR_TELEMETRY_DIR = VAR_DIR / "telemetry"
VAR_UPDATER_DIR = VAR_DIR / "updater"
VAR_UPDATER_REPO_DIR = VAR_UPDATER_DIR / "repo"

TELEMETRY_OUTBOX_PATH = VAR_TELEMETRY_DIR / "outbox.json"
TELEMETRY_EXECUTED_PATH = VAR_TELEMETRY_DIR / "executed_commands.json"
GIT_INFO_PATH = VAR_UPDATER_DIR / "git_info.json"
PIPELINE_STATE_PATH = VAR_CORE_STATE_DIR / ".pipeline_state.json"

# Unités systemd système gérées par Polkit
POLKIT_MANAGED_UNITS: Tuple[str, ...] = (
    "themeteo.service",
    "themeteo.timer",
    "cpu-frequency.service",
    "themeteo-rtcwake.service",
    "themeteo-telemetry.service",
    "themeteo-updater.service",
)

LEGACY_SUDOERS_FILES: Tuple[str, ...] = (
    "/etc/sudoers.d/themeteo-rtcwake",
    "/etc/sudoers.d/themeteo-telemetry",
)

_MIN_SYSTEMD_NOEXEC_VERSION = 248
_USER_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")

RunSudoFn = Callable[[Sequence[str]], Tuple[bool, str]]


def validate_username(username: str) -> str:
    """Valide un nom d'utilisateur Linux pour éviter toute injection dans Polkit/tmpfiles."""
    name = (username or "").strip()
    if not _USER_NAME_RE.match(name):
        raise ValueError(f"Nom d'utilisateur système invalide : {username!r}")
    return name


def detect_systemd_version() -> Optional[int]:
    """Retourne le numéro de version majeur de systemd (ex: 255), ou None si indisponible."""
    systemctl_bin = shutil.which("systemctl")
    if not systemctl_bin:
        return None
    try:
        res = subprocess.run(
            [systemctl_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0 or not res.stdout:
        return None
    m = re.search(r"\bsystemd\s+(\d+)", res.stdout)
    return int(m.group(1)) if m else None


def supports_noexec_paths() -> bool:
    """Indique si systemd supporte NoExecPaths=/ et ExecPaths=... (>= 248)."""
    ver = detect_systemd_version()
    return ver is not None and ver >= _MIN_SYSTEMD_NOEXEC_VERSION


def resolve_exec_paths(binaries: Sequence[Optional[str]]) -> List[str]:
    """Construit la liste blanche ExecPaths= (binaires résolus + bibliothèques système réelles)."""
    paths: List[str] = []

    def _add(p: str) -> None:
        if p and p not in paths:
            paths.append(p)

    for bin_path in binaries:
        if not bin_path:
            continue
        candidate = bin_path if os.path.isabs(bin_path) else (shutil.which(bin_path) or "")
        if not candidate:
            continue
        real = os.path.realpath(candidate)
        if os.path.exists(real):
            _add(real)
        if candidate != real and os.path.exists(candidate):
            _add(candidate)

    # Bibliothèques partagées et chargeur dynamique (compatibilité merged-/usr et classique)
    for lib_dir in ("/usr/lib", "/usr/lib64", "/lib", "/lib64"):
        if os.path.isdir(lib_dir) and not os.path.islink(lib_dir):
            _add(lib_dir)

    return paths


def _group_exists(name: str) -> bool:
    try:
        grp.getgrnam(name)
        return True
    except KeyError:
        return False


def _format_exec_paths_directives(enable_noexec: bool, binaries: Sequence[Optional[str]]) -> List[str]:
    if not enable_noexec:
        return []
    allowed = resolve_exec_paths(binaries)
    if not allowed:
        return []
    return [
        "NoExecPaths=/",
        "ExecPaths=" + " ".join(allowed),
    ]


# ==============================================================================
# Générateurs de fichiers système (tmpfiles.d, polkit, udev)
# ==============================================================================

def render_tmpfiles_conf(installer_user: str) -> str:
    """Génère /etc/tmpfiles.d/themeteo.conf (dossiers /run/themeteo cloisonnés par user)."""
    inst_user = validate_username(installer_user)
    lines = [
        "# TheMeteo — Arborescence volatile isolée (généré par install.py)",
        "# Aucun dossier en 0777/0666 et fin du fichier partagé dans /tmp.",
        f"d {RUN_DIR} 0750 root {GROUP_SHARED} -",
        f"d {RUN_CORE_DIR} 2750 {USER_CORE} {GROUP_SHARED} -",
        f"d {RUN_FREQ_DIR} 2750 {USER_FREQ} {GROUP_SHARED} -",
        f"d {RUN_FREQ_OVERRIDE_DIR} 2770 {inst_user} {USER_FREQ} -",
        f"d {RUN_RTCWAKE_DIR} 2750 {USER_RTCWAKE} {GROUP_SHARED} -",
        f"d {RUN_TELEMETRY_DIR} 2750 {USER_TELEMETRY} {GROUP_SHARED} -",
        f"d {RUN_TELEMETRY_IPC_DIR} 0750 {USER_TELEMETRY} {GROUP_SHARED} -",
        f"d {RUN_UPDATER_DIR} 2750 {USER_UPDATER} {GROUP_SHARED} -",
        f"d {RUN_DESKTOP_DIR} 2750 {inst_user} {GROUP_SHARED} -",
        "",
    ]
    return "\n".join(lines)


def render_polkit_rules(installer_user: str) -> str:
    """Génère /etc/polkit-1/rules.d/50-themeteo.rules (contrôle strict sans sudo NOPASSWD)."""
    inst_user = validate_username(installer_user)
    units_js = ",\n        ".join(f'"{u}"' for u in POLKIT_MANAGED_UNITS)
    return f"""// TheMeteo — Règles Polkit de moindre privilège (généré par install.py)
// - Seuls root et '{inst_user}' peuvent piloter les unités TheMeteo.
// - '{USER_TELEMETRY}' ne peut QUE démarrer '{POLKIT_MANAGED_UNITS[-1]}' et demander un reboot.
// - '{USER_RTCWAKE}' ne peut QUE demander la mise en veille système.
polkit.addRule(function(action, subject) {{
    var managedUnits = [
        {units_js}
    ];

    // 1. Pilotage des unités TheMeteo réservé à l'utilisateur installateur (et root par défaut)
    if (action.id === "org.freedesktop.systemd1.manage-units" &&
        subject.user === "{inst_user}") {{
        var unit = action.lookup("unit");
        if (managedUnits.indexOf(unit) !== -1) {{
            return polkit.Result.YES;
        }}
    }}

    // 2. Déclenchement découplé de l'updater uniquement par {USER_TELEMETRY} (start uniquement)
    if (action.id === "org.freedesktop.systemd1.manage-units" &&
        subject.user === "{USER_TELEMETRY}") {{
        if (action.lookup("unit") === "themeteo-updater.service" &&
            action.lookup("verb") === "start") {{
            return polkit.Result.YES;
        }}
    }}

    // 3. Veille système uniquement par {USER_RTCWAKE}
    if ((action.id === "org.freedesktop.login1.suspend" ||
         action.id === "org.freedesktop.login1.suspend-multiple-sessions") &&
        subject.user === "{USER_RTCWAKE}") {{
        return polkit.Result.YES;
    }}

    // 4. Redémarrage système uniquement par {USER_TELEMETRY}
    if ((action.id === "org.freedesktop.login1.reboot" ||
         action.id === "org.freedesktop.login1.reboot-multiple-sessions") &&
        subject.user === "{USER_TELEMETRY}") {{
        return polkit.Result.YES;
    }}
}});
"""


def render_udev_power_rules() -> str:
    """Génère /etc/udev/rules.d/90-themeteo-power.rules (permissions sysfs minimales au boot/hotplug)."""
    return f"""# TheMeteo — Délégation sysfs minimale sans root (généré par install.py)
# CPUFreq (scaling_max_freq, energy_performance_preference, cpb) -> groupe {GROUP_POWER}
SUBSYSTEM=="cpu", ACTION=="add|change", RUN+="/bin/chgrp {GROUP_POWER} /sys%p/cpufreq/scaling_max_freq /sys%p/cpufreq/energy_performance_preference /sys%p/cpufreq/cpb", RUN+="/bin/chmod 0664 /sys%p/cpufreq/scaling_max_freq /sys%p/cpufreq/energy_performance_preference /sys%p/cpufreq/cpb"
# Intel RAPL (lecture énergie -> {GROUP_RAPL}, limites puissance -> {GROUP_POWER})
SUBSYSTEM=="powercap", KERNEL=="intel-rapl:0", ACTION=="add|change", RUN+="/bin/chgrp {GROUP_RAPL} /sys%p/energy_uj", RUN+="/bin/chmod 0440 /sys%p/energy_uj"
# RTC wakealarm -> {USER_RTCWAKE}
SUBSYSTEM=="rtc", KERNEL=="rtc0", ACTION=="add|change", RUN+="/bin/chgrp {USER_RTCWAKE} /sys%p/wakealarm", RUN+="/bin/chmod 0660 /sys%p/wakealarm"
"""


# ==============================================================================
# Générateurs d'unités systemd durcies (aucun service ne tourne en User=root)
# ==============================================================================

def render_core_service(
    dedicated_server: bool,
    engine: str = "podman",
    python_bin: str = "/usr/bin/python3",
) -> str:
    """Génère /etc/systemd/system/themeteo.service sous l'utilisateur dédié themeteo-core."""
    supp_groups = [GROUP_SHARED]
    rw_paths = [str(VAR_CORE_DIR), str(RUN_CORE_DIR)]
    if engine == "docker":
        supp_groups.append("docker")
        rw_paths.extend(["-/run/docker.sock", "-/var/run/docker.sock"])

    inaccessible = [
        str(VAR_TELEMETRY_DIR),
        str(VAR_UPDATER_DIR),
        str(TELEMETRY_CONFIG_PATH),
        str(UPDATER_CONFIG_PATH),
        str(RUN_FREQ_OVERRIDE_DIR),
        "/boot",
        "/mnt",
        "/media",
        "/srv",
    ]

    lines = [
        "[Unit]",
        "Description=TheMeteo Pipeline Host Daemon (short -> long containers — isolé)",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        f"User={USER_CORE}",
        f"Group={USER_CORE}",
        f"SupplementaryGroups={' '.join(supp_groups)}",
        "UMask=0027",
        "RuntimeDirectory=themeteo-core-runtime",
        "RuntimeDirectoryMode=0700",
        f"WorkingDirectory={VAR_CORE_DIR}",
        f'Environment="HOME={VAR_CORE_DIR}"',
        'Environment="XDG_RUNTIME_DIR=/run/themeteo-core-runtime"',
        'Environment="THEMETEO_ISOLATED=1"',
        f'Environment="THEMETEO_BUSY_LOCK_PATH={CORE_BUSY_LOCK_PATH}"',
        (
            f"ExecStart={shlex.quote(python_bin)} "
            f"{shlex.quote(str(LIB_DIR / 'core' / 'themeteo_daemon.py'))} "
            f"--config {shlex.quote(str(CORE_CONFIG_PATH))} --watch-until-run"
        ),
        "TimeoutStartSec=7200",
        "KillMode=mixed",
        "StandardOutput=journal",
        "StandardError=journal",
        "",
        "# Isolation filesystem (NoNewPrivileges/RestrictNamespaces/PrivateDevices/NoExecPaths",
        "# laissés désactivés pour préserver Podman rootless : newuidmap, userns et /dev/fuse).",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        f"ReadWritePaths={' '.join(rw_paths)}",
        f"InaccessiblePaths={' '.join(inaccessible)}",
    ]
    if not dedicated_server:
        lines.extend([
            "Nice=19",
            "IOSchedulingClass=idle",
            "CPUSchedulingPolicy=idle",
        ])
    lines.extend([
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])
    return "\n".join(lines)


def render_core_timer(utc_slots: Sequence[str]) -> str:
    """Génère /etc/systemd/system/themeteo.timer (timer système)."""
    lines = [
        "[Unit]",
        "Description=TheMeteo UTC Run Windows Timer (16 slots/day — système)",
        "",
        "[Timer]",
    ]
    for slot in utc_slots:
        lines.append(f"OnCalendar=*-*-* {slot}:00 UTC")
    lines.extend([
        "Persistent=true",
        "AccuracySec=1min",
        "Unit=themeteo.service",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])
    return "\n".join(lines)


def render_freq_service(
    python_bin: str = "/usr/bin/python3",
    enable_noexec: bool = True,
    loginctl_bin: Optional[str] = None,
) -> str:
    """Génère /etc/systemd/system/cpu-frequency.service (non-root, sans réseau, NoExecPaths)."""
    if loginctl_bin is None:
        loginctl_bin = shutil.which("loginctl")
    helper = LIB_DIR / "helpers" / "prepare_cpu_power_sysfs.py"
    daemon = LIB_DIR / "extensions" / "frequencyconf" / "cpu_freq_daemon.py"

    rw_paths = [
        str(RUN_FREQ_DIR),
        str(RUN_FREQ_OVERRIDE_DIR),
        "-/sys/devices/system/cpu",
        "-/sys/class/powercap/intel-rapl:0",
        "-/sys/firmware/acpi/platform_profile",
        "-/sys/class/hwmon",
    ]
    inaccessible = [
        str(VAR_TELEMETRY_DIR),
        str(VAR_CORE_DIR),
        str(VAR_UPDATER_DIR),
        str(CORE_ENV_PATH),
        str(TELEMETRY_CONFIG_PATH),
        "/boot",
        "/mnt",
        "/media",
        "/srv",
    ]

    lines = [
        "[Unit]",
        "Description=TheMeteo CPU Frequency Governor Daemon (isolé sans root ni réseau)",
        "After=multi-user.target",
        "",
        "[Service]",
        "Type=simple",
        f"User={USER_FREQ}",
        f"Group={USER_FREQ}",
        f"SupplementaryGroups={GROUP_SHARED} {GROUP_POWER} {GROUP_RAPL}",
        "UMask=0027",
        'Environment="PYTHONUNBUFFERED=1"',
        'Environment="THEMETEO_ISOLATED=1"',
        f'Environment="THEMETEO_FREQ_CONFIG={FREQ_CONFIG_PATH}"',
        f'Environment="THEMETEO_FREQ_STATUS_PATH={FREQ_STATUS_PATH}"',
        f'Environment="THEMETEO_FREQ_OVERRIDE_PATH={FREQ_OVERRIDE_PATH}"',
        f'Environment="THEMETEO_RTCWAKE_STATUS_PATH={RTCWAKE_STATUS_PATH}"',
        f'Environment="THEMETEO_DESKTOP_IDLE_PATH={DESKTOP_IDLE_PATH}"',
        f"ExecStartPre=+{shlex.quote(python_bin)} {shlex.quote(str(helper))}",
        f"ExecStart={shlex.quote(python_bin)} {shlex.quote(str(daemon))}",
        "Restart=always",
        "RestartSec=10",
        "",
        "# Confinement strict : aucune écriture hors /run/themeteo/freq* et sysfs CPU/RAPL",
        "PrivateNetwork=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "ProtectKernelTunables=no",
        "ReadOnlyPaths=/sys",
        f"ReadWritePaths={' '.join(rw_paths)}",
        f"InaccessiblePaths={' '.join(inaccessible)}",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "AmbientCapabilities=",
        "LockPersonality=yes",
        "MemoryDenyWriteExecute=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "RestrictRealtime=yes",
        "RestrictSUIDSGID=yes",
        "RestrictNamespaces=yes",
        "RestrictAddressFamilies=AF_UNIX",
    ]
    lines.extend(_format_exec_paths_directives(enable_noexec, [python_bin, loginctl_bin]))
    lines.extend([
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])
    return "\n".join(lines)


def render_rtcwake_service(
    python_bin: str = "/usr/bin/python3",
    enable_noexec: bool = True,
    loginctl_bin: Optional[str] = None,
    systemctl_bin: Optional[str] = None,
) -> str:
    """Génère /etc/systemd/system/themeteo-rtcwake.service (non-root, sans réseau, zéro sudo)."""
    if loginctl_bin is None:
        loginctl_bin = shutil.which("loginctl")
    if systemctl_bin is None:
        systemctl_bin = shutil.which("systemctl")
    helper = LIB_DIR / "helpers" / "prepare_rtcwake_sysfs.py"
    daemon = LIB_DIR / "extensions" / "themeteo-rtcwake" / "rtcwake_daemon.py"
    busy_locks = f"{CORE_BUSY_LOCK_PATH}:{TELEMETRY_BUSY_LOCK_PATH}:{UPDATER_BUSY_LOCK_PATH}"

    rw_paths = [
        str(RUN_RTCWAKE_DIR),
        str(RUN_TELEMETRY_IPC_DIR),
        "-/sys/class/rtc/rtc0/wakealarm",
        "-/sys/power/state",
    ]
    inaccessible = [
        str(VAR_TELEMETRY_DIR),
        str(VAR_UPDATER_DIR),
        str(CORE_ENV_PATH),
        str(TELEMETRY_CONFIG_PATH),
        str(RUN_FREQ_OVERRIDE_DIR),
        "/boot",
        "/mnt",
        "/media",
        "/srv",
    ]

    lines = [
        "[Unit]",
        "Description=TheMeteo RTCWake Daemon (veille/réveil prédictif — isolé sans root ni réseau)",
        "After=multi-user.target",
        "",
        "[Service]",
        "Type=simple",
        f"User={USER_RTCWAKE}",
        f"Group={USER_RTCWAKE}",
        f"SupplementaryGroups={GROUP_SHARED}",
        "UMask=0027",
        f"WorkingDirectory={RUN_RTCWAKE_DIR}",
        'Environment="PYTHONUNBUFFERED=1"',
        'Environment="THEMETEO_ISOLATED=1"',
        'Environment="THEMETEO_SYSTEM_SERVICE=1"',
        f'Environment="THEMETEO_RTCWAKE_CONFIG={RTCWAKE_CONFIG_PATH}"',
        f'Environment="THEMETEO_RTCWAKE_STATUS_PATH={RTCWAKE_STATUS_PATH}"',
        f'Environment="THEMETEO_STATE_PATH={PIPELINE_STATE_PATH}"',
        f'Environment="THEMETEO_FREQ_CONFIG={FREQ_CONFIG_PATH}"',
        f'Environment="THEMETEO_FREQ_STATUS_PATH={FREQ_STATUS_PATH}"',
        f'Environment="THEMETEO_BUSY_LOCK_PATHS={busy_locks}"',
        f'Environment="THEMETEO_TELEMETRY_SOCKET={TELEMETRY_SOCKET_PATH}"',
        f'Environment="THEMETEO_DESKTOP_IDLE_PATH={DESKTOP_IDLE_PATH}"',
        f"ExecStartPre=+{shlex.quote(python_bin)} {shlex.quote(str(helper))}",
        f"ExecStart={shlex.quote(python_bin)} {shlex.quote(str(daemon))}",
        "Restart=always",
        "RestartSec=10",
        "",
        "# Confinement strict : aucune écriture hors /run/themeteo/rtcwake, socket IPC et sysfs RTC/sleep",
        "PrivateNetwork=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "ProtectKernelTunables=no",
        "ReadOnlyPaths=/sys",
        f"ReadWritePaths={' '.join(rw_paths)}",
        f"InaccessiblePaths={' '.join(inaccessible)}",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "AmbientCapabilities=",
        "LockPersonality=yes",
        "MemoryDenyWriteExecute=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "RestrictRealtime=yes",
        "RestrictSUIDSGID=yes",
        "RestrictNamespaces=yes",
        "RestrictAddressFamilies=AF_UNIX",
    ]
    lines.extend(_format_exec_paths_directives(enable_noexec, [python_bin, loginctl_bin, systemctl_bin]))
    lines.extend([
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])
    return "\n".join(lines)


def render_telemetry_service(
    python_bin: str = "/usr/bin/python3",
    enable_noexec: bool = True,
    journalctl_bin: Optional[str] = None,
    systemctl_bin: Optional[str] = None,
    has_journal_group: Optional[bool] = None,
) -> str:
    """Génère /etc/systemd/system/themeteo-telemetry.service (exposé réseau, confinement maximal)."""
    if journalctl_bin is None:
        journalctl_bin = shutil.which("journalctl")
    if systemctl_bin is None:
        systemctl_bin = shutil.which("systemctl")
    if has_journal_group is None:
        has_journal_group = _group_exists("systemd-journal")

    supp_groups = [GROUP_SHARED, GROUP_RAPL]
    if has_journal_group:
        supp_groups.append("systemd-journal")

    daemon = LIB_DIR / "extensions" / "themeteo-telemetry" / "telemetry_daemon.py"
    busy_locks = f"{CORE_BUSY_LOCK_PATH}:{UPDATER_BUSY_LOCK_PATH}"

    rw_paths = [
        str(RUN_TELEMETRY_DIR),
        str(RUN_TELEMETRY_IPC_DIR),
        str(VAR_TELEMETRY_DIR),
    ]
    inaccessible = [
        str(CORE_ENV_PATH),
        str(VAR_CORE_NUMBA_DIR),
        str(VAR_CORE_RAM_DISK_DIR),
        str(VAR_CORE_DIR / ".local"),
        str(RUN_FREQ_OVERRIDE_DIR),
        "/boot",
        "/mnt",
        "/media",
        "/srv",
    ]

    lines = [
        "[Unit]",
        "Description=TheMeteo Telemetry Agent (supervision Cloudflare — confiné sans accès code)",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"User={USER_TELEMETRY}",
        f"Group={USER_TELEMETRY}",
        f"SupplementaryGroups={' '.join(supp_groups)}",
        "UMask=0027",
        f"WorkingDirectory={VAR_TELEMETRY_DIR}",
        'Environment="PYTHONUNBUFFERED=1"',
        'Environment="THEMETEO_ISOLATED=1"',
        f'Environment="THEMETEO_TELEMETRY_CONFIG={TELEMETRY_CONFIG_PATH}"',
        f'Environment="THEMETEO_TELEMETRY_STATUS_PATH={TELEMETRY_STATUS_PATH}"',
        f'Environment="THEMETEO_TELEMETRY_OUTBOX_PATH={TELEMETRY_OUTBOX_PATH}"',
        f'Environment="THEMETEO_TELEMETRY_EXECUTED_PATH={TELEMETRY_EXECUTED_PATH}"',
        f'Environment="THEMETEO_TELEMETRY_SOCKET={TELEMETRY_SOCKET_PATH}"',
        f'Environment="THEMETEO_DATA_DIR={VAR_CORE_STATE_DIR}"',
        f'Environment="THEMETEO_RTCWAKE_STATUS_PATH={RTCWAKE_STATUS_PATH}"',
        f'Environment="THEMETEO_FREQ_STATUS_PATH={FREQ_STATUS_PATH}"',
        f'Environment="THEMETEO_BUSY_LOCK_PATHS={busy_locks}"',
        f'Environment="THEMETEO_TELEMETRY_BUSY_LOCK_PATH={TELEMETRY_BUSY_LOCK_PATH}"',
        f'Environment="THEMETEO_UPDATE_REQUEST_PATH={UPDATE_REQUEST_PATH}"',
        f'Environment="THEMETEO_UPDATE_RESULT_PATH={UPDATE_RESULT_PATH}"',
        f'Environment="THEMETEO_GIT_INFO_PATH={GIT_INFO_PATH}"',
        f"ExecStart={shlex.quote(python_bin)} {shlex.quote(str(daemon))}",
        "Restart=always",
        "RestartSec=15",
        "SuccessExitStatus=0 143 SIGTERM",
        "",
        "# Confinement maximal : aucune écriture hors telemetry, zéro sudo, zéro git/make/shell",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        f"ReadWritePaths={' '.join(rw_paths)}",
        f"InaccessiblePaths={' '.join(inaccessible)}",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "AmbientCapabilities=",
        "LockPersonality=yes",
        "MemoryDenyWriteExecute=yes",
        "RestrictRealtime=yes",
        "RestrictSUIDSGID=yes",
        "RestrictNamespaces=yes",
        "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
    ]
    lines.extend(_format_exec_paths_directives(enable_noexec, [python_bin, journalctl_bin, systemctl_bin]))
    lines.extend([
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])
    return "\n".join(lines)


def render_updater_service(python_bin: str = "/usr/bin/python3") -> str:
    """Génère /etc/systemd/system/themeteo-updater.service (oneshot découplé pour MAJ/rollback)."""
    stage_script = LIB_DIR / "updater" / "themeteo_updater.py"
    apply_script = LIB_DIR / "updater" / "themeteo_updater_apply.py"
    rw_paths = [
        str(VAR_UPDATER_DIR),
        str(RUN_UPDATER_DIR),
        str(LIB_DIR),
        str(VAR_CORE_DIR),
        str(SYSTEMD_SYSTEM_DIR),
    ]
    inaccessible = [
        str(TELEMETRY_CONFIG_PATH),
        str(VAR_TELEMETRY_DIR),
        str(RUN_FREQ_OVERRIDE_DIR),
        "/boot",
        "/mnt",
        "/media",
        "/srv",
    ]
    lines = [
        "[Unit]",
        "Description=TheMeteo Decoupled Remote Updater (fetch/verify en non-root puis build/apply)",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        f"User={USER_UPDATER}",
        f"Group={USER_UPDATER}",
        f"SupplementaryGroups={GROUP_SHARED}",
        "UMask=0027",
        f"WorkingDirectory={VAR_UPDATER_DIR}",
        'Environment="PYTHONUNBUFFERED=1"',
        'Environment="THEMETEO_ISOLATED=1"',
        f'Environment="THEMETEO_UPDATER_CONFIG={UPDATER_CONFIG_PATH}"',
        f'Environment="THEMETEO_UPDATE_REQUEST_PATH={UPDATE_REQUEST_PATH}"',
        f'Environment="THEMETEO_UPDATER_BUSY_LOCK_PATH={UPDATER_BUSY_LOCK_PATH}"',
        f'Environment="THEMETEO_UPDATER_STAGED_PATH={UPDATER_STAGED_PATH}"',
        f'Environment="THEMETEO_UPDATE_RESULT_PATH={UPDATE_RESULT_PATH}"',
        f'Environment="THEMETEO_GIT_INFO_PATH={GIT_INFO_PATH}"',
        f"ExecStart={shlex.quote(python_bin)} {shlex.quote(str(stage_script))}",
        f"ExecStartPost=+{shlex.quote(python_bin)} {shlex.quote(str(apply_script))}",
        "TimeoutStartSec=1800",
        "StandardOutput=journal",
        "StandardError=journal",
        "",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        f"ReadWritePaths={' '.join(rw_paths)}",
        f"InaccessiblePaths={' '.join(inaccessible)}",
        "",
    ]
    return "\n".join(lines)


def render_desktop_idle_user_service(python_bin: str = "/usr/bin/python3") -> str:
    """Service systemd --user optionnel (Desktop GNOME) publiant uniquement l'inactivité Mutter."""
    bridge = LIB_DIR / "helpers" / "desktop_idle_bridge.py"
    return "\n".join([
        "[Unit]",
        "Description=TheMeteo Desktop Idle Bridge (GNOME Mutter -> /run/themeteo/desktop/idle.json)",
        "After=graphical-session.target",
        "",
        "[Service]",
        "Type=simple",
        'Environment="PYTHONUNBUFFERED=1"',
        f'Environment="THEMETEO_DESKTOP_IDLE_PATH={DESKTOP_IDLE_PATH}"',
        f"ExecStart={shlex.quote(python_bin)} {shlex.quote(str(bridge))}",
        "Restart=on-failure",
        "RestartSec=10",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])


# ==============================================================================
# Helpers de provisionnement système (users, groupes, subuid/subgid, dossiers)
# ==============================================================================

def find_free_subid_range(subid_path: Path, size: int = 65536, min_start: int = 100000) -> Tuple[int, int]:
    """Trouve une plage subuid/subgid libre (compatible Podman rootless)."""
    used: List[Tuple[int, int]] = []
    if subid_path.is_file():
        for raw in subid_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(":")
            if len(parts) >= 3:
                try:
                    start = int(parts[1])
                    count = int(parts[2])
                    if count > 0:
                        used.append((start, start + count))
                except ValueError:
                    continue
    used.sort()
    candidate = min_start
    for start, end in used:
        if candidate + size <= start:
            return candidate, size
        if end > candidate:
            candidate = end
    return candidate, size


def _ensure_subid_entry(
    run_sudo: RunSudoFn,
    username: str,
    subid_path: Path,
    warnings: List[str],
    size: int = 65536,
) -> None:
    if subid_path.is_file():
        try:
            for raw in subid_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if raw.startswith(f"{username}:"):
                    return
        except OSError:
            pass
    start, count = find_free_subid_range(subid_path, size=size)
    flag = "--add-subuids" if subid_path.name == "subuid" else "--add-subgids"
    end = start + count - 1
    ok, err = run_sudo(["usermod", flag, f"{start}-{end}", username])
    if not ok:
        # Fallback d'ajout direct si usermod ne gère pas le flag sur cette distro
        entry = f"{username}:{start}:{count}\n"
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".themeteo-subid.")
        try:
            existing = ""
            if subid_path.is_file():
                try:
                    existing = subid_path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    existing = ""
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                fh.write(existing)
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                fh.write(entry)
            ok2, err2 = run_sudo(["install", "-m", "0644", "-o", "root", "-g", "root", tmp_name, str(subid_path)])
            if not ok2:
                warnings.append(
                    f"Impossible d'ajouter {entry.strip()} dans {subid_path} ({err} / {err2})."
                )
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def provision_users_and_groups(
    run_sudo: RunSudoFn,
    installer_user: str,
    engine: str,
    extensions: Sequence[str],
    warnings: List[str],
) -> None:
    """Crée les groupes et utilisateurs système dédiés de moindre privilège."""
    inst_user = validate_username(installer_user)
    nologin = "/usr/sbin/nologin" if Path("/usr/sbin/nologin").exists() else "/sbin/nologin"

    # 1. Groupes système
    for grp_name in ALL_SYSTEM_GROUPS:
        if not _group_exists(grp_name):
            ok, err = run_sudo(["groupadd", "--system", grp_name])
            if not ok:
                warnings.append(f"Impossible de créer le groupe '{grp_name}' ({err}).")

    # 2. Utilisateurs système sans shell ni home interactif
    user_specs: List[Tuple[str, str, str, List[str]]] = [
        (USER_CORE, str(VAR_CORE_DIR), "TheMeteo Core Daemon", [GROUP_SHARED]),
        (USER_UPDATER, str(VAR_UPDATER_DIR), "TheMeteo Remote Updater", [GROUP_SHARED]),
    ]
    if engine == "docker" and _group_exists("docker"):
        user_specs[0][3].append("docker")

    if "frequencyconf" in extensions:
        user_specs.append(
            (USER_FREQ, "/nonexistent", "TheMeteo CPU Frequency Daemon", [GROUP_SHARED, GROUP_POWER, GROUP_RAPL])
        )
    if "themeteo-rtcwake" in extensions:
        user_specs.append(
            (USER_RTCWAKE, "/nonexistent", "TheMeteo RTCWake Daemon", [GROUP_SHARED])
        )
    if "themeteo-telemetry" in extensions:
        tel_groups = [GROUP_SHARED, GROUP_RAPL]
        if _group_exists("systemd-journal"):
            tel_groups.append("systemd-journal")
        user_specs.append(
            (USER_TELEMETRY, "/nonexistent", "TheMeteo Telemetry Agent", tel_groups)
        )

    for uname, home_dir, comment, supp_groups in user_specs:
        # Vérifie l'existence via `id` (non bloquant)
        exists = subprocess.run(["id", uname], capture_output=True).returncode == 0
        if not exists:
            cmd = [
                "useradd",
                "--system",
                "--user-group",
                "--no-create-home",
                "--home-dir",
                home_dir,
                "--shell",
                nologin,
                "--comment",
                comment,
                uname,
            ]
            ok, err = run_sudo(cmd)
            if not ok:
                warnings.append(f"Impossible de créer l'utilisateur système '{uname}' ({err}).")
                continue
        if supp_groups:
            ok_mod, err_mod = run_sudo(["usermod", "-a", "-G", ",".join(supp_groups), uname])
            if not ok_mod:
                warnings.append(
                    f"Impossible d'ajouter '{uname}' aux groupes {supp_groups} ({err_mod})."
                )

    # 3. L'utilisateur installateur rejoint uniquement `themeteo` (lecture des status + écriture override)
    ok_inst, err_inst = run_sudo(["usermod", "-a", "-G", GROUP_SHARED, inst_user])
    if not ok_inst:
        warnings.append(
            f"Impossible d'ajouter '{inst_user}' au groupe '{GROUP_SHARED}' ({err_inst})."
        )

    # 4. Podman rootless : plages subuid/subgid pour themeteo-core
    if engine == "podman":
        _ensure_subid_entry(run_sudo, USER_CORE, Path("/etc/subuid"), warnings)
        _ensure_subid_entry(run_sudo, USER_CORE, Path("/etc/subgid"), warnings)


def provision_directories(
    run_sudo: RunSudoFn,
    installer_user: str,
    warnings: List[str],
) -> None:
    """Crée l'arborescence FHS avec propriétaires et permissions strictes."""
    inst_user = validate_username(installer_user)
    dir_specs: List[Tuple[str, str, str, str]] = [
        # (mode, owner, group, path)
        ("0755", "root", "root", str(LIB_DIR)),
        ("0755", "root", "root", str(LIB_DIR / "core")),
        ("0755", "root", "root", str(LIB_DIR / "extensions")),
        ("0755", "root", "root", str(LIB_DIR / "helpers")),
        ("0755", "root", "root", str(LIB_DIR / "updater")),
        ("0755", "root", "root", str(LIB_DIR / "buildconfig")),
        ("0750", "root", GROUP_SHARED, str(ETC_DIR)),
        ("0750", "root", GROUP_SHARED, str(VAR_DIR)),
        ("2750", USER_CORE, GROUP_SHARED, str(VAR_CORE_DIR)),
        ("2750", USER_CORE, GROUP_SHARED, str(VAR_CORE_STATE_DIR)),
        ("0750", USER_CORE, USER_CORE, str(VAR_CORE_NUMBA_DIR)),
        ("0750", USER_CORE, USER_CORE, str(VAR_CORE_RAM_DISK_DIR)),
        ("0750", USER_CORE, USER_CORE, str(VAR_CORE_CONTAINERS_DIR)),
        ("0750", USER_TELEMETRY, USER_TELEMETRY, str(VAR_TELEMETRY_DIR)),
        ("2750", USER_UPDATER, GROUP_SHARED, str(VAR_UPDATER_DIR)),
        ("0750", USER_UPDATER, USER_UPDATER, str(VAR_UPDATER_REPO_DIR)),
        ("0750", "root", GROUP_SHARED, str(RUN_DIR)),
        ("2750", USER_CORE, GROUP_SHARED, str(RUN_CORE_DIR)),
        ("2750", USER_FREQ, GROUP_SHARED, str(RUN_FREQ_DIR)),
        ("2770", inst_user, USER_FREQ, str(RUN_FREQ_OVERRIDE_DIR)),
        ("2750", USER_RTCWAKE, GROUP_SHARED, str(RUN_RTCWAKE_DIR)),
        ("2750", USER_TELEMETRY, GROUP_SHARED, str(RUN_TELEMETRY_DIR)),
        ("0750", USER_TELEMETRY, GROUP_SHARED, str(RUN_TELEMETRY_IPC_DIR)),
        ("2750", USER_UPDATER, GROUP_SHARED, str(RUN_UPDATER_DIR)),
        ("2750", inst_user, GROUP_SHARED, str(RUN_DESKTOP_DIR)),
    ]
    for mode, owner, group, path in dir_specs:
        # N'échoue pas si un user d'extension non sélectionnée n'existe pas encore
        owner_use = owner
        if owner.startswith("themeteo-") and subprocess.run(["id", owner], capture_output=True).returncode != 0:
            owner_use = "root"
        group_use = group
        if group.startswith("themeteo") and not _group_exists(group):
            group_use = "root"
        ok, err = run_sudo(["install", "-d", "-m", mode, "-o", owner_use, "-g", group_use, path])
        if not ok:
            warnings.append(f"Impossible de créer {path} ({err}).")


def cleanup_legacy_sudoers(run_sudo: RunSudoFn, warnings: List[str]) -> None:
    """Supprime les anciennes règles sudoers NOPASSWD remplacées par Polkit/sysfs."""
    for legacy_path in LEGACY_SUDOERS_FILES:
        if Path(legacy_path).exists():
            ok, err = run_sudo(["rm", "-f", legacy_path])
            if not ok:
                warnings.append(f"Impossible de supprimer l'ancienne règle {legacy_path} ({err}).")


def write_root_file(
    run_sudo: RunSudoFn,
    dest: Path,
    content: str,
    mode: str = "0644",
    owner: str = "root",
    group: str = "root",
    warnings: Optional[List[str]] = None,
) -> bool:
    """Écrit atomiquement un fichier système via un fichier temporaire + `sudo install`."""
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        ok, err = run_sudo(["install", "-m", mode, "-o", owner, "-g", group, tmp_name, str(dest)])
        if not ok and warnings is not None:
            warnings.append(f"Impossible d'installer {dest} ({err}).")
        return ok
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
