#!/usr/bin/env python3
"""
TheMeteo RTCWake Daemon — Gestionnaire Intelligent de Veille & Réveil Matériel
Surveille l'inactivité bureautique sous GNOME Wayland, le statut des calculs TheMeteo,
gère les timeouts amont (snooze au lieu de rester éveillé), programme l'alarme RTC
et met le PC en veille profonde (S3/suspend-to-RAM) pour maximiser les économies d'énergie.
"""

import os
import re
import sys
import glob
import time
import json
import signal
import socket
import logging
import subprocess
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, List, Tuple, Optional


def _resolve_path_env(env_key: str, isolated_default: Path, legacy_default: Path) -> Path:
    raw = os.environ.get(env_key, "").strip()
    if raw:
        return Path(raw)
    if os.environ.get("THEMETEO_ISOLATED") == "1" or isolated_default.exists():
        return isolated_default
    return legacy_default


DIR = Path(__file__).resolve().parent
IS_ISOLATED = os.environ.get("THEMETEO_ISOLATED") == "1"
IS_SYSTEM_SERVICE = os.environ.get("THEMETEO_SYSTEM_SERVICE") == "1" or IS_ISOLATED
CONFIG_PATH = _resolve_path_env("THEMETEO_RTCWAKE_CONFIG", Path("/etc/themeteo/rtcwake.conf"), DIR / "rtcwake.conf")
STATUS_PATH = _resolve_path_env("THEMETEO_RTCWAKE_STATUS_PATH", Path("/run/themeteo/rtcwake/status.json"), DIR / "status.json")
FREQ_CONFIG_PATH = _resolve_path_env(
    "THEMETEO_FREQ_CONFIG", Path("/etc/themeteo/freq.conf"), DIR.parent / "frequencyconf" / "freq.conf"
)
FREQ_STATUS_PATH = _resolve_path_env(
    "THEMETEO_FREQ_STATUS_PATH", Path("/run/themeteo/freq/status.json"), DIR.parent / "frequencyconf" / "status.json"
)
FREQ_OVERRIDE_PATH = _resolve_path_env(
    "THEMETEO_FREQ_OVERRIDE_PATH",
    Path("/run/themeteo/freq-override/override.json"),
    DIR.parent / "frequencyconf" / "override.json",
)
TELEMETRY_SOCKET_PATH = Path(os.environ.get("THEMETEO_TELEMETRY_SOCKET", "/run/themeteo/telemetry-ipc/events.sock"))
DESKTOP_IDLE_PATH = Path(os.environ.get("THEMETEO_DESKTOP_IDLE_PATH", "/run/themeteo/desktop/idle.json"))
RTC_WAKEALARM_PATH = Path(os.environ.get("THEMETEO_RTC_WAKEALARM_PATH", "/sys/class/rtc/rtc0/wakealarm"))
POWER_STATE_PATH = Path(os.environ.get("THEMETEO_POWER_STATE_PATH", "/sys/power/state"))
PROC_UPTIME_PATH = Path("/proc/uptime")
PROC_STAT_PATH = Path("/proc/stat")
SYS_CLASS_NET = Path("/sys/class/net")
DEFAULT_BUSY_LOCK_PATH = (
    "/run/themeteo/core/busy.lock" if IS_ISOLATED else "/tmp/themeteo_busy.lock"
)
PIPELINE_PROC_RE = re.compile(
    r"src\.pipeline_orchestrator|download_ifs|download_arome|parse_arome|parse_ifs|parse_aifs|final_ifs_0p1|final_ifs_medium_0p1"
)

MIN_RTCWAKE_SLEEP_SEC = 240       # 4 min min avant tout appel rtcwake
MIN_PRE_WAKE_MARGIN_SEC = 180     # 3 min min d'avance pour renégociation DHCPv4/DHCPv6/DNS sur eno1
MIN_UPTIME_FLOOR_SEC = 180        # Plancher minimum (3 min) de délai de grâce au démarrage
NET_QUIET_THRESHOLD_BPS = 8192.0  # 8 Ko/s
CPU_QUIET_THRESHOLD_PCT = 15.0    # 15% CPU

_LAST_SUSPEND_ATTEMPTED = True


def _set_last_suspend_attempted(val: bool) -> None:
    global _LAST_SUSPEND_ATTEMPTED
    _LAST_SUSPEND_ATTEMPTED = val


def _get_last_suspend_attempted() -> bool:
    return _LAST_SUSPEND_ATTEMPTED

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [THEMETEO-RTCWAKE] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("themeteo_rtcwake")

# Horaires opérationnels (heure_run_utc, délai_moyen_disponibilité_heures)
# AROME calibré d'après les timestamps réels Last-Modified S3 OVH Météo-France (27-28 déc. 2026)
AROME_SCHEDULE = [
    (0, 3 + 15 / 60),   # 00z -> S3 complet vers 03h15 UTC (SP1 02:59, HP2 03:08, SP2 03:16)
    (3, 2 + 45 / 60),   # 03z -> S3 complet vers 05h45 UTC (SP1/SP2 05:45, HP2 05:41)
    (6, 5 + 40 / 60),   # 06z -> S3 complet vers 11h40 UTC (SP1/SP2 11:37, HP2 11:28)
    (9, 4 + 15 / 60),   # 09z -> S3 complet vers 13h15 UTC (SP1 13:09, SP2 13:10, HP2 13:11)
    (12, 4 + 45 / 60),  # 12z -> S3 complet vers 16h45 UTC (SP1/SP2 16:38, HP2 16:43)
    (15, 4 + 0 / 60),   # 15z -> S3 complet vers 19h00 UTC (SP1/SP2 18:57, HP2 18:51)
    (18, 5 + 35 / 60),  # 18z -> S3 complet vers 23h35 UTC (SP1 23:26, SP2 23:27, HP2 23:33)
    (21, 4 + 15 / 60),  # 21z -> S3 complet vers 01h15 UTC (SP1 01:11, SP2 01:12, HP2 01:10)
]

AIFS_SCHEDULE = [
    (0, 6 + 40 / 60),   # 00z -> disponible vers 06h40 UTC (déjà prêt à 06:36..06:44)
    (6, 7 + 40 / 60),   # 06z -> disponible vers 13h40 UTC (observé 13:28..14:03, méd. 13:40)
    (12, 6 + 25 / 60),  # 12z -> disponible vers 18h25 UTC (déjà prêt à 18:24..18:44, groupé avec AROME 12z)
    (18, 6 + 30 / 60),  # 18z -> disponible vers 00h30 UTC (déjà prêt à 00:00..00:44, groupé avec AROME 18z)
]
ECMWF_SCHEDULE = AIFS_SCHEDULE

ECMWF_0P1_SHORT_SCHEDULE = [
    (0, 9 + 45 / 60),   # 00z -> oper 09h34 + enfo 09h40/09h44 -> disponible vers 09h45 UTC
    (6, 9 + 10 / 60),   # 06z -> oper 14h27 + enfo 15h04/15h08 -> disponible vers 15h10 UTC
    (12, 9 + 45 / 60),  # 12z -> oper 21h34 + enfo 21h40/21h44 -> disponible vers 21h45 UTC
    (18, 9 + 10 / 60),  # 18z -> oper 02h27 + enfo 03h04/03h07 -> disponible vers 03h10 UTC
]

ECMWF_0P1_MEDIUM_SCHEDULE = [
    (0, 9 + 55 / 60),   # 00z -> enfo 204h 09h40/09h55 -> disponible vers 09h55 UTC
    (6, 9 + 20 / 60),   # 06z -> enfo 144h 15h04/15h15 -> disponible vers 15h20 UTC
    (12, 9 + 55 / 60),  # 12z -> enfo 192h 21h40/21h54 -> disponible vers 21h55 UTC
    (18, 9 + 20 / 60),  # 18z -> enfo 144h 03h04/03h16 -> disponible vers 03h20 UTC
]


