#!/usr/bin/env python3
"""
TheMeteo Telemetry Daemon — Agent léger de supervision distante (Cloudflare Worker + D1).

Fonctionnalités :
- Zéro dépendance externe (100 % bibliothèque standard Python 3).
- Priorité CPU minimale (nice 19) et empreinte mémoire négligeable.
- Cadence périodique bornée entre 5 min (300s) et 10 min (600s) lorsque le PC est allumé.
- Push immédiat sur transitions critiques (boot, pre_sleep, post_wake, sleep_aborted, manual).
- File hors-ligne persistante (outbox.json) pour rejouer les événements si le réseau/DHCP n'est pas encore prêt.
"""

import glob
import hashlib
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from command_executor import (  # noqa: E402
    REMOTE_CONTROL_VERSION,
    acquire_command_busy_lock,
    ack_command,
    check_reboot_capability,
    collect_git_info,
    execute_git_action,
    execute_reboot,
    is_other_process_busy,
    release_command_busy_lock,
)


def _resolve_path_env(env_key: str, isolated_default: Path, legacy_default: Path) -> Path:
    raw = os.environ.get(env_key, "").strip()
    if raw:
        return Path(raw)
    if os.environ.get("THEMETEO_ISOLATED") == "1" or isolated_default.exists():
        return isolated_default
    return legacy_default


DIR = Path(__file__).resolve().parent
IS_ISOLATED = os.environ.get("THEMETEO_ISOLATED") == "1"
CONFIG_PATH = _resolve_path_env("THEMETEO_TELEMETRY_CONFIG", Path("/etc/themeteo/telemetry.conf"), DIR / "telemetry.conf")
CONFIG_EXAMPLE_PATH = DIR / "telemetry.conf.example"
STATUS_PATH = _resolve_path_env("THEMETEO_TELEMETRY_STATUS_PATH", Path("/run/themeteo/telemetry/status.json"), DIR / "status.json")
OUTBOX_PATH = _resolve_path_env("THEMETEO_TELEMETRY_OUTBOX_PATH", Path("/var/lib/themeteo/telemetry/outbox.json"), DIR / "outbox.json")
SOCKET_PATH = Path(os.environ.get("THEMETEO_TELEMETRY_SOCKET", "/run/themeteo/telemetry-ipc/events.sock"))
DEFAULT_TELEMETRY_BUSY_LOCK = (
    os.environ.get("THEMETEO_TELEMETRY_BUSY_LOCK_PATH", "/run/themeteo/telemetry/busy.lock")
    if IS_ISOLATED
    else "/tmp/themeteo_busy.lock"
)
_PUSH_LOCK = threading.Lock()

MIN_HEARTBEAT_SEC = 300
MAX_HEARTBEAT_SEC = 600
MAX_OUTBOX_ITEMS = 30
MAX_RUNS_PER_PUSH = 10

# AROME calibré d'après S3 OVH Météo-France (27-28 déc. 2026), AIFS d'après D1
AROME_SCHEDULE = [
    (0, 3 + 15 / 60),   # 00z -> ~03h15 UTC
    (3, 2 + 45 / 60),   # 03z -> ~05h45 UTC
    (6, 5 + 40 / 60),   # 06z -> ~11h40 UTC
    (9, 4 + 15 / 60),   # 09z -> ~13h15 UTC
    (12, 4 + 45 / 60),  # 12z -> ~16h45 UTC
    (15, 4 + 0 / 60),   # 15z -> ~19h00 UTC
    (18, 5 + 35 / 60),  # 18z -> ~23h35 UTC
    (21, 4 + 15 / 60),  # 21z -> ~01h15 UTC
]
AIFS_SCHEDULE = [
    (0, 6 + 40 / 60),   # 00z -> ~06h40 UTC
    (6, 7 + 40 / 60),   # 06z -> ~13h40 UTC
    (12, 6 + 25 / 60),  # 12z -> ~18h25 UTC
    (18, 6 + 30 / 60),  # 18z -> ~00h30 UTC
]
ECMWF_0P1_SHORT_SCHEDULE = [
    (0, 9 + 45 / 60),
    (6, 9 + 10 / 60),
    (12, 9 + 45 / 60),
    (18, 9 + 10 / 60),
]
ECMWF_0P1_MEDIUM_SCHEDULE = [
    (0, 9 + 55 / 60),
    (6, 9 + 20 / 60),
    (12, 9 + 55 / 60),
    (18, 9 + 20 / 60),
]

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [THEMETEO-TELEMETRY] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("themeteo_telemetry")


def load_config() -> Dict[str, Any]:
    """Charge telemetry.conf (ou telemetry.conf.example en lecture seule si absent)."""
    cfg: Dict[str, Any] = {
        "api_url": "",
        "ingest_api_token": "",
        "server_id": "",
        "heartbeat_interval_sec": 300,
        "http_timeout_sec": 8.0,
        "pre_sleep_timeout_sec": 4.0,
        "net_interface": "eno1",
        "themeteo_data_dir": "/var/lib/themeteo/core/state" if IS_ISOLATED else str(DIR.parent.parent / "core" / "data"),
        "rtcwake_status_path": "/run/themeteo/rtcwake/status.json" if IS_ISOLATED else str(DIR.parent / "themeteo-rtcwake" / "status.json"),
        "frequencyconf_status_path": "/run/themeteo/freq/status.json" if IS_ISOLATED else str(DIR.parent / "frequencyconf" / "status.json"),
        "busy_lock_path": DEFAULT_TELEMETRY_BUSY_LOCK,
    }

    src_path = CONFIG_PATH if CONFIG_PATH.exists() else (CONFIG_EXAMPLE_PATH if not IS_ISOLATED else CONFIG_PATH)
    if src_path.exists():
        try:
            for raw_line in src_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                key = k.strip()
                val = v.strip().strip('"').strip("'")
                if key in ("heartbeat_interval_sec",):
                    try:
                        cfg[key] = int(float(val))
                    except ValueError:
                        pass
                elif key in ("http_timeout_sec", "pre_sleep_timeout_sec"):
                    try:
                        cfg[key] = float(val)
                    except ValueError:
                        pass
                elif key in cfg:
                    cfg[key] = val
        except Exception as e:
            logger.warning(f"Erreur lecture configuration {src_path}: {e}")

    for env_key, cfg_key in (
        ("THEMETEO_DATA_DIR", "themeteo_data_dir"),
        ("THEMETEO_RTCWAKE_STATUS_PATH", "rtcwake_status_path"),
        ("THEMETEO_FREQ_STATUS_PATH", "frequencyconf_status_path"),
        ("THEMETEO_TELEMETRY_BUSY_LOCK_PATH", "busy_lock_path"),
    ):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            cfg[cfg_key] = env_val

    hb = int(cfg.get("heartbeat_interval_sec", 300))
    cfg["heartbeat_interval_sec"] = max(MIN_HEARTBEAT_SEC, min(MAX_HEARTBEAT_SEC, hb))
    raw_url = str(cfg.get("api_url", "")).strip().rstrip("/")
    if raw_url and not raw_url.startswith(("http://", "https://")):
        raw_url = f"https://{raw_url}"
    cfg["api_url"] = raw_url
    cfg["ingest_api_token"] = str(cfg.get("ingest_api_token", "")).strip()
    if not cfg.get("server_id"):
        cfg["server_id"] = socket.gethostname() or "themeteo-home"
    return cfg


