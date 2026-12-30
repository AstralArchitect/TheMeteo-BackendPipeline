#!/usr/bin/env python3
"""
CPU Power & Frequency Scheduling Daemon (Service Système Root Indépendant — Intel & AMD)
- Supporte Intel (RAPL PL1/PL2 + intel_pstate) et AMD (RyzenAdj SMU PPT + amd-pstate-epp / acpi-cpufreq + Core Performance Boost).
- Adaptatif Desktop (GNOME Wayland/X11) & Serveur Dédié Headless (SSH/TTY ou autonome).
- Utilisateur actif (présent au PC ou en SSH) : Débridage systématique au maximum.
- Utilisateur absent (inactif > 60s ou serveur sans session) : Application du planning freq.conf (ex: 65W jour / 20W nuit).
- Commande dérogation manuelle (boost / tâche de fond) : Débridage maximal ET interdiction de la veille.
"""

import os
import sys
import glob
import time
import json
import re
import shutil
import signal
import logging
import subprocess
from pathlib import Path
from datetime import datetime, time as dtime
from typing import List, Tuple, Optional, Dict, Any

def _resolve_path_env(env_key: str, isolated_default: Path, legacy_default: Path) -> Path:
    raw = os.environ.get(env_key, "").strip()
    if raw:
        return Path(raw)
    if os.environ.get("THEMETEO_ISOLATED") == "1" or isolated_default.exists():
        return isolated_default
    return legacy_default


DIR = Path(__file__).resolve().parent
CONFIG_PATH = _resolve_path_env("THEMETEO_FREQ_CONFIG", Path("/etc/themeteo/freq.conf"), DIR / "freq.conf")
OVERRIDE_PATH = _resolve_path_env(
    "THEMETEO_FREQ_OVERRIDE_PATH", Path("/run/themeteo/freq-override/override.json"), DIR / "override.json"
)
STATUS_PATH = _resolve_path_env(
    "THEMETEO_FREQ_STATUS_PATH", Path("/run/themeteo/freq/status.json"), DIR / "status.json"
)
RTCWAKE_STATUS_PATH = _resolve_path_env(
    "THEMETEO_RTCWAKE_STATUS_PATH",
    Path("/run/themeteo/rtcwake/status.json"),
    DIR.parent / "themeteo-rtcwake" / "status.json",
)
DESKTOP_IDLE_PATH = Path(os.environ.get("THEMETEO_DESKTOP_IDLE_PATH", "/run/themeteo/desktop/idle.json"))
IS_ISOLATED = os.environ.get("THEMETEO_ISOLATED") == "1"

SYSFS_CPU_FREQ_PATTERN = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_max_freq"
SYSFS_CPU_INFO_MAX_PATTERN = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_max_freq"
SYSFS_CPU_INFO_MIN_PATTERN = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpuinfo_min_freq"
SYSFS_CPU_BASE_FREQ_PATTERN = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/base_frequency"
SYSFS_EPP_PATTERN = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/energy_performance_preference"
SYSFS_CPB_PATTERN = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/cpb"
SYSFS_GLOBAL_BOOST_PATH = Path("/sys/devices/system/cpu/cpufreq/boost")
SYSFS_INTEL_NO_TURBO_PATH = Path("/sys/devices/system/cpu/intel_pstate/no_turbo")
SYSFS_PLATFORM_PROFILE_PATH = Path("/sys/firmware/acpi/platform_profile")
SYSFS_PLATFORM_CHOICES_PATH = Path("/sys/firmware/acpi/platform_profile_choices")

RAPL_DIR = Path("/sys/class/powercap/intel-rapl:0")
PL1_PATH = RAPL_DIR / "constraint_0_power_limit_uw"
PL2_PATH = RAPL_DIR / "constraint_1_power_limit_uw"

# État interne mémorisé pour les processeurs AMD sans lecture directe de limite RAPL
_LAST_APPLIED_STATE: Dict[str, Any] = {
    "power_w": 253.0,
    "freq_khz": 0,
    "epp": "balance_performance",
    "boost_enabled": True,
    "backend_used": "init"
}

# Cache de la fréquence maximale Turbo réelle (pour éviter que cpuinfo_max_freq ne renvoie
# la fréquence de base 3.80 GHz lorsque cpufreq/boost=0 en mode nuit sur amd-pstate-epp)
_TRUE_HW_MAX_FREQ_KHZ: int = 0

# Délai d'inactivité avant de considérer l'utilisateur absent (en secondes)
# 900 secondes = 15 minutes (identique au seuil bureautique themeteo-rtcwake)
USER_ACTIVE_THRESHOLD_SEC = 900

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [CPU-FREQ-DAEMON] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("cpu_freq_daemon")


