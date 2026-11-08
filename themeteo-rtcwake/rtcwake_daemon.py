#!/usr/bin/env python3
"""
TheMeteo RTCWake Daemon — Gestionnaire Intelligent de Veille & Réveil Matériel
Surveille l'inactivité bureautique sous GNOME Wayland, le statut des calculs TheMeteo,
gère les timeouts amont (snooze au lieu de rester éveillé), programme l'alarme RTC
et met le PC en veille profonde (S3/suspend-to-RAM) pour maximiser les économies d'énergie.
"""

import os
import sys
import glob
import time
import json
import signal
import logging
import subprocess
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Tuple, Optional

DIR = Path(__file__).resolve().parent
CONFIG_PATH = DIR / "rtcwake.conf"
STATUS_PATH = DIR / "status.json"

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [THEMETEO-RTCWAKE] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("themeteo_rtcwake")

# Horaires opérationnels (heure_run_utc, délai_moyen_disponibilité_heures)
AROME_SCHEDULE = [
    (0, 3.75),   # 00z -> disponible vers 03h45 UTC
    (3, 3.75),   # 03z -> disponible vers 06h45 UTC
    (6, 3.75),   # 06z -> disponible vers 09h45 UTC
    (9, 3.75),   # 09z -> disponible vers 12h45 UTC
    (12, 3.75),  # 12z -> disponible vers 15h45 UTC
    (15, 3.75),  # 15z -> disponible vers 18h45 UTC
    (18, 3.75),  # 18z -> disponible vers 21h45 UTC
    (21, 3.75),  # 21z -> disponible vers 00h45 UTC
]

ECMWF_SCHEDULE = [
    (0, 7 + 35 / 60),   # 00z -> fin diffusion 07h34 UTC, disponible vers 07h35 UTC
    (6, 6 + 32 / 60),   # 06z -> fin diffusion 12h27 UTC (pas 0-144h), disponible vers 12h32 UTC
    (12, 7 + 35 / 60),  # 12z -> fin diffusion 19h34 UTC, disponible vers 19h35 UTC
    (18, 6 + 32 / 60),  # 18z -> fin diffusion 00h27 UTC (pas 0-144h), disponible vers 00h32 UTC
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
        "check_interval_sec": 5,
        "themeteo_state_path": "/home/matth/Documents/TheMeteo/TheMeteoBackend/data/.pipeline_state.json",
        "sleep_mode": "auto"
    }
    if not CONFIG_PATH.exists():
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
                        "min_sleep_sec",
                        "pre_wake_margin_sec",
                        "check_interval_sec"
                    ):
                        cfg[k] = max(2, int(v))
                    elif k in ("themeteo_state_path", "sleep_mode"):
                        cfg[k] = v
    except Exception as e:
        logger.warning(f"Erreur de lecture de {CONFIG_PATH} : {e}")

    # Synchronisation optionnelle avec le seuil d'inactivité de freq.conf si présent
    freq_conf = Path("/home/matth/Documents/TheMeteo/frequencyconf/freq.conf")
    if freq_conf.exists():
        try:
            with open(freq_conf, "r", encoding="utf-8") as f:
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


def _get_gnome_mutter_idle_seconds() -> Optional[float]:
    """
    Interroge GNOME Mutter (Wayland/X11) via D-Bus.
    Retourne le nombre de secondes d'inactivité si une session GNOME active répond,
    ou None si Mutter est absent (ex: serveur headless sans interface graphique).
    """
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
    """Vérifie si le service systemd utilisateur themeteo.service est actif."""
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", "themeteo.service"],
            capture_output=True, text=True, timeout=2.0
        )
        st = res.stdout.strip()
        if st == "active":
            return True, "actif"
        return False, f"inactif ({st})"
    except Exception as ex:
        return True, f"inconnu ({ex})"