def _atomic_write_json(path: Path, data: Any, mode: int = 0o644) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
        tmp.replace(path)
        try:
            os.chmod(path, mode)
        except Exception:
            pass
    except Exception:
        pass


def _read_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def _is_pid_alive(pid: int) -> bool:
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
        return Path(f"/proc/{pid}").exists()


def _get_uptime_seconds() -> Optional[float]:
    try:
        raw = Path("/proc/uptime").read_text(encoding="utf-8").split()
        return round(float(raw[0]), 1)
    except Exception:
        return None


def _configured_external_lock_paths(primary: Path) -> List[Path]:
    paths: List[Path] = []
    raw = os.environ.get("THEMETEO_BUSY_LOCK_PATHS", "").strip()
    if raw:
        for item in raw.split(":"):
            p = item.strip()
            if p:
                cand = Path(p)
                if cand not in paths:
                    paths.append(cand)
    if primary not in paths:
        paths.append(primary)
    return paths


def _read_single_busy_lock(lock_path: Path) -> Dict[str, Any]:
    if not lock_path.exists():
        return {"active": False, "pid": None, "stage": None, "age_sec": None}
    try:
        lines = lock_path.read_text(encoding="utf-8").splitlines()
        if not lines:
            return {"active": False, "pid": None, "stage": None, "age_sec": None}
        pid = int(lines[0].strip())
        if not _is_pid_alive(pid):
            return {"active": False, "pid": pid, "stage": None, "age_sec": None}
        meta = json.loads(lines[1]) if len(lines) > 1 else {}
        ts = meta.get("ts")
        age = round(max(0.0, time.time() - float(ts)), 1) if ts else None
        return {
            "active": True,
            "pid": pid,
            "stage": meta.get("stage", "active"),
            "age_sec": age,
        }
    except Exception:
        return {"active": False, "pid": None, "stage": None, "age_sec": None}


def _read_busy_lock(lock_path: Path) -> Dict[str, Any]:
    for cand in _configured_external_lock_paths(lock_path):
        info = _read_single_busy_lock(cand)
        if info.get("active"):
            return info
    return {"active": False, "pid": None, "stage": None, "age_sec": None}


def _read_proc_stat_totals() -> Optional[Tuple[int, int]]:
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            first = f.readline()
        if not first.startswith("cpu "):
            return None
        parts = [int(x) for x in first.split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
        return total, idle
    except Exception:
        return None


def _read_rapl_energy_uj() -> Optional[int]:
    p = Path("/sys/class/powercap/intel-rapl:0/energy_uj")
    try:
        if p.exists():
            return int(p.read_text(encoding="utf-8").strip())
    except Exception:
        pass
    return None


def _read_net_bytes(iface: str) -> Optional[Tuple[int, int]]:
    base = Path(f"/sys/class/net/{iface}")
    try:
        rx_b = int((base / "statistics/rx_bytes").read_text(encoding="utf-8").strip())
        tx_b = int((base / "statistics/tx_bytes").read_text(encoding="utf-8").strip())
        return rx_b, tx_b
    except Exception:
        return None


def _sample_cpu_power_and_net(
    sample_sec: float = 0.35,
    preferred_iface: str = "eno1",
) -> Tuple[Optional[float], Optional[float], Dict[str, Any]]:
    iface = _resolve_net_interface(preferred_iface)
    stat1 = _read_proc_stat_totals()
    e1 = _read_rapl_energy_uj()
    net1 = _read_net_bytes(iface)
    t1 = _clock_boottime()
    time.sleep(sample_sec)
    t2 = _clock_boottime()
    stat2 = _read_proc_stat_totals()
    e2 = _read_rapl_energy_uj()
    net2 = _read_net_bytes(iface)

    cpu_pct: Optional[float] = None
    if stat1 and stat2:
        dt_total = stat2[0] - stat1[0]
        dt_idle = stat2[1] - stat1[1]
        if dt_total > 0:
            cpu_pct = round(max(0.0, min(100.0, (1.0 - (dt_idle / dt_total)) * 100.0)), 1)

    actual_power_w: Optional[float] = None
    dt_sec = t2 - t1
    if e1 is not None and e2 is not None and dt_sec > 0.05 and e2 >= e1:
        actual_power_w = round(((e2 - e1) / 1_000_000.0) / dt_sec, 1)

    base = Path(f"/sys/class/net/{iface}")
    operstate = "unknown"
    try:
        if (base / "operstate").exists():
            operstate = (base / "operstate").read_text(encoding="utf-8").strip()
    except Exception:
        pass

    rx_mbps: Optional[float] = None
    tx_mbps: Optional[float] = None
    if net1 and net2 and dt_sec > 0.05 and net2[0] >= net1[0] and net2[1] >= net1[1]:
        rx_mbps = round(((net2[0] - net1[0]) * 8.0) / (dt_sec * 1_000_000.0), 2)
        tx_mbps = round(((net2[1] - net1[1]) * 8.0) / (dt_sec * 1_000_000.0), 2)

    net_info: Dict[str, Any] = {
        "interface": iface,
        "operstate": operstate,
        "rx_bytes": net2[0] if net2 else None,
        "tx_bytes": net2[1] if net2 else None,
        "rx_mbps": rx_mbps,
        "tx_mbps": tx_mbps,
    }
    return cpu_pct, actual_power_w, net_info


def _collect_cpu_freqs_and_load() -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "cpu_cores": os.cpu_count(),
        "load_1m": None,
        "load_5m": None,
        "load_15m": None,
        "cpu_freq_avg_ghz": None,
        "cpu_freq_max_ghz": None,
    }
    try:
        la = Path("/proc/loadavg").read_text(encoding="utf-8").split()
        out["load_1m"] = round(float(la[0]), 2)
        out["load_5m"] = round(float(la[1]), 2)
        out["load_15m"] = round(float(la[2]), 2)
    except Exception:
        pass

    freqs_khz: List[int] = []
    for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"):
        try:
            freqs_khz.append(int(Path(p).read_text(encoding="utf-8").strip()))
        except Exception:
            pass
    if freqs_khz:
        out["cpu_freq_avg_ghz"] = round((sum(freqs_khz) / len(freqs_khz)) / 1_000_000.0, 2)
        out["cpu_freq_max_ghz"] = round(max(freqs_khz) / 1_000_000.0, 2)
    return out