def detect_max_hardware_power_w(cpu_hw: Dict[str, Any]) -> Tuple[float, str]:
    """
    Détecte la puissance maximale physique / TDP du processeur lorsque disponible :
    1. Mesure via RAPL sysfs (constraint_*_max_power_uw et constraint_*_power_limit_uw).
    2. Mesure via AMD ryzenadj (si installé et supporté par le SMU).
    3. Mesure via capteurs hwmon power1_cap_max / power1_max / power1_cap_default.
    4. Heuristique basée sur la spécification TDP officielle du modèle CPU (AMD Ryzen 200/U/H/X, Intel N/U/P/H/K).
    5. Fallback par défaut sécurisé (65W ou 45W).
    """
    vendor = cpu_hw.get("vendor", "Generic")
    model = cpu_hw.get("model_name", "")

    # 1. RAPL sysfs (Intel & AMD si supporté)
    rapl_vals = []
    for p in glob.glob("/sys/class/powercap/intel-rapl:0/constraint_*_max_power_uw"):
        try:
            v = int(Path(p).read_text().strip())
            if v > 0:
                name_file = Path(p.replace("max_power_uw", "name"))
                c_name = name_file.read_text().strip() if name_file.exists() else "power"
                rapl_vals.append((v / 1_000_000, f"RAPL {c_name} max"))
        except Exception:
            pass

    # N'inspecte power_limit_uw que sur Intel ou si RAPL est réellement inscriptible
    if vendor == "Intel" or cpu_hw.get("rapl_writable"):
        for p in glob.glob("/sys/class/powercap/intel-rapl:0/constraint_*_power_limit_uw"):
            try:
                v = int(Path(p).read_text().strip())
                if v > 0:
                    name_file = Path(p.replace("power_limit_uw", "name"))
                    c_name = name_file.read_text().strip() if name_file.exists() else "power"
                    rapl_vals.append((v / 1_000_000, f"RAPL {c_name} limit"))
            except Exception:
                pass

    if rapl_vals:
        best_w, best_src = max(rapl_vals, key=lambda x: x[0])
        if best_w >= 10.0:
            return round(best_w, 1), f"Matériel {best_src} ({best_w:.0f}W)"

    # 2. AMD RyzenAdj (si disponible et supporté)
    ryzenadj_bin = cpu_hw.get("ryzenadj_bin") or shutil.which("ryzenadj")
    if ryzenadj_bin:
        try:
            res = subprocess.run([ryzenadj_bin, "-i"], capture_output=True, text=True, timeout=2.0)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    if any(k in line.lower() for k in ("fast-limit", "stapm-limit", "slow-limit", "ppt limit")):
                        m = re.search(r"\|\s*([0-9]+\.?[0-9]*)\s*\|", line)
                        if m:
                            val = float(m.group(1))
                            if val > 1000:
                                val /= 1000.0
                            if 5.0 <= val <= 250.0:
                                return round(val, 1), f"AMD RyzenAdj SMU ({val:.0f}W)"
        except Exception:
            pass

    # 3. Hwmon power caps (incluant power1_cap_default sur APU AMD)
    hwmon_candidates = (
        glob.glob("/sys/class/hwmon/hwmon*/power1_cap_max")
        + glob.glob("/sys/class/hwmon/hwmon*/power1_max")
        + glob.glob("/sys/class/hwmon/hwmon*/power1_cap_default")
    )
    for p in hwmon_candidates:
        try:
            v = int(Path(p).read_text().strip())
            if v > 0:
                val = v / 1_000_000
                if 5.0 <= val <= 500.0:
                    return round(val, 1), f"Hwmon power cap ({val:.0f}W)"
        except Exception:
            pass

    # 4. Heuristiques basées sur le modèle CPU et son enveloppe TDP constructeur
    m_lower = model.lower()
    if vendor == "AMD" or "ryzen" in m_lower:
        if re.search(r"ryzen\s+[3579]\s+2[0-9]{2}\b", m_lower):
            return 45.0, "Spécification AMD Ryzen 200-Series Hawk Point (TDP 45W)"
        if re.search(r"\b\d{4,5}u\b", m_lower):
            return 25.0, "Spécification AMD Ryzen U-Series (TDP 15-25W)"
        if re.search(r"\b\d{4,5}(h|hs|hx)\b", m_lower):
            return 54.0, "Spécification AMD Ryzen H/HS-Series (TDP 45-54W)"
        if re.search(r"\b\d{4,5}g\b", m_lower):
            return 65.0, "Spécification AMD Ryzen Desktop APU (TDP 65W)"
        if re.search(r"\b\d{4,5}x3d\b", m_lower):
            return 120.0, "Spécification AMD Ryzen X3D (TDP 120W)"
        if re.search(r"\b\d{4,5}x\b", m_lower):
            return 105.0, "Spécification AMD Ryzen X-Series (TDP 105W)"
        return 45.0, "Spécification AMD Ryzen APU/Mobile (TDP 45W)"
    elif vendor == "Intel" or "intel" in m_lower:
        if re.search(r"\b(n100|n95|n97|n200|n300|n305)\b", m_lower):
            return 15.0, "Spécification Intel N-Series Alder Lake-N (TDP 6-15W)"
        if re.search(r"\b(n5105|n5095|j4125|j6412)\b", m_lower):
            return 15.0, "Spécification Intel Celeron/Pentium (TDP 10-15W)"
        if re.search(r"\b\d{4,5}(k|kf|ks)\b", m_lower):
            return 253.0, "Spécification Intel K-Series Desktop MTP (253W)"
        if re.search(r"\b\d{4,5}u\b", m_lower):
            return 25.0, "Spécification Intel Mobile U-Series (TDP 15-25W)"
        if re.search(r"\b\d{4,5}p\b", m_lower):
            return 35.0, "Spécification Intel Mobile P-Series (TDP 28-35W)"
        if re.search(r"\b\d{4,5}h\b", m_lower):
            return 65.0, "Spécification Intel Mobile H-Series (TDP 45-65W)"
        if re.search(r"\b\d{4,5}\b", m_lower):
            return 65.0, "Spécification Intel Desktop non-K (TDP 65W)"
        return 65.0, "Spécification Intel par défaut (65W)"

    return 65.0, "Défaut générique (65W)"