def load_config() -> Dict[str, Any]:
    """Charge la configuration depuis rtcwake.conf avec valeurs par défaut robustes."""
    cfg = {
        "idle_threshold_sec": 900,
        "fast_idle_threshold_sec": 90,
        "pending_wait_timeout_sec": 1200,
        "snooze_interval_sec": 1800,
        "min_sleep_sec": 600,
        "pre_wake_margin_sec": 300,
        "min_uptime_sec": 300,
        "check_interval_sec": 5,
        "themeteo_state_path": str(DIR.parent.parent / "core" / "data" / ".pipeline_state.json"),
        "sleep_mode": "auto",
        "busy_lock_path": DEFAULT_BUSY_LOCK_PATH,
        "net_interface": "eno1",
        "net_cpu_quiet_sec": 15,
    }
    if not CONFIG_PATH.exists():
        env_state = os.environ.get("THEMETEO_STATE_PATH", "").strip()
        if env_state:
            cfg["themeteo_state_path"] = env_state
        return cfg

    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = [p.strip() for p in line.split("=", 1)]
                    if k in (
                        "idle_threshold_sec",
                        "fast_idle_threshold_sec",
                        "pending_wait_timeout_sec",
                        "snooze_interval_sec",
                        "check_interval_sec",
                        "net_cpu_quiet_sec",
                    ):
                        cfg[k] = max(2, int(v))
                    elif k == "min_sleep_sec":
                        cfg[k] = max(MIN_RTCWAKE_SLEEP_SEC, int(v))
                    elif k == "pre_wake_margin_sec":
                        cfg[k] = max(MIN_PRE_WAKE_MARGIN_SEC, int(v))
                    elif k == "min_uptime_sec":
                        cfg[k] = max(MIN_UPTIME_FLOOR_SEC, int(v))
                    elif k in ("themeteo_state_path", "sleep_mode", "busy_lock_path", "net_interface"):
                        cfg[k] = v
    except Exception as e:
        logger.warning(f"Erreur de lecture de {CONFIG_PATH} : {e}")

    # Synchronisation optionnelle avec le seuil d'inactivité de freq.conf si présent
    if FREQ_CONFIG_PATH.exists():
        try:
            with open(FREQ_CONFIG_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("#") or not line:
                        continue
                    if "=" in line:
                        k, v = [p.strip() for p in line.split("=", 1)]
                        if k in ("idle_threshold_sec", "idle_threshold", "inactivity_threshold_sec"):
                            s_val = v.lower().replace("s", "")
                            if "m" in s_val:
                                val_sec = int(float(s_val.replace("m", "")) * 60)
                            else:
                                val_sec = int(s_val)
                            cfg["idle_threshold_sec"] = max(10, val_sec)
        except Exception:
            pass

    env_state = os.environ.get("THEMETEO_STATE_PATH", "").strip()
    if env_state:
        cfg["themeteo_state_path"] = env_state

    return cfg


def detect_sleep_capability(requested_mode: str = "auto") -> Tuple[str, str, bool]:
    """
    Interroge le noyau Linux (/sys/power/state et /sys/power/mem_sleep) pour savoir
    si le matériel supporte la veille profonde ACPI S3 (deep / mem).
    - Si S3 est disponible : retourne ("mem", description, True)
    - Si S3 n'est PAS disponible (ex: mini-PC Soyo S4 Plus) : bascule automatiquement
      sur S0ix via rtcwake ("freeze", description, False), car systemctl suspend
      n'utilise pas S0ix en fallback.
    """
    req = (requested_mode or "auto").strip().lower()

    power_states = []
    mem_sleep_raw = ""
    try:
        state_path = Path("/sys/power/state")
        if state_path.exists():
            power_states = state_path.read_text(encoding="utf-8").strip().split()
    except Exception:
        pass

    try:
        mem_sleep_path = Path("/sys/power/mem_sleep")
        if mem_sleep_path.exists():
            mem_sleep_raw = mem_sleep_path.read_text(encoding="utf-8").strip()
    except Exception:
        pass

    # S3 est supporté ssi "mem" est dans /sys/power/state ET "deep" est proposé dans /sys/power/mem_sleep
    has_mem = "mem" in power_states
    if mem_sleep_raw:
        clean_tokens = [t.strip("[]") for t in mem_sleep_raw.split()]
        has_deep = "deep" in clean_tokens
    else:
        has_deep = has_mem

    s3_supported = has_mem and has_deep

    if req in ("freeze", "s2idle", "s0ix"):
        return "freeze", "S0ix (Modern Standby / s2idle — forcé par config)", False

    if s3_supported:
        return "mem", "S3 (Suspend-to-RAM / deep)", True
    else:
        return "freeze", "S0ix (Modern Standby / s2idle)", False


def _read_desktop_idle_file(path: Path = DESKTOP_IDLE_PATH, max_age_sec: float = 20.0) -> Optional[float]:
    """Lit le temps d'inactivité Mutter publié par desktop_idle_bridge.py si récent."""
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        ts = float(data.get("ts", 0.0))
        if abs(time.time() - ts) > max_age_sec:
            return None
        return max(0.0, float(data["idle_seconds"]))
    except Exception:
        return None


def _get_gnome_mutter_idle_seconds() -> Optional[float]:
    """
    Interroge GNOME Mutter (Wayland/X11) via le pont /run/themeteo/desktop/idle.json
    (mode isolé) ou D-Bus de session (mode legacy non isolé).
    """
    bridged = _read_desktop_idle_file()
    if bridged is not None:
        return bridged
    if IS_ISOLATED:
        return None

    env = os.environ.copy()
    if "DBUS_SESSION_BUS_ADDRESS" not in env:
        bus_path = f"/run/user/{os.getuid()}/bus"
        if os.path.exists(bus_path):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"

    try:
        res = subprocess.run([
            "gdbus", "call", "--session",
            "--dest", "org.gnome.Mutter.IdleMonitor",
            "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
            "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"
        ], capture_output=True, text=True, timeout=2.0, env=env)

        if res.returncode == 0:
            out = res.stdout.strip()
            if "uint64" in out:
                ms_val = int(out.split("uint64")[1].replace(")", "").replace(",", "").strip())
                return ms_val / 1000.0
    except Exception as ex:
        logger.debug(f"Mutter IdleMonitor inaccessible : {ex}")

    return None


def _get_terminal_sessions_idle(mutter_active: bool = False) -> Tuple[bool, Optional[float], int, bool]:
    """
    Inspecte les sessions loginctl ainsi que directement les pseudo-terminaux /dev/pts/[0-9]*
    et consoles /dev/tty[1-6] pour détecter :
    - Si une session graphique (wayland/x11) existe
    - Si des sessions terminales interactives (SSH, VS Code Remote, tmux, TTY local) sont ouvertes
      et quel est leur temps d'inactivité clavier réel (via st_atime du périphérique /dev/pts/X).
      Note : sous Linux (drivers/tty/tty_io.c), st_atime n'est mis à jour que lors d'une saisie
      clavier réelle (tty_read) et non lors d'affichages en arrière-plan (tty_write -> st_mtime).
    Retourne : (has_graphical_session, min_tty_idle_sec, active_tty_count, graphical_idle_hint)
    """
    has_graphical = False
    has_remote_session = False
    graphical_idle_hint = False
    tty_idles = []
    now_ts = time.time()

    try:
        res = subprocess.run(
            ["loginctl", "list-sessions", "--no-legend"],
            capture_output=True, text=True, timeout=2.0
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split()
                if not parts:
                    continue
                sess_id = parts[0]
                s_res = subprocess.run(
                    ["loginctl", "show-session", sess_id],
                    capture_output=True, text=True, timeout=2.0
                )
                if s_res.returncode != 0:
                    continue

                props: Dict[str, str] = {}
                for s_line in s_res.stdout.splitlines():
                    if "=" in s_line:
                        k, v = s_line.split("=", 1)
                        props[k.strip()] = v.strip()

                if props.get("Class") != "user":
                    continue
                state = props.get("State", "")
                if state not in ("active", "online"):
                    continue

                sess_type = props.get("Type", "")
                remote = props.get("Remote", "no") == "yes"
                tty_name = props.get("TTY", "")

                if remote:
                    has_remote_session = True

                if sess_type in ("wayland", "x11"):
                    has_graphical = True
                    if props.get("IdleHint") == "yes":
                        graphical_idle_hint = True
                elif remote or sess_type == "tty":
                    if tty_name:
                        dev_path = Path(f"/dev/{tty_name}")
                        if dev_path.exists():
                            try:
                                st = dev_path.stat()
                                last_act = st.st_atime if st.st_atime > 0 else st.st_mtime
                                tty_idles.append(max(0.0, now_ts - last_act))
                            except Exception:
                                pass
    except Exception as ex:
        logger.debug(f"Erreur inspection loginctl : {ex}")

    # Inspection directe de tous les pseudo-terminaux /dev/pts/[0-9]* appartenant à un utilisateur
    # humain (UID >= 1000). Comme st_atime n'est mis à jour par le noyau Linux (tty_io.c) QUE lors d'une
    # lecture clavier réelle (stdin) et jamais lors d'un affichage stdout, cette mesure est 100% fiable
    # aussi bien en SSH / VS Code Remote qu'en terminal local.
    pts_count = 0
    for p_str in sorted(glob.glob("/dev/pts/[0-9]*")):
        try:
            st = os.stat(p_str)
            if st.st_uid >= 1000:
                pts_count += 1
                last_act = st.st_atime if st.st_atime > 0 else st.st_mtime
                tty_idles.append(max(0.0, now_ts - last_act))
        except Exception:
            pass

    if not tty_idles:
        return has_graphical, None, 0, graphical_idle_hint

    eff_count = max(1, pts_count if pts_count > 0 else len(tty_idles))
    return has_graphical, min(tty_idles), eff_count, graphical_idle_hint


def detect_environment_and_idle(fallback_since_ts: float) -> Tuple[float, str, bool, str]:
    """
    Détecte de façon adaptative si l'on tourne sur un Desktop ou un Serveur dédié,
    et calcule le temps d'inactivité réel en secondes.
    Retourne : (idle_seconds, env_mode, has_interactive_session, env_label)
      - env_mode : "desktop" ou "server"
      - has_interactive_session : True si un bureau graphique ou une session SSH/TTY est ouverte
    """
    mutter_idle = _get_gnome_mutter_idle_seconds()
    has_graphical, min_tty_idle, tty_count, graph_idle_hint = _get_terminal_sessions_idle(
        mutter_active=(mutter_idle is not None)
    )

    # Cas 1 : Environnement Desktop (GNOME Mutter actif ou session Wayland/X11 active)
    if mutter_idle is not None or has_graphical:
        if mutter_idle is not None:
            desktop_idle = mutter_idle
        else:
            desktop_idle = 9999.0 if graph_idle_hint else 0.0

        if min_tty_idle is not None and tty_count > 0:
            eff_idle = min(desktop_idle, min_tty_idle)
            label = f"Desktop + {tty_count} session(s) SSH/terminal"
        else:
            eff_idle = desktop_idle
            label = "Desktop (Session Graphique)"

        return eff_idle, "desktop", True, label

    # Cas 2 : Environnement Serveur Dédié / Headless (aucune session graphique)
    if min_tty_idle is not None and tty_count > 0:
        s_plur = "s" if tty_count > 1 else ""
        return (
            min_tty_idle,
            "server",
            True,
            f"Serveur Dédié ({tty_count} session{s_plur} SSH/terminal active{s_plur})"
        )

    # Serveur 100% autonome (aucune session graphique ni SSH ouverte)
    autonomous_idle = max(0.0, time.time() - fallback_since_ts)
    return (
        autonomous_idle,
        "server",
        False,
        "Serveur Dédié Autonome (Headless — aucune session ouverte)"
    )


def is_themeteo_service_active() -> Tuple[bool, str]:
    """Vérifie si la planification TheMeteo est active (timer/service système, user ou cron)."""
    timer_st = "inconnu"
    svc_st = "inconnu"
    base_cmd = ["systemctl"] if IS_SYSTEM_SERVICE else ["systemctl", "--user"]
    try:
        res_t = subprocess.run(
            base_cmd + ["is-active", "themeteo.timer"],
            capture_output=True, text=True, timeout=2.0
        )
        timer_st = (res_t.stdout or res_t.stderr).strip() or "inactive"
        if timer_st == "active":
            return True, "actif (timer)"

        res_s = subprocess.run(
            base_cmd + ["is-active", "themeteo.service"],
            capture_output=True, text=True, timeout=2.0
        )
        svc_st = (res_s.stdout or res_s.stderr).strip() or "inactive"
        if svc_st in ("active", "activating"):
            return True, f"actif ({svc_st})"
    except Exception as ex:
        return True, f"inconnu ({ex})"

    if not IS_SYSTEM_SERVICE:
        try:
            res_c = subprocess.run(
                ["crontab", "-l"],
                capture_output=True, text=True, timeout=2.0
            )
            if res_c.returncode == 0 and "themeteo_daemon.py" in (res_c.stdout or ""):
                return True, "actif (cron)"
        except Exception:
            pass

    return False, f"inactif (timer={timer_st}, service={svc_st})"


def _monotonic_clock() -> Tuple[float, float]:
    """
    Retourne (time.monotonic(), CLOCK_BOOTTIME).
    Sur Linux, CLOCK_BOOTTIME inclut le temps passé en veille (s2idle/freeze/mem),
    contrairement à CLOCK_MONOTONIC qui peut être figé pendant le gel du noyau.
    """
    t_mono = time.monotonic()
    t_boot = time.clock_gettime(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else t_mono
    return t_mono, t_boot


def _is_pid_alive(pid: int) -> bool:
    """Vérifie si un processus avec ce PID est actif sous Linux."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return os.path.exists(f"/proc/{pid}")


def get_system_uptime_seconds() -> Optional[float]:
    """Lit /proc/uptime et retourne la durée d'activité du système en secondes."""
    try:
        if PROC_UPTIME_PATH.exists():
            raw = PROC_UPTIME_PATH.read_text(encoding="utf-8").strip()
            if raw:
                return float(raw.split()[0])
    except Exception as ex:
        logger.debug(f"Erreur lecture {PROC_UPTIME_PATH} : {ex}")
    return None


def get_backoff_delay_sec(echecs_consecutifs: int) -> int:
    """
    Retourne le délai de temporisation progressive (backoff) en secondes :
    - 1er échec   : 5 min (300s)
    - 2e échec    : 15 min (900s)
    - 3e échec    : 30 min (1800s)
    - >= 4 échecs : 2 heures (7200s, coupe-circuit)
    """
    if echecs_consecutifs <= 0:
        return 0
    if echecs_consecutifs == 1:
        return 300
    if echecs_consecutifs == 2:
        return 900
    if echecs_consecutifs == 3:
        return 1800
    return 7200


def evaluate_suspend_result(
    resumed: bool,
    duree_reelle: float,
    duree_demandee: float,
    alert_30s_triggered: bool,
    echecs_consecutifs: int
) -> Tuple[int, int, str]:
    """
    Évalue l'issue d'un cycle de veille et met à jour echecs_consecutifs et la pause backoff.
    Retourne : (nouveau_echecs_consecutifs, backoff_delay_sec, statut_code)
    """
    premature_wake = (duree_demandee > 120.0 and duree_reelle < 60.0)
    if (not resumed) or alert_30s_triggered or premature_wake:
        new_echecs = echecs_consecutifs + 1
        return new_echecs, get_backoff_delay_sec(new_echecs), "failure"

    if resumed and (not alert_30s_triggered) and duree_reelle >= 120.0:
        return 0, 0, "reset"

    return echecs_consecutifs, 0, "unchanged"


def compute_wake_target_timestamp(
    next_run_dt_utc: datetime,
    pre_wake_margin_sec: int,
    is_snooze: bool = False
) -> Tuple[float, int]:
    """
    Calcule le timestamp UTC/local cible pour l'alarme RTC en garantissant
    une marge d'avance >= 3 min (180s) afin de permettre à NetworkManager de
    renégocier DHCPv4/DHCPv6 et DNS sur eno1 avant la collecte.
    """
    next_run_ts = next_run_dt_utc.replace(tzinfo=timezone.utc).timestamp()
    wake_margin = MIN_PRE_WAKE_MARGIN_SEC if is_snooze else max(MIN_PRE_WAKE_MARGIN_SEC, int(pre_wake_margin_sec))
    return next_run_ts - wake_margin, wake_margin


def _flush_and_sync_disks() -> None:
    """Force le vidage des tampons logs/Python (stdout/stderr) et appelle os.sync()."""
    try:
        for handler in logging.getLogger().handlers:
            try:
                handler.flush()
            except Exception:
                pass
        for handler in logger.handlers:
            try:
                handler.flush()
            except Exception:
                pass
    except Exception:
        pass
    try:
        sys.stdout.flush()
    except Exception:
        pass
    try:
        sys.stderr.flush()
    except Exception:
        pass
    try:
        os.sync()
    except Exception as ex:
        logger.debug(f"Erreur lors de os.sync() : {ex}")


def _configured_busy_lock_paths(primary: Path = Path(DEFAULT_BUSY_LOCK_PATH)) -> List[Path]:
    paths: List[Path] = []
    raw = os.environ.get("THEMETEO_BUSY_LOCK_PATHS", "").strip()
    if raw:
        for item in raw.split(":"):
            p = item.strip()
            if p:
                candidate = Path(p)
                if candidate not in paths:
                    paths.append(candidate)
    if primary not in paths:
        paths.insert(0, primary)
    return paths


def check_busy_lock(lock_path: Path = Path(DEFAULT_BUSY_LOCK_PATH)) -> Tuple[bool, Optional[int], str]:
    """
    Vérifie un fichier verrou partagé en lecture seule sûre (sans échouer en cas de PermissionError).
    Nettoie un verrou orphelin uniquement si le fichier/dossier est inscriptible par ce processus.
    Retourne : (is_locked, owner_pid, message)
    """
    try:
        if not lock_path.exists():
            return False, None, ""
        raw_lines = lock_path.read_text(encoding="utf-8").splitlines()
        owner_pid = None
        if raw_lines:
            try:
                owner_pid = int(raw_lines[0].strip())
            except ValueError:
                owner_pid = None

        if owner_pid is not None and _is_pid_alive(owner_pid):
            return True, owner_pid, f"verrou inter-processus actif ({lock_path} — PID {owner_pid})"

        # Nettoyage opportuniste uniquement si le dossier parent est inscriptible
        if os.access(lock_path.parent, os.W_OK):
            try:
                lock_path.unlink(missing_ok=True)
                logger.info(f"🧹 Verrou inter-processus orphelin nettoyé ({lock_path}, PID={owner_pid})")
            except OSError as ex:
                logger.debug(f"Impossible de nettoyer le verrou orphelin {lock_path} : {ex}")
        return False, None, ""
    except Exception as ex:
        logger.debug(f"Erreur lecture verrou {lock_path} : {ex}")
        return False, None, ""


def check_busy_locks(lock_paths: Optional[List[Path]] = None) -> Tuple[bool, Optional[int], str]:
    """Inspecte l'ensemble des verrous (core, telemetry, updater) en lecture seule."""
    targets = lock_paths if lock_paths is not None else _configured_busy_lock_paths()
    for lp in targets:
        locked, pid, msg = check_busy_lock(lp)
        if locked:
            return True, pid, msg
    return False, None, ""


class SystemQuietMonitor:
    """
    Vérifie que la charge CPU globale et le trafic réseau sur eno1 restent calmes
    pendant au moins net_cpu_quiet_sec (15s) avant d'autoriser la mise en veille.
    """
    def __init__(
        self,
        interface: str = "eno1",
        quiet_required_sec: float = 15.0,
        net_threshold_bps: float = NET_QUIET_THRESHOLD_BPS,
        cpu_threshold_pct: float = CPU_QUIET_THRESHOLD_PCT
    ):
        self.interface = interface
        self.quiet_required_sec = float(quiet_required_sec)
        self.net_threshold_bps = float(net_threshold_bps)
        self.cpu_threshold_pct = float(cpu_threshold_pct)
        self._prev_mono: Optional[float] = None
        self._prev_net_bytes: Optional[int] = None
        self._prev_cpu_totals: Optional[Tuple[int, int]] = None
        self.last_busy_mono: float = time.monotonic()
        self.last_net_bps: float = 0.0
        self.last_cpu_pct: float = 0.0

    def reset(self, now_mono: Optional[float] = None) -> None:
        self._prev_mono = None
        self._prev_net_bytes = None
        self._prev_cpu_totals = None
        self.last_busy_mono = time.monotonic() if now_mono is None else now_mono
        self.last_net_bps = 0.0
        self.last_cpu_pct = 0.0

    def _read_net_bytes(self) -> Optional[int]:
        try:
            iface_dir = SYS_CLASS_NET / self.interface / "statistics"
            if iface_dir.exists():
                rx = int((iface_dir / "rx_bytes").read_text(encoding="utf-8").strip())
                tx = int((iface_dir / "tx_bytes").read_text(encoding="utf-8").strip())
                return rx + tx

            if SYS_CLASS_NET.exists():
                total = 0
                found = False
                for p in SYS_CLASS_NET.iterdir():
                    if p.name == "lo":
                        continue
                    stats = p / "statistics"
                    if (stats / "rx_bytes").exists() and (stats / "tx_bytes").exists():
                        rx = int((stats / "rx_bytes").read_text(encoding="utf-8").strip())
                        tx = int((stats / "tx_bytes").read_text(encoding="utf-8").strip())
                        total += rx + tx
                        found = True
                if found:
                    return total
        except Exception as ex:
            logger.debug(f"Erreur lecture trafic réseau {self.interface} : {ex}")
        return None

    def _read_cpu_totals(self) -> Optional[Tuple[int, int]]:
        try:
            if PROC_STAT_PATH.exists():
                for line in PROC_STAT_PATH.read_text(encoding="utf-8").splitlines():
                    if line.startswith("cpu "):
                        vals = [int(x) for x in line.split()[1:]]
                        if len(vals) >= 4:
                            idle_all = vals[3] + (vals[4] if len(vals) > 4 else 0)
                            return idle_all, sum(vals)
        except Exception as ex:
            logger.debug(f"Erreur lecture {PROC_STAT_PATH} : {ex}")
        return None

    def sample_and_check(self, now_mono: Optional[float] = None) -> Tuple[bool, float, str]:
        now = time.monotonic() if now_mono is None else now_mono
        cur_net = self._read_net_bytes()
        cur_cpu = self._read_cpu_totals()

        if self._prev_mono is not None and now > self._prev_mono:
            dt = now - self._prev_mono
            if cur_net is not None and self._prev_net_bytes is not None and cur_net >= self._prev_net_bytes:
                self.last_net_bps = (cur_net - self._prev_net_bytes) / dt
            if cur_cpu is not None and self._prev_cpu_totals is not None:
                d_idle = cur_cpu[0] - self._prev_cpu_totals[0]
                d_total = cur_cpu[1] - self._prev_cpu_totals[1]
                if d_total > 0:
                    self.last_cpu_pct = max(0.0, min(100.0, 100.0 * (1.0 - (d_idle / d_total))))

            if self.last_net_bps > self.net_threshold_bps or self.last_cpu_pct > self.cpu_threshold_pct:
                self.last_busy_mono = now

        self._prev_mono = now
        self._prev_net_bytes = cur_net
        self._prev_cpu_totals = cur_cpu

        quiet_elapsed = max(0.0, now - self.last_busy_mono)
        is_quiet = quiet_elapsed >= self.quiet_required_sec
        if not is_quiet:
            rem = max(1, int(self.quiet_required_sec - quiet_elapsed))
            msg = (
                f"Activité CPU/réseau récente sur {self.interface} "
                f"(CPU: {self.last_cpu_pct:.1f}%, Net: {self.last_net_bps / 1024:.1f} Ko/s — "
                f"calme requis encore {rem}s/{int(self.quiet_required_sec)}s)"
            )
        else:
            msg = (
                f"Système calme depuis {int(quiet_elapsed)}s "
                f"(CPU: {self.last_cpu_pct:.1f}%, Net {self.interface}: {self.last_net_bps / 1024:.1f} Ko/s)"
            )
        return is_quiet, quiet_elapsed, msg


def _scan_proc_for_pipeline(proc_root: Path = Path("/proc")) -> bool:
    """Scanne /proc/[0-9]*/cmdline en pur Python (évite d'autoriser /usr/bin/pgrep)."""
    my_pid = str(os.getpid())
    try:
        for entry in proc_root.iterdir():
            name = entry.name
            if not name.isdigit() or name == my_pid:
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
                if not raw:
                    continue
                cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore")
                if PIPELINE_PROC_RE.search(cmdline):
                    return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def is_themeteo_pipeline_active(lock_path: Path = Path(DEFAULT_BUSY_LOCK_PATH)) -> Tuple[bool, str]:
    """
    Vérifie si le pipeline de calcul/téléchargement/updater TheMeteo est actuellement actif
    (via les verrous inter-processus et un scan /proc en pur Python).
    """
    is_locked, _, lock_msg = check_busy_locks(_configured_busy_lock_paths(lock_path))
    if is_locked:
        return True, lock_msg

    if _scan_proc_for_pipeline():
        return True, "calculs / téléchargements météo en cours d'exécution"

    return False, "inactif (en attente du prochain run)"


def is_frequencyconf_boost_active() -> Tuple[bool, str]:
    """Vérifie si une tâche de fond débridée (frequencyconf boost) est active avec interdiction de veille."""
    max_pwr_str = ""
    if FREQ_STATUS_PATH.exists():
        try:
            with open(FREQ_STATUS_PATH, "r", encoding="utf-8") as f:
                st_data = json.load(f)
            if "hw_max_power_w" in st_data:
                max_pwr_str = f"{float(st_data['hw_max_power_w']):.0f}W"
            # En mode isolé, themeteo-rtcwake n'a pas accès à freq-override/ :
            # on lit directement l'état publié dans /run/themeteo/freq/status.json.
            if st_data.get("sleep_inhibited") and isinstance(st_data.get("override"), dict):
                ov = st_data["override"]
                expires_at = ov.get("expires_at")
                now_ts = time.time()
                if expires_at is None or now_ts < float(expires_at):
                    rem_sec = max(0, int(float(expires_at) - now_ts)) if expires_at is not None else -1
                    tval = ov.get("target_str") or ov.get("target_power") or max_pwr_str or "Max"
                    if tval == "max":
                        tval = f"{max_pwr_str or 'Max'} (Plein régime)"
                    return True, f"Tâche de fond débridée en cours ({tval}, encore {rem_sec}s jusqu'à {ov.get('expires_at_iso')}) — Veille interdite"
        except Exception:
            pass

    if not IS_ISOLATED and FREQ_OVERRIDE_PATH.exists():
        try:
            with open(FREQ_OVERRIDE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            expires_at = data.get("expires_at")
            now_ts = time.time()
            if expires_at and now_ts < expires_at:
                rem_sec = max(0, int(expires_at - now_ts))
                tval = data.get("target_power") or data.get("target_freq") or max_pwr_str or "Max"
                if tval == "max":
                    tval = f"{max_pwr_str or 'Max'} (Plein régime)"
                return True, f"Tâche de fond débridée en cours ({tval}, encore {rem_sec}s jusqu'à {data.get('expires_at_iso')}) — Veille interdite"
        except Exception:
            pass
    return False, ""


PARSED_MODELS_SPEC = (
    ("arome", "AROME", "arome_parsed_run", "arome_latest_run", "arome_parsed_at_utc"),
    ("ifs_0p1", "IFS 0.1° Court", "ifs_0p1_parsed_run", "ifs_0p1_latest_run", "ifs_0p1_parsed_at_utc"),
    ("ifs_medium_0p1", "IFS 0.1° Moyen", "ifs_medium_0p1_parsed_run", "ifs_medium_0p1_latest_run", "ifs_medium_0p1_parsed_at_utc"),
    ("aifs", "AIFS", "aifs_parsed_run", "aifs_latest_run", "aifs_parsed_at_utc"),
)


def get_parsed_runs_info(state_file_path: Path) -> Dict[str, Any]:
    """
    Lit .pipeline_state.json et retourne le dernier run parsé ainsi que l'heure
    de son parsage pour chaque modèle (AROME, IFS Court, IFS Moyen, AIFS).
    """
    result: Dict[str, Any] = {
        "models": [],
        "last_success_utc": None,
        "last_status": None,
    }
    st: Dict[str, Any] = {}
    if state_file_path.exists():
        try:
            with open(state_file_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    st = loaded
        except Exception:
            st = {}

    result["last_success_utc"] = st.get("last_success_utc")
    result["last_status"] = st.get("last_status")
    for key, label, parsed_key, fallback_key, parsed_at_key in PARSED_MODELS_SPEC:
        parsed_run = st.get(parsed_key)
        fallback_run = st.get(fallback_key)
        parsed_at = st.get(parsed_at_key)
        if parsed_run and fallback_run and str(fallback_run) > str(parsed_run):
            run_val = fallback_run
            parsed_at = None
        else:
            run_val = parsed_run or fallback_run
        result["models"].append({
            "key": key,
            "label": label,
            "run": run_val,
            "parsed_at_utc": parsed_at,
        })
    return result


def _is_run_already_processed(run_iso: str, latest_local: Optional[str]) -> bool:
    """Retourne True si ce créneau (ou un run plus récent) est déjà enregistré localement."""
    return bool(latest_local and str(latest_local) >= run_iso)


def get_next_scheduled_run(
    state_file_path: Path,
    pending_timeout_sec: float = 1200,
    snooze_interval_sec: float = 1800
) -> Tuple[datetime, str, bool, bool]:
    """
    Calcule la date et heure UTC du prochain run attendu en fonction du calendrier,
    des derniers runs enregistrés dans .pipeline_state.json, et gère les dépassements amont.
    
    Retourne : (target_dt, label, is_pending_now, is_snooze)
    - is_pending_now: True si le run est attendu MAINTENANT (< 20 min de retard amont). Bloque la veille.
    - is_snooze: True si le run a dépassé la fenêtre d'attente (> 20 min). Autorise la veille pour 30 min.
    """
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    latest_arome = None
    latest_aifs = None
    latest_ifs_0p1 = None
    latest_ifs_med_0p1 = None

    if state_file_path.exists():
        try:
            with open(state_file_path, "r", encoding="utf-8") as f:
                st = json.load(f)
                latest_arome = st.get("arome_latest_run")
                latest_aifs = st.get("aifs_latest_run")
                latest_ifs_0p1 = st.get("ifs_0p1_latest_run")
                latest_ifs_med_0p1 = st.get("ifs_medium_0p1_latest_run")
        except Exception:
            pass

    pending_runs = []
    snooze_candidates = []

    model_schedules = (
        ("AROME", AROME_SCHEDULE, latest_arome, 3),
        ("AIFS", AIFS_SCHEDULE, latest_aifs, 5),
        ("IFS 0.1° Court", ECMWF_0P1_SHORT_SCHEDULE, latest_ifs_0p1, 5),
        ("IFS 0.1° Moyen", ECMWF_0P1_MEDIUM_SCHEDULE, latest_ifs_med_0p1, 5),
    )

    # 1. Vérification des runs récents (attente active ou snooze)
    for model_label, schedule, latest_local, window_hours in model_schedules:
        for hour, delay in schedule:
            for day_offset in [-1, 0]:
                run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
                avail_dt = run_dt + timedelta(hours=delay)
                if avail_dt <= now_utc < avail_dt + timedelta(hours=window_hours):
                    run_iso = run_dt.strftime("%Y-%m-%dT%H:00:00Z")
                    if not _is_run_already_processed(run_iso, latest_local):
                        elapsed = (now_utc - avail_dt).total_seconds()
                        if elapsed < pending_timeout_sec:
                            rem_wait = max(0, int((pending_timeout_sec - elapsed) // 60))
                            pending_runs.append((
                                avail_dt + timedelta(seconds=pending_timeout_sec),
                                f"{model_label} {hour:02d}z en attente amont (attente active max {rem_wait}m)",
                                True
                            ))
                        else:
                            snooze_dt = now_utc + timedelta(seconds=snooze_interval_sec)
                            snooze_candidates.append((
                                snooze_dt,
                                f"{model_label} {hour:02d}z retard amont (snooze veille 30m, réveil vers {snooze_dt.strftime('%H:%M')} UTC)",
                                True
                            ))

    # Si au moins un run est dans sa fenêtre d'attente immédiate active :
    if pending_runs:
        pending_runs.sort(key=lambda x: x[0])
        return pending_runs[0][0], pending_runs[0][1], True, False

    # Sinon, on examine les snoozes et les futurs créneaux normaux
    next_candidates = []

    for s_dt, s_label, _ in snooze_candidates:
        next_candidates.append((s_dt, s_label, True))

    # 2. Prochains créneaux futurs pour tous les modèles (AROME, AIFS 0.25°, IFS 0.1° Court & Moyen)
    for model_label, schedule, latest_local, _ in model_schedules:
        for hour, delay in schedule:
            for day_offset in [-1, 0, 1]:
                run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
                avail_dt = run_dt + timedelta(hours=delay)
                if avail_dt > now_utc:
                    run_iso = run_dt.strftime("%Y-%m-%dT%H:00:00Z")
                    if not _is_run_already_processed(run_iso, latest_local):
                        next_candidates.append((
                            avail_dt,
                            f"{model_label} {hour:02d}z (vers {avail_dt.strftime('%H:%M')} UTC)",
                            False
                        ))

    # Tri par date la plus proche
    next_candidates.sort(key=lambda x: x[0])

    if next_candidates:
        chosen = next_candidates[0]
        return chosen[0], chosen[1], False, chosen[2]

    fallback_dt = now_utc + timedelta(hours=3)
    return fallback_dt, "Estimation par défaut (+3h)", False, False


class HumanActivityTracker:
    """
    Distingue la présence humaine (Desktop ou SSH Serveur) du mode autonome (réveil automatique batch).
    - En présence humaine (session graphique ou SSH active < 15 min) : applique le seuil de 15 min (900s).
    - En mode autonome (réveil RTC sans interaction humaine ou serveur headless sans aucune session SSH) :
      autorise la veille rapide (90s) dès la fin des calculs.
    """
    def __init__(
        self,
        idle_threshold_sec: float = 900,
        fast_idle_threshold_sec: float = 90,
        snooze_probe_wait_sec: float = 360.0,
    ):
        self.idle_threshold_sec = idle_threshold_sec
        self.fast_idle_threshold_sec = fast_idle_threshold_sec
        self.snooze_probe_wait_sec = snooze_probe_wait_sec
        self.human_present = False
        self.interacted_since_wake = False
        self.wake_was_snooze = False
        self.wake_ts = time.time()

    def on_wake(self, is_snooze: bool = False):
        self.wake_ts = time.time()
        # Au réveil matériel RTC, aucun humain n'est présumé devant l'ordinateur
        self.human_present = False
        self.interacted_since_wake = False
        self.wake_was_snooze = bool(is_snooze)

    def update(
        self,
        user_idle_sec: float,
        has_interactive_session: bool = True,
        env_label: str = "Desktop"
    ) -> Tuple[bool, float, str]:
        time_since_wake = time.time() - self.wake_ts

        if not has_interactive_session:
            # Serveur dédié sans aucune session graphique ni SSH ouverte -> 100% autonome
            self.human_present = False
            self.interacted_since_wake = False
        else:
            # Si l'inactivité est inférieure au seuil (15 min) et qu'une interaction a eu lieu
            # depuis le réveil (ou avant le démarrage du démon), l'humain est présent.
            if user_idle_sec < self.idle_threshold_sec and (
                self.interacted_since_wake or user_idle_sec < 120.0 or user_idle_sec <= time_since_wake + 5.0
            ):
                self.human_present = True
                self.interacted_since_wake = True

            # Si l'inactivité dépasse le seuil de 15 min : l'humain s'est absenté
            if user_idle_sec >= self.idle_threshold_sec:
                self.human_present = False

        if self.human_present or (has_interactive_session and self.interacted_since_wake):
            threshold = self.idle_threshold_sec
            rem = max(0, int(threshold - user_idle_sec))
            is_active = user_idle_sec < threshold
            if is_active:
                desc = f"Présence humaine [{env_label}] (inactivité: {int(user_idle_sec)}s / seuil: {int(threshold)}s — encore {rem}s)"
            else:
                desc = f" Inactivité humaine prolongée [{env_label}] (inactivité: {int(user_idle_sec)}s >= seuil: {int(threshold)}s)"
        else:
            threshold = self.fast_idle_threshold_sec
            # Laisse 45s après un réveil normal, ou 360s après un réveil snooze pour que le
            # démon (poll toutes les 300s) ait le temps d'exécuter au moins une sonde S3/ECMWF.
            stabilization_sec = self.snooze_probe_wait_sec if self.wake_was_snooze else 45.0
            rem_wake = max(0, int(stabilization_sec - time_since_wake))
            is_active = (user_idle_sec < threshold and has_interactive_session) or (time_since_wake < stabilization_sec)

            if time_since_wake < stabilization_sec:
                if self.wake_was_snooze:
                    desc = f"Attente sonde post-snooze [{env_label}] (encore {rem_wake}s avant autorisation de veille)"
                else:
                    desc = f"Stabilisation post-réveil autonome [{env_label}] (encore {rem_wake}s avant autorisation de veille)"
            else:
                desc = f"Mode autonome sans humain [{env_label}] (inactivité: {int(user_idle_sec)}s, seuil rapide: {int(threshold)}s)"

        return is_active, threshold, desc


def write_status(
    user_idle_sec: float,
    idle_threshold_sec: float,
    user_active: bool,
    human_present: bool,
    env_mode: str,
    env_label: str,
    sleep_hw_mode: str,
    sleep_hw_label: str,
    s3_supported: bool,
    service_active: bool,
    service_status: str,
    pipeline_active: bool,
    pipeline_msg: str,
    next_run_dt_utc: datetime,
    next_run_label: str,
    is_snooze: bool,
    wake_target_dt_local: datetime,
    can_sleep: bool,
    sleep_block_reason: str,
    system_uptime_seconds: Optional[float] = None,
    consecutive_failures: int = 0,
    backoff_remaining_seconds: int = 0,
    lock_file_active: bool = False,
    net_cpu_quiet_seconds: float = 0.0,
    parsed_runs: Optional[Dict[str, Any]] = None
):
    """Écrit l'état complet dans status.json pour le CLI themeteo-rtcwake."""
    try:
        now_dt = datetime.now()
        data = {
            "last_updated_iso": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "last_updated_ts": now_dt.timestamp(),
            "env_mode": env_mode,
            "env_label": env_label,
            "sleep_hw_mode": sleep_hw_mode,
            "sleep_hw_label": sleep_hw_label,
            "s3_supported": s3_supported,
            "user_idle_seconds": round(user_idle_sec, 1),
            "idle_threshold_seconds": idle_threshold_sec,
            "user_is_active": user_active,
            "human_presence_detected": human_present,
            "themeteo_service_active": service_active,
            "themeteo_service_status": service_status,
            "pipeline_is_active": pipeline_active,
            "pipeline_status": pipeline_msg,
            "parsed_runs": parsed_runs or {},
            "next_run_expected_utc": next_run_dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "next_run_label": next_run_label,
            "is_snooze": is_snooze,
            "wake_target_local": wake_target_dt_local.strftime("%Y-%m-%d %H:%M:%S"),
            "seconds_until_wake": max(0, int((wake_target_dt_local - now_dt).total_seconds())),
            "can_sleep_now": can_sleep,
            "block_reason": sleep_block_reason,
            "system_uptime_seconds": round(system_uptime_seconds, 1) if system_uptime_seconds is not None else None,
            "consecutive_failures": consecutive_failures,
            "backoff_remaining_seconds": backoff_remaining_seconds,
            "lock_file_active": lock_file_active,
            "net_cpu_quiet_seconds": round(net_cpu_quiet_seconds, 1),
        }
        tmp_path = STATUS_PATH.with_suffix(".tmp")
        STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        tmp_path.replace(STATUS_PATH)
        try:
            os.chmod(STATUS_PATH, 0o640 if IS_ISOLATED else 0o644)
        except Exception:
            pass
    except Exception:
        pass


def _notify_telemetry(
    event_type: str,
    extra: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 4.0,
    socket_path: Optional[Path] = None,
) -> bool:
    """Notifie l'agent themeteo-telemetry via socket Unix local (sans lire telemetry.conf)."""
    sock_target = socket_path if socket_path is not None else TELEMETRY_SOCKET_PATH
    if sock_target.exists():
        sock = None
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(max(0.5, float(timeout_sec)))
            sock.connect(str(sock_target))
            payload = json.dumps({
                "cmd": "push_event",
                "event_type": event_type,
                "extra": extra or {},
                "timeout_sec": float(timeout_sec),
            }) + "\n"
            sock.sendall(payload.encode("utf-8"))
            resp = sock.recv(4096).decode("utf-8", errors="ignore").strip()
            if resp:
                data = json.loads(resp)
                return bool(data.get("ok"))
            return True
        except Exception as ex:
            logger.debug(f"Notification IPC telemetry échouée ({sock_target}) : {ex}")
            return False
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    if IS_ISOLATED:
        return False

    # Repli legacy (uniquement hors mode isolé)
    try:
        telemetry_dir = DIR.parent / "themeteo-telemetry"
        if not telemetry_dir.exists():
            return False
        if str(telemetry_dir) not in sys.path:
            sys.path.insert(0, str(telemetry_dir))
        from telemetry_daemon import push_event
        ok, _ = push_event(event_type=event_type, extra=extra or {}, timeout_sec=timeout_sec, sample_sec=0.15)
        return bool(ok)
    except Exception:
        return False


def _rtc_uses_local_time(adjtime_path: Path = Path("/etc/adjtime")) -> bool:
    try:
        if adjtime_path.is_file():
            lines = adjtime_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if len(lines) >= 3 and lines[2].strip().upper() == "LOCAL":
                return True
    except OSError:
        pass
    return False


def _arm_rtc_wakealarm_sysfs(
    safe_target_ts: int,
    wakealarm_path: Optional[Path] = None,
    adjtime_path: Path = Path("/etc/adjtime"),
) -> bool:
    """Programme l'alarme RTC matérielle via /sys/class/rtc/rtc0/wakealarm (zéro sudo)."""
    target_path = wakealarm_path if wakealarm_path is not None else RTC_WAKEALARM_PATH
    if not target_path.exists():
        return False
    alarm_epoch = int(safe_target_ts)
    if _rtc_uses_local_time(adjtime_path):
        # Si l'horloge matérielle est réglée en heure locale, décale selon l'offset courant
        local_offset = int(datetime.now().astimezone().utcoffset().total_seconds())
        alarm_epoch += local_offset
    try:
        target_path.write_text("0\n", encoding="utf-8")
        target_path.write_text(f"{alarm_epoch}\n", encoding="utf-8")
        return True
    except OSError as ex:
        logger.debug(f"Échec écriture wakealarm sysfs ({target_path}) : {ex}")
        return False


def _suspend_via_sysfs(eff_mode: str, power_state_path: Optional[Path] = None) -> bool:
    """Déclenche la veille S0ix (freeze) ou S3 (mem) via /sys/power/state (zéro sudo)."""
    target_path = power_state_path if power_state_path is not None else POWER_STATE_PATH
    mode_val = "freeze" if eff_mode == "freeze" else "mem"
    if not target_path.exists():
        return False
    try:
        target_path.write_text(f"{mode_val}\n", encoding="utf-8")
        return True
    except OSError as ex:
        logger.debug(f"Échec écriture power/state ({target_path}) : {ex}")
        return False


def execute_suspend(
    wake_target_ts: float,
    configured_sleep_mode: str = "auto",
    env_mode: str = "desktop",
    busy_lock_path: str = DEFAULT_BUSY_LOCK_PATH,
    is_snooze: bool = False,
    next_run_label: str = "",
    next_run_utc_str: str = ""
) -> Tuple[bool, float, bool]:
    """
    Arme l'alarme matérielle RTC et suspend le système sans root ni sudo en mode isolé
    (via /sys/class/rtc/rtc0/wakealarm + /sys/power/state ou systemctl suspend Polkit).
    """
    uptime_sec = get_system_uptime_seconds()
    if uptime_sec is not None and uptime_sec < MIN_UPTIME_FLOOR_SEC:
        logger.warning(
            f"🛡️ Garde-fou uptime : démarrage récent ({int(uptime_sec)}s < {MIN_UPTIME_FLOOR_SEC}s) — mise en veille annulée."
        )
        _set_last_suspend_attempted(False)
        return False, 0.0, False

    remaining_sec = wake_target_ts - time.time()
    if remaining_sec < MIN_RTCWAKE_SLEEP_SEC:
        logger.info(
            f"⏳ Durée de sommeil calculée ({int(remaining_sec)}s < {MIN_RTCWAKE_SLEEP_SEC}s) : attente Python sans appel rtcwake."
        )
        _set_last_suspend_attempted(False)
        if remaining_sec > 0:
            time.sleep(min(5.0, remaining_sec))
        return False, 0.0, False

    pipe_active, pipe_msg = is_themeteo_pipeline_active(Path(busy_lock_path))
    if pipe_active:
        logger.warning(f"⛔ Mise en veille annulée avant rtcwake : {pipe_msg}")
        _set_last_suspend_attempted(False)
        return False, 0.0, False

    _set_last_suspend_attempted(True)
    eff_mode, sleep_label, is_s3 = detect_sleep_capability(configured_sleep_mode)
    safe_target_ts = max(int(time.time()) + MIN_RTCWAKE_SLEEP_SEC, int(wake_target_ts))
    wake_dt_local = datetime.fromtimestamp(safe_target_ts)

    logger.info("=" * 72)
    logger.info("💤 [THEMETEO-RTCWAKE] DÉCLENCHEMENT DE LA MISE EN VEILLE AUTOMATIQUE")
    logger.info(f"🖥️  Profil machine       : {env_mode.upper()}")
    logger.info(f"⚡ Mode de veille choisi : {sleep_label} (mode={eff_mode})")
    logger.info(f"⏰ Heure de réveil RTC   : {wake_dt_local.strftime('%Y-%m-%d %H:%M:%S')} (dans ~{int(safe_target_ts - time.time()) // 60} min)")
    logger.info("=" * 72)

    t_debut, t_debut_boot = _monotonic_clock()
    t_before = time.time()
    used_async_systemctl = False

    _notify_telemetry(
        "pre_sleep",
        {
            "wake_target_ts": safe_target_ts,
            "sleep_hw_mode": eff_mode,
            "sleep_hw_label": sleep_label,
            "is_snooze": is_snooze,
            "next_run_label": next_run_label,
            "next_run_expected_utc": next_run_utc_str,
        },
        timeout_sec=4.0,
    )

    if not is_s3 or eff_mode == "freeze":
        # Mode S0ix (s2idle / freeze) : sysfs natif sans sudo en priorité
        try:
            logger.info("⏳ Passage en veille S0ix (s2idle)...")
            _flush_and_sync_disks()
            if _arm_rtc_wakealarm_sysfs(safe_target_ts) and _suspend_via_sysfs("freeze"):
                logger.info("✓ Veille S0ix déclenchée via sysfs (wakealarm + /sys/power/state).")
            elif not IS_ISOLATED:
                subprocess.run(["sudo", "rtcwake", "-m", "freeze", "-t", str(safe_target_ts)], check=True)
            else:
                raise RuntimeError(
                    f"Droits sysfs insuffisants sur {RTC_WAKEALARM_PATH} ou {POWER_STATE_PATH} "
                    "(vérifiez ExecStartPre=+prepare_rtcwake_sysfs.py)."
                )
        except Exception as ex:
            t_fin_mono, t_fin_boot = _monotonic_clock()
            duree_err = max(0.0, max(t_fin_mono - t_debut, t_fin_boot - t_debut_boot))
            logger.error(f"❌ Échec de la mise en veille S0ix : {ex}")
            _notify_telemetry("sleep_aborted", {"reason": f"s0ix_error: {ex}"}, timeout_sec=3.0)
            return False, duree_err, False
    else:
        # Mode S3 (Suspend-to-RAM / deep) disponible
        if env_mode == "desktop":
            try:
                _flush_and_sync_disks()
                if _arm_rtc_wakealarm_sysfs(safe_target_ts):
                    logger.info("✓ Alarme RTC matérielle programmée via sysfs.")
                elif not IS_ISOLATED:
                    subprocess.run(["sudo", "rtcwake", "-m", "no", "-t", str(safe_target_ts)], check=True, timeout=5.0)
                    logger.info("✓ Alarme RTC matérielle programmée avec succès via /usr/sbin/rtcwake.")
                else:
                    raise RuntimeError(f"Droits sysfs insuffisants sur {RTC_WAKEALARM_PATH}.")
                time.sleep(0.5)
                _flush_and_sync_disks()
                subprocess.run(["systemctl", "suspend"], check=True)
                used_async_systemctl = True
            except Exception as ex:
                logger.warning(f"⚠️ 'systemctl suspend' a échoué ({ex}), bascule directe sur veille S3 sysfs...")
                try:
                    _flush_and_sync_disks()
                    if _arm_rtc_wakealarm_sysfs(safe_target_ts) and _suspend_via_sysfs("mem"):
                        used_async_systemctl = False
                    elif not IS_ISOLATED:
                        subprocess.run(["sudo", "rtcwake", "-m", "mem", "-t", str(safe_target_ts)], check=True)
                        used_async_systemctl = False
                    else:
                        raise RuntimeError(f"Droits sysfs insuffisants sur {RTC_WAKEALARM_PATH} ou {POWER_STATE_PATH}.")
                except Exception as ex2:
                    t_fin_mono, t_fin_boot = _monotonic_clock()
                    duree_err = max(0.0, max(t_fin_mono - t_debut, t_fin_boot - t_debut_boot))
                    logger.error(f"❌ Échec de la veille S3 : {ex2}")
                    _notify_telemetry("sleep_aborted", {"reason": f"s3_error: {ex2}"}, timeout_sec=3.0)
                    return False, duree_err, False
        else:
            # Serveur dédié avec S3 disponible : sysfs natif sans sudo
            try:
                logger.info("⏳ Passage en veille S3 (Serveur)...")
                _flush_and_sync_disks()
                if _arm_rtc_wakealarm_sysfs(safe_target_ts) and _suspend_via_sysfs("mem"):
                    logger.info("✓ Veille S3 déclenchée via sysfs (wakealarm + /sys/power/state).")
                elif not IS_ISOLATED:
                    subprocess.run(["sudo", "rtcwake", "-m", "mem", "-t", str(safe_target_ts)], check=True)
                else:
                    raise RuntimeError(f"Droits sysfs insuffisants sur {RTC_WAKEALARM_PATH} ou {POWER_STATE_PATH}.")
            except Exception as ex:
                t_fin_mono, t_fin_boot = _monotonic_clock()
                duree_err = max(0.0, max(t_fin_mono - t_debut, t_fin_boot - t_debut_boot))
                logger.error(f"❌ Échec de la mise en veille S3 : {ex}")
                _notify_telemetry("sleep_aborted", {"reason": f"s3_server_error: {ex}"}, timeout_sec=3.0)
                return False, duree_err, False

    # Détection de la reprise et mesure de la durée réelle AVANT toute pause post-réveil :
    # - Avec 'rtcwake -m freeze' ou 'rtcwake -m mem', l'appel est synchrone et bloque pendant tout le sommeil.
    # - Avec 'systemctl suspend', l'appel est asynchrone : on attend que l'horloge saute de > 5s.
    resumed = False
    alert_30s_triggered = False

    if not used_async_systemctl:
        t_fin_mono, t_fin_boot = _monotonic_clock()
        duree_reelle = max(0.0, max(t_fin_mono - t_debut, t_fin_boot - t_debut_boot))
        if duree_reelle > 3.0 or (time.time() - t_before) > 3.0:
            resumed = True
        else:
            logger.warning(f"⚠️ Réveil immédiat ou mise en veille interrompue après {duree_reelle:.1f}s (rtcwake -m {eff_mode}).")
            _notify_telemetry("sleep_aborted", {"reason": f"immediate_wake_{duree_reelle:.1f}s"}, timeout_sec=3.0)
            return False, duree_reelle, False
    else:
        last_mono, last_boot = _monotonic_clock()
        last_wall = time.time()
        duree_reelle = 0.0
        for _ in range(30):
            time.sleep(1.0)
            cur_mono, cur_boot = _monotonic_clock()
            cur_wall = time.time()
            if (cur_boot - last_boot) > 5.0 or (cur_mono - last_mono) > 5.0 or (cur_wall - last_wall) > 5.0:
                resumed = True
                duree_reelle = max(0.0, max(cur_mono - t_debut, cur_boot - t_debut_boot))
                break
            last_mono, last_boot = cur_mono, cur_boot
            last_wall = cur_wall

        if not resumed:
            cur_mono, cur_boot = _monotonic_clock()
            duree_reelle = max(0.0, max(cur_mono - t_debut, cur_boot - t_debut_boot))
            alert_30s_triggered = True
            logger.warning("⚠️ La mise en veille n'a pas été détectée après 30s (interrompue ou réveil immédiat).")
            _notify_telemetry("sleep_aborted", {"reason": "suspend_not_detected_30s"}, timeout_sec=3.0)
            return False, duree_reelle, True

    logger.info("=" * 72)
    logger.info(f"☀️ [THEMETEO-RTCWAKE] REPRISE / RÉVEIL DU SYSTÈME DÉTECTÉ ({sleep_label}) !")
    logger.info(f"⏱️ Horloge locale au réveil : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (sommeil réel : ~{int(duree_reelle // 60)} min {int(duree_reelle % 60)}s)")
    logger.info("⏳ Pause de 10s pour rétablissement du réseau et des interfaces...")
    logger.info("=" * 72)
    time.sleep(10.0)
    _notify_telemetry(
        "post_wake",
        {
            "actual_sleep_sec": round(duree_reelle, 1),
            "sleep_hw_mode": eff_mode,
            "sleep_hw_label": sleep_label,
        },
        timeout_sec=5.0,
    )
    return True, duree_reelle, False


def run_daemon():
    initial_cfg = load_config()
    eff_sleep_mode, sleep_hw_label, s3_supported = detect_sleep_capability(initial_cfg["sleep_mode"])
    init_idle, init_env_mode, init_has_sess, init_env_label = detect_environment_and_idle(time.time())

    logger.info("==============================================================================")
    logger.info("🌙 THEMETEO RTCWAKE DAEMON DÉMARRÉ (V4 Fiabilisée — Phoenix S0ix/S3)")
    logger.info(f"📁 Configuration      : {CONFIG_PATH}")
    logger.info(f"🖥️  Profil détecté     : {init_env_label}")
    logger.info(f"⚡ Capacité de veille : {sleep_hw_label} (S3 supporté: {'OUI' if s3_supported else 'NON -> S0ix'})")
    logger.info(f"🛡️ Protections actives : uptime>={initial_cfg['min_uptime_sec']}s | verrou={initial_cfg['busy_lock_path']} | calme {initial_cfg['net_interface']}>={initial_cfg['net_cpu_quiet_sec']}s")
    logger.info("==============================================================================")

    running = True

    def _sig_handler(sig, frame):
        nonlocal running
        logger.info("🛑 Signal d'arrêt reçu. Arrêt propre du démon rtcwake.")
        running = False
        sys.exit(0)

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    tracker = HumanActivityTracker(
        idle_threshold_sec=initial_cfg["idle_threshold_sec"],
        fast_idle_threshold_sec=initial_cfg["fast_idle_threshold_sec"]
    )
    if init_has_sess and init_idle < initial_cfg["idle_threshold_sec"]:
        tracker.human_present = True
        tracker.interacted_since_wake = True

    quiet_monitor = SystemQuietMonitor(
        interface=initial_cfg["net_interface"],
        quiet_required_sec=initial_cfg["net_cpu_quiet_sec"]
    )
    echecs_consecutifs = 0
    backoff_until_mono = 0.0

    while running:
        cfg = load_config()
        tracker.idle_threshold_sec = cfg["idle_threshold_sec"]
        tracker.fast_idle_threshold_sec = cfg["fast_idle_threshold_sec"]
        quiet_monitor.interface = cfg["net_interface"]
        quiet_monitor.quiet_required_sec = float(cfg["net_cpu_quiet_sec"])

        state_file = Path(cfg["themeteo_state_path"])
        lock_path = Path(cfg["busy_lock_path"])

        # 0. Détection matérielle S3 vs S0ix et mesure uptime démarrage
        eff_sleep_mode, sleep_hw_label, s3_supported = detect_sleep_capability(cfg["sleep_mode"])
        uptime_sec = get_system_uptime_seconds()

        # 1. Vérification du service backend TheMeteo
        svc_active, svc_msg = is_themeteo_service_active()

        # 2. Détection adaptative Desktop / Serveur et mesure d'inactivité
        idle_sec, env_mode, has_interactive_sess, env_label = detect_environment_and_idle(tracker.wake_ts)
        user_active, eff_threshold, user_desc = tracker.update(
            idle_sec,
            has_interactive_session=has_interactive_sess,
            env_label=env_label
        )

        # 3. Vérification verrou inter-processus, activité pipeline et calme CPU/réseau eno1
        lock_active, _, _ = check_busy_lock(lock_path)
        pipeline_active, pipeline_msg = is_themeteo_pipeline_active(lock_path)
        is_quiet, quiet_elapsed, quiet_msg = quiet_monitor.sample_and_check()

        # 4. Calcul du prochain run / créneau / snooze (avec marge réseau >= 3 min)
        parsed_runs_info = get_parsed_runs_info(state_file)
        next_run_dt_utc, next_run_label, is_pending, is_snooze = get_next_scheduled_run(
            state_file,
            pending_timeout_sec=cfg["pending_wait_timeout_sec"],
            snooze_interval_sec=cfg["snooze_interval_sec"]
        )

        # Si le service backend est inactif, il ne peut pas télécharger : on n'interdit pas la veille
        if not svc_active and is_pending:
            logger.warning(f"⚠️ themeteo.service est {svc_msg} : désactivation de l'attente bloquante.")
            is_pending = False

        wake_target_ts, _ = compute_wake_target_timestamp(
            next_run_dt_utc,
            pre_wake_margin_sec=cfg["pre_wake_margin_sec"],
            is_snooze=is_snooze
        )
        wake_target_dt_local = datetime.fromtimestamp(wake_target_ts)

        now_ts = time.time()
        time_until_wake = wake_target_ts - now_ts
        min_required_sleep = max(MIN_RTCWAKE_SLEEP_SEC, cfg["min_sleep_sec"])
        backoff_rem = max(0.0, backoff_until_mono - time.monotonic())

        # 5. Décision de mise en veille
        boost_active, boost_msg = is_frequencyconf_boost_active()
        can_sleep = False
        block_reason = ""
        short_sleep_python_wait = False

        if uptime_sec is not None and uptime_sec < cfg["min_uptime_sec"]:
            rem_up = max(1, int(cfg["min_uptime_sec"] - uptime_sec))
            block_reason = f"Délai de grâce au démarrage (uptime: {int(uptime_sec)}s < {cfg['min_uptime_sec']}s — encore {rem_up}s)"
        elif backoff_rem > 0:
            block_reason = (
                f"Coupe-circuit / Backoff actif ({echecs_consecutifs} échec(s) consécutif(s) "
                f"— attente encore {int(backoff_rem // 60)}m {int(backoff_rem % 60):02d}s)"
            )
        elif boost_active:
            block_reason = boost_msg
        elif pipeline_active:
            block_reason = f"Calculs météo en cours ({pipeline_msg})"
        elif is_pending:
            block_reason = f"Nouveau run en attente de publication amont ({next_run_label})"
        elif user_active:
            block_reason = user_desc
        elif not is_quiet:
            block_reason = quiet_msg
        elif time_until_wake < min_required_sleep:
            if 0 < time_until_wake < MIN_RTCWAKE_SLEEP_SEC:
                short_sleep_python_wait = True
                block_reason = (
                    f"Sommeil trop court pour rtcwake ({int(time_until_wake)}s < {MIN_RTCWAKE_SLEEP_SEC}s) "
                    f"— attente Python en cours"
                )
            else:
                block_reason = (
                    f"Prochain réveil trop proche ({int(time_until_wake // 60)} min restantes "
                    f"< seuil min {min_required_sleep // 60} min)"
                )
        else:
            can_sleep = True
            block_reason = f"Prêt pour la mise en veille ({sleep_hw_label})"

        write_status(
            user_idle_sec=idle_sec,
            idle_threshold_sec=eff_threshold,
            user_active=user_active,
            human_present=tracker.human_present,
            env_mode=env_mode,
            env_label=env_label,
            sleep_hw_mode=eff_sleep_mode,
            sleep_hw_label=sleep_hw_label,
            s3_supported=s3_supported,
            service_active=svc_active,
            service_status=svc_msg,
            pipeline_active=pipeline_active,
            pipeline_msg=pipeline_msg,
            next_run_dt_utc=next_run_dt_utc,
            next_run_label=next_run_label,
            is_snooze=is_snooze,
            wake_target_dt_local=wake_target_dt_local,
            can_sleep=can_sleep,
            sleep_block_reason=block_reason,
            system_uptime_seconds=uptime_sec,
            consecutive_failures=echecs_consecutifs,
            backoff_remaining_seconds=int(backoff_rem),
            lock_file_active=lock_active,
            net_cpu_quiet_seconds=quiet_elapsed,
            parsed_runs=parsed_runs_info
        )

        if can_sleep:
            _set_last_suspend_attempted(True)
            duree_demandee = max(0.0, wake_target_ts - time.time())
            resumed, duree_reelle, alert_30s = execute_suspend(
                wake_target_ts,
                cfg["sleep_mode"],
                env_mode=env_mode,
                busy_lock_path=cfg["busy_lock_path"],
                is_snooze=is_snooze,
                next_run_label=next_run_label,
                next_run_utc_str=next_run_dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
            )
            if _get_last_suspend_attempted():
                new_echecs, pause_sec, status_code = evaluate_suspend_result(
                    resumed=resumed,
                    duree_reelle=duree_reelle,
                    duree_demandee=duree_demandee,
                    alert_30s_triggered=alert_30s,
                    echecs_consecutifs=echecs_consecutifs
                )
                if status_code == "failure":
                    echecs_consecutifs = new_echecs
                    backoff_until_mono = time.monotonic() + pause_sec
                    logger.warning(
                        f"🛡️ Backoff activé : échec #{echecs_consecutifs} "
                        f"(durée réelle: {duree_reelle:.1f}s / demandée: {int(duree_demandee)}s) "
                        f"-> pause veille {pause_sec // 60} min."
                    )
                elif status_code == "reset":
                    if echecs_consecutifs > 0:
                        logger.info(
                            f"✅ Cycle de veille réussi ({int(duree_reelle)}s >= 120s) : "
                            f"remise à zéro du compteur echecs_consecutifs (était {echecs_consecutifs})."
                        )
                    echecs_consecutifs = 0
                    backoff_until_mono = 0.0
            else:
                logger.info("ℹ️ Mise en veille annulée par garde-fou pré-rtcwake (aucun échec comptabilisé).")

            if resumed:
                tracker.on_wake(is_snooze=is_snooze)
                quiet_monitor.reset()
        else:
            logger.debug(f"[Statut] {block_reason}")

        if short_sleep_python_wait:
            time.sleep(min(cfg["check_interval_sec"], max(1.0, time_until_wake)))
        else:
            time.sleep(cfg["check_interval_sec"])


if __name__ == "__main__":
    run_daemon()