def _collect_temperatures() -> Dict[str, Optional[float]]:
    cpu_candidates: List[Tuple[int, float, float]] = []
    nvme_temps: List[float] = []

    for hwmon in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        hw_path = Path(hwmon)
        try:
            name = (hw_path / "name").read_text(encoding="utf-8").strip().lower()
        except Exception:
            name = ""

        for inp in sorted(glob.glob(f"{hwmon}/temp*_input")):
            inp_path = Path(inp)
            try:
                raw_val = int(inp_path.read_text(encoding="utf-8").strip())
                temp_c = round(raw_val / 1000.0, 1)
                if not (5.0 <= temp_c <= 125.0):
                    continue
            except Exception:
                continue

            lbl_path = Path(str(inp_path).replace("_input", "_label"))
            label = ""
            try:
                if lbl_path.exists():
                    label = lbl_path.read_text(encoding="utf-8").strip().lower()
            except Exception:
                pass

            if "nvme" in name:
                nvme_temps.append(temp_c)
            elif name in ("k10temp", "zenpower"):
                prio = 0 if ("tctl" in label or "tdie" in label) else 1
                cpu_candidates.append((prio, -temp_c, temp_c))
            elif name == "coretemp":
                prio = 0 if "package" in label else 1
                cpu_candidates.append((prio, -temp_c, temp_c))
            elif "x86_pkg_temp" in name:
                cpu_candidates.append((2, -temp_c, temp_c))
            elif "acpitz" in name:
                cpu_candidates.append((4, -temp_c, temp_c))

    cpu_temp = min(cpu_candidates, key=lambda x: (x[0], x[1]))[2] if cpu_candidates else None
    nvme_temp = round(max(nvme_temps), 1) if nvme_temps else None
    return {"cpu_temp_c": cpu_temp, "nvme_temp_c": nvme_temp}


def _collect_memory_and_storage() -> Dict[str, Any]:
    mem: Dict[str, Any] = {
        "ram_total_gb": None,
        "ram_used_gb": None,
        "ram_available_gb": None,
        "ram_percent": None,
        "swap_total_gb": None,
        "swap_used_gb": None,
        "tmpfs_path": "/tmp/themeteo_ram",
        "tmpfs_total_gb": None,
        "tmpfs_used_gb": None,
        "tmpfs_themeteo_mb": None,
        "disk_total_gb": None,
        "disk_used_gb": None,
        "disk_percent": None,
    }
    try:
        info: Dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, rest = line.split(":", 1)
                num = rest.strip().split()[0]
                info[k] = int(num) * 1024
        tot = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        if tot > 0:
            used = max(0, tot - avail)
            mem["ram_total_gb"] = round(tot / (1024 ** 3), 2)
            mem["ram_available_gb"] = round(avail / (1024 ** 3), 2)
            mem["ram_used_gb"] = round(used / (1024 ** 3), 2)
            mem["ram_percent"] = round((used / tot) * 100.0, 1)
        sw_tot = info.get("SwapTotal", 0)
        sw_free = info.get("SwapFree", 0)
        mem["swap_total_gb"] = round(sw_tot / (1024 ** 3), 2)
        mem["swap_used_gb"] = round(max(0, sw_tot - sw_free) / (1024 ** 3), 2)
    except Exception:
        pass

    ram_dir = Path(os.environ.get("THEMETEO_RAM_DIR", "/tmp/themeteo_ram"))
    probe_dir = ram_dir if ram_dir.exists() else Path("/tmp")
    mem["tmpfs_path"] = str(ram_dir)
    try:
        du = shutil.disk_usage(probe_dir)
        mem["tmpfs_total_gb"] = round(du.total / (1024 ** 3), 2)
        mem["tmpfs_used_gb"] = round(du.used / (1024 ** 3), 2)
    except Exception:
        pass

    if ram_dir.exists():
        try:
            total_bytes = 0
            for root, _dirs, files in os.walk(ram_dir):
                for fn in files:
                    try:
                        total_bytes += (Path(root) / fn).stat().st_size
                    except Exception:
                        pass
            mem["tmpfs_themeteo_mb"] = round(total_bytes / (1024 ** 2), 1)
        except Exception:
            pass
    else:
        mem["tmpfs_themeteo_mb"] = 0.0

    try:
        disk_du = shutil.disk_usage(DIR.parent)
        mem["disk_total_gb"] = round(disk_du.total / (1024 ** 3), 1)
        mem["disk_used_gb"] = round(disk_du.used / (1024 ** 3), 1)
        if disk_du.total > 0:
            mem["disk_percent"] = round((disk_du.used / disk_du.total) * 100.0, 1)
    except Exception:
        pass

    return mem


def _resolve_net_interface(preferred: str) -> str:
    sys_net = Path("/sys/class/net")
    if preferred and (sys_net / preferred).exists():
        return preferred
    try:
        for line in Path("/proc/net/route").read_text(encoding="utf-8").splitlines()[1:]:
            cols = line.split()
            if len(cols) >= 2 and cols[1] == "00000000" and (sys_net / cols[0]).exists():
                return cols[0]
    except Exception:
        pass
    try:
        for p in sorted(sys_net.iterdir()):
            if p.name != "lo":
                return p.name
    except Exception:
        pass
    return preferred or "eno1"