def is_themeteo_pipeline_active() -> Tuple[bool, str]:
    """Vérifie si le pipeline de calcul/téléchargement TheMeteo est actuellement actif."""
    try:
        # Vérification des sous-processus orchestrateur, downloaders ou parsers
        res = subprocess.run([
            "pgrep", "-f",
            "src.pipeline_orchestrator|download_ifs|download_arome|parse_arome|parse_ifs|parse_aifs"
        ], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return True, "calculs / téléchargements météo en cours d'exécution"
    except Exception as ex:
        logger.debug(f"Erreur vérification processus TheMeteo : {ex}")

    return False, "inactif (en attente du prochain run)"


def is_frequencyconf_boost_active() -> Tuple[bool, str]:
    """Vérifie si une tâche de fond débridée (frequencyconf boost) est active avec interdiction de veille."""
    override_path = Path("/home/matth/Documents/TheMeteo/frequencyconf/override.json")
    status_path = Path("/home/matth/Documents/TheMeteo/frequencyconf/status.json")

    max_pwr_str = ""
    if status_path.exists():
        try:
            with open(status_path, "r", encoding="utf-8") as f:
                st_data = json.load(f)
            if "hw_max_power_w" in st_data:
                max_pwr_str = f"{float(st_data['hw_max_power_w']):.0f}W"
        except Exception:
            pass

    if override_path.exists():
        try:
            with open(override_path, "r", encoding="utf-8") as f:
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
    latest_ifs = None

    if state_file_path.exists():
        try:
            with open(state_file_path, "r", encoding="utf-8") as f:
                st = json.load(f)
                latest_arome = st.get("arome_latest_run")
                latest_ifs = st.get("ifs_latest_run")
        except Exception:
            pass

    pending_runs = []
    snooze_candidates = []

    # 1. Vérification AROME des runs récents
    for hour, delay in AROME_SCHEDULE:
        for day_offset in [-1, 0]:
            run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
            avail_dt = run_dt + timedelta(hours=delay)
            # Si le run est théoriquement disponible depuis moins de 3h mais non encore enregistré
            if avail_dt <= now_utc < avail_dt + timedelta(hours=3):
                run_iso = run_dt.strftime("%Y-%m-%dT%H:00:00Z")
                if run_iso != latest_arome:
                    elapsed = (now_utc - avail_dt).total_seconds()
                    if elapsed < pending_timeout_sec:
                        # Dans la fenêtre d'attente active (< 20 min)
                        rem_wait = max(0, int((pending_timeout_sec - elapsed) // 60))
                        pending_runs.append((
                            avail_dt + timedelta(seconds=pending_timeout_sec),
                            f"AROME {hour:02d}z en attente amont (attente active max {rem_wait}m)",
                            True
                        ))
                    else:
                        # Dépassement de la fenêtre d'attente -> Mode SNOOZE (ne pas rester éveillé 3h !)
                        snooze_dt = now_utc + timedelta(seconds=snooze_interval_sec)
                        snooze_candidates.append((
                            snooze_dt,
                            f"AROME {hour:02d}z retard amont (snooze veille 30m, réveil vers {snooze_dt.strftime('%H:%M')} UTC)",
                            True
                        ))

    # 2. Vérification ECMWF des runs récents
    for hour, delay in ECMWF_SCHEDULE:
        for day_offset in [-1, 0]:
            run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
            avail_dt = run_dt + timedelta(hours=delay)
            if avail_dt <= now_utc < avail_dt + timedelta(hours=5):
                run_iso = run_dt.strftime("%Y-%m-%dT%H:00:00Z")
                if run_iso != latest_ifs:
                    elapsed = (now_utc - avail_dt).total_seconds()
                    if elapsed < pending_timeout_sec:
                        rem_wait = max(0, int((pending_timeout_sec - elapsed) // 60))
                        pending_runs.append((
                            avail_dt + timedelta(seconds=pending_timeout_sec),
                            f"ECMWF {hour:02d}z en attente amont (attente active max {rem_wait}m)",
                            True
                        ))
                    else:
                        snooze_dt = now_utc + timedelta(seconds=snooze_interval_sec)
                        snooze_candidates.append((
                            snooze_dt,
                            f"ECMWF {hour:02d}z retard amont (snooze veille 30m, réveil vers {snooze_dt.strftime('%H:%M')} UTC)",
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

    # 3. Prochains créneaux futurs AROME
    for hour, delay in AROME_SCHEDULE:
        for day_offset in [0, 1]:
            run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
            avail_dt = run_dt + timedelta(hours=delay)
            if avail_dt > now_utc:
                run_iso = run_dt.strftime("%Y-%m-%dT%H:00:00Z")
                if run_iso != latest_arome:
                    next_candidates.append((
                        avail_dt,
                        f"AROME {hour:02d}z (vers {avail_dt.strftime('%H:%M')} UTC)",
                        False
                    ))

    # 4. Prochains créneaux futurs ECMWF
    for hour, delay in ECMWF_SCHEDULE:
        for day_offset in [0, 1]:
            run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
            avail_dt = run_dt + timedelta(hours=delay)
            if avail_dt > now_utc:
                next_candidates.append((
                    avail_dt,
                    f"ECMWF {hour:02d}z (vers {avail_dt.strftime('%H:%M')} UTC)",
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
    def __init__(self, idle_threshold_sec: float = 900, fast_idle_threshold_sec: float = 90):
        self.idle_threshold_sec = idle_threshold_sec
        self.fast_idle_threshold_sec = fast_idle_threshold_sec
        self.human_present = False
        self.interacted_since_wake = False
        self.wake_ts = time.time()

    def on_wake(self):
        self.wake_ts = time.time()
        # Au réveil matériel RTC, aucun humain n'est présumé devant l'ordinateur
        self.human_present = False
        self.interacted_since_wake = False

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
            # Laisse au moins 45s après le réveil pour la réactivation des cartes réseau
            rem_wake = max(0, int(45.0 - time_since_wake))
            is_active = (user_idle_sec < threshold and has_interactive_session) or (time_since_wake < 45.0)

            if time_since_wake < 45.0:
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
    sleep_block_reason: str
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
            "next_run_expected_utc": next_run_dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "next_run_label": next_run_label,
            "is_snooze": is_snooze,
            "wake_target_local": wake_target_dt_local.strftime("%Y-%m-%d %H:%M:%S"),
            "seconds_until_wake": max(0, int((wake_target_dt_local - now_dt).total_seconds())),
            "can_sleep_now": can_sleep,
            "block_reason": sleep_block_reason
        }
        tmp_path = STATUS_PATH.with_suffix(".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        tmp_path.replace(STATUS_PATH)
        try:
            os.chmod(STATUS_PATH, 0o664)
        except Exception:
            pass
    except Exception:
        pass


def execute_suspend(
    wake_target_ts: float,
    configured_sleep_mode: str = "auto",
    env_mode: str = "desktop"
) -> bool:
    """
    Arme l'alarme matérielle RTC et suspend le système de manière adaptative :
    - Si S3 (deep/mem) est supporté :
        • Sur Desktop : arme RTC (-m no) puis appelle 'systemctl suspend' (fallback 'rtcwake -m mem').
        • Sur Serveur : appelle directement 'sudo rtcwake -m mem -t <ts>'.
    - Si S3 N'EST PAS supporté (ex: Soyo S4 Plus) :
        • N'utilise PAS 'systemctl suspend' (qui ne fait pas de fallback S0ix).
        • Utilise directement 'sudo rtcwake -m freeze -t <ts>' pour entrer en S0ix (s2idle).
    """
    eff_mode, sleep_label, is_s3 = detect_sleep_capability(configured_sleep_mode)
    safe_target_ts = max(int(time.time()) + 60, int(wake_target_ts))
    wake_dt_local = datetime.fromtimestamp(safe_target_ts)

    logger.info("=" * 72)
    logger.info("💤 [THEMETEO-RTCWAKE] DÉCLENCHEMENT DE LA MISE EN VEILLE AUTOMATIQUE")
    logger.info(f"🖥️  Profil machine       : {env_mode.upper()}")
    logger.info(f"⚡ Mode de veille choisi : {sleep_label} (rtcwake -m {eff_mode})")
    logger.info(f"⏰ Heure de réveil RTC   : {wake_dt_local.strftime('%Y-%m-%d %H:%M:%S')} (dans ~{int(safe_target_ts - time.time()) // 60} min)")
    logger.info("=" * 72)

    t_before = time.time()
    used_async_systemctl = False

    if not is_s3 or eff_mode == "freeze":
        # Mode S0ix (s2idle / freeze) : appel synchrone direct via rtcwake -m freeze
        # (systemctl suspend n'est jamais appelé car il ne supporte pas le fallback S0ix sans S3)
        try:
            logger.info("⏳ Passage en veille S0ix (s2idle) via 'sudo rtcwake -m freeze'...")
            cmd_freeze = ["sudo", "rtcwake", "-m", "freeze", "-t", str(safe_target_ts)]
            subprocess.run(cmd_freeze, check=True)
        except Exception as ex:
            logger.error(f"❌ Échec de la mise en veille S0ix ('rtcwake -m freeze') : {ex}")
            return False
    else:
        # Mode S3 (Suspend-to-RAM / deep) disponible
        if env_mode == "desktop":
            try:
                cmd_rtc = ["sudo", "rtcwake", "-m", "no", "-t", str(safe_target_ts)]
                subprocess.run(cmd_rtc, check=True, timeout=5.0)
                logger.info("✓ Alarme RTC matérielle programmée avec succès via /usr/sbin/rtcwake.")
                time.sleep(0.5)
                subprocess.run(["systemctl", "suspend"], check=True)
                used_async_systemctl = True
            except Exception as ex:
                logger.warning(f"⚠️ 'systemctl suspend' a échoué ({ex}), bascule directe sur 'sudo rtcwake -m mem'...")
                try:
                    subprocess.run(["sudo", "rtcwake", "-m", "mem", "-t", str(safe_target_ts)], check=True)
                    used_async_systemctl = False
                except Exception as ex2:
                    logger.error(f"❌ Échec de 'rtcwake -m mem' : {ex2}")
                    return False
        else:
            # Serveur dédié avec S3 disponible : appel synchrone direct sans dépendre de polkit desktop
            try:
                logger.info("⏳ Passage en veille S3 (Serveur) via 'sudo rtcwake -m mem'...")
                subprocess.run(["sudo", "rtcwake", "-m", "mem", "-t", str(safe_target_ts)], check=True)
            except Exception as ex:
                logger.error(f"❌ Échec de la mise en veille S3 ('rtcwake -m mem') : {ex}")
                return False

    # Détection de la reprise :
    # - Avec 'rtcwake -m freeze' ou 'rtcwake -m mem', l'appel est synchrone et bloque pendant tout le sommeil.
    # - Avec 'systemctl suspend', l'appel est asynchrone : on attend que l'horloge saute de > 5s.
    resumed = False
    if (time.time() - t_before) > 3.0 and not used_async_systemctl:
        resumed = True
    else:
        last_tick = time.time()
        for _ in range(30):
            time.sleep(1.0)
            current_tick = time.time()
            if (current_tick - last_tick) > 5.0:
                resumed = True
                break
            last_tick = current_tick

    t_after = time.time()
    elapsed = max(0, t_after - t_before)

    if not resumed:
        logger.warning("⚠️ La mise en veille n'a pas été détectée après 30s (interrompue ou réveil immédiat).")
        return False

    logger.info("=" * 72)
    logger.info(f"☀️ [THEMETEO-RTCWAKE] REPRISE / RÉVEIL DU SYSTÈME DÉTECTÉ ({sleep_label}) !")
    logger.info(f"⏱️ Horloge locale au réveil : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (sommeil : ~{int(elapsed // 60)} min {int(elapsed % 60)}s)")
    logger.info("⏳ Pause de 10s pour rétablissement du réseau et des interfaces...")
    logger.info("=" * 72)
    time.sleep(10.0)
    return True


def run_daemon():
    initial_cfg = load_config()
    eff_sleep_mode, sleep_hw_label, s3_supported = detect_sleep_capability(initial_cfg["sleep_mode"])
    init_idle, init_env_mode, init_has_sess, init_env_label = detect_environment_and_idle(time.time())

    logger.info("==============================================================================")
    logger.info("🌙 THEMETEO RTCWAKE DAEMON DÉMARRÉ (V3 Adaptative Desktop/Serveur & S3/S0ix)")
    logger.info(f"📁 Configuration      : {CONFIG_PATH}")
    logger.info(f"🖥️  Profil détecté     : {init_env_label}")
    logger.info(f"⚡ Capacité de veille : {sleep_hw_label} (S3 supporté: {'OUI' if s3_supported else 'NON -> S0ix'})")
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

    while running:
        cfg = load_config()
        tracker.idle_threshold_sec = cfg["idle_threshold_sec"]
        tracker.fast_idle_threshold_sec = cfg["fast_idle_threshold_sec"]
        state_file = Path(cfg["themeteo_state_path"])

        # 0. Détection matérielle S3 vs S0ix
        eff_sleep_mode, sleep_hw_label, s3_supported = detect_sleep_capability(cfg["sleep_mode"])

        # 1. Vérification du service backend TheMeteo
        svc_active, svc_msg = is_themeteo_service_active()

        # 2. Détection adaptative Desktop / Serveur et mesure d'inactivité
        idle_sec, env_mode, has_interactive_sess, env_label = detect_environment_and_idle(tracker.wake_ts)
        user_active, eff_threshold, user_desc = tracker.update(
            idle_sec,
            has_interactive_session=has_interactive_sess,
            env_label=env_label
        )

        # 3. Vérification de l'activité du pipeline TheMeteo
        pipeline_active, pipeline_msg = is_themeteo_pipeline_active()

        # 4. Calcul du prochain run / créneau / snooze
        next_run_dt_utc, next_run_label, is_pending, is_snooze = get_next_scheduled_run(
            state_file,
            pending_timeout_sec=cfg["pending_wait_timeout_sec"],
            snooze_interval_sec=cfg["snooze_interval_sec"]
        )

        # Si le service backend est inactif, il ne peut pas télécharger : on n'interdit pas la veille
        if not svc_active and is_pending:
            logger.warning(f"⚠️ themeteo.service est {svc_msg} : désactivation de l'attente bloquante.")
            is_pending = False

        # Conversion en timestamp local pour rtcwake
        next_run_ts = next_run_dt_utc.replace(tzinfo=timezone.utc).timestamp()
        wake_margin = 0 if is_snooze else cfg["pre_wake_margin_sec"]
        wake_target_ts = next_run_ts - wake_margin
        wake_target_dt_local = datetime.fromtimestamp(wake_target_ts)

        now_ts = time.time()
        time_until_wake = wake_target_ts - now_ts

        # 5. Décision de mise en veille
        boost_active, boost_msg = is_frequencyconf_boost_active()
        can_sleep = False
        block_reason = ""

        if boost_active:
            block_reason = boost_msg
        elif pipeline_active:
            block_reason = f"Calculs météo en cours ({pipeline_msg})"
        elif is_pending:
            block_reason = f"Nouveau run en attente de publication amont ({next_run_label})"
        elif user_active:
            block_reason = user_desc
        elif time_until_wake < cfg["min_sleep_sec"]:
            block_reason = f"Prochain réveil trop proche ({int(time_until_wake // 60)} min restantes < seuil min {cfg['min_sleep_sec'] // 60} min)"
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
            sleep_block_reason=block_reason
        )

        if can_sleep:
            resumed = execute_suspend(wake_target_ts, cfg["sleep_mode"], env_mode=env_mode)
            if resumed:
                tracker.on_wake()
        else:
            logger.debug(f"[Statut] {block_reason}")

        time.sleep(cfg["check_interval_sec"])


if __name__ == "__main__":
    run_daemon()
