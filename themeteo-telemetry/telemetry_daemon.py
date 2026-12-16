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
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DIR = Path(__file__).resolve().parent
CONFIG_PATH = DIR / "telemetry.conf"
CONFIG_EXAMPLE_PATH = DIR / "telemetry.conf.example"
STATUS_PATH = DIR / "status.json"
OUTBOX_PATH = DIR / "outbox.json"

MIN_HEARTBEAT_SEC = 300
MAX_HEARTBEAT_SEC = 600
MAX_OUTBOX_ITEMS = 30
MAX_RUNS_PER_PUSH = 10

AROME_SCHEDULE = [(h, 3.75) for h in (0, 3, 6, 9, 12, 15, 18, 21)]
AIFS_SCHEDULE = [(h, 7 + 45 / 60) for h in (0, 6, 12, 18)]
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

_LAST_NET_SAMPLE: Dict[str, Any] = {}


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
        "themeteo_data_dir": "/home/matth/Documents/TheMeteo/TheMeteoBackend/data",
        "rtcwake_status_path": "/home/matth/Documents/TheMeteo/themeteo-rtcwake/status.json",
        "frequencyconf_status_path": "/home/matth/Documents/TheMeteo/frequencyconf/status.json",
        "busy_lock_path": "/tmp/themeteo_busy.lock",
    }

    src_path = CONFIG_PATH if CONFIG_PATH.exists() else CONFIG_EXAMPLE_PATH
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


def _read_busy_lock(lock_path: Path) -> Dict[str, Any]:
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


def _sample_cpu_and_power(sample_sec: float = 0.35) -> Tuple[Optional[float], Optional[float]]:
    stat1 = _read_proc_stat_totals()
    e1 = _read_rapl_energy_uj()
    t1 = time.monotonic()
    time.sleep(sample_sec)
    t2 = time.monotonic()
    stat2 = _read_proc_stat_totals()
    e2 = _read_rapl_energy_uj()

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

    return cpu_pct, actual_power_w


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
    cpu_candidates: List[Tuple[int, float]] = []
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
                if not (-20.0 <= temp_c <= 130.0):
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
                cpu_candidates.append((prio, temp_c))
            elif name == "coretemp":
                prio = 0 if "package" in label else 1
                cpu_candidates.append((prio, temp_c))
            elif "x86_pkg_temp" in name:
                cpu_candidates.append((2, temp_c))
            elif "acpitz" in name:
                cpu_candidates.append((4, temp_c))

    cpu_temp = min(cpu_candidates, key=lambda x: x[0])[1] if cpu_candidates else None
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


def _collect_network(preferred_iface: str) -> Dict[str, Any]:
    global _LAST_NET_SAMPLE
    iface = _resolve_net_interface(preferred_iface)
    base = Path(f"/sys/class/net/{iface}")
    out: Dict[str, Any] = {
        "interface": iface,
        "operstate": "unknown",
        "rx_bytes": None,
        "tx_bytes": None,
        "rx_mbps": None,
        "tx_mbps": None,
    }
    try:
        if (base / "operstate").exists():
            out["operstate"] = (base / "operstate").read_text(encoding="utf-8").strip()
        rx_b = int((base / "statistics/rx_bytes").read_text(encoding="utf-8").strip())
        tx_b = int((base / "statistics/tx_bytes").read_text(encoding="utf-8").strip())
        out["rx_bytes"] = rx_b
        out["tx_bytes"] = tx_b

        now_m = time.monotonic()
        prev = _LAST_NET_SAMPLE
        if prev.get("iface") == iface and prev.get("ts"):
            dt = now_m - prev["ts"]
            if dt > 0.5 and rx_b >= prev["rx_b"] and tx_b >= prev["tx_b"]:
                out["rx_mbps"] = round(((rx_b - prev["rx_b"]) * 8.0) / (dt * 1_000_000.0), 2)
                out["tx_mbps"] = round(((tx_b - prev["tx_b"]) * 8.0) / (dt * 1_000_000.0), 2)
        _LAST_NET_SAMPLE = {"iface": iface, "ts": now_m, "rx_b": rx_b, "tx_b": tx_b}
    except Exception:
        pass
    return out


