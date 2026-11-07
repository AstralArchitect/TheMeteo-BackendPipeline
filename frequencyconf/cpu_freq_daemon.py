#!/usr/bin/env python3
"""
CPU Power & Frequency Scheduling Daemon (Service Système Root Indépendant)
- Utilisateur actif (présent au PC) : Débridage systématique à 253 Watts (Maximum).
- Utilisateur absent (inactif > 60s) : Application du planning freq.conf (65W jour / 45W nuit).
- Commande dérogation manuelle (boost / tâche de fond) : Débridage à 253 Watts ET interdiction de la veille.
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
from datetime import datetime, time as dtime
from typing import List, Tuple, Optional, Dict, Any

CONFIG_PATH = Path("/home/matth/Documents/TheMeteo/frequencyconf/freq.conf")
OVERRIDE_PATH = Path("/home/matth/Documents/TheMeteo/frequencyconf/override.json")
STATUS_PATH = Path("/home/matth/Documents/TheMeteo/frequencyconf/status.json")

SYSFS_CPU_FREQ_PATTERN = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_max_freq"
SYSFS_CPU_INFO_MAX_PATTERN = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq"

RAPL_DIR = Path("/sys/class/powercap/intel-rapl:0")
PL1_PATH = RAPL_DIR / "constraint_0_power_limit_uw"
PL2_PATH = RAPL_DIR / "constraint_1_power_limit_uw"
STOCK_POWER_UW = 253_000_000  # 253 Watts

# Délai d'inactivité avant de considérer l'utilisateur absent (en secondes)
USER_ACTIVE_THRESHOLD_SEC = 60

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [CPU-FREQ-DAEMON] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("cpu_freq_daemon")


def parse_time_str(t_str: str) -> dtime:
    """Convertit 'HH:MM' en objet datetime.time."""
    parts = t_str.strip().split(":")
    return dtime(hour=int(parts[0]), minute=int(parts[1]))


def is_time_in_range(start: dtime, end: dtime, current: dtime) -> bool:
    """Vérifie si 'current' est compris dans la plage horaire [start, end] (gère le passage à minuit)."""
    if start <= end:
        return start <= current < end
    else:
        return current >= start or current < end


def parse_target_val(val_str: str, hardware_max_khz: int) -> Tuple[str, float, str]:
    """
    Parse une consigne en puissance (Watts) ou fréquence (kHz).
    Retourne : (mode, valeur, label_propre)
    """
    s = str(val_str).strip().lower()
    if s in ("max", "default", "unlimited", "stock", "boost"):
        return "power", 253.0, "253W (Max Stock)"

    if s.endswith("w") or s.endswith("watt") or s.endswith("watts"):
        clean_w = float(s.replace("watts", "").replace("watt", "").replace("w", "").strip())
        return "power", clean_w, f"{clean_w:.0f}W"

    if s.endswith("ghz") or s.endswith("mhz") or s.endswith("khz"):
        if s.endswith("ghz"):
            v = float(s.replace("ghz", "").strip()) * 1_000_000
        elif s.endswith("mhz"):
            v = float(s.replace("mhz", "").strip()) * 1_000
        else:
            v = float(s.replace("khz", "").strip())
        return "freq", float(int(v)), s

    try:
        val = float(s)
        if val <= 300:
            return "power", val, f"{val:.0f}W"
        else:
            return "freq", val, f"{val / 1_000_000:.2f}GHz"
    except Exception:
        return "power", 253.0, "253W (Max Stock)"


def get_hardware_max_freq_khz() -> int:
    """Lit la fréquence maximale physique du processeur."""
    info_files = glob.glob(SYSFS_CPU_INFO_MAX_PATTERN)
    if info_files:
        try:
            with open(info_files[0], "r") as f:
                return int(f.read().strip())
        except Exception:
            pass
    return 4_900_000


def get_user_idle_seconds() -> float:
    """
    Interroge le moniteur d'inactivité Mutter GNOME Wayland via le bus de session.
    1. Tente l'interrogation directe via Mutter D-Bus (sous l'identité de l'UID propriétaire si root).
    2. Fallback robuste sur le status.json de themeteo-rtcwake (exécuté dans la session utilisateur).
    3. Fallback loginctl IdleHint.
    En cas d'échec total, renvoie 0.0s (considéré actif par sécurité).
    """
    # 1. Interrogation directe D-Bus (Mutter IdleMonitor)
    try:
        bus_paths = sorted(glob.glob("/run/user/[0-9]*/bus"), key=lambda p: 0 if "1000" in p else 1)
        for b_path in bus_paths:
            uid_str = Path(b_path).parent.name
            if not uid_str.isdigit() or uid_str == "0":
                continue
            uid = int(uid_str)
            env = os.environ.copy()
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={b_path}"
            env["XDG_RUNTIME_DIR"] = f"/run/user/{uid}"

            kwargs = {}
            if os.geteuid() == 0:
                kwargs["user"] = uid
                kwargs["group"] = uid

            res = subprocess.run([
                "gdbus", "call", "--session",
                "--dest", "org.gnome.Mutter.IdleMonitor",
                "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
                "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"
            ], capture_output=True, text=True, timeout=1.5, env=env, **kwargs)

            if res.returncode == 0 and "uint64" in res.stdout:
                ms_val = int(res.stdout.split("uint64")[1].replace(")", "").replace(",", "").strip())
                return ms_val / 1000.0
    except Exception:
        pass

    # 2. Fallback robuste sur status.json de themeteo-rtcwake
    try:
        rtcwake_status = Path("/home/matth/Documents/TheMeteo/themeteo-rtcwake/status.json")
        if rtcwake_status.exists():
            with open(rtcwake_status, "r", encoding="utf-8") as f:
                data = json.load(f)
            ts = data.get("last_updated_ts")
            if ts is None and "last_updated_iso" in data:
                try:
                    ts = datetime.strptime(data["last_updated_iso"], "%Y-%m-%d %H:%M:%S").timestamp()
                except Exception:
                    ts = 0.0
            if ts and abs(time.time() - ts) < 90:
                elapsed = max(0.0, time.time() - ts)
                base_idle = float(data.get("user_idle_seconds", 0.0))
                return base_idle + elapsed
    except Exception:
        pass

    # 3. Fallback loginctl
    try:
        res = subprocess.run(
            ["loginctl", "show-user", "1000", "-p", "IdleHint"],
            capture_output=True, text=True, timeout=1.5
        )
        if "IdleHint=yes" in res.stdout:
            return 9999.0
    except Exception:
        pass

    return 0.0


def apply_power_limit(target_w: float, label: str) -> bool:
    """
    Applique la limite de puissance en Watts (PL1 / PL2) via Intel RAPL
    et s'assure que la fréquence d'horloge est débridée au maximum physique.
    """
    try:
        power_uw = int(target_w * 1_000_000)
        success_rapl = False
        if PL1_PATH.exists():
            with open(PL1_PATH, "w") as f:
                f.write(f"{power_uw}\n")
            success_rapl = True
        if PL2_PATH.exists():
            with open(PL2_PATH, "w") as f:
                f.write(f"{power_uw}\n")
            success_rapl = True

        # Débrider la fréquence d'horloge
        hw_max = get_hardware_max_freq_khz()
        apply_max_frequency(hw_max, silent=True)

        if success_rapl:
            logger.info(f"⚡ [PUISSANCE APPLIQUÉE] {target_w:.0f} W ({label}). Horloge libre jusqu'à {hw_max / 1_000_000:.2f} GHz.")
            return True
        return False
    except Exception as e:
        logger.error(f"Échec d'application de la puissance RAPL : {e}")
        return False


def apply_max_frequency(target_khz: int, silent: bool = False) -> bool:
    """Écrit la fréquence maximale dans sysfs."""
    freq_files = sorted(glob.glob(SYSFS_CPU_FREQ_PATTERN))
    if not freq_files:
        return False

    success_count = 0
    for f_path in freq_files:
        try:
            with open(f_path, "w") as f:
                f.write(f"{target_khz}\n")
            success_count += 1
        except Exception:
            pass
    return success_count > 0


def get_current_power_limit_w() -> float:
    """Lit la limite de puissance PL1 actuelle en Watts."""
    if PL1_PATH.exists():
        try:
            with open(PL1_PATH, "r") as f:
                return int(f.read().strip()) / 1_000_000
        except Exception:
            pass
    return 253.0


def load_config(config_file: Path, hardware_max_khz: int) -> List[Tuple[dtime, dtime, str, float, str]]:
    """
    Lit et parse freq.conf (planning d'absence uniquement).
    Retourne la liste des règles : [(start, end, mode, val, label)]
    """
    rules = []
    if not config_file.exists():
        t_night_start = dtime(21, 0)
        t_night_end = dtime(7, 0)
        rules.append((t_night_start, t_night_end, "power", 45.0, "45W (Nuit)"))
        rules.append((t_night_end, t_night_start, "power", 65.0, "65W (Jour)"))
        return rules

    try:
        with open(config_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue

                if "=" in line and "-" in line:
                    key, val = [p.strip() for p in line.split("=", 1)]
                    try:
                        start_str, end_str = key.split("-")
                        start_t = parse_time_str(start_str)
                        end_t = parse_time_str(end_str)
                        rmode, rval, rlabel = parse_target_val(val, hardware_max_khz)
                        rules.append((start_t, end_t, rmode, rval, rlabel))
                    except Exception as ex:
                        logger.error(f"Erreur de syntaxe sur la ligne '{line}' : {ex}")
    except Exception as e:
        logger.error(f"Impossible de lire le fichier de config {config_file} : {e}")

    if not rules:
        rules.append((dtime(21, 0), dtime(7, 0), "power", 45.0, "45W"))
        rules.append((dtime(7, 0), dtime(21, 0), "power", 65.0, "65W"))

    return rules


def check_override(hw_max_khz: int) -> Optional[Dict[str, Any]]:
    """Vérifie si une dérogation temporaire existe et est encore active."""
    if not OVERRIDE_PATH.exists():
        return None

    try:
        with open(OVERRIDE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)

        expires_at = data.get("expires_at")
        now_ts = time.time()

        if expires_at is not None and now_ts >= expires_at:
            logger.info("⏱️ [OVERRIDE EXPIRÉ] Fin de la dérogation temporaire. Rétablissement du mode automatique.")
            try:
                OVERRIDE_PATH.unlink(missing_ok=True)
            except Exception:
                pass
            return None

        target_str = data.get("target_power") or data.get("target_freq") or "max"
        mode, val, label = parse_target_val(target_str, hw_max_khz)
        remaining_sec = max(0, int(expires_at - now_ts)) if expires_at is not None else -1
        inhibit_sleep = data.get("inhibit_sleep", True)

        return {
            "mode": mode,
            "val": val,
            "target_str": target_str,
            "label": f"DÉROGATION MANUELLE ({target_str}) - Veille interdite",
            "inhibit_sleep": inhibit_sleep,
            "expires_at": expires_at,
            "expires_at_iso": data.get("expires_at_iso"),
            "duration_str": data.get("duration_str", "personnalisée"),
            "remaining_sec": remaining_sec
        }
    except Exception as e:
        logger.warning(f"Erreur de lecture de override.json : {e}")
        return None


def write_status_file(
    current_mode: str,
    current_val: float,
    current_label: str,
    hw_max_khz: int,
    user_idle_sec: float,
    user_active: bool,
    override_info: Optional[Dict[str, Any]]
):
    """Écrit le statut actuel dans status.json."""
    try:
        now_dt = datetime.now()
        power_w = get_current_power_limit_w()
        status_data = {
            "current_mode": current_mode,
            "current_target_label": current_label,
            "current_power_w": power_w,
            "hw_max_ghz": round(hw_max_khz / 1_000_000, 2),
            "user_idle_sec": round(user_idle_sec, 1),
            "user_is_active": user_active,
            "override_active": override_info is not None,
            "override": override_info,
            "sleep_inhibited": (override_info is not None and override_info.get("inhibit_sleep", False)),
            "last_updated_iso": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "last_updated_ts": time.time()
        }
        tmp_status = STATUS_PATH.with_suffix(".tmp")
        with open(tmp_status, "w", encoding="utf-8") as f:
            json.dump(status_data, f, indent=2)
        tmp_status.replace(STATUS_PATH)
        try:
            os.chmod(STATUS_PATH, 0o666)
        except Exception:
            pass
    except Exception:
        pass


def run_daemon():
    if os.geteuid() != 0:
        logger.error("Ce script nécessite les privilèges ROOT pour modifier /sys/class/powercap/...")
        print("Erreur : Lancez ce daemon en root.", file=sys.stderr)
        sys.exit(1)

    running = True

    def _sig_handler(sig, frame):
        logger.info("Signal d'arrêt reçu, restauration de la puissance stock (253W)...")
        apply_power_limit(253.0, "restauration stock")
        sys.exit(0)

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    logger.info("==============================================================================")
    logger.info("🚀 DÉMARRAGE DU DAEMON CPU : 253W SI ACTIF / PLANNING EN ABSENCE (65W / 45W)")
    logger.info(f"📁 Planning d'absence : {CONFIG_PATH}")
    logger.info(f"🔥 Dérogations       : {OVERRIDE_PATH}")
    logger.info("==============================================================================")

    hw_max_khz = get_hardware_max_freq_khz()
    last_applied_key = ""
    last_status_write = 0.0

    while running:
        hw_max_khz = get_hardware_max_freq_khz()
        override_info = check_override(hw_max_khz)

        # 1. Mesure de l'inactivité utilisateur (GNOME Mutter Wayland)
        user_idle_sec = get_user_idle_seconds()
        user_active = user_idle_sec < USER_ACTIVE_THRESHOLD_SEC

        # 2. Arbitrage de la consigne
        if override_info is not None:
            # CAS 1 : Dérogation manuelle explicite (boost / tâche de fond) -> 253W et veille bloquée
            target_mode = override_info["mode"]
            target_val = override_info["val"]
            target_label = override_info["label"]
        elif user_active:
            # CAS 2 : Utilisateur présent au PC -> DÉBRIDAGE SYSTÉMATIQUE À 253W (Max stock)
            target_mode = "power"
            target_val = 253.0
            target_label = f"UTILISATEUR ACTIF (253W Débridé - inactivité: {int(user_idle_sec)}s)"
        else:
            # CAS 3 : Utilisateur absent (> 60s sans activité) -> Application du planning freq.conf
            rules = load_config(CONFIG_PATH, hw_max_khz)
            now_t = datetime.now().time()
            sched_mode, sched_val, sched_label = "power", 65.0, "65W"
            for start_t, end_t, rmode, rval, rlabel in rules:
                if is_time_in_range(start_t, end_t, now_t):
                    sched_mode, sched_val, sched_label = rmode, rval, rlabel
                    break

            target_mode = sched_mode
            target_val = sched_val
            target_label = f"PLANNING ABSENCE ({sched_label}) [inactivité: {int(user_idle_sec)}s]"

        target_key = f"{target_mode}_{target_val}"

        # 3. Application en cas de changement de consigne OU de dérive matérielle (post-veille / thermald)
        current_actual_w = get_current_power_limit_w()
        need_reapply = False
        if target_key != last_applied_key:
            need_reapply = True
        elif target_mode == "power" and abs(current_actual_w - target_val) > 2.0:
            need_reapply = True

        if need_reapply:
            if target_key != last_applied_key:
                logger.info(f"🕒 Consigne : {target_label}")
            else:
                logger.info(f"⚡ [RÉALIGNEMENT MATÉRIEL] Restauration de la puissance cible {target_val:.0f}W (dérive détectée : {current_actual_w:.0f}W mesurés)")

            applied = False
            if target_mode == "power":
                applied = apply_power_limit(target_val, target_label)
            else:
                applied = apply_max_frequency(int(target_val))

            if applied:
                last_applied_key = target_key

        now_epoch = time.time()
        if now_epoch - last_status_write >= 3.0 or target_key != last_applied_key:
            write_status_file(
                target_mode, target_val, target_label, hw_max_khz,
                user_idle_sec, user_active, override_info
            )
            last_status_write = now_epoch

        time.sleep(2)


if __name__ == "__main__":
    run_daemon()