def detect_cpu_hardware() -> Dict[str, Any]:
    """
    Détecte le constructeur CPU (Intel vs AMD), le modèle, le driver cpufreq,
    et les interfaces matérielles de contrôle de puissance disponibles.
    """
    vendor = "Generic"
    model_name = "Unknown CPU"
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("vendor_id") and ":" in line:
                    v = line.split(":", 1)[1].strip()
                    if "AMD" in v:
                        vendor = "AMD"
                    elif "Intel" in v:
                        vendor = "Intel"
                elif line.startswith("model name") and ":" in line:
                    model_name = line.split(":", 1)[1].strip()
                    break
    except Exception:
        pass

    scaling_driver = "unknown"
    drv_path = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver")
    if drv_path.exists():
        try:
            scaling_driver = drv_path.read_text(encoding="utf-8").strip()
        except Exception:
            pass

    # Vérifie si RAPL PL1 est réellement disponible et inscriptible (Intel principalement)
    rapl_writable = False
    if PL1_PATH.exists():
        try:
            cur_val = PL1_PATH.read_text(encoding="utf-8").strip()
            with open(PL1_PATH, "w") as f:
                f.write(f"{cur_val}\n")
            rapl_writable = True
        except Exception:
            rapl_writable = False

    ryzenadj_bin = shutil.which("ryzenadj")
    ryzenadj_works = False
    if vendor == "AMD" and ryzenadj_bin and os.geteuid() == 0:
        try:
            res = subprocess.run([ryzenadj_bin, "-i"], capture_output=True, text=True, timeout=2.0)
            ryzenadj_works = (res.returncode == 0)
        except Exception:
            ryzenadj_works = False

    # Vérifie si un capteur hwmon AMD expose power1_cap inscriptible (certains GPU/APU/CPU AMD)
    amd_hwmon_cap_path: Optional[Path] = None
    if vendor == "AMD":
        for p_str in glob.glob("/sys/class/hwmon/hwmon*/power1_cap"):
            p = Path(p_str)
            if os.access(p, os.W_OK):
                amd_hwmon_cap_path = p
                break

    has_epp = len(glob.glob(SYSFS_EPP_PATTERN)) > 0
    has_boost_ctrl = SYSFS_GLOBAL_BOOST_PATH.exists() or len(glob.glob(SYSFS_CPB_PATTERN)) > 0

    if rapl_writable:
        primary_backend = "Intel RAPL (PL1/PL2)" if vendor == "Intel" else "RAPL (PL1/PL2)"
    elif vendor == "AMD" and ryzenadj_works:
        primary_backend = f"AMD RyzenAdj SMU + {scaling_driver}"
    elif vendor == "AMD" and amd_hwmon_cap_path:
        primary_backend = f"AMD Hwmon PowerCap + {scaling_driver}"
    elif vendor == "AMD":
        primary_backend = f"AMD P-State ({scaling_driver}" + (" + EPP" if has_epp else "") + (" + Core Boost" if has_boost_ctrl else "") + ")"
    else:
        primary_backend = f"CPUFreq ({scaling_driver})"

    info = {
        "vendor": vendor,
        "model_name": model_name,
        "scaling_driver": scaling_driver,
        "rapl_writable": rapl_writable,
        "ryzenadj_bin": ryzenadj_bin,
        "ryzenadj_works": ryzenadj_works,
        "amd_hwmon_cap_path": str(amd_hwmon_cap_path) if amd_hwmon_cap_path else None,
        "has_epp": has_epp,
        "has_boost_ctrl": has_boost_ctrl,
        "primary_backend": primary_backend
    }

    max_w, max_src = detect_max_hardware_power_w(info)
    info["max_power_w"] = max_w
    info["max_power_source"] = max_src
    return info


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


def parse_target_val(val_str: str, hardware_max_khz: int, max_stock_w: float = 253.0) -> Tuple[str, float, str]:
    """
    Parse une consigne en puissance (Watts) ou fréquence (kHz).
    Retourne : (mode, valeur, label_propre)
    """
    s = str(val_str).strip().lower()
    if s in ("max", "default", "unlimited", "stock", "boost"):
        return "power", max_stock_w, f"{max_stock_w:.0f}W (Max Stock)"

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
        if val <= max(350, max_stock_w + 50):
            return "power", val, f"{val:.0f}W"
        else:
            return "freq", val, f"{val / 1_000_000:.2f}GHz"
    except Exception:
        return "power", max_stock_w, f"{max_stock_w:.0f}W (Max Stock)"


def get_hardware_max_freq_khz() -> int:
    """
    Lit la fréquence maximale physique (Turbo inclus) du processeur.
    Mémorise la valeur haute dans _TRUE_HW_MAX_FREQ_KHZ afin que la désactivation
    temporaire du Turbo (cpufreq/boost=0 en mode nuit sur amd-pstate-epp) ne fasse
    pas croire que le plafond matériel du CPU est tombé à la fréquence de base (ex: 3.80 GHz).
    """
    global _TRUE_HW_MAX_FREQ_KHZ
    info_files = glob.glob(SYSFS_CPU_INFO_MAX_PATTERN)
    if info_files:
        try:
            with open(info_files[0], "r") as f:
                val = int(f.read().strip())
                if val > _TRUE_HW_MAX_FREQ_KHZ:
                    _TRUE_HW_MAX_FREQ_KHZ = val
                return _TRUE_HW_MAX_FREQ_KHZ
        except Exception:
            pass
    return _TRUE_HW_MAX_FREQ_KHZ if _TRUE_HW_MAX_FREQ_KHZ > 0 else 4_900_000


