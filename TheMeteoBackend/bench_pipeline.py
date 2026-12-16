#!/usr/bin/env python3
"""
Benchmark & Télémétrie Complète du Pipeline TheMeteo (`bench_pipeline.py`)

Instrumente de manière non-invasive l'orchestrateur complet (`DynamicPipelineOrchestrator`)
sans modifier les fichiers de production :
  - Télémétrie système temps réel (CPU global & par cœur, fréquence, loadavg, processus+enfants,
    RAM système, tmpfs /tmp & /dev/shm + ventilation de ram_dir, débit réseau RX/TX, I/O disque).
  - Chronométrage granulaire par modèle, par étape interne et par pas (download, scan/decode/compute C,
    interpolation 3h->1h, historique, Numba, sérialisation C, downscale, splice, upload R2).
  - Génération d'un rapport massif dans `--report-dir` :
      • report.md (KPIs, Gantt ASCII, tableaux pas-à-pas, stats p50/p95/p99/max, pics, diagnostic)
      • telemetry.csv (tous les échantillons bruts)
      • benchmark_data.json (dump JSON complet)
      • charts/*.png (4 graphiques haute résolution si matplotlib est disponible)
"""

import argparse
import csv
import functools
import json
import os
import platform
import shutil
import statistics
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ==============================================================================
# 1. UTILITAIRES STATISTIQUES & FORMATAGE
# ==============================================================================