def _next_expected_run(
    schedule: List[Tuple[int, float]],
    now_utc: datetime,
    latest_run: Optional[str] = None,
) -> Dict[str, Any]:
    candidates: List[Tuple[datetime, str]] = []
    for day_offset in (-1, 0, 1):
        base_day = (now_utc + timedelta(days=day_offset)).replace(hour=0, minute=0, second=0, microsecond=0)
        for run_h, delay_h in schedule:
            avail_dt = base_day + timedelta(hours=run_h + delay_h)
            run_dt = base_day + timedelta(hours=run_h)
            run_iso = run_dt.strftime("%Y-%m-%dT%H:00:00Z")
            if latest_run and run_iso <= latest_run:
                continue
            if avail_dt > now_utc:
                candidates.append((avail_dt, run_iso))
    candidates.sort(key=lambda x: x[0])
    if not candidates:
        return {"run": None, "expected_utc": None, "eta_sec": None}
    avail_dt, run_iso = candidates[0]
    return {
        "run": run_iso,
        "expected_utc": avail_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "eta_sec": max(0, int((avail_dt - now_utc).total_seconds())),
    }


def _parse_local_dt_to_ts(local_str: Optional[str]) -> Optional[int]:
    if not local_str:
        return None
    try:
        dt = datetime.strptime(local_str.strip(), "%Y-%m-%d %H:%M:%S")
        return int(dt.timestamp())
    except Exception:
        return None


def _find_extended_parsed_at(st: Dict[str, Any], recent_runs: List[Dict[str, Any]]) -> Optional[str]:
    candidates: List[Dict[str, Any]] = []
    if isinstance(st.get("last_run_report"), dict):
        candidates.append(st["last_run_report"])
    candidates.extend(reversed(recent_runs))
    for run in candidates:
        if run.get("status") != "SUCCESS":
            continue
        for step in run.get("steps") or []:
            if step.get("name") == "Upload R2 Prévision Étendue" and step.get("status") == "COMPLETED":
                if run.get("finished_utc"):
                    return run["finished_utc"]

    ifs_latest = st.get("ifs_latest_run")
    if ifs_latest and ifs_latest == st.get("ifs_medium_0p1_latest_run") and st.get("ifs_medium_0p1_parsed_at_utc"):
        return st.get("ifs_medium_0p1_parsed_at_utc")
    if ifs_latest and st.get("ifs_med_parsed_run") == ifs_latest and st.get("ifs_med_parsed_at_utc"):
        return st.get("ifs_med_parsed_at_utc")
    return st.get("last_success_utc")