def get_hardware_min_freq_khz() -> int:
    """Lit la fréquence minimale physique du processeur."""
    info_files = glob.glob(SYSFS_CPU_INFO_MIN_PATTERN)
    if info_files:
        try:
            with open(info_files[0], "r") as f:
                return int(f.read().strip())
        except Exception:
            pass
    return 800_000


def get_hardware_base_freq_khz(hw_max_khz: int) -> int:
    """Lit la fréquence de base (hors Turbo) sur AMD/Intel ou l'estime à ~75% du max."""
    base_files = glob.glob(SYSFS_CPU_BASE_FREQ_PATTERN)
    if base_files:
        try:
            with open(base_files[0], "r") as f:
                val = int(f.read().strip())
                if 400_000 <= val <= hw_max_khz:
                    return val
        except Exception:
            pass
    # Si cpufreq/boost est actuellement à 0 sur amd-pstate-epp, cpuinfo_max_freq vaut justement la base_freq !
    if SYSFS_GLOBAL_BOOST_PATH.exists():
        try:
            if SYSFS_GLOBAL_BOOST_PATH.read_text().strip() == "0":
                info_files = glob.glob(SYSFS_CPU_INFO_MAX_PATTERN)
                if info_files:
                    val = int(Path(info_files[0]).read_text().strip())
                    if 400_000 <= val < hw_max_khz:
                        return val
        except Exception:
            pass
    return int(hw_max_khz * 0.75)


def get_current_scaling_max_khz() -> int:
    """Lit la fréquence maximale actuellement autorisée dans scaling_max_freq."""
    freq_files = sorted(glob.glob(SYSFS_CPU_FREQ_PATTERN))
    if freq_files:
        try:
            with open(freq_files[0], "r") as f:
                return int(f.read().strip())
        except Exception:
            pass
    return get_hardware_max_freq_khz()


def set_cpu_boost(enable: bool) -> bool:
    """Active ou désactive le Turbo Boost matériel (Core Performance Boost AMD / Turbo Intel)."""
    global _TRUE_HW_MAX_FREQ_KHZ
    applied = False
    if SYSFS_GLOBAL_BOOST_PATH.exists():
        try:
            with open(SYSFS_GLOBAL_BOOST_PATH, "w") as f:
                f.write("1\n" if enable else "0\n")
            applied = True
        except Exception:
            pass

    cpb_files = glob.glob(SYSFS_CPB_PATTERN)
    for c_path in cpb_files:
        try:
            with open(c_path, "w") as f:
                f.write("1\n" if enable else "0\n")
            applied = True
        except Exception:
            pass

    if SYSFS_INTEL_NO_TURBO_PATH.exists():
        try:
            with open(SYSFS_INTEL_NO_TURBO_PATH, "w") as f:
                f.write("0\n" if enable else "1\n")
            applied = True
        except Exception:
            pass

    # Dès que le Boost est activé, on met à jour le cache de la fréquence maximale Turbo réelle
    if enable:
        info_files = glob.glob(SYSFS_CPU_INFO_MAX_PATTERN)
        if info_files:
            try:
                val = int(Path(info_files[0]).read_text().strip())
                if val > _TRUE_HW_MAX_FREQ_KHZ:
                    _TRUE_HW_MAX_FREQ_KHZ = val
            except Exception:
                pass

    return applied


def set_energy_performance_preference(pref: str) -> bool:
    """Configure l'EPP (amd-pstate-epp / intel_pstate) sur tous les coeurs."""
    epp_files = sorted(glob.glob(SYSFS_EPP_PATTERN))
    if not epp_files:
        return False

    success = 0
    for e_path in epp_files:
        try:
            with open(e_path, "w") as f:
                f.write(f"{pref}\n")
            success += 1
        except Exception:
            pass
    return success > 0


def set_acpi_platform_profile(profile: str) -> bool:
    """Configure le profil ACPI matériel (low-power / balanced / performance) si disponible."""
    if not SYSFS_PLATFORM_PROFILE_PATH.exists():
        return False
    try:
        if SYSFS_PLATFORM_CHOICES_PATH.exists():
            choices = SYSFS_PLATFORM_CHOICES_PATH.read_text(encoding="utf-8").strip().split()
            if profile not in choices:
                return False
        with open(SYSFS_PLATFORM_PROFILE_PATH, "w") as f:
            f.write(f"{profile}\n")
        return True
    except Exception:
        return False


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