def _percentile(sorted_vals: List[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return float(sorted_vals[f])
    return float(sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f))


def summarize_series(values: List[float]) -> Dict[str, float]:
    if not values:
        return {"count": 0, "sum": 0.0, "min": 0.0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
    sv = sorted(float(v) for v in values)
    return {
        "count": len(sv),
        "sum": float(sum(sv)),
        "min": sv[0],
        "mean": float(statistics.fmean(sv)),
        "p50": _percentile(sv, 50.0),
        "p95": _percentile(sv, 95.0),
        "p99": _percentile(sv, 99.0),
        "max": sv[-1],
    }


def _ascii_sparkline(values: List[float], width: int = 60, height: int = 8, unit: str = "", title: str = "") -> str:
    """Génère un graphe ASCII multi-lignes lisible dans report.md."""
    if not values:
        return f"{title} : (aucune donnée)\n"
    n = len(values)
    # Ré-échantillonnage par max-pooling sur `width` colonnes
    bins: List[float] = []
    for i in range(width):
        i0 = int(i * n / width)
        i1 = max(i0 + 1, int((i + 1) * n / width))
        bins.append(max(values[i0:i1]))
    vmax = max(bins) if max(bins) > 0 else 1.0
    vmin = 0.0
    lines = [f"**{title}** (min={min(values):.2f}{unit}, moy={statistics.fmean(values):.2f}{unit}, max={max(values):.2f}{unit})"]
    lines.append("```text")
    for row in range(height, 0, -1):
        thresh = vmin + (vmax - vmin) * (row - 0.5) / height
        label = f"{vmax * row / height:6.1f}{unit:>4s} |"
        chars = "".join("█" if v >= thresh else " " for v in bins)
        lines.append(f"{label} {chars}")
    lines.append(" " * 11 + "+" + "-" * len(bins))
    lines.append("```")
    return "\n".join(lines)


# ==============================================================================
# 2. EMPREINTE MATÉRIELLE & ENVIRONNEMENT
# ==============================================================================

def collect_hardware_fingerprint(ram_dir: Path, cli_args: List[str]) -> Dict[str, Any]:
    cpu_model = "Unknown"
    cpu_cores_phys = 0
    core_ids = set()
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("model name") and cpu_model == "Unknown":
                cpu_model = line.split(":", 1)[1].strip()
            elif line.startswith("core id"):
                core_ids.add(line.split(":", 1)[1].strip())
        cpu_cores_phys = len(core_ids) or (os.cpu_count() or 1)
    except Exception:
        cpu_cores_phys = os.cpu_count() or 1

    cpu_max_mhz = 0.0
    try:
        p = Path("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
        if p.exists():
            cpu_max_mhz = int(p.read_text().strip()) / 1000.0
    except Exception:
        pass

    mem_total_gb = 0.0
    swap_total_gb = 0.0
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                mem_total_gb = int(line.split()[1]) / (1024 ** 2)
            elif line.startswith("SwapTotal:"):
                swap_total_gb = int(line.split()[1]) / (1024 ** 2)
    except Exception:
        pass

    mounts: Dict[str, Dict[str, Any]] = {}
    for label, path in (("ram_dir", ram_dir), ("/tmp", Path("/tmp")), ("/dev/shm", Path("/dev/shm"))):
        try:
            path.mkdir(parents=True, exist_ok=True)
            du = shutil.disk_usage(path)
            mounts[label] = {
                "path": str(path),
                "total_gb": round(du.total / (1024 ** 3), 2),
                "free_gb": round(du.free / (1024 ** 3), 2),
            }
        except Exception:
            mounts[label] = {"path": str(path), "total_gb": 0.0, "free_gb": 0.0}

    so_path = PROJECT_ROOT / "c_core" / "libthemeteo.so"
    so_info: Dict[str, Any] = {"exists": so_path.exists()}
    if so_path.exists():
        st = so_path.stat()
        so_info["size_kb"] = round(st.st_size / 1024.0, 1)
        so_info["mtime_utc"] = datetime.fromtimestamp(st.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        import numba
        numba_ver = numba.__version__
    except Exception:
        numba_ver = None

    return {
        "hostname": platform.node(),
        "kernel": platform.release(),
        "python_version": platform.python_version(),
        "cpu_model": cpu_model,
        "cpu_logical": os.cpu_count() or 1,
        "cpu_physical": cpu_cores_phys,
        "cpu_max_mhz": round(cpu_max_mhz, 1),
        "mem_total_gb": round(mem_total_gb, 2),
        "swap_total_gb": round(swap_total_gb, 2),
        "mounts": mounts,
        "libthemeteo_so": so_info,
        "numba_version": numba_ver,
        "cli_args": cli_args,
    }


# ==============================================================================
# 3. STORE THREAD-SAFE DES ÉVÉNEMENTS & MÉTRIQUES GRANULAIRES
# ==============================================================================

@dataclass
class PhaseSpan:
    name: str
    category: str
    thread_name: str
    start_ts: float
    end_ts: float = 0.0
    status: str = "RUNNING"
    detail: str = ""

    @property
    def duration_s(self) -> float:
        return max(0.0, (self.end_ts or time.time()) - self.start_ts)


class BenchmarkStore:
    """Registre central thread-safe pour phases, pas-à-pas, calculs internes et télémétrie."""

    def __init__(self, t0_wall: float):
        self.t0_wall = t0_wall
        self._lock = threading.Lock()
        self.phases: List[PhaseSpan] = []
        self._active_stack: Dict[int, List[PhaseSpan]] = {}

        self.ram_guard_decisions: List[Dict[str, Any]] = []

        # Données granulaires par modèle
        self.ifs_short_dl_steps: List[Dict[str, Any]] = []
        self.ifs_short_parse_steps: List[Dict[str, Any]] = []
        self.ifs_short_final_ops: List[Dict[str, Any]] = []

        self.arome_s3_files: List[Dict[str, Any]] = []
        self.arome_parse_ops: List[Dict[str, Any]] = []
        self.arome_assemble_steps: List[Dict[str, Any]] = []
        self.arome_final_ops: List[Dict[str, Any]] = []

        self.ifs_med_dl_steps: List[Dict[str, Any]] = []
        self.ifs_med_parse_steps: List[Dict[str, Any]] = []
        self.ifs_med_push_steps: List[Dict[str, Any]] = []
        self.ifs_med_final_ops: List[Dict[str, Any]] = []

        self.aifs_decode_steps: List[Dict[str, Any]] = []
        self.aifs_days: List[Dict[str, Any]] = []
        self.aifs_ops: List[Dict[str, Any]] = []

        self.extended_ops: List[Dict[str, Any]] = []
        self.r2_uploads: List[Dict[str, Any]] = []
        self.telemetry: List[Dict[str, Any]] = []

    def begin_phase(self, name: str, category: str = "pipeline") -> PhaseSpan:
        tid = threading.get_ident()
        span = PhaseSpan(
            name=name,
            category=category,
            thread_name=threading.current_thread().name,
            start_ts=time.time(),
        )
        with self._lock:
            self.phases.append(span)
            self._active_stack.setdefault(tid, []).append(span)
        return span

    def end_phase(self, span: PhaseSpan, status: str = "OK", detail: str = "") -> None:
        tid = threading.get_ident()
        with self._lock:
            span.end_ts = time.time()
            span.status = status
            span.detail = detail
            stk = self._active_stack.get(tid)
            if stk and span in stk:
                stk.remove(span)

    def active_phase_names(self) -> List[str]:
        with self._lock:
            names: List[str] = []
            for stk in self._active_stack.values():
                if stk:
                    names.append(stk[-1].name)
            return names

    def append(self, attr: str, item: Dict[str, Any]) -> None:
        with self._lock:
            getattr(self, attr).append(item)


# ==============================================================================
# 4. COLLECTEUR DE TÉLÉMÉTRIE SYSTÈME TEMPS RÉEL (/proc & /sys)
# ==============================================================================

def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file() or path.is_symlink():
        try:
            return path.stat().st_size
        except Exception:
            return 0
    total = 0
    try:
        for root, _, files in os.walk(path):
            for fname in files:
                try:
                    total += os.path.getsize(os.path.join(root, fname))
                except Exception:
                    pass
    except Exception:
        pass
    return total


class SystemTelemetrySampler:
    """Échantillonne CPU, RAM, tmpfs (ventilé), débit réseau et I/O disque en temps réel."""

    def __init__(
        self,
        store: BenchmarkStore,
        ram_dir: Path,
        interval_s: float = 0.25,
        net_iface: Optional[str] = None,
    ):
        self.store = store
        self.ram_dir = ram_dir
        self.interval_s = max(0.05, float(interval_s))
        self.net_iface = net_iface
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._root_pid = os.getpid()
        self._clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])

        # États précédents pour calcul des deltas
        self._prev_cpu_all: Optional[List[int]] = None
        self._prev_cpu_cores: Dict[str, List[int]] = {}
        self._prev_proc_ticks: Optional[int] = None
        self._prev_net: Optional[Tuple[int, int]] = None
        self._prev_io: Optional[Tuple[int, int]] = None
        self._prev_ts: Optional[float] = None
        self._base_net: Optional[Tuple[int, int]] = None
        self._base_io: Optional[Tuple[int, int]] = None

    def _read_proc_stat(self) -> Tuple[List[int], Dict[str, List[int]]]:
        total: List[int] = []
        cores: Dict[str, List[int]] = {}
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("cpu "):
                total = [int(x) for x in line.split()[1:]]
            elif line.startswith("cpu") and line[3:4].isdigit():
                parts = line.split()
                cores[parts[0]] = [int(x) for x in parts[1:]]
        return total, cores

    def _collect_tree_pids(self, root_pid: int) -> List[int]:
        pids = [root_pid]
        queue = [root_pid]
        seen = {root_pid}
        while queue:
            pid = queue.pop()
            task_dir = Path(f"/proc/{pid}/task")
            if not task_dir.exists():
                continue
            try:
                for t in task_dir.iterdir():
                    cfile = t / "children"
                    if cfile.exists():
                        for tok in cfile.read_text().split():
                            cpid = int(tok)
                            if cpid not in seen:
                                seen.add(cpid)
                                pids.append(cpid)
                                queue.append(cpid)
            except Exception:
                pass
        return pids

    def _read_proc_tree_stats(self) -> Tuple[int, float, float, int]:
        """Retourne (cpu_ticks, rss_mb, hwm_mb, threads_count) sur le processus et ses enfants."""
        ticks_sum = 0
        rss_kb = 0
        hwm_kb = 0
        threads_sum = 0
        for pid in self._collect_tree_pids(self._root_pid):
            try:
                stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
                rparen = stat_txt.rfind(")")
                fields = stat_txt[rparen + 2:].split()
                utime = int(fields[11])
                stime = int(fields[12])
                ticks_sum += utime + stime
                threads_sum += int(fields[17])
            except Exception:
                pass
            try:
                for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
                    if line.startswith("VmRSS:"):
                        rss_kb += int(line.split()[1])
                    elif line.startswith("VmHWM:"):
                        hwm_kb += int(line.split()[1])
            except Exception:
                pass
        return ticks_sum, rss_kb / 1024.0, hwm_kb / 1024.0, threads_sum

    def _read_meminfo(self) -> Dict[str, float]:
        vals: Dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, rest = line.split(":", 1)
                toks = rest.strip().split()
                if toks:
                    vals[k] = int(toks[0])
        total = vals.get("MemTotal", 0)
        avail = vals.get("MemAvailable", vals.get("MemFree", 0))
        used = max(0, total - avail)
        swap_used = max(0, vals.get("SwapTotal", 0) - vals.get("SwapFree", 0))
        return {
            "mem_total_gb": total / (1024 ** 2),
            "mem_used_gb": used / (1024 ** 2),
            "mem_available_gb": avail / (1024 ** 2),
            "mem_cached_gb": vals.get("Cached", 0) / (1024 ** 2),
            "mem_shmem_gb": vals.get("Shmem", 0) / (1024 ** 2),
            "swap_used_gb": swap_used / (1024 ** 2),
        }

    def _read_net_bytes(self) -> Tuple[int, int]:
        rx_total = 0
        tx_total = 0
        for line in Path("/proc/net/dev").read_text(encoding="utf-8").splitlines()[2:]:
            if ":" not in line:
                continue
            iface, data = line.split(":", 1)
            iface = iface.strip()
            if self.net_iface:
                if iface != self.net_iface:
                    continue
            else:
                if iface == "lo" or iface.startswith(("docker", "br-", "veth", "virbr")):
                    continue
            cols = data.split()
            if len(cols) >= 9:
                rx_total += int(cols[0])
                tx_total += int(cols[8])
        return rx_total, tx_total

    def _read_self_io_bytes(self) -> Tuple[int, int]:
        r_bytes = 0
        w_bytes = 0
        try:
            for line in Path("/proc/self/io").read_text(encoding="utf-8").splitlines():
                if line.startswith("read_bytes:"):
                    r_bytes = int(line.split(":")[1].strip())
                elif line.startswith("write_bytes:"):
                    w_bytes = int(line.split(":")[1].strip())
        except Exception:
            pass
        return r_bytes, w_bytes

    def _read_cpu_freq_avg_mhz(self) -> float:
        freqs: List[float] = []
        try:
            for p in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq"):
                try:
                    freqs.append(int(p.read_text().strip()) / 1000.0)
                except Exception:
                    pass
        except Exception:
            pass
        return statistics.fmean(freqs) if freqs else 0.0

    def _scan_ram_dir(self) -> Dict[str, float]:
        gb = 1024 ** 3
        arome_b = _dir_size_bytes(self.ram_dir / "arome")
        ifs_short_b = _dir_size_bytes(self.ram_dir / "ifs_short_0p1") + _dir_size_bytes(self.ram_dir / "ifs_short")
        ifs_grib_b = _dir_size_bytes(self.ram_dir / "_tmp_ifs_0p1_grib")
        ifs_med_b = _dir_size_bytes(self.ram_dir / "ifs_medium_0p1") + _dir_size_bytes(self.ram_dir / "ifs_medium_0p1_grib_cache")
        aifs_b = _dir_size_bytes(self.ram_dir / "aifs")
        bins_b = 0
        try:
            if self.ram_dir.exists():
                for item in self.ram_dir.iterdir():
                    if item.is_file() and item.suffix in (".bin", ".json"):
                        bins_b += item.stat().st_size
        except Exception:
            pass
        total_b = _dir_size_bytes(self.ram_dir)
        return {
            "ram_dir_total_gb": total_b / gb,
            "ram_arome_gb": arome_b / gb,
            "ram_ifs_short_gb": ifs_short_b / gb,
            "ram_ifs_grib_gb": ifs_grib_b / gb,
            "ram_ifs_med_gb": ifs_med_b / gb,
            "ram_aifs_gb": aifs_b / gb,
            "ram_bins_gb": bins_b / gb,
        }

    def _sample_once(self) -> None:
        now = time.time()
        cpu_all, cpu_cores = self._read_proc_stat()
        proc_ticks, rss_mb, hwm_mb, n_threads = self._read_proc_tree_stats()
        mem = self._read_meminfo()
        rx_b, tx_b = self._read_net_bytes()
        io_r_b, io_w_b = self._read_self_io_bytes()

        if self._base_net is None:
            self._base_net = (rx_b, tx_b)
        if self._base_io is None:
            self._base_io = (io_r_b, io_w_b)

        cpu_total_pct = cpu_user_pct = cpu_sys_pct = cpu_iowait_pct = 0.0
        core_max_pct = 0.0
        cores_gt50 = cores_gt80 = 0
        proc_cpu_pct = 0.0
        net_rx_mbps = net_tx_mbps = net_rx_mbs = net_tx_mbs = 0.0
        disk_r_mbs = disk_w_mbs = 0.0

        if self._prev_ts is not None and (now - self._prev_ts) > 1e-6:
            dt = now - self._prev_ts
            if self._prev_cpu_all and len(cpu_all) >= 5:
                d = [cpu_all[i] - self._prev_cpu_all[i] for i in range(min(len(cpu_all), len(self._prev_cpu_all)))]
                tot = max(1, sum(d))
                idle = d[3] + (d[4] if len(d) > 4 else 0)
                cpu_total_pct = 100.0 * (tot - idle) / tot
                cpu_user_pct = 100.0 * (d[0] + d[1]) / tot
                cpu_sys_pct = 100.0 * d[2] / tot
                cpu_iowait_pct = 100.0 * (d[4] if len(d) > 4 else 0) / tot

            for cname, vals in cpu_cores.items():
                prev_v = self._prev_cpu_cores.get(cname)
                if prev_v and len(vals) >= 5:
                    dc = [vals[i] - prev_v[i] for i in range(min(len(vals), len(prev_v)))]
                    ctot = max(1, sum(dc))
                    cidle = dc[3] + (dc[4] if len(dc) > 4 else 0)
                    cpct = 100.0 * (ctot - cidle) / ctot
                    if cpct > core_max_pct:
                        core_max_pct = cpct
                    if cpct >= 50.0:
                        cores_gt50 += 1
                    if cpct >= 80.0:
                        cores_gt80 += 1

            if self._prev_proc_ticks is not None:
                dticks = max(0, proc_ticks - self._prev_proc_ticks)
                proc_cpu_pct = 100.0 * (dticks / self._clk_tck) / dt

            if self._prev_net is not None:
                drx = max(0, rx_b - self._prev_net[0])
                dtx = max(0, tx_b - self._prev_net[1])
                net_rx_mbs = (drx / dt) / (1024 ** 2)
                net_tx_mbs = (dtx / dt) / (1024 ** 2)
                net_rx_mbps = (drx * 8.0 / dt) / 1e6
                net_tx_mbps = (dtx * 8.0 / dt) / 1e6

            if self._prev_io is not None:
                dio_r = max(0, io_r_b - self._prev_io[0])
                dio_w = max(0, io_w_b - self._prev_io[1])
                disk_r_mbs = (dio_r / dt) / (1024 ** 2)
                disk_w_mbs = (dio_w / dt) / (1024 ** 2)

        self._prev_ts = now
        self._prev_cpu_all = cpu_all
        self._prev_cpu_cores = cpu_cores
        self._prev_proc_ticks = proc_ticks
        self._prev_net = (rx_b, tx_b)
        self._prev_io = (io_r_b, io_w_b)

        try:
            load_1m = float(Path("/proc/loadavg").read_text().split()[0])
        except Exception:
            load_1m = 0.0

        tmp_used_gb = tmp_free_gb = shm_used_gb = shm_free_gb = 0.0
        try:
            du_tmp = shutil.disk_usage("/tmp")
            tmp_used_gb = du_tmp.used / (1024 ** 3)
            tmp_free_gb = du_tmp.free / (1024 ** 3)
        except Exception:
            pass
        try:
            du_shm = shutil.disk_usage("/dev/shm")
            shm_used_gb = du_shm.used / (1024 ** 3)
            shm_free_gb = du_shm.free / (1024 ** 3)
        except Exception:
            pass

        ram_breakdown = self._scan_ram_dir()
        active_phases = " | ".join(self.store.active_phase_names()) or "idle"

        sample = {
            "t_rel_s": round(now - self.store.t0_wall, 3),
            "ts": now,
            "active_phases": active_phases,
            "cpu_total_pct": round(cpu_total_pct, 2),
            "cpu_user_pct": round(cpu_user_pct, 2),
            "cpu_sys_pct": round(cpu_sys_pct, 2),
            "cpu_iowait_pct": round(cpu_iowait_pct, 2),
            "core_max_pct": round(core_max_pct, 2),
            "cores_gt50": cores_gt50,
            "cores_gt80": cores_gt80,
            "load_1m": round(load_1m, 2),
            "cpu_freq_avg_mhz": round(self._read_cpu_freq_avg_mhz(), 1),
            "proc_cpu_pct": round(proc_cpu_pct, 2),
            "proc_rss_mb": round(rss_mb, 2),
            "proc_hwm_mb": round(hwm_mb, 2),
            "proc_threads": n_threads,
            "mem_total_gb": round(mem["mem_total_gb"], 3),
            "mem_used_gb": round(mem["mem_used_gb"], 3),
            "mem_available_gb": round(mem["mem_available_gb"], 3),
            "mem_cached_gb": round(mem["mem_cached_gb"], 3),
            "mem_shmem_gb": round(mem["mem_shmem_gb"], 3),
            "swap_used_gb": round(mem["swap_used_gb"], 3),
            "tmp_used_gb": round(tmp_used_gb, 3),
            "tmp_free_gb": round(tmp_free_gb, 3),
            "shm_used_gb": round(shm_used_gb, 3),
            "shm_free_gb": round(shm_free_gb, 3),
            "ram_dir_total_gb": round(ram_breakdown["ram_dir_total_gb"], 3),
            "ram_arome_gb": round(ram_breakdown["ram_arome_gb"], 3),
            "ram_ifs_short_gb": round(ram_breakdown["ram_ifs_short_gb"], 3),
            "ram_ifs_grib_gb": round(ram_breakdown["ram_ifs_grib_gb"], 3),
            "ram_ifs_med_gb": round(ram_breakdown["ram_ifs_med_gb"], 3),
            "ram_aifs_gb": round(ram_breakdown["ram_aifs_gb"], 3),
            "ram_bins_gb": round(ram_breakdown["ram_bins_gb"], 3),
            "net_rx_mbps": round(net_rx_mbps, 2),
            "net_rx_mbs": round(net_rx_mbs, 3),
            "net_tx_mbps": round(net_tx_mbps, 2),
            "net_tx_mbs": round(net_tx_mbs, 3),
            "net_rx_cum_mb": round((rx_b - self._base_net[0]) / (1024 ** 2), 2),
            "net_tx_cum_mb": round((tx_b - self._base_net[1]) / (1024 ** 2), 2),
            "disk_read_mbs": round(disk_r_mbs, 3),
            "disk_write_mbs": round(disk_w_mbs, 3),
            "disk_read_cum_mb": round((io_r_b - self._base_io[0]) / (1024 ** 2), 2),
            "disk_write_cum_mb": round((io_w_b - self._base_io[1]) / (1024 ** 2), 2),
        }
        self.store.append("telemetry", sample)

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._sample_once()
            except Exception:
                pass
            self._stop.wait(self.interval_s)

    def start(self) -> None:
        self._sample_once()
        self._thread = threading.Thread(target=self._run_loop, name="BenchTelemetrySampler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        try:
            self._sample_once()
        except Exception:
            pass


# ==============================================================================
# 5. INSTRUMENTATION NON-INVASIVE DES MODULES DU PIPELINE
# ==============================================================================

class PipelineInstrumenter:
    """Context manager installant et restaurant proprement les hooks de benchmark."""

    def __init__(self, store: BenchmarkStore):
        self.store = store
        self._patches: List[Tuple[Any, str, Any]] = []

    def _patch(self, obj: Any, attr: str, wrapper_fn: Callable[[Any], Any]) -> None:
        if not hasattr(obj, attr):
            return
        orig = getattr(obj, attr)
        self._patches.append((obj, attr, orig))
        setattr(obj, attr, wrapper_fn(orig))

    def _wrap_phase(self, phase_name: str, category: str):
        store = self.store

        def _decorator(orig):
            @functools.wraps(orig)
            def _wrapped(*args, **kwargs):
                span = store.begin_phase(phase_name, category)
                try:
                    res = orig(*args, **kwargs)
                    store.end_phase(span, "OK")
                    return res
                except Exception as ex:
                    store.end_phase(span, "FAILED", str(ex))
                    raise
            return _wrapped
        return _decorator

    def _wrap_op(self, target_list: str, op_name: str):
        store = self.store

        def _decorator(orig):
            @functools.wraps(orig)
            def _wrapped(*args, **kwargs):
                t0 = time.perf_counter()
                res = orig(*args, **kwargs)
                store.append(target_list, {
                    "op": op_name,
                    "duration_s": round(time.perf_counter() - t0, 4),
                    "t_rel_s": round(time.time() - store.t0_wall, 3),
                })
                return res
            return _wrapped
        return _decorator

    def __enter__(self) -> "PipelineInstrumenter":
        import src.orchestrator.runner as mod_runner
        import src.orchestrator.io_ecmwf as mod_io_ecmwf
        import src.orchestrator.io_meteofrance as mod_io_mf
        import src.orchestrator.io_upload as mod_io_up
        import src.orchestrator.compute as mod_compute

        # --- Orchestrateur ---
        def _wrap_ram_guard(orig):
            @functools.wraps(orig)
            def _wrapped(ram_dir, required_gb=12.0):
                ok, free_gb = orig(ram_dir, required_gb=required_gb)
                self.store.append("ram_guard_decisions", {
                    "t_rel_s": round(time.time() - self.store.t0_wall, 3),
                    "overlap_ok": bool(ok),
                    "free_gb": round(free_gb, 2),
                    "required_gb": float(required_gb),
                })
                return ok, free_gb
            return _wrapped

        self._patch(mod_runner, "can_overlap_arome_download", _wrap_ram_guard)

        # Capture stats par pas IFS Short DL
        def _wrap_dl_ifs_short(orig):
            @functools.wraps(orig)
            def _wrapped(*args, **kwargs):
                span = self.store.begin_phase("DL IFS Short 0.1°", "network_dl")
                try:
                    res = orig(*args, **kwargs)
                    if not res.skipped and res.dl_results:
                        for step, info in sorted(res.dl_results.items()):
                            b = int(info.get("total_bytes", info.get("bytes", 0)))
                            dt_s = float(info.get("total_s", info.get("duration_s", 0.0)))
                            mb = b / (1024 ** 2)
                            mbps = (b * 8.0 / dt_s / 1e6) if dt_s > 0 else 0.0
                            self.store.append("ifs_short_dl_steps", {
                                "step": int(step),
                                "mirror": info.get("mirror", ""),
                                "mb": round(mb, 2),
                                "dl_s": round(dt_s, 3),
                                "mbps": round(mbps, 2),
                            })
                    self.store.end_phase(span, "SKIPPED" if res.skipped else "OK", res.skip_reason)
                    return res
                except Exception as ex:
                    self.store.end_phase(span, "FAILED", str(ex))
                    raise
            return _wrapped

        self._patch(mod_io_ecmwf, "download_ifs_short_0p1", _wrap_dl_ifs_short)
        self._patch(mod_io_ecmwf, "stream_download_and_parse_ifs_medium_0p1", self._wrap_phase("Stream IFS Medium 0.1°", "stream"))
        self._patch(mod_io_ecmwf, "stream_download_and_parse_aifs", self._wrap_phase("Stream AIFS Long Terme", "stream"))
        self._patch(mod_io_mf, "download_arome", self._wrap_phase("DL AROME (S3 + PEARO)", "network_dl"))
        self._patch(mod_io_up, "upload_ifs_short", self._wrap_phase("Upload R2 IFS Short", "network_ul"))
        self._patch(mod_io_up, "upload_arome", self._wrap_phase("Upload R2 AROME", "network_ul"))
        self._patch(mod_io_up, "upload_ifs_medium_0p1", self._wrap_phase("Upload R2 IFS Medium 0.1°", "network_ul"))
        self._patch(mod_io_up, "upload_aifs_standalone", self._wrap_phase("Upload R2 AIFS Standalone", "network_ul"))
        self._patch(mod_io_up, "upload_extended", self._wrap_phase("Upload R2 Extended", "network_ul"))
        self._patch(mod_compute, "compute_ifs_short_0p1", self._wrap_phase("Compute IFS Short 0.1°", "compute"))
        self._patch(mod_compute, "compute_arome", self._wrap_phase("Compute AROME 0.025°", "compute"))
        self._patch(mod_compute, "finalize_ifs_medium_0p1", self._wrap_phase("Finalize IFS Medium 0.1°", "compute"))
        self._patch(mod_compute, "compute_extended_splice", self._wrap_phase("Splice C Extended", "compute"))

        # --- IFS Short 0.1° (C core & final) ---
        try:
            from src.c_bridge.short_term.ifs_short_c import IfsShortCParser
            import src.IFS.final_ifs_0p1 as mod_final_ifs01

            def _wrap_ifs_short_parse_step(orig):
                @functools.wraps(orig)
                def _wrapped(self_parser, step_hours, dt_hours, inputs, out=None):
                    t0 = time.perf_counter()
                    arr, st = orig(self_parser, step_hours, dt_hours, inputs, out=out)
                    wall_ms = (time.perf_counter() - t0) * 1000.0
                    self.store.append("ifs_short_parse_steps", {
                        "step": int(step_hours),
                        "scan_ms": round(float(st.get("scan_ms", 0.0)), 2),
                        "decode_ms": round(float(st.get("decode_ms", 0.0)), 2),
                        "compute_ms": round(float(st.get("compute_ms", 0.0)), 2),
                        "total_ms": round(float(st.get("total_ms", 0.0)), 2),
                        "wall_ms": round(wall_ms, 2),
                        "members": int(st.get("n_ens_members_found", 0)),
                        "t_min": round(float(st.get("t_min", 0.0)), 1),
                        "t_max": round(float(st.get("t_max", 0.0)), 1),
                        "pop_max": round(float(st.get("pop_max", 0.0)), 1),
                    })
                    return arr, st
                return _wrapped

            self._patch(IfsShortCParser, "parse_step", _wrap_ifs_short_parse_step)
            self._patch(mod_final_ifs01, "load_short_term_history", self._wrap_op("ifs_short_final_ops", "load_short_term_history"))
            self._patch(mod_final_ifs01, "unpack_short_history_c", self._wrap_op("ifs_short_final_ops", "unpack_short_history_c"))
            self._patch(mod_final_ifs01, "interpolate_short_term_3h_to_1h", self._wrap_op("ifs_short_final_ops", "interpolate_short_term_3h_to_1h"))
            self._patch(mod_final_ifs01, "pack_short_history_c", self._wrap_op("ifs_short_final_ops", "pack_short_history_c"))
            self._patch(mod_final_ifs01, "save_short_term_history", self._wrap_op("ifs_short_final_ops", "save_short_term_history"))
            self._patch(mod_final_ifs01, "downscale_ifs_short_0p1_to_0p25", self._wrap_op("ifs_short_final_ops", "downscale_ifs_short_0p1_to_0p25"))

            def _wrap_ser_short(orig):
                @functools.wraps(orig)
                def _wrapped(*args, **kwargs):
                    t0 = time.perf_counter()
                    res = orig(*args, **kwargs)
                    self.store.append("ifs_short_final_ops", {
                        "op": "serialize_short_term_buf",
                        "duration_s": round(time.perf_counter() - t0, 4),
                        "c_ms": round(float(res.get("elapsed_ms", 0.0)), 2),
                        "t_rel_s": round(time.time() - self.store.t0_wall, 3),
                    })
                    return res
                return _wrapped

            self._patch(mod_final_ifs01, "serialize_short_term_buf", _wrap_ser_short)
        except Exception:
            pass

        # --- AROME 0.025° ---
        try:
            import src.download_scripts.download_arome as mod_dl_arome
            import src.AROME.parse_arome as mod_parse_arome
            import src.AROME.create_final_arome as mod_final_arome

            def _wrap_s3_file(orig):
                @functools.wraps(orig)
                def _wrapped(url, output_path, logger=None):
                    t0 = time.perf_counter()
                    res = orig(url, output_path, logger=logger)
                    dt_s = time.perf_counter() - t0
                    b = int(res.get("bytes", 0))
                    mb = b / (1024 ** 2)
                    mbps = (b * 8.0 / dt_s / 1e6) if dt_s > 0 else 0.0
                    self.store.append("arome_s3_files", {
                        "file": Path(output_path).name,
                        "mb": round(mb, 2),
                        "dl_s": round(dt_s, 3),
                        "mbps": round(mbps, 2),
                        "cached": bool(res.get("cached", False)),
                        "success": bool(res.get("success", False)),
                    })
                    return res
                return _wrapped

            self._patch(mod_dl_arome, "download_s3_file", _wrap_s3_file)
            self._patch(mod_dl_arome, "detect_latest_deterministic_s3_run", self._wrap_op("arome_parse_ops", "detect_s3_run"))
            self._patch(mod_dl_arome, "download_deterministic_sp1", self._wrap_op("arome_parse_ops", "download_deterministic_sp1_total"))
            self._patch(mod_dl_arome, "download_pearo_ensemble_precip", self._wrap_op("arome_parse_ops", "download_pearo_ensemble_precip"))

            self._patch(mod_parse_arome, "load_arome_data", self._wrap_op("arome_parse_ops", "load_arome_data_eccodes"))
            self._patch(mod_parse_arome, "compute_spatio_temporal_thunderstorm_prob", self._wrap_op("arome_parse_ops", "compute_thunderstorm_prob"))
            self._patch(mod_parse_arome, "compute_spatio_temporal_pop", self._wrap_op("arome_parse_ops", "compute_spatio_temporal_pop"))

            def _wrap_assemble_arome(orig):
                @functools.wraps(orig)
                def _wrapped(*args, **kwargs):
                    t0 = time.perf_counter()
                    res = orig(*args, **kwargs)
                    self.store.append("arome_assemble_steps", {
                        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    })
                    return res
                return _wrapped

            self._patch(mod_parse_arome, "assemble_arome_step_direct_numba", _wrap_assemble_arome)

            self._patch(mod_final_arome, "assemble_72h_matrix", self._wrap_op("arome_final_ops", "assemble_72h_matrix"))
            self._patch(mod_final_arome, "load_short_term_history", self._wrap_op("arome_final_ops", "load_short_term_history"))
            self._patch(mod_final_arome, "fill_past_hours_from_history", self._wrap_op("arome_final_ops", "fill_past_hours_from_history"))
            self._patch(mod_final_arome, "clean_clouds_and_wind_numba", self._wrap_op("arome_final_ops", "clean_clouds_and_wind_numba"))
            self._patch(mod_final_arome, "save_short_term_history", self._wrap_op("arome_final_ops", "save_short_term_history"))

            def _wrap_ser_arome_bin(orig):
                @functools.wraps(orig)
                def _wrapped(*args, **kwargs):
                    t0 = time.perf_counter()
                    res = orig(*args, **kwargs)
                    dt_s = time.perf_counter() - t0
                    tb = int(res.get("total_bytes", 0))
                    self.store.append("arome_final_ops", {
                        "op": "serialize_short_term_bin",
                        "duration_s": round(dt_s, 4),
                        "c_ms": round(float(res.get("elapsed_ms", 0.0)), 2),
                        "total_mb": round(tb / (1024 ** 2), 2),
                        "rate_mbs": round((tb / (1024 ** 2)) / max(1e-6, dt_s), 1),
                        "t_rel_s": round(time.time() - self.store.t0_wall, 3),
                    })
                    return res
                return _wrapped

            self._patch(mod_final_arome, "serialize_short_term_bin", _wrap_ser_arome_bin)
        except Exception:
            pass

        # --- IFS Moyen Terme 0.1° ---
        try:
            import src.IFS.download_and_run_parse_ifs_medium_0p1 as mod_ifs_med_dl
            import src.IFS.final_ifs_medium_0p1 as mod_ifs_med_fin
            from src.c_bridge.mid_term.ifs_mid_c import IfsMidTermCParser
            from src.c_bridge.serializer import MediumBinStream

            def _wrap_dl_med_step(orig):
                @functools.wraps(orig)
                def _wrapped(step, *args, **kwargs):
                    res = orig(step, *args, **kwargs)
                    b = int(res.get("total_bytes", 0))
                    dt_s = float(res.get("total_s", 0.0))
                    mbps = (b * 8.0 / dt_s / 1e6) if dt_s > 0 else 0.0
                    self.store.append("ifs_med_dl_steps", {
                        "step": int(step),
                        "mirror": res.get("mirror", ""),
                        "mb": round(b / (1024 ** 2), 2),
                        "dl_s": round(dt_s, 3),
                        "mbps": round(mbps, 2),
                        "from_cache": bool(res.get("from_cache", False)),
                    })
                    return res
                return _wrapped

            self._patch(mod_ifs_med_dl, "download_ifs_medium_step", _wrap_dl_med_step)

            def _wrap_ifs_med_parse_step(orig):
                @functools.wraps(orig)
                def _wrapped(self_parser, step_hours, dt_hours, inputs, out=None):
                    t0 = time.perf_counter()
                    arr, st = orig(self_parser, step_hours, dt_hours, inputs, out=out)
                    wall_ms = (time.perf_counter() - t0) * 1000.0
                    self.store.append("ifs_med_parse_steps", {
                        "step": int(step_hours),
                        "scan_ms": round(float(st.get("scan_ms", 0.0)), 2),
                        "decode_ms": round(float(st.get("decode_ms", 0.0)), 2),
                        "compute_ms": round(float(st.get("compute_ms", 0.0)), 2),
                        "total_ms": round(float(st.get("total_ms", 0.0)), 2),
                        "wall_ms": round(wall_ms, 2),
                        "members": int(st.get("n_ens_members_found", 0)),
                    })
                    return arr, st
                return _wrapped

            self._patch(IfsMidTermCParser, "parse_step", _wrap_ifs_med_parse_step)

            def _wrap_med_push(orig):
                @functools.wraps(orig)
                def _wrapped(self_stream, step_hours, pts):
                    t0 = time.perf_counter()
                    res = orig(self_stream, step_hours, pts)
                    self.store.append("ifs_med_push_steps", {
                        "step": int(step_hours),
                        "push_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    })
                    return res
                return _wrapped

            def _wrap_med_finish(orig):
                @functools.wraps(orig)
                def _wrapped(self_stream):
                    t0 = time.perf_counter()
                    res = orig(self_stream)
                    self.store.append("ifs_med_final_ops", {
                        "op": "MediumBinStream.finish",
                        "duration_s": round(time.perf_counter() - t0, 4),
                        "c_ms": round(float(res.get("elapsed_ms", 0.0)), 2),
                        "total_gb": round(int(res.get("total_bytes", 0)) / (1024 ** 3), 3),
                        "t_rel_s": round(time.time() - self.store.t0_wall, 3),
                    })
                    return res
                return _wrapped

            self._patch(MediumBinStream, "push_step", _wrap_med_push)
            self._patch(MediumBinStream, "finish", _wrap_med_finish)
            self._patch(mod_ifs_med_fin, "create_final_ifs_medium_0p1_bin", self._wrap_op("ifs_med_final_ops", "create_final_ifs_medium_0p1_bin"))
            self._patch(mod_ifs_med_fin, "downscale_ifs_medium_0p1_to_0p25", self._wrap_op("ifs_med_final_ops", "downscale_ifs_medium_0p1_to_0p25"))
            self._patch(mod_ifs_med_fin, "assemble_spliced_extended_bin", self._wrap_op("extended_ops", "assemble_spliced_extended_bin"))
            self._patch(mod_ifs_med_fin, "splice_extended_bin", self._wrap_op("extended_ops", "splice_extended_bin"))
        except Exception:
            pass

        # --- AIFS Long Terme ---
        try:
            import src.AIFS.generate_aifs_global_forecast as mod_aifs
            import src.download_scripts.download_ifs as mod_dl_ifs

            self._patch(mod_dl_ifs, "download_aifs_worker", self._wrap_op("aifs_ops", "download_aifs_worker"))
            self._patch(mod_aifs, "_warmup_numba_kernels", self._wrap_op("aifs_ops", "_warmup_numba_kernels"))

            def _wrap_decode_aifs_step(orig):
                @functools.wraps(orig)
                def _wrapped(step_file_path, max_workers=None):
                    p = Path(step_file_path)
                    sz_mb = p.stat().st_size / (1024 ** 2) if p.exists() else 0.0
                    t0 = time.perf_counter()
                    res = orig(step_file_path, max_workers=max_workers)
                    dt_s = time.perf_counter() - t0
                    self.store.append("aifs_decode_steps", {
                        "file": p.name,
                        "mb": round(sz_mb, 2),
                        "decode_s": round(dt_s, 3),
                        "rate_mbs": round(sz_mb / max(1e-6, dt_s), 2),
                    })
                    return res
                return _wrapped

            def _wrap_aifs_day(orig):
                @functools.wraps(orig)
                def _wrapped(*args, **kwargs):
                    day_num = kwargs.get("day_num", args[1] if len(args) > 1 else -1)
                    t0 = time.perf_counter()
                    res = orig(*args, **kwargs)
                    self.store.append("aifs_days", {
                        "day": f"J+{day_num}",
                        "calc_s": round(time.perf_counter() - t0, 3),
                    })
                    return res
                return _wrapped

            self._patch(mod_aifs, "decode_single_aifs_step_file", _wrap_decode_aifs_step)
            self._patch(mod_aifs, "_process_and_inject_day_by_latitude", _wrap_aifs_day)
        except Exception:
            pass

        # --- Upload Cloudflare R2 ---
        try:
            import src.upload_scripts.upload_to_r2 as mod_r2

            def _wrap_r2_file(orig):
                @functools.wraps(orig)
                def _wrapped(s3_client, bucket_name, local_path, s3_key, *args, **kwargs):
                    p = Path(local_path)
                    sz = p.stat().st_size if p.exists() else 0
                    t0 = time.perf_counter()
                    res = orig(s3_client, bucket_name, local_path, s3_key, *args, **kwargs)
                    dt_s = time.perf_counter() - t0
                    mb = sz / (1024 ** 2)
                    self.store.append("r2_uploads", {
                        "s3_key": str(s3_key),
                        "mb": round(mb, 2),
                        "duration_s": round(dt_s, 3),
                        "mbs": round(mb / max(1e-6, dt_s), 2),
                        "mbps": round((sz * 8.0 / max(1e-6, dt_s)) / 1e6, 2),
                    })
                    return res
                return _wrapped

            self._patch(mod_r2, "upload_file_to_r2", _wrap_r2_file)
        except Exception:
            pass

        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        for obj, attr, orig in reversed(self._patches):
            try:
                setattr(obj, attr, orig)
            except Exception:
                pass
        self._patches.clear()


# ==============================================================================
# 6. GÉNÉRATEUR DE RAPPORT COMPLET (MD + CSV + JSON + PNG)
# ==============================================================================

class ReportGenerator:
    """Produit report.md, telemetry.csv, benchmark_data.json et charts/*.png."""

    def __init__(
        self,
        report_dir: Path,
        hw: Dict[str, Any],
        store: BenchmarkStore,
        total_wall_s: float,
        exit_code: int,
        no_plots: bool = False,
    ):
        self.report_dir = report_dir
        self.hw = hw
        self.store = store
        self.total_wall_s = total_wall_s
        self.exit_code = exit_code
        self.no_plots = no_plots

    def _write_csv(self) -> Optional[Path]:
        rows = self.store.telemetry
        if not rows:
            return None
        csv_path = self.report_dir / "telemetry.csv"
        fieldnames = list(rows[0].keys())
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        return csv_path

    def _write_json(self) -> Path:
        json_path = self.report_dir / "benchmark_data.json"
        payload = {
            "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "total_wall_s": round(self.total_wall_s, 3),
            "exit_code": self.exit_code,
            "hardware": self.hw,
            "ram_guard_decisions": self.store.ram_guard_decisions,
            "phases": [
                {
                    "name": p.name,
                    "category": p.category,
                    "thread_name": p.thread_name,
                    "start_rel_s": round(p.start_ts - self.store.t0_wall, 3),
                    "end_rel_s": round((p.end_ts or p.start_ts) - self.store.t0_wall, 3),
                    "duration_s": round(p.duration_s, 3),
                    "status": p.status,
                    "detail": p.detail,
                }
                for p in self.store.phases
            ],
            "ifs_short_dl_steps": self.store.ifs_short_dl_steps,
            "ifs_short_parse_steps": self.store.ifs_short_parse_steps,
            "ifs_short_final_ops": self.store.ifs_short_final_ops,
            "arome_s3_files": self.store.arome_s3_files,
            "arome_parse_ops": self.store.arome_parse_ops,
            "arome_assemble_steps": self.store.arome_assemble_steps,
            "arome_final_ops": self.store.arome_final_ops,
            "ifs_med_dl_steps": self.store.ifs_med_dl_steps,
            "ifs_med_parse_steps": self.store.ifs_med_parse_steps,
            "ifs_med_push_steps": self.store.ifs_med_push_steps,
            "ifs_med_final_ops": self.store.ifs_med_final_ops,
            "aifs_decode_steps": self.store.aifs_decode_steps,
            "aifs_days": self.store.aifs_days,
            "aifs_ops": self.store.aifs_ops,
            "extended_ops": self.store.extended_ops,
            "r2_uploads": self.store.r2_uploads,
            "telemetry": self.store.telemetry,
        }
        json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return json_path

    def _generate_charts(self) -> List[Path]:
        if self.no_plots or not self.store.telemetry:
            return []
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
        except Exception:
            return []

        charts_dir = self.report_dir / "charts"
        charts_dir.mkdir(parents=True, exist_ok=True)
        generated: List[Path] = []
        tel = self.store.telemetry
        ts = [r["t_rel_s"] for r in tel]

        # 1. CPU & Processus
        p1 = charts_dir / "cpu_usage.png"
        fig, ax = plt.subplots(figsize=(13, 5))
        ax.plot(ts, [r["cpu_total_pct"] for r in tel], label="CPU Système (%)", linewidth=1.3)
        ax.plot(ts, [r["core_max_pct"] for r in tel], label="Cœur max (%)", linewidth=0.9, alpha=0.7)
        ax.set_title("Charge CPU Temps Réel")
        ax.set_xlabel("Temps (s)")
        ax.set_ylabel("CPU (%)")
        ax.set_ylim(0, 105)
        ax.grid(True, alpha=0.3)
        ax.legend(loc="upper right")
        fig.tight_layout()
        fig.savefig(p1, dpi=140)
        plt.close(fig)
        generated.append(p1)

        # 2. RAM & tmpfs ventilé
        p2 = charts_dir / "ram_tmpfs.png"
        fig, ax = plt.subplots(figsize=(13, 5))
        ax.plot(ts, [r["mem_used_gb"] for r in tel], label="RAM Système utilisée (Go)", linewidth=1.4)
        ax.plot(ts, [r["proc_rss_mb"] / 1024.0 for r in tel], label="RSS Processus+Enfants (Go)", linewidth=1.3)
        ax.plot(ts, [r["ram_dir_total_gb"] for r in tel], label="ram_dir tmpfs total (Go)", linewidth=1.3)
        ax.plot(ts, [r["ram_bins_gb"] for r in tel], label="ram_dir .bin/.json (Go)", linewidth=1.0, linestyle="--")
        ax.set_title("Consommation RAM & tmpfs Temps Réel")
        ax.set_xlabel("Temps (s)")
        ax.set_ylabel("Go")
        ax.grid(True, alpha=0.3)
        ax.legend(loc="upper right")
        fig.tight_layout()
        fig.savefig(p2, dpi=140)
        plt.close(fig)
        generated.append(p2)

        # 3. Débit Réseau RX / TX
        p3 = charts_dir / "network_throughput.png"
        fig, ax = plt.subplots(figsize=(13, 5))
        ax.plot(ts, [r["net_rx_mbps"] for r in tel], label="Download RX (Mbps)", linewidth=1.2)
        ax.plot(ts, [r["net_tx_mbps"] for r in tel], label="Upload TX (Mbps)", linewidth=1.2)
        ax.set_title("Débit Réseau Temps Réel (Download RX vs Upload TX)")
        ax.set_xlabel("Temps (s)")
        ax.set_ylabel("Mbps")
        ax.grid(True, alpha=0.3)
        ax.legend(loc="upper right")
        fig.tight_layout()
        fig.savefig(p3, dpi=140)
        plt.close(fig)
        generated.append(p3)

        # 4. Décomposition C (Decode vs Compute) par pas
        if self.store.ifs_short_parse_steps or self.store.ifs_med_parse_steps:
            p4 = charts_dir / "c_parse_breakdown.png"
            fig, axes = plt.subplots(1, 2, figsize=(14, 5))
            for ax_i, (title, rows) in enumerate((
                ("IFS Short 0.1° (ms/pas)", self.store.ifs_short_parse_steps),
                ("IFS Medium 0.1° (ms/pas)", self.store.ifs_med_parse_steps),
            )):
                ax = axes[ax_i]
                if rows:
                    x = list(range(len(rows)))
                    dec = [r["decode_ms"] for r in rows]
                    comp = [r["compute_ms"] for r in rows]
                    ax.bar(x, dec, label="Decode (ecCodes)", width=0.8)
                    ax.bar(x, comp, bottom=dec, label="Compute (C)", width=0.8)
                    ax.set_xticks(x[::max(1, len(x) // 10)])
                    ax.set_xticklabels([f"H+{rows[i]['step']}" for i in x[::max(1, len(x) // 10)]], rotation=35, fontsize=8)
                ax.set_title(title)
                ax.set_ylabel("ms")
                ax.grid(True, alpha=0.3)
                ax.legend()
            fig.tight_layout()
            fig.savefig(p4, dpi=140)
            plt.close(fig)
            generated.append(p4)

        return generated

    def _phase_telemetry_stats(self, phase: PhaseSpan) -> Dict[str, float]:
        t0 = phase.start_ts - self.store.t0_wall
        t1 = (phase.end_ts or time.time()) - self.store.t0_wall
        sub = [r for r in self.store.telemetry if t0 <= r["t_rel_s"] <= t1]
        if not sub:
            return {"cpu_mean": 0.0, "cpu_max": 0.0, "rss_max_gb": 0.0, "ram_dir_max_gb": 0.0, "rx_mean": 0.0, "tx_mean": 0.0}
        return {
            "cpu_mean": statistics.fmean(r["cpu_total_pct"] for r in sub),
            "cpu_max": max(r["cpu_total_pct"] for r in sub),
            "rss_max_gb": max(r["proc_rss_mb"] for r in sub) / 1024.0,
            "ram_dir_max_gb": max(r["ram_dir_total_gb"] for r in sub),
            "rx_mean": statistics.fmean(r["net_rx_mbps"] for r in sub),
            "tx_mean": statistics.fmean(r["net_tx_mbps"] for r in sub),
        }

    def _build_gantt_ascii(self) -> str:
        if not self.store.phases or self.total_wall_s <= 0:
            return "(aucune phase)"
        width = 60
        lines = ["```text"]
        for p in self.store.phases:
            s0 = max(0.0, p.start_ts - self.store.t0_wall)
            s1 = max(s0, (p.end_ts or time.time()) - self.store.t0_wall)
            i0 = min(width - 1, int(s0 / self.total_wall_s * width))
            i1 = max(i0 + 1, min(width, int(s1 / self.total_wall_s * width + 0.99)))
            bar = "." * i0 + "#" * (i1 - i0) + "." * (width - i1)
            lines.append(f"{p.name:<28s} [{bar}] {s0:6.1f}s -> {s1:6.1f}s ({p.duration_s:6.1f}s) {p.status}")
        lines.append("```")
        return "\n".join(lines)

    def _build_markdown(self, chart_paths: List[Path]) -> str:
        tel = self.store.telemetry
        cpu_st = summarize_series([r["cpu_total_pct"] for r in tel])
        rss_st = summarize_series([r["proc_rss_mb"] / 1024.0 for r in tel])
        mem_st = summarize_series([r["mem_used_gb"] for r in tel])
        ram_dir_st = summarize_series([r["ram_dir_total_gb"] for r in tel])
        rx_st = summarize_series([r["net_rx_mbps"] for r in tel])
        tx_st = summarize_series([r["net_tx_mbps"] for r in tel])

        dl_total_mb = tel[-1]["net_rx_cum_mb"] if tel else 0.0
        ul_total_mb = tel[-1]["net_tx_cum_mb"] if tel else 0.0
        disk_w_mb = tel[-1]["disk_write_cum_mb"] if tel else 0.0
        disk_r_mb = tel[-1]["disk_read_cum_mb"] if tel else 0.0

        sum_phase_s = sum(p.duration_s for p in self.store.phases)
        overlap_gain_s = max(0.0, sum_phase_s - self.total_wall_s)

        md: List[str] = []
        md.append(f"# Rapport de Benchmark Complet — TheMeteo Pipeline\n")
        md.append(f"- **Date UTC** : {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ')}")
        md.append(f"- **Durée murale totale** : **{self.total_wall_s:.2f} s** ({self.total_wall_s / 60.0:.2f} min) | **Exit code** : `{self.exit_code}`")
        md.append(f"- **Somme brute des phases** : {sum_phase_s:.2f} s → **Gain par parallélisme I/O ↔ CPU** : **{overlap_gain_s:.2f} s**\n")

        # SECTION 1 — KPIs
        md.append("## 1. Résumé Exécutif & KPIs Globaux\n")
        md.append("| Indicateur | Valeur |")
        md.append("| :--- | ---: |")
        md.append(f"| CPU système moyen / pic | {cpu_st['mean']:.1f}% / {cpu_st['max']:.1f}% |")
        md.append(f"| RSS processus+enfants moyen / pic | {rss_st['mean']:.2f} Go / {rss_st['max']:.2f} Go |")
        md.append(f"| RAM système utilisée pic | {mem_st['max']:.2f} Go / {self.hw['mem_total_gb']:.2f} Go |")
        md.append(f"| `ram_dir` tmpfs pic | {ram_dir_st['max']:.2f} Go |")
        md.append(f"| Débit Réseau RX (DL) moy / p95 / pic | {rx_st['mean']:.1f} / {rx_st['p95']:.1f} / {rx_st['max']:.1f} Mbps |")
        md.append(f"| Débit Réseau TX (UL) moy / p95 / pic | {tx_st['mean']:.1f} / {tx_st['p95']:.1f} / {tx_st['max']:.1f} Mbps |")
        md.append(f"| Volume réseau cumulé RX / TX | {dl_total_mb / 1024.0:.2f} Go / {ul_total_mb / 1024.0:.2f} Go |")
        md.append(f"| I/O Disque physique processus (R / W) | {disk_r_mb:.1f} Mo / {disk_w_mb:.1f} Mo |\n")

        # SECTION 2 — Matériel & RAM Guard
        md.append("## 2. Matériel, Environnement & Décisions RAM Guard\n")
        md.append(f"- **Machine** : `{self.hw['hostname']}` | Kernel `{self.hw['kernel']}` | Python `{self.hw['python_version']}` | Numba `{self.hw['numba_version']}`")
        md.append(f"- **CPU** : {self.hw['cpu_model']} ({self.hw['cpu_physical']} cœurs physiques / {self.hw['cpu_logical']} threads, max {self.hw['cpu_max_mhz']} MHz)")
        md.append(f"- **RAM / Swap** : {self.hw['mem_total_gb']} Go / {self.hw['swap_total_gb']} Go")
        md.append(f"- **libthemeteo.so** : `{self.hw['libthemeteo_so']}`")
        md.append(f"- **CLI** : `{' '.join(self.hw['cli_args'])}`")
        if self.store.ram_guard_decisions:
            md.append("\n**Décisions RAM Guard (Cycle 1)** :")
            for d in self.store.ram_guard_decisions:
                md.append(f"- `t={d['t_rel_s']}s` : `overlap_ok={d['overlap_ok']}` ({d['free_gb']} Go libres vs seuil {d['required_gb']} Go)")
        md.append("")

        # SECTION 3 — Chronologie & Gantt
        md.append("## 3. Chronologie des Phases & Diagramme de Gantt\n")
        md.append(self._build_gantt_ascii())
        md.append("\n| Phase | Catégorie | Thread | Début (s) | Durée (s) | Statut | CPU moy/max | RSS pic (Go) | tmpfs pic (Go) | RX/TX moy (Mbps) |")
        md.append("| :--- | :--- | :--- | ---: | ---: | :--- | ---: | ---: | ---: | ---: |")
        for p in self.store.phases:
            ps = self._phase_telemetry_stats(p)
            md.append(
                f"| {p.name} | {p.category} | {p.thread_name} | {p.start_ts - self.store.t0_wall:.1f} | "
                f"{p.duration_s:.2f} | {p.status} | {ps['cpu_mean']:.1f}%/{ps['cpu_max']:.1f}% | "
                f"{ps['rss_max_gb']:.2f} | {ps['ram_dir_max_gb']:.2f} | {ps['rx_mean']:.1f}/{ps['tx_mean']:.1f} |"
            )
        md.append("")

        # SECTION 4 — Analyse Granulaire par Modèle
        md.append("## 4. Analyse Granulaire par Modèle & par Pas\n")

        # 4.1 IFS Short 0.1°
        md.append("### 4.1 IFS Court Terme 0.1° (+ Downscale 0.25°)\n")
        if self.store.ifs_short_dl_steps or self.store.ifs_short_parse_steps:
            dl_map = {r["step"]: r for r in self.store.ifs_short_dl_steps}
            pa_map = {r["step"]: r for r in self.store.ifs_short_parse_steps}
            all_steps = sorted(set(dl_map) | set(pa_map))
            md.append("| Pas | Miroir | DL (Mo) | DL (s) | Débit (Mbps) | Scan (ms) | Decode (ms) | Compute (ms) | Total C (ms) | Wall (ms) | Membres |")
            md.append("| ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
            for s in all_steps:
                d = dl_map.get(s, {})
                p = pa_map.get(s, {})
                md.append(
                    f"| H+{s:03d} | {d.get('mirror', '-')} | {d.get('mb', 0):.2f} | {d.get('dl_s', 0):.2f} | "
                    f"{d.get('mbps', 0):.1f} | {p.get('scan_ms', 0):.1f} | {p.get('decode_ms', 0):.1f} | "
                    f"{p.get('compute_ms', 0):.1f} | {p.get('total_ms', 0):.1f} | {p.get('wall_ms', 0):.1f} | {p.get('members', 0)}/50 |"
                )
            if self.store.ifs_short_parse_steps:
                dec_st = summarize_series([r["decode_ms"] for r in self.store.ifs_short_parse_steps])
                cmp_st = summarize_series([r["compute_ms"] for r in self.store.ifs_short_parse_steps])
                tot_st = summarize_series([r["total_ms"] for r in self.store.ifs_short_parse_steps])
                tot_s = max(1e-6, tot_st["sum"])
                md.append(
                    f"\n- **Agrégat C IFS Short** : Decode={dec_st['sum']/1000:.2f}s ({100*dec_st['sum']/tot_s:.1f}%), "
                    f"Compute={cmp_st['sum']/1000:.2f}s ({100*cmp_st['sum']/tot_s:.1f}%), "
                    f"Total C={tot_s/1000:.2f}s | p50={tot_st['p50']:.1f}ms, p95={tot_st['p95']:.1f}ms, max={tot_st['max']:.1f}ms"
                )
        if self.store.ifs_short_final_ops:
            md.append("\n**Étapes internes `create_final_ifs_0p1_bin` (agrégées)** :\n")
            md.append("| Opération | Appels | Durée totale (s) | C pur total (ms) |")
            md.append("| :--- | ---: | ---: | ---: |")
            agg_ops: Dict[str, List[float]] = {}
            for op in self.store.ifs_short_final_ops:
                entry = agg_ops.setdefault(op["op"], [0, 0.0, 0.0])
                entry[0] += 1
                entry[1] += float(op["duration_s"])
                entry[2] += float(op.get("c_ms", 0.0))
            for op_name, (cnt, dur_s, c_ms) in agg_ops.items():
                c_str = f"{c_ms:.1f}" if c_ms > 0 else "-"
                md.append(f"| `{op_name}` | {int(cnt)} | {dur_s:.3f} | {c_str} |")
        md.append("")

        # 4.2 AROME
        md.append("### 4.2 AROME 0.025° (+ PE-AROME)\n")
        if self.store.arome_s3_files:
            md.append("| Fichier S3 | Taille (Mo) | DL (s) | Débit (Mbps) | Cache |")
            md.append("| :--- | ---: | ---: | ---: | :--- |")
            for f in self.store.arome_s3_files:
                md.append(f"| `{f['file']}` | {f['mb']:.2f} | {f['dl_s']:.2f} | {f['mbps']:.1f} | {f['cached']} |")
        if self.store.arome_parse_ops or self.store.arome_final_ops:
            md.append("\n**Étapes internes AROME (Parsing + Finalisation)** :\n")
            md.append("| Opération | Durée (s) | Détail |")
            md.append("| :--- | ---: | :--- |")
            for op in self.store.arome_parse_ops + self.store.arome_final_ops:
                extra = f"{op.get('rate_mbs', '')} Mo/s (C: {op.get('c_ms', '')} ms)" if "rate_mbs" in op else ""
                md.append(f"| `{op['op']}` | {op['duration_s']:.3f} | {extra} |")
        if self.store.arome_assemble_steps:
            asm_st = summarize_series([r["duration_ms"] for r in self.store.arome_assemble_steps])
            md.append(f"\n- **Assemblage Numba par pas** ({int(asm_st['count'])} pas) : sum={asm_st['sum']/1000:.2f}s, mean={asm_st['mean']:.1f}ms, p95={asm_st['p95']:.1f}ms, max={asm_st['max']:.1f}ms")
        md.append("")

        # 4.3 IFS Medium 0.1°
        md.append("### 4.3 IFS Moyen Terme 0.1° (Streaming C)\n")
        if self.store.ifs_med_dl_steps or self.store.ifs_med_parse_steps:
            dl_map = {r["step"]: r for r in self.store.ifs_med_dl_steps}
            pa_map = {r["step"]: r for r in self.store.ifs_med_parse_steps}
            pu_map = {r["step"]: r for r in self.store.ifs_med_push_steps}
            all_steps = sorted(set(dl_map) | set(pa_map))
            md.append("| Pas | Miroir | DL (Mo) | DL (s) | Débit (Mbps) | Scan (ms) | Decode (ms) | Compute (ms) | Total C (ms) | Push Bin (ms) | Membres |")
            md.append("| ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
            for s in all_steps:
                d = dl_map.get(s, {})
                p = pa_map.get(s, {})
                pu = pu_map.get(s, {})
                md.append(
                    f"| H+{s:03d} | {d.get('mirror', '-')} | {d.get('mb', 0):.2f} | {d.get('dl_s', 0):.2f} | "
                    f"{d.get('mbps', 0):.1f} | {p.get('scan_ms', 0):.1f} | {p.get('decode_ms', 0):.1f} | "
                    f"{p.get('compute_ms', 0):.1f} | {p.get('total_ms', 0):.1f} | {pu.get('push_ms', 0):.1f} | {p.get('members', 0)}/50 |"
                )
        if self.store.ifs_med_final_ops:
            md.append("\n**Finalisation & Downscale IFS Medium 0.1°** :\n")
            md.append("| Opération | Durée (s) | Détail |")
            md.append("| :--- | ---: | :--- |")
            for op in self.store.ifs_med_final_ops:
                extra = f"{op.get('total_gb', '')} Go (C: {op.get('c_ms', '')} ms)" if "total_gb" in op else ""
                md.append(f"| `{op['op']}` | {op['duration_s']:.3f} | {extra} |")
        md.append("")

        # 4.4 AIFS Long Terme
        md.append("### 4.4 AIFS Long Terme (Standalone)\n")
        if self.store.aifs_ops:
            for op in self.store.aifs_ops:
                md.append(f"- `{op['op']}` : **{op['duration_s']:.3f} s**")
        if self.store.aifs_decode_steps:
            md.append("\n| Fichier GRIB AIFS | Taille (Mo) | Decode (s) | Débit (Mo/s) |")
            md.append("| :--- | ---: | ---: | ---: |")
            for r in self.store.aifs_decode_steps:
                md.append(f"| `{r['file']}` | {r['mb']:.2f} | {r['decode_s']:.3f} | {r['rate_mbs']:.1f} |")
        if self.store.aifs_days:
            md.append("\n| Journée AIFS | Calcul Ward + Injection (s) |")
            md.append("| :--- | ---: |")
            for d in self.store.aifs_days:
                md.append(f"| {d['day']} | {d['calc_s']:.3f} |")
        md.append("")

        # 4.5 Extended + R2
        md.append("### 4.5 Splice C Étendu & 4.6 Téléversements Cloudflare R2\n")
        for op in self.store.extended_ops:
            md.append(f"- `{op['op']}` : **{op['duration_s']:.3f} s**")
        if self.store.r2_uploads:
            md.append("\n| Clé R2 | Taille (Mo) | Durée (s) | Débit (Mo/s) | Débit (Mbps) |")
            md.append("| :--- | ---: | ---: | ---: | ---: |")
            for u in self.store.r2_uploads:
                md.append(f"| `{u['s3_key']}` | {u['mb']:.2f} | {u['duration_s']:.2f} | {u['mbs']:.1f} | {u['mbps']:.1f} |")
        md.append("")

        # SECTION 5 — Télémétrie Système Temps Réel
        md.append("## 5. Télémétrie Système Temps Réel\n")
        if tel:
            md.append("| Métrique | Min | Moy | p50 | p95 | p99 | Max |")
            md.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: |")
            for label, key in (
                ("CPU Système (%)", "cpu_total_pct"),
                ("CPU User (%)", "cpu_user_pct"),
                ("CPU Sys (%)", "cpu_sys_pct"),
                ("CPU IOWait (%)", "cpu_iowait_pct"),
                ("Cœur Max (%)", "core_max_pct"),
                ("RSS Processus (Mo)", "proc_rss_mb"),
                ("RAM Système Utilisée (Go)", "mem_used_gb"),
                ("tmpfs ram_dir (Go)", "ram_dir_total_gb"),
                ("Réseau RX (Mbps)", "net_rx_mbps"),
                ("Réseau TX (Mbps)", "net_tx_mbps"),
            ):
                st = summarize_series([r[key] for r in tel])
                md.append(f"| {label} | {st['min']:.2f} | {st['mean']:.2f} | {st['p50']:.2f} | {st['p95']:.2f} | {st['p99']:.2f} | {st['max']:.2f} |")
            md.append("")
            md.append(_ascii_sparkline([r["cpu_total_pct"] for r in tel], unit="%", title="CPU Système (%)"))
            md.append(_ascii_sparkline([r["ram_dir_total_gb"] for r in tel], unit="Go", title="Occupation tmpfs ram_dir (Go)"))
            md.append(_ascii_sparkline([r["net_rx_mbps"] for r in tel], unit="Mb", title="Débit Download RX (Mbps)"))
            md.append(_ascii_sparkline([r["net_tx_mbps"] for r in tel], unit="Mb", title="Débit Upload TX (Mbps)"))

            if chart_paths:
                md.append("\n**Graphiques générés** :")
                for cp in chart_paths:
                    md.append(f"- `charts/{cp.name}`")

            md.append("\n### Top Pics Observés\n")
            for title, key, fmt in (
                ("Pic RSS Processus", "proc_rss_mb", "{:.1f} Mo"),
                ("Pic tmpfs `ram_dir`", "ram_dir_total_gb", "{:.2f} Go"),
                ("Pic CPU Système", "cpu_total_pct", "{:.1f}%"),
                ("Pic Download RX", "net_rx_mbps", "{:.1f} Mbps"),
                ("Pic Upload TX", "net_tx_mbps", "{:.1f} Mbps"),
            ):
                peak = max(tel, key=lambda r: r[key])
                md.append(
                    f"- **{title}** : {fmt.format(peak[key])} à `t={peak['t_rel_s']}s` "
                    f"(phases: `{peak['active_phases']}` | arome={peak['ram_arome_gb']:.2f}G, "
                    f"ifs_s={peak['ram_ifs_short_gb']:.2f}G, ifs_grib={peak['ram_ifs_grib_gb']:.2f}G, "
                    f"ifs_m={peak['ram_ifs_med_gb']:.2f}G, aifs={peak['ram_aifs_gb']:.2f}G, bins={peak['ram_bins_gb']:.2f}G)"
                )

        # SECTION 6 — Diagnostic Automatique
        md.append("\n## 6. Diagnostic Automatique des Goulots d'Étranglement\n")
        if disk_w_mb > 50.0:
            md.append(f"- ⚠️ **Écritures disque physiques détectées** : {disk_w_mb:.1f} Mo écrits hors tmpfs (`/proc/self/io`).")
        else:
            md.append(f"- ✅ **Zéro écriture SSD confirmé** : seulement {disk_w_mb:.1f} Mo écrits sur disque physique.")
        if tel and max(r["swap_used_gb"] for r in tel) > 0.1:
            md.append("- ⚠️ **Swap utilisé** pendant le run : réduire la concurrence ou abaisser le seuil RAM Guard.")
        if self.store.ifs_short_parse_steps:
            dec_s = sum(r["decode_ms"] for r in self.store.ifs_short_parse_steps) / 1000.0
            cmp_s = sum(r["compute_ms"] for r in self.store.ifs_short_parse_steps) / 1000.0
            md.append(f"- 📊 **IFS Short C** : le décodage GRIB représente {100.0 * dec_s / max(1e-6, dec_s + cmp_s):.1f}% du temps C ({dec_s:.2f}s decode vs {cmp_s:.2f}s compute).")
        if self.store.ifs_med_parse_steps:
            dec_s = sum(r["decode_ms"] for r in self.store.ifs_med_parse_steps) / 1000.0
            cmp_s = sum(r["compute_ms"] for r in self.store.ifs_med_parse_steps) / 1000.0
            md.append(f"- 📊 **IFS Medium C** : le décodage GRIB représente {100.0 * dec_s / max(1e-6, dec_s + cmp_s):.1f}% du temps C ({dec_s:.2f}s decode vs {cmp_s:.2f}s compute).")
        if tel and cpu_st["mean"] < 40.0 and rx_st["mean"] > 50.0:
            md.append("- 🌐 **Pipeline majoritairement I/O-bound** (CPU moyen < 40%, débit réseau soutenu).")
        elif tel and cpu_st["mean"] >= 60.0:
            md.append("- 🔥 **Pipeline fortement CPU-bound** (CPU moyen >= 60%).")

        return "\n".join(md) + "\n"

    def generate(self) -> Path:
        self.report_dir.mkdir(parents=True, exist_ok=True)
        self._write_csv()
        self._write_json()
        charts = self._generate_charts()
        md_path = self.report_dir / "report.md"
        md_path.write_text(self._build_markdown(charts), encoding="utf-8")
        return md_path


# ==============================================================================
# 7. CLI & POINT D'ENTRÉE
# ==============================================================================

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark & Télémétrie Temps Réel Complète du Pipeline TheMeteo"
    )
    # Options pipeline (miroir exact de src/pipeline_orchestrator.py)
    parser.add_argument("--output-dir", type=str, default="data")
    parser.add_argument("--time", type=int, default=None, choices=[0, 6, 12, 18])
    parser.add_argument("--ifs-short-time", "--ifs-0p1-time", dest="ifs_0p1_time", type=str, default=None)
    parser.add_argument("--ifs-medium-time", "--ifs-medium-0p1-time", dest="ifs_medium_0p1_time", type=str, default=None)
    parser.add_argument("--aifs-time", "--ifs-time", dest="aifs_time", type=str, default=None)
    parser.add_argument("--source", type=str, default="ecmwf", choices=["azure", "aws", "google", "ecmwf"])
    parser.add_argument("--threads", type=int, default=10)
    parser.add_argument("--no-arome", action="store_true")
    parser.add_argument("--no-ifs", action="store_true")
    parser.add_argument("--no-ifs-short", "--no-ifs-0p1", dest="no_ifs_0p1", action="store_true")
    parser.add_argument("--no-ifs-medium", "--no-ifs-medium-0p1", dest="no_ifs_medium_0p1", action="store_true")
    parser.add_argument("--no-aifs", action="store_true")
    parser.add_argument("--no-upload", action="store_true")
    parser.add_argument("--dry-run-upload", action="store_true")
    parser.add_argument("--max-age-hours", type=float, default=60.0)
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--keep-bin", action="store_true")
    parser.add_argument("--dedicated-server", "--dedicated_server", "--dedicated", action="store_true", dest="dedicated_server")
    parser.add_argument("--force", action="store_true")

    # Options benchmark
    parser.add_argument("--report-dir", type=str, default=None, help="Dossier de sortie du rapport")
    parser.add_argument("--sample-interval", type=float, default=0.25, help="Intervalle d'échantillonnage télémétrie en secondes (défaut: 0.25)")
    parser.add_argument("--net-iface", type=str, default=None, help="Interface réseau spécifique (défaut: auto)")
    parser.add_argument("--no-plots", action="store_true", help="Désactiver la génération des graphiques PNG")
    return parser


def main() -> int:
    args = build_arg_parser().parse_args()

    from src.orchestrator.runner import DynamicPipelineOrchestrator

    report_dir = (
        Path(args.report_dir)
        if args.report_dir
        else PROJECT_ROOT / "bench_reports" / f"bench_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    )

    orch = DynamicPipelineOrchestrator(
        output_dir=args.output_dir,
        run_time=args.time,
        source=args.source,
        threads=args.threads,
        no_arome=args.no_arome,
        no_ifs=args.no_ifs,
        no_ifs_0p1=args.no_ifs_0p1,
        no_ifs_medium_0p1=args.no_ifs_medium_0p1,
        no_aifs=args.no_aifs,
        no_upload=args.no_upload,
        dry_run_upload=args.dry_run_upload,
        max_age_hours=args.max_age_hours,
        debug=args.debug,
        dedicated_server=args.dedicated_server,
        keep_bin=args.keep_bin,
        force=args.force,
        ifs_run_time=args.aifs_time,
        ifs_0p1_run_time=args.ifs_0p1_time,
        ifs_medium_0p1_run_time=args.ifs_medium_0p1_time,
    )

    t0_wall = time.time()
    store = BenchmarkStore(t0_wall=t0_wall)
    hw = collect_hardware_fingerprint(orch.cfg.ram_dir, sys.argv[1:])
    sampler = SystemTelemetrySampler(
        store=store,
        ram_dir=orch.cfg.ram_dir,
        interval_s=args.sample_interval,
        net_iface=args.net_iface,
    )

    exit_code = 0
    sampler.start()
    try:
        with PipelineInstrumenter(store):
            orch.run()
    except SystemExit as se:
        exit_code = int(se.code) if isinstance(se.code, int) else (1 if se.code else 0)
    except Exception as ex:
        exit_code = 1
        print(f"\n❌ [Bench] Exception pipeline : {ex}", file=sys.stderr, flush=True)
    finally:
        sampler.stop()

    total_wall_s = time.time() - t0_wall
    md_path = ReportGenerator(
        report_dir=report_dir,
        hw=hw,
        store=store,
        total_wall_s=total_wall_s,
        exit_code=exit_code,
        no_plots=args.no_plots,
    ).generate()

    print("\n" + "=" * 88)
    print(f"📊 RAPPORT DE BENCHMARK GÉNÉRÉ : {md_path}")
    print("=" * 88)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