def _next_expected_run(schedule: List[Tuple[int, float]], now_utc: datetime) -> Dict[str, Any]:
    candidates: List[Tuple[datetime, str]] = []
    for day_offset in (-1, 0, 1):
        base_day = (now_utc + timedelta(days=day_offset)).replace(hour=0, minute=0, second=0, microsecond=0)
        for run_h, delay_h in schedule:
            avail_dt = base_day + timedelta(hours=run_h + delay_h)
            if avail_dt > now_utc:
                run_dt = base_day + timedelta(hours=run_h)
                candidates.append((avail_dt, run_dt.strftime("%Y-%m-%dT%H:00:00Z")))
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


def _collect_weather_models(data_dir: Path) -> Dict[str, Any]:
    state_file = data_dir / ".pipeline_state.json"
    st = _read_json_safe(state_file) or {}
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)

    models = {
        "arome": {
            "label": "AROME 0.025° (France)",
            "latest_run": st.get("arome_latest_run"),
            "parsed_run": st.get("arome_parsed_run"),
            "parsed_at_utc": st.get("arome_parsed_at_utc"),
            "next_expected": _next_expected_run(AROME_SCHEDULE, now_utc),
        },
        "ifs_short_0p1": {
            "label": "IFS Court Terme 0.1° / 0.25°",
            "latest_run": st.get("ifs_0p1_latest_run") or st.get("ifs_short_latest_run"),
            "parsed_run": st.get("ifs_0p1_parsed_run") or st.get("ifs_short_parsed_run"),
            "parsed_at_utc": st.get("ifs_0p1_parsed_at_utc") or st.get("ifs_short_parsed_at_utc"),
            "next_expected": _next_expected_run(ECMWF_0P1_SHORT_SCHEDULE, now_utc),
        },
        "ifs_medium_0p1": {
            "label": "IFS Moyen Terme 0.1°",
            "latest_run": st.get("ifs_medium_0p1_latest_run"),
            "parsed_run": st.get("ifs_medium_0p1_parsed_run"),
            "parsed_at_utc": st.get("ifs_medium_0p1_parsed_at_utc"),
            "next_expected": _next_expected_run(ECMWF_0P1_MEDIUM_SCHEDULE, now_utc),
        },
        "aifs": {
            "label": "AIFS Long Terme 0.25°",
            "latest_run": st.get("aifs_latest_run"),
            "parsed_run": st.get("aifs_parsed_run"),
            "parsed_at_utc": st.get("aifs_parsed_at_utc"),
            "next_expected": _next_expected_run(AIFS_SCHEDULE, now_utc),
        },
        "extended": {
            "label": "Global Extended (Moyen + Long)",
            "latest_run": st.get("ifs_latest_run"),
            "parsed_run": st.get("ifs_med_parsed_run") or st.get("ifs_latest_run"),
            "parsed_at_utc": st.get("ifs_med_parsed_at_utc") or st.get("last_success_utc"),
            "next_expected": _next_expected_run(ECMWF_0P1_MEDIUM_SCHEDULE, now_utc),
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
        res = subprocess.run(
            [
                "journalctl",
                "--user",
                "-u",
                "themeteo.service",
                "-u",
                "themeteo-rtcwake.service",
                "-u",
                "themeteo-telemetry.service",
                "-p",
                "warning",
                "-n",
                str(limit),
                "--no-pager",
                "-o",
                "json",
            ],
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
                    unit = entry.get("_SYSTEMD_USER_UNIT") or entry.get("SYSLOG_IDENTIFIER") or "themeteo"
                    msg = str(entry.get("MESSAGE", "")).strip()
                    if not msg:
                        continue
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

    cpu_pct, actual_power_w = _sample_cpu_and_power(sample_sec=sample_sec)
    cpu_extra = _collect_cpu_freqs_and_load()
    temps = _collect_temperatures()
    mem = _collect_memory_and_storage()
    net = _collect_network(cfg.get("net_interface", "eno1"))
    weather = _collect_weather_models(data_dir)
    recent_runs = _collect_recent_runs(data_dir)
    error_logs = _collect_error_logs(data_dir)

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

    planned_wake_utc = (
        datetime.fromtimestamp(planned_wake_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if planned_wake_ts
        else None
    )

    is_snooze = bool(extra.get("is_snooze") if "is_snooze" in extra else rtcwake_st.get("is_snooze", False))

    sleep_info = {
        "sleep_hw_mode": extra.get("sleep_hw_mode") or rtcwake_st.get("sleep_hw_mode"),
        "sleep_hw_label": extra.get("sleep_hw_label") or rtcwake_st.get("sleep_hw_label"),
        "s3_supported": rtcwake_st.get("s3_supported"),
        "is_snooze": is_snooze,
        "can_sleep_now": rtcwake_st.get("can_sleep_now"),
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
        "reason": extra.get("reason") or ("snooze" if is_snooze else ("post_run" if event_type == "pre_sleep" else None)),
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
    cfg = load_config()
    snapshot = collect_snapshot(cfg=cfg, event_type=event_type, extra=extra, sample_sec=sample_sec)
    _atomic_write_json(STATUS_PATH, snapshot, mode=0o644)

    api_url = cfg["api_url"]
    token = cfg["ingest_api_token"]
    if not api_url or not token:
        return False, "not_configured"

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
            return True, msg
    else:
        ok, msg = _post_json(ingest_url, token, snapshot, eff_timeout)
        if ok:
            return True, msg

    if event_type in ("pre_sleep", "post_wake", "sleep_aborted", "boot"):
        outbox.append(snapshot)
        _save_outbox(outbox)

    return False, msg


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
    logger.info("==============================================================================")

    running = True

    def _sig_handler(sig, _frame):
        nonlocal running
        logger.info(f"🛑 Signal {sig} reçu, arrêt du démon telemetry.")
        running = False

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    # Attente courte au boot si le réseau vient de monter
    ok, msg = push_event("boot", timeout_sec=cfg["http_timeout_sec"])
    if ok:
        logger.info("✓ Snapshot initial 'boot' envoyé vers Cloudflare Worker.")
    elif msg != "not_configured":
        logger.warning(f"⚠️ Échec push initial 'boot' ({msg}) — mis en file d'attente.")

    last_push_mono = time.monotonic()
    last_mono = time.monotonic()
    last_boot = _clock_boottime()
    pending_wake_retry = False

    while running:
        time.sleep(5.0)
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
            logger.info(f"☀️ Reprise post-veille détectée (+{int(boot_jump)}s) -> push 'post_wake'.")
            pending_wake_retry = True

        # Vérifie également si status.json est resté sur pre_sleep (ex. poussé par rtcwake_daemon)
        if not pending_wake_retry and _load_outbox():
            last_local = _read_json_safe(STATUS_PATH)
            if last_local and last_local.get("event_type") == "pre_sleep":
                if (time.time() - float(last_local.get("timestamp_unix", 0))) > 20.0:
                    pending_wake_retry = True

        if pending_wake_retry:
            ok, msg = push_event("post_wake", timeout_sec=cfg["http_timeout_sec"])
            if ok:
                logger.info("✓ Push 'post_wake' réussi.")
                pending_wake_retry = False
                last_push_mono = now_mono
            else:
                if msg == "not_configured":
                    pending_wake_retry = False
                else:
                    logger.debug(f"En attente réseau pour 'post_wake' ({msg})...")
                    time.sleep(5.0)
            continue

        interval = cfg["heartbeat_interval_sec"]
        if (now_mono - last_push_mono) >= interval:
            ok, msg = push_event("heartbeat", timeout_sec=cfg["http_timeout_sec"])
            last_push_mono = now_mono
            if ok:
                logger.info(f"💓 Heartbeat envoyé (prochain dans {interval}s).")
            elif msg != "not_configured":
                logger.warning(f"⚠️ Échec heartbeat ({msg}).")


if __name__ == "__main__":
    run_daemon()