def get_user_idle_seconds(daemon_start_ts: float = 0.0) -> float:
    """
    Mesure adaptative de l'inactivité utilisateur (Desktop GNOME Wayland/X11 & Serveur Dédié SSH/Headless) :
    1. Lit /run/themeteo/desktop/idle.json (publié par le pont utilisateur sans privilège).
    2. En mode legacy root uniquement, tente l'interrogation directe via Mutter D-Bus.
    3. Inspecte les terminaux interactifs /dev/pts/[0-9]* et loginctl.
    4. Consulte également le status.json de themeteo-rtcwake.
    5. Si serveur headless sans aucune session ouverte : renvoie le temps écoulé depuis le démarrage.
    """
    mutter_idle: Optional[float] = _read_desktop_idle_file()

    # 1. Interrogation directe D-Bus uniquement en mode legacy root non isolé
    if mutter_idle is None and os.geteuid() == 0 and not IS_ISOLATED:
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

                res = subprocess.run([
                    "gdbus", "call", "--session",
                    "--dest", "org.gnome.Mutter.IdleMonitor",
                    "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
                    "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"
                ], capture_output=True, text=True, timeout=1.5, env=env, user=uid, group=uid)

                if res.returncode == 0 and "uint64" in res.stdout:
                    ms_val = int(res.stdout.split("uint64")[1].replace(")", "").replace(",", "").strip())
                    mutter_idle = ms_val / 1000.0
                    break
        except Exception:
            pass

    # 2. Inspection directe des sessions terminales /dev/pts/[0-9]* et loginctl
    now_ts = time.time()
    tty_idles: List[float] = []
    has_active_graphical = (mutter_idle is not None)
    has_remote_session = False

    try:
        res = subprocess.run(
            ["loginctl", "list-sessions", "--no-legend"],
            capture_output=True, text=True, timeout=1.5
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split()
                if not parts:
                    continue
                s_res = subprocess.run(
                    ["loginctl", "show-session", parts[0]],
                    capture_output=True, text=True, timeout=1.5
                )
                if s_res.returncode != 0:
                    continue
                props = dict(
                    l.split("=", 1) for l in s_res.stdout.splitlines() if "=" in l
                )
                if props.get("Class") != "user" or props.get("State") not in ("active", "online"):
                    continue
                stype = props.get("Type", "")
                if props.get("Remote") == "yes":
                    has_remote_session = True
                if stype in ("wayland", "x11"):
                    has_active_graphical = True
                    if mutter_idle is None and props.get("IdleHint") == "yes":
                        mutter_idle = 9999.0
                elif props.get("Remote") == "yes" or stype == "tty":
                    tty_name = props.get("TTY", "")
                    if tty_name and Path(f"/dev/{tty_name}").exists():
                        st = Path(f"/dev/{tty_name}").stat()
                        last_act = st.st_atime if st.st_atime > 0 else st.st_mtime
                        tty_idles.append(max(0.0, now_ts - last_act))
    except Exception:
        pass

    # Inspection directe de tous les pseudo-terminaux /dev/pts/[0-9]* appartenant à un utilisateur humain (UID >= 1000)
    for p_str in sorted(glob.glob("/dev/pts/[0-9]*")):
        try:
            st = os.stat(p_str)
            if st.st_uid >= 1000:
                last_act = st.st_atime if st.st_atime > 0 else st.st_mtime
                tty_idles.append(max(0.0, now_ts - last_act))
        except Exception:
            pass

    candidates: List[float] = []
    if mutter_idle is not None:
        candidates.append(mutter_idle)
    if tty_idles:
        candidates.append(min(tty_idles))

    if candidates:
        return min(candidates)

    # 3. Fallback sur status.json de themeteo-rtcwake si une session humaine y est signalée
    try:
        if RTCWAKE_STATUS_PATH.exists():
            with open(RTCWAKE_STATUS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            ts = data.get("last_updated_ts")
            if ts and abs(now_ts - ts) < 90 and data.get("human_presence_detected"):
                elapsed = max(0.0, now_ts - ts)
                base_idle = float(data.get("user_idle_seconds", 0.0))
                return base_idle + elapsed
    except Exception:
        pass

    # 4. Serveur dédié autonome sans aucune session graphique ni SSH ouverte -> mode absence
    if not has_active_graphical:
        return max(999.0, now_ts - daemon_start_ts) if daemon_start_ts else 9999.0

    return 0.0


def apply_power_limit(target_w: float, label: str, cpu_hw: Optional[Dict[str, Any]] = None) -> bool:
    """
    Applique la consigne de puissance de manière compatible Intel ET AMD :
    - Sur Intel (ou RAPL inscriptible) : applique PL1/PL2 via RAPL et débride l'horloge max.
    - Sur AMD :
        1. Si ryzenadj est présent et supporté : configure STAPM/Fast/Slow PPT en mW dans le SMU AMD.
        2. Si hwmon power1_cap est inscriptible : configure l'enveloppe en µW.
        3. Pilote systématiquement amd-pstate-epp / acpi-cpufreq (Core Performance Boost + EPP + scaling_max_freq)
           en activant d'abord le Boost avant de lire cpuinfo_max_freq (4.97 GHz).
    """
    if cpu_hw is None:
        cpu_hw = detect_cpu_hardware()

    max_stock_w = float(cpu_hw.get("max_power_w", 253.0))
    full_power_threshold_w = min(100.0, max_stock_w * 0.95)

    # CAS A : RAPL PL1/PL2 inscriptible (Intel principalement)
    if cpu_hw.get("rapl_writable"):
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

            set_cpu_boost(True)
            hw_max = get_hardware_max_freq_khz()
            apply_max_frequency(hw_max, silent=True)

            if success_rapl:
                _LAST_APPLIED_STATE.update({
                    "power_w": target_w,
                    "freq_khz": hw_max,
                    "epp": "balance_performance",
                    "boost_enabled": True,
                    "backend_used": "RAPL"
                })
                logger.info(f"⚡ [PUISSANCE INTEL RAPL] {target_w:.0f} W ({label}). Horloge libre jusqu'à {hw_max / 1_000_000:.2f} GHz.")
                return True
        except Exception as e:
            logger.warning(f"Échec RAPL ({e}), bascule sur le contrôle P-State/CPUFreq...")

    # CAS B : Processeurs AMD (Ryzen / EPYC / APU Soyo S4 Plus) ou fallback sans RAPL inscriptible
    hw_cap_applied = False
    ryzenadj_bin = cpu_hw.get("ryzenadj_bin")
    if ryzenadj_bin:
        try:
            eff_w = min(target_w, 100.0) if target_w >= 150.0 else target_w
            mw = int(eff_w * 1000)
            res = subprocess.run(
                [ryzenadj_bin, f"--stapm-limit={mw}", f"--fast-limit={mw}", f"--slow-limit={mw}"],
                capture_output=True, text=True, timeout=3.0
            )
            if res.returncode == 0:
                hw_cap_applied = True
        except Exception as ex:
            logger.debug(f"ryzenadj non applicable : {ex}")

    amd_hwmon_cap = cpu_hw.get("amd_hwmon_cap_path")
    if amd_hwmon_cap and not hw_cap_applied:
        try:
            with open(amd_hwmon_cap, "w") as f:
                f.write(f"{int(target_w * 1_000_000)}\n")
            hw_cap_applied = True
        except Exception:
            pass

    # Détermination du mode Boost AVANT la lecture de hw_max (car sous amd-pstate-epp,
    # cpufreq/boost=0 abaisse cpuinfo_max_freq à la fréquence de base 3.80 GHz au lieu de 4.97 GHz !)
    boost_on = target_w > 25.0
    set_cpu_boost(boost_on)

    hw_max = get_hardware_max_freq_khz()
    hw_min = get_hardware_min_freq_khz()
    hw_base = get_hardware_base_freq_khz(hw_max)

    # Pilotage AMD P-State / CPUFreq + EPP + Core Performance Boost (Turbo)
    if target_w >= full_power_threshold_w:
        # Régime Débridé / Pleine Puissance (ex: 45W sur Ryzen 7 255 45W, ou 253W sur i7-12700K)
        epp = "balance_performance"
        acpi_prof = "performance"
        target_freq_khz = hw_max
    elif target_w > 25.0:
        # Régime Absence Jour / Modéré (inférieur au TDP max stock mais > 25W)
        epp = "balance_power"
        acpi_prof = "balanced"
        if hw_cap_applied:
            target_freq_khz = hw_max
        else:
            span = max(10.0, full_power_threshold_w - 25.0)
            ratio = min(1.0, max(0.2, (target_w - 25.0) / span))
            target_freq_khz = int(hw_base + ratio * (hw_max - hw_base))
    else:
        # Régime Absence Nuit / Éco Silencieux (ex: 20W) -> Coupure du Turbo Boost AMD (CPB=0) !
        epp = "power"
        acpi_prof = "low-power"
        if hw_cap_applied:
            target_freq_khz = hw_base
        else:
            ratio = min(1.0, max(0.35, (target_w - 10.0) / 15.0))
            target_freq_khz = max(hw_min, int(hw_min + ratio * (hw_base - hw_min)))

    set_energy_performance_preference(epp)
    set_acpi_platform_profile(acpi_prof)
    freq_ok = apply_max_frequency(target_freq_khz, silent=True)

    _LAST_APPLIED_STATE.update({
        "power_w": target_w,
        "freq_khz": target_freq_khz,
        "epp": epp,
        "boost_enabled": boost_on,
        "backend_used": cpu_hw.get("primary_backend", "AMD P-State/CPUFreq")
    })

    boost_str = "ON" if boost_on else "OFF (Éco Nuit)"
    logger.info(
        f"⚡ [PUISSANCE {cpu_hw.get('vendor', 'CPU')}] Consigne {target_w:.0f} W ({label}) -> "
        f"Max {target_freq_khz / 1_000_000:.2f} GHz | Turbo: {boost_str} | EPP: {epp}"
        + (" | SMU RyzenAdj actif" if hw_cap_applied else "")
    )
    return freq_ok or hw_cap_applied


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
    if success_count > 0 and not silent:
        _LAST_APPLIED_STATE["freq_khz"] = target_khz
        logger.info(f"🎯 [FRÉQUENCE APPLIQUÉE] Plafond fixé à {target_khz / 1_000_000:.2f} GHz sur {success_count} coeurs.")
    return success_count > 0


def get_current_power_limit_w(cpu_hw: Optional[Dict[str, Any]] = None) -> float:
    """
    Lit la limite de puissance actuelle en Watts :
    - Sur Intel RAPL : lit constraint_0_power_limit_uw.
    - Sur AMD (sans fichier constraint_0_power_limit_uw) : retourne la consigne active mémorisée.
    """
    if (cpu_hw is None or cpu_hw.get("rapl_writable")) and PL1_PATH.exists():
        try:
            with open(PL1_PATH, "r") as f:
                return int(f.read().strip()) / 1_000_000
        except Exception:
            pass
    fallback_w = cpu_hw.get("max_power_w", 253.0) if cpu_hw else 253.0
    return float(_LAST_APPLIED_STATE.get("power_w", fallback_w))


def load_config(config_file: Path, hardware_max_khz: int, max_stock_w: float = 253.0) -> Tuple[List[Tuple[dtime, dtime, str, float, str]], int]:
    """
    Lit et parse freq.conf (planning d'absence et seuil d'inactivité).
    Retourne : (rules, idle_threshold_sec)
    """
    rules = []
    idle_threshold_sec = USER_ACTIVE_THRESHOLD_SEC
    if not config_file.exists():
        t_night_start = dtime(21, 0)
        t_night_end = dtime(7, 0)
        rules.append((t_night_start, t_night_end, "power", min(45.0, max_stock_w), "Nuit"))
        rules.append((t_night_end, t_night_start, "power", min(65.0, max_stock_w), "Jour"))
        return rules, idle_threshold_sec

    try:
        with open(config_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue

                if "=" in line:
                    key, val = [p.strip() for p in line.split("=", 1)]
                    if key in ("idle_threshold_sec", "idle_threshold", "inactivity_threshold_sec"):
                        try:
                            s_val = val.lower().replace("s", "")
                            if "m" in s_val:
                                idle_threshold_sec = int(float(s_val.replace("m", "")) * 60)
                            else:
                                idle_threshold_sec = int(s_val)
                            idle_threshold_sec = max(10, idle_threshold_sec)
                        except Exception:
                            pass
                        continue
                    if "-" in key:
                        try:
                            start_str, end_str = key.split("-")
                            start_t = parse_time_str(start_str)
                            end_t = parse_time_str(end_str)
                            rmode, rval, rlabel = parse_target_val(val, hardware_max_khz, max_stock_w=max_stock_w)
                            rules.append((start_t, end_t, rmode, rval, rlabel))
                        except Exception as ex:
                            logger.error(f"Erreur de syntaxe sur la ligne '{line}' : {ex}")
    except Exception as e:
        logger.error(f"Impossible de lire le fichier de config {config_file} : {e}")

    if not rules:
        rules.append((dtime(21, 0), dtime(7, 0), "power", min(45.0, max_stock_w), "45W"))
        rules.append((dtime(7, 0), dtime(21, 0), "power", min(65.0, max_stock_w), "65W"))

    return rules, idle_threshold_sec


def check_override(hw_max_khz: int, max_stock_w: float = 253.0) -> Optional[Dict[str, Any]]:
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
        mode, val, label = parse_target_val(target_str, hw_max_khz, max_stock_w=max_stock_w)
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
    override_info: Optional[Dict[str, Any]],
    cpu_hw: Optional[Dict[str, Any]] = None,
    idle_threshold_sec: int = USER_ACTIVE_THRESHOLD_SEC
):
    """Écrit le statut actuel dans status.json."""
    try:
        if cpu_hw is None:
            cpu_hw = detect_cpu_hardware()
        now_dt = datetime.now()
        power_w = get_current_power_limit_w(cpu_hw)
        cur_scaling_khz = get_current_scaling_max_khz()
        status_data = {
            "cpu_vendor": cpu_hw.get("vendor", "Generic"),
            "cpu_model": cpu_hw.get("model_name", "Unknown CPU"),
            "scaling_driver": cpu_hw.get("scaling_driver", "unknown"),
            "power_backend": cpu_hw.get("primary_backend", "CPUFreq"),
            "rapl_writable": cpu_hw.get("rapl_writable", False),
            "hw_max_power_w": cpu_hw.get("max_power_w", 253.0),
            "hw_max_power_source": cpu_hw.get("max_power_source", "Défaut"),
            "current_mode": current_mode,
            "current_target_label": current_label,
            "current_power_w": power_w,
            "current_scaling_max_ghz": round(cur_scaling_khz / 1_000_000, 2),
            "current_epp": _LAST_APPLIED_STATE.get("epp", "balance_performance"),
            "boost_enabled": _LAST_APPLIED_STATE.get("boost_enabled", True),
            "hw_max_ghz": round(hw_max_khz / 1_000_000, 2),
            "user_idle_sec": round(user_idle_sec, 1),
            "idle_threshold_sec": idle_threshold_sec,
            "user_is_active": user_active,
            "override_active": override_info is not None,
            "override": override_info,
            "sleep_inhibited": (override_info is not None and override_info.get("inhibit_sleep", False)),
            "last_updated_iso": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "last_updated_ts": time.time()
        }
        tmp_status = STATUS_PATH.with_suffix(".tmp")
        STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp_status, "w", encoding="utf-8") as f:
            json.dump(status_data, f, indent=2)
        tmp_status.replace(STATUS_PATH)
        try:
            os.chmod(STATUS_PATH, 0o640 if IS_ISOLATED else 0o644)
        except Exception:
            pass
    except Exception:
        pass


def has_writable_cpu_control() -> bool:
    """Vérifie si au moins une interface matérielle CPU/RAPL/ACPI est accessible en écriture."""
    candidates: List[str] = (
        glob.glob(SYSFS_CPU_FREQ_PATTERN)
        + glob.glob(SYSFS_EPP_PATTERN)
        + glob.glob(SYSFS_CPB_PATTERN)
        + glob.glob("/sys/class/hwmon/hwmon*/power1_cap")
    )
    for p in (PL1_PATH, PL2_PATH, SYSFS_GLOBAL_BOOST_PATH, SYSFS_INTEL_NO_TURBO_PATH, SYSFS_PLATFORM_PROFILE_PATH):
        candidates.append(str(p))
    return any(os.path.exists(p) and os.access(p, os.W_OK) for p in candidates)


def run_daemon():
    if os.geteuid() != 0 and not has_writable_cpu_control():
        logger.error(
            "Aucune interface sysfs CPUFreq/RAPL accessible en écriture. "
            "Vérifiez que l'utilisateur fait partie du groupe 'themeteo-power' et que "
            "prepare_cpu_power_sysfs.py a été exécuté (ExecStartPre=+)."
        )
        print("Erreur : droits d'écriture sysfs CPU/RAPL manquants.", file=sys.stderr)
        sys.exit(1)

    cpu_hw = detect_cpu_hardware()
    max_stock_w = cpu_hw.get("max_power_w", 253.0)
    _LAST_APPLIED_STATE["power_w"] = max_stock_w
    daemon_start_ts = time.time()
    running = True

    def _sig_handler(sig, frame):
        logger.info(f"Signal d'arrêt reçu, restauration de la puissance stock débridée ({max_stock_w:.0f}W)...")
        apply_power_limit(max_stock_w, "restauration stock", cpu_hw=cpu_hw)
        sys.exit(0)

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    logger.info("==============================================================================")
    logger.info("🚀 DÉMARRAGE DU DAEMON CPU (Compatible Intel & AMD — Desktop & Serveur)")
    logger.info(f"🧠 Processeur détecté : {cpu_hw['model_name']} ({cpu_hw['vendor']})")
    logger.info(f"⚙️  Pilote / Backend   : {cpu_hw['primary_backend']}")
    logger.info(f"⚡ Puissance max stock : {max_stock_w:.0f} W ({cpu_hw.get('max_power_source', 'Détectée')})")
    logger.info(f"📁 Planning d'absence : {CONFIG_PATH}")
    logger.info(f"🔥 Dérogations       : {OVERRIDE_PATH}")
    logger.info("==============================================================================")

    # Si cpufreq/boost était resté à 0 avant le démarrage du démon, on l'active brièvement
    # pour échantillonner la vraie fréquence maximale Turbo du processeur (ex: 4.97 GHz au lieu de 3.80 GHz)
    if SYSFS_GLOBAL_BOOST_PATH.exists():
        try:
            if SYSFS_GLOBAL_BOOST_PATH.read_text().strip() == "0":
                set_cpu_boost(True)
        except Exception:
            pass

    hw_max_khz = get_hardware_max_freq_khz()
    last_applied_key = ""
    last_status_write = 0.0

    while running:
        hw_max_khz = get_hardware_max_freq_khz()
        override_info = check_override(hw_max_khz, max_stock_w=max_stock_w)

        # 1. Chargement du planning et du seuil d'inactivité
        rules, idle_threshold_sec = load_config(CONFIG_PATH, hw_max_khz, max_stock_w=max_stock_w)

        # 2. Mesure adaptative de l'inactivité utilisateur (Desktop GNOME / Serveur SSH ou Headless)
        user_idle_sec = get_user_idle_seconds(daemon_start_ts=daemon_start_ts)
        user_active = user_idle_sec < idle_threshold_sec

        # 3. Arbitrage de la consigne
        if override_info is not None:
            # CAS 1 : Dérogation manuelle explicite (boost / tâche de fond) -> Pleine puissance et veille bloquée
            target_mode = override_info["mode"]
            target_val = override_info["val"]
            target_label = override_info["label"]
        elif user_active:
            # CAS 2 : Utilisateur présent au PC (ou session SSH active) -> DÉBRIDAGE SYSTÉMATIQUE
            rem_active = max(0, int(idle_threshold_sec - user_idle_sec))
            target_mode = "power"
            target_val = max_stock_w
            target_label = f"UTILISATEUR ACTIF ({max_stock_w:.0f}W Débridé - inactivité: {int(user_idle_sec)}s / seuil: {idle_threshold_sec}s, encore {rem_active}s)"
        else:
            # CAS 3 : Utilisateur absent (>= seuil d'inactivité) -> Application du planning freq.conf
            now_t = datetime.now().time()
            sched_mode, sched_val, sched_label = "power", min(65.0, max_stock_w), "65W"
            for start_t, end_t, rmode, rval, rlabel in rules:
                if is_time_in_range(start_t, end_t, now_t):
                    sched_mode, sched_val, sched_label = rmode, rval, rlabel
                    break

            target_mode = sched_mode
            target_val = sched_val
            target_label = f"PLANNING ABSENCE ({sched_label}) [inactivité: {int(user_idle_sec)}s >= {idle_threshold_sec}s]"

        target_key = f"{target_mode}_{target_val}_{'active' if user_active else 'idle'}"

        # 3. Application en cas de changement de consigne OU de dérive matérielle (post-veille S3/S0ix)
        current_actual_w = get_current_power_limit_w(cpu_hw)
        need_reapply = False
        if target_key != last_applied_key:
            need_reapply = True
        elif target_mode == "power":
            if cpu_hw.get("rapl_writable") and abs(current_actual_w - target_val) > 2.0:
                need_reapply = True
            elif not cpu_hw.get("rapl_writable"):
                expected_khz = _LAST_APPLIED_STATE.get("freq_khz", 0)
                if expected_khz > 0 and abs(get_current_scaling_max_khz() - expected_khz) > 50_000:
                    need_reapply = True

        if need_reapply:
            if target_key != last_applied_key:
                logger.info(f"🕒 Consigne : {target_label}")
            else:
                logger.info(f"⚡ [RÉALIGNEMENT MATÉRIEL] Restauration de la consigne cible ({target_label})")

            applied = False
            if target_mode == "power":
                applied = apply_power_limit(target_val, target_label, cpu_hw=cpu_hw)
            else:
                applied = apply_max_frequency(int(target_val))

            if applied:
                last_applied_key = target_key

        now_epoch = time.time()
        if now_epoch - last_status_write >= 2.0 or target_key != last_applied_key:
            write_status_file(
                target_mode, target_val, target_label, get_hardware_max_freq_khz(),
                user_idle_sec, user_active, override_info, cpu_hw=cpu_hw,
                idle_threshold_sec=idle_threshold_sec
            )
            last_status_write = now_epoch

        time.sleep(2)


if __name__ == "__main__":
    run_daemon()