def _collect_weather_models(data_dir: Path, recent_runs: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    state_file = data_dir / ".pipeline_state.json"
    st = _read_json_safe(state_file) or {}
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    recent_runs = recent_runs or []

    arome_latest = st.get("arome_latest_run")
    ifs_short_latest = st.get("ifs_0p1_latest_run") or st.get("ifs_short_latest_run")
    ifs_med_latest = st.get("ifs_medium_0p1_latest_run")
    aifs_latest = st.get("aifs_latest_run")
    ext_latest = st.get("ifs_latest_run")

    models = {
        "arome": {
            "label": "AROME 0.025° (France)",
            "latest_run": arome_latest,
            "parsed_run": st.get("arome_parsed_run"),
            "parsed_at_utc": st.get("arome_parsed_at_utc"),
            "next_expected": _next_expected_run(AROME_SCHEDULE, now_utc, latest_run=arome_latest),
        },
        "ifs_short_0p1": {
            "label": "IFS Court Terme 0.1° / 0.25°",
            "latest_run": ifs_short_latest,
            "parsed_run": st.get("ifs_0p1_parsed_run") or st.get("ifs_short_parsed_run"),
            "parsed_at_utc": st.get("ifs_0p1_parsed_at_utc") or st.get("ifs_short_parsed_at_utc"),
            "next_expected": _next_expected_run(ECMWF_0P1_SHORT_SCHEDULE, now_utc, latest_run=ifs_short_latest),
        },
        "ifs_medium_0p1": {
            "label": "IFS Moyen Terme 0.1°",
            "latest_run": ifs_med_latest,
            "parsed_run": st.get("ifs_medium_0p1_parsed_run"),
            "parsed_at_utc": st.get("ifs_medium_0p1_parsed_at_utc"),
            "next_expected": _next_expected_run(ECMWF_0P1_MEDIUM_SCHEDULE, now_utc, latest_run=ifs_med_latest),
        },
        "aifs": {
            "label": "AIFS Long Terme 0.25°",
            "latest_run": aifs_latest,
            "parsed_run": st.get("aifs_parsed_run"),
            "parsed_at_utc": st.get("aifs_parsed_at_utc"),
            "next_expected": _next_expected_run(AIFS_SCHEDULE, now_utc, latest_run=aifs_latest),
        },
        "extended": {
            "label": "Global Extended (Moyen + Long)",
            "latest_run": ext_latest,
            "parsed_run": ext_latest or st.get("ifs_med_parsed_run"),
            "parsed_at_utc": _find_extended_parsed_at(st, recent_runs),
            "next_expected": _next_expected_run(ECMWF_0P1_MEDIUM_SCHEDULE, now_utc, latest_run=ext_latest),
        },
    }

    return {
        "last_success_utc": st.get("last_success_utc"),
        "last_status": st.get("last_status"),
        "last_error": st.get("last_error"),
        "last_error_utc": st.get("last_error_utc"),
        "last_run_report": st.get("last_run_report"),
        "models": models,
    }


def _collect_recent_runs(data_dir: Path, limit: int = MAX_RUNS_PER_PUSH) -> List[Dict[str, Any]]:
    history_path = data_dir / ".pipeline_runs_history.jsonl"
    runs: List[Dict[str, Any]] = []
    if not history_path.exists():
        return runs
    try:
        lines = [ln for ln in history_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        for ln in lines[-limit:]:
            try:
                runs.append(json.loads(ln))
            except Exception:
                pass
    except Exception:
        pass
    return runs


def _collect_error_logs(data_dir: Path, limit: int = 20) -> List[Dict[str, Any]]:
    logs: List[Dict[str, Any]] = []
    try:
        jcmd = ["journalctl"]
        if not IS_ISOLATED:
            jcmd.append("--user")
        jcmd.extend([
            "-u", "themeteo.service",
            "-u", "themeteo-rtcwake.service",
            "-u", "themeteo-telemetry.service",
        ])
        if IS_ISOLATED:
            jcmd.extend([
                "-u", "cpu-frequency.service",
                "-u", "themeteo-updater.service",
            ])
        jcmd.extend([
            "-p", "warning",
            "-n", str(limit),
            "--no-pager",
            "-o", "json",
        ])
        res = subprocess.run(
            jcmd,
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if res.returncode == 0 and res.stdout:
            for line in res.stdout.splitlines():
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                    rt_us = int(entry.get("__REALTIME_TIMESTAMP", 0))
                    ts = int(rt_us / 1_000_000) if rt_us > 0 else int(time.time())
                    prio = int(entry.get("PRIORITY", 4))
                    level = "ERROR" if prio <= 3 else "WARNING"
                    unit = entry.get("_SYSTEMD_USER_UNIT") or ""
                    if not unit or unit == "init.scope":
                        unit = (
                            entry.get("USER_UNIT")
                            or entry.get("_SYSTEMD_UNIT")
                            or entry.get("SYSLOG_IDENTIFIER")
                            or "themeteo"
                        )
                    msg = str(entry.get("MESSAGE", "")).strip()
                    if not msg:
                        continue
                    if any(k in msg for k in ("Failed with result", "oom-kill", "terminated abnormally", "Main process exited")):
                        level = "ERROR"
                    msg = msg[:500]
                    lid = hashlib.sha1(f"{ts}:{unit}:{msg}".encode("utf-8")).hexdigest()[:16]
                    logs.append(
                        {
                            "log_id": lid,
                            "ts": ts,
                            "ts_utc": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "level": level,
                            "source": unit,
                            "message": msg,
                        }
                    )
                except Exception:
                    continue
    except Exception:
        pass

    st = _read_json_safe(data_dir / ".pipeline_state.json") or {}
    last_err = st.get("last_error")
    last_err_utc = st.get("last_error_utc")
    if last_err and last_err_utc:
        try:
            dt = datetime.strptime(last_err_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            ts = int(dt.timestamp())
            msg = str(last_err)[:500]
            lid = hashlib.sha1(f"{ts}:pipeline_state:{msg}".encode("utf-8")).hexdigest()[:16]
            if not any(x["log_id"] == lid for x in logs):
                logs.append(
                    {
                        "log_id": lid,
                        "ts": ts,
                        "ts_utc": last_err_utc,
                        "level": "ERROR",
                        "source": "pipeline_orchestrator",
                        "message": msg,
                    }
                )
        except Exception:
            pass

    logs.sort(key=lambda x: x["ts"], reverse=True)
    return logs[:limit]


def collect_snapshot(
    cfg: Optional[Dict[str, Any]] = None,
    event_type: str = "heartbeat",
    extra: Optional[Dict[str, Any]] = None,
    sample_sec: float = 0.35,
) -> Dict[str, Any]:
    """Collecte un snapshot complet 100 % réel de l'état serveur, matériel, veille et météo."""
    if cfg is None:
        cfg = load_config()
    extra = extra or {}

    now_ts = int(time.time())
    now_utc = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    data_dir = Path(cfg["themeteo_data_dir"])
    rtcwake_st = _read_json_safe(Path(cfg["rtcwake_status_path"])) or {}
    freq_st = _read_json_safe(Path(cfg["frequencyconf_status_path"])) or {}
    lock_info = _read_busy_lock(Path(cfg["busy_lock_path"]))

    cpu_pct, actual_power_w, net = _sample_cpu_power_and_net(
        sample_sec=sample_sec,
        preferred_iface=cfg.get("net_interface", "eno1"),
    )
    cpu_extra = _collect_cpu_freqs_and_load()
    temps = _collect_temperatures()
    if (
        event_type in ("post_wake", "sleep_aborted")
        and temps.get("cpu_temp_c") is not None
        and temps["cpu_temp_c"] < 19.0
        and temps.get("nvme_temp_c") is not None
        and temps["nvme_temp_c"] > 35.0
    ):
        time.sleep(0.2)
        temps = _collect_temperatures()

    mem = _collect_memory_and_storage()
    recent_runs = _collect_recent_runs(data_dir)
    weather = _collect_weather_models(data_dir, recent_runs=recent_runs)
    error_logs = _collect_error_logs(data_dir)
    git_info = collect_git_info(DIR.parent.parent)

    pipeline_active = bool(lock_info.get("active") or rtcwake_st.get("pipeline_is_active"))
    if event_type == "pre_sleep":
        status = "SLEEPING"
    elif pipeline_active:
        status = "RUNNING"
    else:
        status = "ONLINE"

    planned_wake_ts: Optional[int] = None
    if extra.get("wake_target_ts") is not None:
        try:
            planned_wake_ts = int(extra["wake_target_ts"])
        except Exception:
            planned_wake_ts = None
    elif rtcwake_st.get("wake_target_local"):
        planned_wake_ts = _parse_local_dt_to_ts(rtcwake_st.get("wake_target_local"))

    if status != "SLEEPING" and planned_wake_ts is not None and planned_wake_ts < (now_ts - 60):
        planned_wake_ts = None

    planned_wake_utc = (
        datetime.fromtimestamp(planned_wake_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if planned_wake_ts
        else None
    )

    if event_type in ("post_wake", "sleep_aborted", "boot") or status == "RUNNING":
        is_snooze = False
        can_sleep_now = False
    else:
        is_snooze = bool(extra.get("is_snooze") if "is_snooze" in extra else rtcwake_st.get("is_snooze", False))
        can_sleep_now = rtcwake_st.get("can_sleep_now")

    if event_type == "pre_sleep":
        sleep_reason = extra.get("reason") or ("snooze" if is_snooze else "post_run")
    else:
        sleep_reason = extra.get("reason")

    sleep_info = {
        "sleep_hw_mode": extra.get("sleep_hw_mode") or rtcwake_st.get("sleep_hw_mode"),
        "sleep_hw_label": extra.get("sleep_hw_label") or rtcwake_st.get("sleep_hw_label"),
        "s3_supported": rtcwake_st.get("s3_supported"),
        "is_snooze": is_snooze,
        "can_sleep_now": can_sleep_now,
        "block_reason": rtcwake_st.get("block_reason"),
        "human_presence_detected": rtcwake_st.get("human_presence_detected"),
        "user_idle_seconds": rtcwake_st.get("user_idle_seconds"),
        "idle_threshold_seconds": rtcwake_st.get("idle_threshold_seconds"),
        "env_mode": rtcwake_st.get("env_mode"),
        "env_label": rtcwake_st.get("env_label"),
        "themeteo_service_active": rtcwake_st.get("themeteo_service_active"),
        "themeteo_service_status": rtcwake_st.get("themeteo_service_status"),
        "pipeline_status": rtcwake_st.get("pipeline_status"),
        "next_run_expected_utc": extra.get("next_run_expected_utc") or rtcwake_st.get("next_run_expected_utc"),
        "next_run_label": extra.get("next_run_label") or rtcwake_st.get("next_run_label"),
        "planned_wake_ts": planned_wake_ts,
        "planned_wake_utc": planned_wake_utc,
        "consecutive_failures": rtcwake_st.get("consecutive_failures", 0),
        "actual_sleep_sec": extra.get("actual_sleep_sec"),
        "reason": sleep_reason,
    }

    hardware = {
        "cpu_vendor": freq_st.get("cpu_vendor"),
        "cpu_model": freq_st.get("cpu_model"),
        "power_backend": freq_st.get("power_backend"),
        "cpu_percent": cpu_pct,
        "cpu_cores": cpu_extra["cpu_cores"],
        "load_1m": cpu_extra["load_1m"],
        "load_5m": cpu_extra["load_5m"],
        "load_15m": cpu_extra["load_15m"],
        "cpu_freq_avg_ghz": cpu_extra["cpu_freq_avg_ghz"],
        "cpu_freq_max_ghz": cpu_extra["cpu_freq_max_ghz"],
        "current_scaling_max_ghz": freq_st.get("current_scaling_max_ghz"),
        "hw_max_ghz": freq_st.get("hw_max_ghz"),
        "power_limit_w": freq_st.get("current_power_w"),
        "hw_max_power_w": freq_st.get("hw_max_power_w"),
        "actual_power_w": actual_power_w,
        "power_profile_mode": freq_st.get("current_mode"),
        "power_profile_label": freq_st.get("current_target_label"),
        "boost_enabled": freq_st.get("boost_enabled"),
        "override_active": freq_st.get("override_active"),
        "sleep_inhibited": freq_st.get("sleep_inhibited"),
        "cpu_temp_c": temps["cpu_temp_c"],
        "nvme_temp_c": temps["nvme_temp_c"],
        **mem,
        "network": net,
    }

    return {
        "server_id": cfg["server_id"],
        "timestamp_unix": now_ts,
        "timestamp_utc": now_utc,
        "event_type": event_type,
        "status": status,
        "uptime_sec": _get_uptime_seconds(),
        "busy_lock": lock_info,
        "sleep": sleep_info,
        "hardware": hardware,
        "weather": weather,
        "git": git_info,
        "capabilities": {
            "remote_control_version": REMOTE_CONTROL_VERSION,
            "reboot_nopasswd": check_reboot_capability(),
            "git_available": bool(git_info.get("available")),
        },
        "recent_runs": recent_runs,
        "error_logs": error_logs,
    }


def _load_outbox() -> List[Dict[str, Any]]:
    data = _read_json_safe(OUTBOX_PATH)
    if isinstance(data, list):
        return data
    return []


def _save_outbox(items: List[Dict[str, Any]]) -> None:
    _atomic_write_json(OUTBOX_PATH, items[-MAX_OUTBOX_ITEMS:], mode=0o600)


def _post_json(url: str, token: str, payload: Any, timeout_sec: float) -> Tuple[bool, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "TheMeteo-Telemetry/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            resp_body = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                return True, resp_body
            return False, f"HTTP {resp.status}: {resp_body[:200]}"
    except urllib.error.HTTPError as e:
        err_txt = e.read().decode("utf-8", errors="replace")[:200]
        return False, f"HTTP {e.code}: {err_txt}"
    except Exception as e:
        return False, str(e)


def push_event_detailed(
    event_type: str = "heartbeat",
    extra: Optional[Dict[str, Any]] = None,
    timeout_sec: Optional[float] = None,
    sample_sec: float = 0.25,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Collecte un snapshot, le pousse vers Cloudflare Worker et retourne (ok, raw_msg, parsed_json).
    """
    with _PUSH_LOCK:
        cfg = load_config()
        snapshot = collect_snapshot(cfg=cfg, event_type=event_type, extra=extra, sample_sec=sample_sec)
        _atomic_write_json(STATUS_PATH, snapshot, mode=0o640 if IS_ISOLATED else 0o644)

        api_url = cfg["api_url"]
        token = cfg["ingest_api_token"]
        if not api_url or not token:
            return False, "not_configured", {}

        ingest_url = f"{api_url}/api/ingest"
        eff_timeout = timeout_sec if timeout_sec is not None else (
            cfg["pre_sleep_timeout_sec"] if event_type == "pre_sleep" else cfg["http_timeout_sec"]
        )

        outbox = _load_outbox()
        if outbox:
            batch = outbox + [snapshot]
            ok, msg = _post_json(ingest_url, token, {"batch": batch}, eff_timeout)
            if ok:
                _save_outbox([])
                try:
                    return True, msg, json.loads(msg) if msg else {}
                except Exception:
                    return True, msg, {}
        else:
            ok, msg = _post_json(ingest_url, token, snapshot, eff_timeout)
            if ok:
                try:
                    return True, msg, json.loads(msg) if msg else {}
                except Exception:
                    return True, msg, {}

        if event_type in ("pre_sleep", "post_wake", "sleep_aborted", "boot"):
            outbox.append(snapshot)
            _save_outbox(outbox)

        return False, msg, {}


def push_event(
    event_type: str = "heartbeat",
    extra: Optional[Dict[str, Any]] = None,
    timeout_sec: Optional[float] = None,
    sample_sec: float = 0.25,
) -> Tuple[bool, str]:
    """
    Collecte un snapshot et le pousse vers Cloudflare Worker.
    Utilisable directement par rtcwake_daemon.py et par le CLI.
    """
    ok, msg, _ = push_event_detailed(
        event_type=event_type,
        extra=extra,
        timeout_sec=timeout_sec,
        sample_sec=sample_sec,
    )
    return ok, msg


def poll_pending_command(cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    api_url = cfg["api_url"]
    token = cfg["ingest_api_token"]
    if not api_url or not token:
        return None
    url = f"{api_url}/api/commands/poll?server_id={cfg['server_id']}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "TheMeteo-Telemetry/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=cfg["http_timeout_sec"]) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data.get("pending_command")
    except Exception:
        return None


def process_pending_command(
    cmd: Optional[Dict[str, Any]],
    cfg: Dict[str, Any],
    repo_dir: Optional[Path] = None,
    ack_fn: Optional[Callable[..., Tuple[bool, int, Dict[str, Any]]]] = None,
    reboot_runner: Optional[Callable[[], Tuple[int, str]]] = None,
    healthcheck_fn: Optional[Callable[[], Tuple[bool, str]]] = None,
    service_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    healthcheck_wait_sec: float = 3.5,
) -> Tuple[str, bool]:
    """
    Traite une commande distante en respectant /tmp/themeteo_busy.lock.
    Retourne (status_traitement, should_restart_self) où status_traitement vaut
    'NONE', 'DEFERRED', 'EXECUTED' ou 'FAILED'.
    """
    if not cmd or not isinstance(cmd, dict) or not cmd.get("cmd_id"):
        return "NONE", False

    lock_path = Path(cfg["busy_lock_path"])
    action = str(cmd.get("action") or "")
    force = bool(cmd.get("force"))
    cmd_id = str(cmd["cmd_id"])
    ack = ack_fn or ack_command

    busy, stage = is_other_process_busy(lock_path)
    if busy and not (action == "REBOOT" and force):
        if cmd.get("status") != "DEFERRED":
            ack(
                cfg["api_url"],
                cfg["ingest_api_token"],
                cfg["server_id"],
                cmd_id,
                "DEFERRED",
                result_message=f"Calcul météo en cours ({stage}) — exécution différée dès la fin du run.",
            )
        return "DEFERRED", False

    acquired = acquire_command_busy_lock(lock_path, stage=f"remote_{action.lower()}")
    if not acquired and not (action == "REBOOT" and force):
        return "DEFERRED", False

    try:
        if action == "REBOOT":
            ok, msg = execute_reboot(cmd, cfg, ack_fn=ack, reboot_runner=reboot_runner)
            return ("EXECUTED" if ok else "FAILED"), False
        elif action in ("GIT_PULL", "GIT_ROLLBACK"):
            ok, restart_self, msg = execute_git_action(
                cmd,
                cfg,
                repo_dir=repo_dir or DIR.parent.parent,
                ack_fn=ack,
                healthcheck_fn=healthcheck_fn,
                service_runner=service_runner,
                healthcheck_wait_sec=healthcheck_wait_sec,
            )
            return ("EXECUTED" if ok else "FAILED"), restart_self
        else:
            ack(
                cfg["api_url"],
                cfg["ingest_api_token"],
                cfg["server_id"],
                cmd_id,
                "FAILED",
                result_message=f"Action inconnue : {action}",
            )
            return "FAILED", False
    finally:
        if action != "REBOOT":
            release_command_busy_lock(lock_path)


def flush_outbox_only(cfg: Dict[str, Any]) -> bool:
    outbox = _load_outbox()
    if not outbox or not cfg["api_url"] or not cfg["ingest_api_token"]:
        return False
    ok, _ = _post_json(f"{cfg['api_url']}/api/ingest", cfg["ingest_api_token"], {"batch": outbox}, cfg["http_timeout_sec"])
    if ok:
        _save_outbox([])
    return ok


def _clock_boottime() -> float:
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except Exception:
        return time.monotonic()


_ALLOWED_IPC_EVENTS = {
    "pre_sleep",
    "post_wake",
    "sleep_aborted",
    "manual",
    "boot",
    "heartbeat",
    "command_done",
}


def _handle_ipc_client(conn: socket.socket) -> None:
    try:
        conn.settimeout(5.0)
        chunks = []
        while True:
            buf = conn.recv(8192)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf or sum(len(c) for c in chunks) > 32768:
                break
        raw = b"".join(chunks).decode("utf-8", errors="ignore").strip()
        if not raw:
            return
        req = json.loads(raw)
        if not isinstance(req, dict):
            conn.sendall(b'{"ok":false,"error":"invalid_payload"}\n')
            return
        cmd = str(req.get("cmd") or "")
        if cmd == "status":
            snap = _read_json_safe(STATUS_PATH)
            if snap is None:
                snap = collect_snapshot(event_type="ipc_status", sample_sec=0.1)
            conn.sendall((json.dumps({"ok": True, "snapshot": snap}, ensure_ascii=False) + "\n").encode("utf-8"))
        elif cmd == "push_event":
            ev = str(req.get("event_type") or "manual")
            if ev not in _ALLOWED_IPC_EVENTS:
                conn.sendall(b'{"ok":false,"error":"invalid_event_type"}\n')
                return
            extra = req.get("extra") if isinstance(req.get("extra"), dict) else {}
            tout = req.get("timeout_sec")
            eff_tout = float(tout) if isinstance(tout, (int, float)) else None
            ok, msg, _ = push_event_detailed(
                event_type=ev,
                extra=extra,
                timeout_sec=eff_tout,
                sample_sec=0.15,
            )
            conn.sendall((json.dumps({"ok": bool(ok), "msg": msg[:500]}, ensure_ascii=False) + "\n").encode("utf-8"))
        else:
            conn.sendall(b'{"ok":false,"error":"unknown_command"}\n')
    except Exception as exc:
        try:
            conn.sendall((json.dumps({"ok": False, "error": str(exc)[:200]}) + "\n").encode("utf-8"))
        except OSError:
            pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _start_ipc_server(sock_path: Path, stop_event: threading.Event) -> Optional[threading.Thread]:
    """Démarre le serveur Unix socket local (0660) pour rtcwake et themeteo-telemetry CLI."""
    try:
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        if sock_path.exists():
            sock_path.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        os.chmod(sock_path, 0o660)
        srv.listen(8)
        srv.settimeout(0.5)
    except OSError as exc:
        logger.warning(f"⚠️ Impossible de créer le socket IPC {sock_path} : {exc}")
        return None

    def _serve() -> None:
        try:
            while not stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                t = threading.Thread(target=_handle_ipc_client, args=(conn,), daemon=True)
                t.start()
        finally:
            try:
                srv.close()
            except OSError:
                pass
            try:
                sock_path.unlink(missing_ok=True)
            except OSError:
                pass

    thread = threading.Thread(target=_serve, name="telemetry-ipc", daemon=True)
    thread.start()
    return thread


def run_daemon() -> None:
    try:
        os.nice(19)
    except Exception:
        pass

    cfg = load_config()
    logger.info("==============================================================================")
    logger.info("📡 THEMETEO TELEMETRY DAEMON DÉMARRÉ")
    logger.info(f"🆔 Serveur           : {cfg['server_id']}")
    logger.info(f"⏱️  Cadence éveillée  : {cfg['heartbeat_interval_sec']}s (min 300s / max 600s)")
    logger.info(f"🌐 Endpoint Worker   : {cfg['api_url'] or '(non configuré — mode local status.json)'}")
    logger.info(f"🔌 Socket IPC        : {SOCKET_PATH}")
    logger.info("==============================================================================")

    running = True
    stop_event = threading.Event()
    ipc_thread = _start_ipc_server(SOCKET_PATH, stop_event)

    def _sig_handler(sig, _frame):
        nonlocal running
        logger.info(f"🛑 Signal {sig} reçu, arrêt du démon telemetry.")
        running = False
        stop_event.set()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    # Attente courte au boot si le réseau vient de monter
    ok, msg, resp_data = push_event_detailed("boot", timeout_sec=cfg["http_timeout_sec"])
    if ok:
        logger.info("✓ Snapshot initial 'boot' envoyé vers Cloudflare Worker.")
    elif msg != "not_configured":
        logger.warning(f"⚠️ Échec push initial 'boot' ({msg}) — mis en file d'attente.")

    pending_cmd: Optional[Dict[str, Any]] = resp_data.get("pending_command") if ok else None
    last_push_wall = time.time()
    last_mono = time.monotonic()
    last_boot = _clock_boottime()
    pending_wake_retry = False
    deferred_cmd_active = False

    def _interruptible_sleep(sec: float) -> None:
        end_t = time.monotonic() + sec
        while running and time.monotonic() < end_t:
            time.sleep(min(1.0, max(0.05, end_t - time.monotonic())))

    def _handle_command_if_any(cmd_obj: Optional[Dict[str, Any]]) -> None:
        nonlocal pending_cmd, deferred_cmd_active, running, last_push_wall
        if not cmd_obj:
            deferred_cmd_active = False
            return
        res_status, restart_self = process_pending_command(cmd_obj, cfg)
        if res_status == "DEFERRED":
            deferred_cmd_active = True
            pending_cmd = cmd_obj
            return
        deferred_cmd_active = False
        pending_cmd = None
        if res_status in ("EXECUTED", "FAILED"):
            ok_done, _, _ = push_event_detailed("command_done", timeout_sec=cfg["http_timeout_sec"])
            if ok_done:
                last_push_wall = time.time()
        if restart_self:
            if IS_ISOLATED:
                logger.info("🔄 Code telemetry mis à jour : arrêt propre (systemd Restart=always relancera le service).")
            else:
                logger.info("🔄 Code telemetry mis à jour : redémarrage différé du service dans 1s...")
                subprocess.Popen(
                    ["sh", "-c", "sleep 1 && systemctl --user restart themeteo-telemetry.service"],
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            running = False
            stop_event.set()

    if pending_cmd:
        _handle_command_if_any(pending_cmd)

    while running:
        try:
            _interruptible_sleep(5.0)
            if not running:
                break

            cfg = load_config()
            now_mono = time.monotonic()
            now_boot = _clock_boottime()

            # Détecte une reprise après veille S3/S0ix (écart CLOCK_BOOTTIME vs CLOCK_MONOTONIC > 15s)
            boot_jump = (now_boot - last_boot) - (now_mono - last_mono)
            last_mono = now_mono
            last_boot = now_boot

            if boot_jump > 15.0:
                logger.info(f"☀️ Reprise post-veille détectée (+{int(boot_jump)}s) — attente rtcwake_daemon...")
                _interruptible_sleep(18.0)
                if not running:
                    break
                last_mono = time.monotonic()
                last_boot = _clock_boottime()
                last_local = _read_json_safe(STATUS_PATH)
                already_pushed = (
                    last_local
                    and last_local.get("event_type") in ("post_wake", "sleep_aborted")
                    and (time.time() - float(last_local.get("timestamp_unix", 0))) < 45.0
                    and not _load_outbox()
                )
                if already_pushed:
                    logger.info("✓ 'post_wake' déjà envoyé par rtcwake_daemon (doublon évité).")
                    last_push_wall = float(last_local.get("timestamp_unix", time.time()))
                    pending_cmd = poll_pending_command(cfg)
                    if pending_cmd:
                        _handle_command_if_any(pending_cmd)
                else:
                    pending_wake_retry = True

            # Si outbox contient un pre_sleep vieux de > 20s sans post_wake
            if not pending_wake_retry and _load_outbox():
                last_local = _read_json_safe(STATUS_PATH)
                if last_local and last_local.get("event_type") == "pre_sleep":
                    if (time.time() - float(last_local.get("timestamp_unix", 0))) > 20.0:
                        pending_wake_retry = True

            if pending_wake_retry:
                wake_extra = {"actual_sleep_sec": round(boot_jump, 1)} if boot_jump > 15.0 else None
                ok, msg, rdata = push_event_detailed(
                    "post_wake", extra=wake_extra, timeout_sec=cfg["http_timeout_sec"]
                )
                if ok:
                    logger.info("✓ Push 'post_wake' réussi.")
                    pending_wake_retry = False
                    last_push_wall = time.time()
                    _handle_command_if_any(rdata.get("pending_command"))
                else:
                    if msg == "not_configured":
                        pending_wake_retry = False
                    else:
                        logger.debug(f"En attente réseau pour 'post_wake' ({msg})...")
                        _interruptible_sleep(5.0)
                continue

            if deferred_cmd_active:
                busy, _ = is_other_process_busy(Path(cfg["busy_lock_path"]))
                if not busy:
                    fresh_cmd = poll_pending_command(cfg)
                    _handle_command_if_any(fresh_cmd)
                    continue

            last_local = _read_json_safe(STATUS_PATH)
            if last_local and last_local.get("timestamp_unix"):
                last_push_wall = max(last_push_wall, float(last_local["timestamp_unix"]))

            interval = cfg["heartbeat_interval_sec"]
            if (time.time() - last_push_wall) >= interval:
                ok, msg, rdata = push_event_detailed("heartbeat", timeout_sec=cfg["http_timeout_sec"])
                last_push_wall = time.time()
                if ok:
                    logger.info(f"💓 Heartbeat envoyé (prochain dans {interval}s).")
                    _handle_command_if_any(rdata.get("pending_command"))
                elif msg != "not_configured":
                    logger.warning(f"⚠️ Échec heartbeat ({msg}).")
        except Exception as loop_ex:
            logger.error(f"⚠️ Erreur inattendue dans la boucle telemetry : {loop_ex}")
            _interruptible_sleep(5.0)

    stop_event.set()
    if ipc_thread is not None:
        ipc_thread.join(timeout=1.5)


if __name__ == "__main__":
    run_daemon()
