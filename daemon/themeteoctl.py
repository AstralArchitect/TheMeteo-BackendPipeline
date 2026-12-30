#!/usr/bin/env python3
"""
CLI de pilotage TheMeteo (`themeteoctl`) — 100% Python stdlib.

Installé uniquement en mode fixe (`<install_dir>/themeteoctl` + lien
`~/.local/bin/themeteoctl`). Permet de superviser, lancer, consulter les logs,
reconfigurer, reconstruire, mettre à jour depuis GitHub et désinstaller TheMeteo.
"""

import argparse
import getpass
import glob
import json
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

BUSY_LOCK_PATH = Path("/tmp/themeteo_busy.lock")
ISO_ETC_DIR = Path("/etc/themeteo")
ISO_VAR_DIR = Path("/var/lib/themeteo")
ISO_RUN_DIR = Path("/run/themeteo")
ISO_LIB_DIR = Path("/usr/local/lib/themeteo")
ISO_CONFIG_PATH = ISO_ETC_DIR / "config.json"
ISO_CORE_ENV_PATH = ISO_ETC_DIR / "core.env"
ISO_FREQ_STATUS_PATH = ISO_RUN_DIR / "freq" / "status.json"
ISO_FREQ_OVERRIDE_PATH = ISO_RUN_DIR / "freq-override" / "override.json"
ISO_FREQ_CONFIG_PATH = ISO_ETC_DIR / "freq.conf"
ISO_RTCWAKE_STATUS_PATH = ISO_RUN_DIR / "rtcwake" / "status.json"
ISO_TELEMETRY_STATUS_PATH = ISO_RUN_DIR / "telemetry" / "status.json"
ISO_TELEMETRY_PUBLIC_PATH = ISO_ETC_DIR / "telemetry.public.json"
ISO_TELEMETRY_SOCKET_PATH = ISO_RUN_DIR / "telemetry-ipc" / "events.sock"
ISO_CORE_BUSY_LOCK_PATH = ISO_RUN_DIR / "core" / "busy.lock"
ISO_TELEMETRY_BUSY_LOCK_PATH = ISO_RUN_DIR / "telemetry" / "busy.lock"
ISO_UPDATER_BUSY_LOCK_PATH = ISO_RUN_DIR / "updater" / "busy.lock"
ISO_SYSTEMD_DIR = Path("/etc/systemd/system")
ISO_POLKIT_PATH = Path("/etc/polkit-1/rules.d/50-themeteo.rules")
ISO_TMPFILES_PATH = Path("/etc/tmpfiles.d/themeteo.conf")
ISO_UDEV_PATH = Path("/etc/udev/rules.d/90-themeteo-power.rules")
ISO_CTL_LINK = Path("/usr/local/bin/themeteoctl")
ISO_TEL_CLI_LINK = Path("/usr/local/bin/themeteo-telemetry")

CRON_BEGIN_MARKER = "# BEGIN THEMETEO MANAGED"
CRON_END_MARKER = "# END THEMETEO MANAGED"
VALID_UPLOAD_PROVIDERS: Tuple[str, ...] = ("cloudflare", "gcp", "aws", "azure", "none")
VALID_ENGINES: Tuple[str, ...] = ("auto", "podman", "docker")
VALID_ARCHES: Tuple[str, ...] = ("native", "portable")
ALL_EXTENSIONS: Tuple[str, ...] = ("frequencyconf", "themeteo-rtcwake", "themeteo-telemetry")
DEFAULT_CTL_LINK = Path.home() / ".local" / "bin" / "themeteoctl"


def _is_isolated(cfg: Dict[str, Any]) -> bool:
    return bool(cfg.get("system_isolated", False))


def _resolve_install_paths(config_override: Optional[Path] = None) -> Tuple[Path, Path]:
    if config_override is not None:
        cfg_path = config_override.expanduser().resolve()
        return cfg_path.parent, cfg_path
    env_cfg = os.environ.get("THEMETEOCTL_CONFIG", "").strip()
    if env_cfg:
        cfg_path = Path(env_cfg).expanduser().resolve()
        return cfg_path.parent, cfg_path
    base_dir = Path(__file__).resolve().parent
    local_cfg = base_dir / "config.json"
    if (str(base_dir).startswith(str(ISO_LIB_DIR)) or not local_cfg.is_file()) and ISO_CONFIG_PATH.is_file():
        return ISO_ETC_DIR, ISO_CONFIG_PATH
    return base_dir, local_cfg


def _load_config(config_override: Optional[Path] = None) -> Tuple[Dict[str, Any], Path, Path]:
    install_dir, cfg_path = _resolve_install_paths(config_override)
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Configuration introuvable : {cfg_path}")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError(f"Format JSON invalide dans {cfg_path}")
    if cfg.get("portable", False) or cfg.get("mode") == "portable":
        raise RuntimeError(
            "themeteoctl est réservé aux installations à chemin fixe (indisponible en mode portable)."
        )
    return cfg, install_dir, cfg_path


def _save_config_atomic(cfg_path: Path, cfg: Dict[str, Any]) -> None:
    payload = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
    if _is_isolated(cfg) and cfg_path == ISO_CONFIG_PATH and os.geteuid() != 0:
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".config.", suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            res = subprocess.run(
                ["sudo", "install", "-m", "0640", "-o", "root", "-g", "themeteo", tmp_name, str(cfg_path)],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                raise RuntimeError(f"Échec sauvegarde {cfg_path} : {(res.stderr or res.stdout).strip()}")
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=str(cfg_path.parent))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.chmod(tmp_name, 0o640 if _is_isolated(cfg) else 0o644)
        os.replace(tmp_name, cfg_path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _resolve_runtime_paths(cfg: Dict[str, Any], install_dir: Path) -> Dict[str, Path]:
    p = cfg.get("paths", {})
    def _p(key: str, default: str) -> Path:
        raw = p.get(key, default)
        path = Path(raw).expanduser()
        return path.resolve() if path.is_absolute() else (install_dir / path).resolve()
    is_iso = _is_isolated(cfg)
    daemon_path = (ISO_LIB_DIR / "core" / "themeteo_daemon.py") if is_iso else (install_dir / "themeteo_daemon.py")
    busy_default = str(ISO_CORE_BUSY_LOCK_PATH) if is_iso else str(BUSY_LOCK_PATH)
    return {
        "install_dir": install_dir,
        "state_dir": _p("state_dir", str(ISO_VAR_DIR / "core" / "state") if is_iso else "state"),
        "numba_cache_dir": _p("numba_cache_dir", str(ISO_VAR_DIR / "core" / "numba_cache") if is_iso else "numba_cache"),
        "env_file": _p("env_file", str(ISO_CORE_ENV_PATH) if is_iso else ".env"),
        "busy_lock_path": _p("busy_lock_path", busy_default),
        "daemon": daemon_path,
    }


def _systemd_user_env() -> Dict[str, str]:
    env = dict(os.environ)
    uid = os.getuid()
    runtime_dir = Path(f"/run/user/{uid}")
    bus_sock = runtime_dir / "bus"
    if not env.get("XDG_RUNTIME_DIR") and runtime_dir.is_dir():
        env["XDG_RUNTIME_DIR"] = str(runtime_dir)
    if not env.get("DBUS_SESSION_BUS_ADDRESS") and bus_sock.exists():
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_sock}"
    return env


def _is_bus_unavailable(stderr_text: str) -> bool:
    low = (stderr_text or "").lower()
    return any(
        m in low
        for m in (
            "failed to connect to bus",
            "no medium found",
            "system has not been booted with systemd",
            "failed to get d-bus connection",
            "cannot autolaunch d-bus",
            "transport endpoint is not connected",
        )
    )


def _run_systemctl(args: Sequence[str], capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user"] + list(args),
        capture_output=capture,
        text=True,
        env=_systemd_user_env(),
    )


def _detect_engine(preferred: str = "auto") -> Optional[str]:
    env_override = os.environ.get("CONTAINER_ENGINE", "").strip().lower()
    pref = env_override or (preferred or "auto").strip().lower()
    if pref == "auto":
        for cand in ("podman", "docker"):
            if shutil.which(cand):
                return cand
        return None
    return pref if shutil.which(pref) else None


def _parse_env_file(env_path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            values[k] = v
    return values


def _escape_env_value(val: str) -> str:
    val = str(val)
    if any(ch in val for ch in (" ", "\t", '"', "'", "#", "$", "`")):
        return '"' + val.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return val


def _write_env_atomic(env_path: Path, values: Dict[str, str]) -> None:
    lines = [
        "# Configuration TheMeteo (.env — permissions 0600)",
        "# Modifiable via 'themeteoctl config env'",
    ]
    if "UPLOAD_PROVIDER" in values:
        lines.append(f"UPLOAD_PROVIDER={_escape_env_value(values['UPLOAD_PROVIDER'])}")
    for k in sorted(values.keys()):
        if k == "UPLOAD_PROVIDER":
            continue
        if values[k] != "":
            lines.append(f"{k}={_escape_env_value(values[k])}")
    content = "\n".join(lines) + "\n"

    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=str(env_path.parent))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp_name, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_name, env_path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _read_env_file_for_cfg(cfg: Dict[str, Any], env_path: Path) -> Dict[str, str]:
    if _is_isolated(cfg) and env_path == ISO_CORE_ENV_PATH and os.geteuid() != 0:
        res = subprocess.run(["sudo", "cat", str(env_path)], capture_output=True, text=True)
        if res.returncode != 0:
            return {}
        values: Dict[str, str] = {}
        for raw in res.stdout.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if k:
                values[k] = v
        return values
    return _parse_env_file(env_path)


def _write_env_for_cfg(cfg: Dict[str, Any], env_path: Path, values: Dict[str, str]) -> None:
    if _is_isolated(cfg) and env_path == ISO_CORE_ENV_PATH:
        lines = [
            "# Configuration TheMeteo (.env — permissions 0600 themeteo-core:themeteo-core)",
            "# Modifiable via 'themeteoctl config env'",
        ]
        if "UPLOAD_PROVIDER" in values:
            lines.append(f"UPLOAD_PROVIDER={_escape_env_value(values['UPLOAD_PROVIDER'])}")
        for k in sorted(values.keys()):
            if k == "UPLOAD_PROVIDER":
                continue
            if values[k] != "":
                lines.append(f"{k}={_escape_env_value(values[k])}")
        content = "\n".join(lines) + "\n"
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".core.env.", suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.chmod(tmp_name, 0o600)
            cmd = ["install", "-m", "0600", "-o", "themeteo-core", "-g", "themeteo-core", tmp_name, str(env_path)]
            if os.geteuid() != 0:
                cmd = ["sudo"] + cmd
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError(f"Échec sauvegarde {env_path} : {(res.stderr or res.stdout).strip()}")
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return
    _write_env_atomic(env_path, values)


def _parse_bool(raw: str) -> bool:
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "oui", "on"):
        return True
    if low in ("0", "false", "no", "non", "off"):
        return False
    raise ValueError(f"Valeur booléenne invalide : {raw!r} (attendu true/false/oui/non/1/0).")


def _copy_exec_atomic(src: Path, dst: Path) -> None:
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
    try:
        data = src.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        with os.fdopen(tmp_fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp_name, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
        os.replace(tmp_name, dst)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _import_repo_builder(repo_root: Path):
    if not repo_root.is_dir():
        raise FileNotFoundError(f"Dépôt source introuvable : {repo_root}")
    repo_str = str(repo_root)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
    from buildconfig import catalog, generator, installer
    return catalog, generator, installer


def _tail_file(path: Path, lines: int, follow: bool) -> int:
    if not path.is_file():
        print(f"ℹ️  Fichier de log absent : {path}")
        return 0
    if follow:
        tail_bin = shutil.which("tail")
        if tail_bin:
            return subprocess.run([tail_bin, "-n", str(lines), "-f", str(path)]).returncode
    content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for ln in content[-lines:]:
        print(ln)
    return 0


def _cron_block_active() -> Optional[bool]:
    if not shutil.which("crontab"):
        return None
    res = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if res.returncode != 0:
        return False
    return CRON_BEGIN_MARKER in res.stdout


def _remove_cron_managed() -> Tuple[bool, str]:
    if not shutil.which("crontab"):
        return False, "Commande 'crontab' introuvable."
    res = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if res.returncode != 0:
        return True, "Aucun crontab utilisateur existant."
    kept: List[str] = []
    in_block = False
    removed = False
    for line in res.stdout.splitlines():
        st = line.strip()
        if st == CRON_BEGIN_MARKER:
            in_block = True
            removed = True
            continue
        if st == CRON_END_MARKER:
            in_block = False
            continue
        if not in_block:
            kept.append(line)
    if not removed:
        return True, "Aucun bloc cron TheMeteo présent."
    payload = ("\n".join(kept).rstrip() + "\n") if kept else ""
    proc = subprocess.run(["crontab", "-"], input=payload, text=True, capture_output=True)
    if proc.returncode != 0:
        return False, f"Échec mise à jour crontab : {proc.stderr.strip()}"
    return True, "Bloc cron TheMeteo supprimé."


def _confirm(prompt: str, default: bool = False) -> bool:
    suffix = "[O/n]" if default else "[o/N]"
    raw = input(f"{prompt} {suffix} : ").strip().lower()
    if not raw:
        return default
    return raw in ("o", "oui", "y", "yes", "1", "true")


def _ctl_link_path(cfg: Dict[str, Any]) -> Path:
    raw = cfg.get("ctl_link")
    return Path(raw).expanduser() if raw else DEFAULT_CTL_LINK


def _image_exists(engine: str, tag: str) -> bool:
    res = subprocess.run([engine, "image", "inspect", tag], capture_output=True, text=True)
    return res.returncode == 0


LEGACY_REPO_DIR = Path("/home/matth/Documents/TheMeteo")

_EXTENSION_UNITS: Dict[str, Tuple[str, bool]] = {
    "frequencyconf": ("cpu-frequency.service", True),
    "themeteo-rtcwake": ("themeteo-rtcwake.service", False),
    "themeteo-telemetry": ("themeteo-telemetry.service", False),
}

_MODEL_DASHBOARD_SPECS = (
    (
        "arpege",
        "ARPEGE 0.1°",
        ("arpege_parsed_run",),
        ("arpege_latest_run",),
        ("arpege_parsed_at_utc",),
        [(0, 4.25), (6, 4.25), (12, 4.25), (18, 4.25)],
    ),
    (
        "arome",
        "AROME 0.025°",
        ("arome_parsed_run",),
        ("arome_latest_run",),
        ("arome_parsed_at_utc",),
        [(h, 3.75) for h in range(0, 24, 3)],
    ),
    (
        "ifs_0p1",
        "IFS 0.1° Court",
        ("ifs_0p1_parsed_run", "ifs_short_parsed_run"),
        ("ifs_0p1_latest_run", "ifs_short_latest_run"),
        ("ifs_0p1_parsed_at_utc", "ifs_short_parsed_at_utc"),
        [(0, 9 + 45 / 60), (6, 9 + 10 / 60), (12, 9 + 45 / 60), (18, 9 + 10 / 60)],
    ),
    (
        "ifs_medium_0p1",
        "IFS 0.1° Moyen",
        ("ifs_medium_0p1_parsed_run",),
        ("ifs_medium_0p1_latest_run",),
        ("ifs_medium_0p1_parsed_at_utc",),
        [(0, 9 + 55 / 60), (6, 9 + 20 / 60), (12, 9 + 55 / 60), (18, 9 + 20 / 60)],
    ),
    (
        "aifs",
        "AIFS Long Terme",
        ("aifs_parsed_run",),
        ("aifs_latest_run",),
        ("aifs_parsed_at_utc",),
        [(0, 7.75), (6, 7.75), (12, 7.75), (18, 7.75)],
    ),
)

_EXTENDED_SCHEDULE = [(0, 9 + 55 / 60), (6, 9 + 20 / 60), (12, 9 + 55 / 60), (18, 9 + 20 / 60)]


def _format_duration(sec: float) -> str:
    sec = max(0, int(sec))
    m = sec // 60
    s = sec % 60
    if m >= 60:
        h = m // 60
        rem_m = m % 60
        return f"{h}h {rem_m:02d}m"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def _format_age(sec: float) -> str:
    sec = max(0, int(sec))
    if sec >= 86400:
        d = sec // 86400
        h = (sec % 86400) // 3600
        return f"{d}j {h:02d}h"
    return _format_duration(sec)


def _parse_duration_to_seconds(dur_str: str) -> int:
    """Parse '1h', '2h', '30m', '90m', '1h30', '1h30m', '45', '2.5h', '90s'."""
    s = dur_str.strip().lower()
    if not s:
        raise ValueError("Durée vide.")
    if "h" in s and "m" in s:
        parts = s.split("h", 1)
        h = float(parts[0])
        m_str = parts[1].replace("mins", "").replace("min", "").replace("m", "").strip()
        m = float(m_str) if m_str else 0.0
        total = int(h * 3600 + m * 60)
    elif "h" in s and not s.endswith("h"):
        parts = s.split("h", 1)
        h = float(parts[0])
        m = float(parts[1].strip()) if parts[1].strip() else 0.0
        total = int(h * 3600 + m * 60)
    elif s.endswith("h"):
        total = int(float(s[:-1].strip()) * 3600)
    elif s.endswith("mins"):
        total = int(float(s[:-4].strip()) * 60)
    elif s.endswith("min"):
        total = int(float(s[:-3].strip()) * 60)
    elif s.endswith("m"):
        total = int(float(s[:-1].strip()) * 60)
    elif s.endswith("sec"):
        total = int(float(s[:-3].strip()))
    elif s.endswith("s"):
        total = int(float(s[:-1].strip()))
    else:
        total = int(float(s) * 60)
    if total <= 0:
        raise ValueError(f"La durée doit être strictement positive (reçu {dur_str!r}).")
    return total


def _parse_utc_iso(iso_str: Optional[str]) -> Optional[datetime]:
    if not iso_str or not isinstance(iso_str, str):
        return None
    try:
        cleaned = iso_str.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _format_run_id(run_str: Optional[str]) -> str:
    if not run_str:
        return "Aucun"
    dt = _parse_utc_iso(run_str)
    if dt is not None:
        return f"{dt.strftime('%Y-%m-%d %H:%M')} UTC ({dt.hour:02d}z)"
    return str(run_str)


def _format_local_time_with_age(utc_iso: Optional[str], prefix: str = "") -> str:
    if not utc_iso:
        return "heure non enregistrée"
    dt_utc = _parse_utc_iso(utc_iso)
    if dt_utc is not None:
        dt_local = dt_utc.astimezone()
        age_sec = max(0.0, (datetime.now(timezone.utc) - dt_utc).total_seconds())
        return f"{prefix}{dt_local.strftime('%Y-%m-%d %H:%M:%S')} (il y a {_format_age(age_sec)})"
    return f"{prefix}{utc_iso}"


def _read_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return None


def _write_json_atomic(path: Path, data: Any, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _resolve_extension_dir(cfg: Dict[str, Any], ext: str) -> Optional[Path]:
    repo_root_raw = cfg.get("repo_root")
    candidates: List[Path] = []
    if repo_root_raw:
        root = Path(repo_root_raw)
        candidates.append(root / "extensions" / ext)
        candidates.append(root / ext)
    candidates.append(LEGACY_REPO_DIR / "extensions" / ext)
    candidates.append(LEGACY_REPO_DIR / ext)

    for candidate in candidates:
        if candidate.is_dir() and (candidate / "status.json").is_file():
            return candidate
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0] if candidates else None


def _detect_extension_presence(cfg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    configured_set = set(cfg.get("extensions") or [])
    is_iso = _is_isolated(cfg)
    result: Dict[str, Dict[str, Any]] = {}
    for ext in ALL_EXTENSIONS:
        ext_dir = _resolve_extension_dir(cfg, ext)
        unit_name, is_system_legacy = _EXTENSION_UNITS[ext]
        is_system = True if is_iso else is_system_legacy
        if is_iso:
            status_path = (
                ISO_FREQ_STATUS_PATH
                if ext == "frequencyconf"
                else (ISO_RTCWAKE_STATUS_PATH if ext == "themeteo-rtcwake" else ISO_TELEMETRY_STATUS_PATH)
            )
            status_exists = status_path.is_file()
            unit_path = ISO_SYSTEMD_DIR / unit_name
        else:
            status_exists = bool(ext_dir and (ext_dir / "status.json").is_file())
            unit_path = (
                Path("/etc/systemd/system") / unit_name
                if is_system
                else Path.home() / ".config" / "systemd" / "user" / unit_name
            )
        unit_installed = unit_path.is_file()
        configured = ext in configured_set
        present = bool(configured or status_exists or unit_installed)
        result[ext] = {
            "configured": configured,
            "dir": str(ext_dir) if ext_dir else None,
            "status_file_exists": status_exists,
            "unit_name": unit_name,
            "unit_installed": unit_installed,
            "is_system_unit": is_system,
            "present": present,
        }
    return result


def _check_systemd_unit(unit: str, system: bool = False) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "available": False,
        "active": "unknown",
        "enabled": "unknown",
        "next_elapse": None,
        "bus_unavailable": False,
    }
    if not shutil.which("systemctl"):
        return info

    base_cmd = ["systemctl"] if system else ["systemctl", "--user"]
    run_env = None if system else _systemd_user_env()

    en_res = subprocess.run(base_cmd + ["is-enabled", unit], capture_output=True, text=True, env=run_env)
    act_res = subprocess.run(base_cmd + ["is-active", unit], capture_output=True, text=True, env=run_env)

    if _is_bus_unavailable(en_res.stderr) or _is_bus_unavailable(act_res.stderr):
        info["bus_unavailable"] = True
        return info

    info["available"] = True
    info["enabled"] = en_res.stdout.strip() or en_res.stderr.strip() or "disabled"
    info["active"] = act_res.stdout.strip() or "inactive"

    if unit.endswith(".timer"):
        nx_res = subprocess.run(
            base_cmd + ["show", unit, "-p", "NextElapseUSecRealtime", "--value"],
            capture_output=True,
            text=True,
            env=run_env,
        )
        val = (nx_res.stdout or "").strip()
        if nx_res.returncode == 0 and val and val.lower() not in ("n/a", "0"):
            info["next_elapse"] = val
    return info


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
        return False


def _read_single_busy_lock(lock_path: Path) -> Dict[str, Any]:
    res: Dict[str, Any] = {"active": False, "pid": None, "stage": None, "age_sec": None, "path": str(lock_path)}
    if not lock_path.exists():
        return res
    try:
        lines = lock_path.read_text(encoding="utf-8").splitlines()
        if not lines:
            return res
        pid = int(lines[0].strip())
        if not _is_pid_alive(pid):
            return res
        meta = json.loads(lines[1]) if len(lines) > 1 else {}
        ts = meta.get("ts")
        res["active"] = True
        res["pid"] = pid
        res["stage"] = meta.get("stage")
        if isinstance(ts, (int, float)):
            res["age_sec"] = max(0, int(time.time() - ts))
    except Exception:
        pass
    return res


def _read_busy_lock_details(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if cfg and _is_isolated(cfg):
        for lp in (ISO_CORE_BUSY_LOCK_PATH, ISO_UPDATER_BUSY_LOCK_PATH, ISO_TELEMETRY_BUSY_LOCK_PATH):
            info = _read_single_busy_lock(lp)
            if info["active"]:
                return info
        return {"active": False, "pid": None, "stage": None, "age_sec": None}
    return _read_single_busy_lock(BUSY_LOCK_PATH)


def _next_expected_run(
    schedule: Sequence[Tuple[int, float]],
    now_utc_naive: datetime,
    latest_run: Optional[str] = None,
) -> Dict[str, Any]:
    candidates: List[Tuple[datetime, str]] = []
    for day_offset in (-1, 0, 1, 2):
        base_day = now_utc_naive.date() + timedelta(days=day_offset)
        for run_h, delay_h in schedule:
            run_dt = datetime(base_day.year, base_day.month, base_day.day, run_h, 0, 0)
            run_iso = run_dt.strftime("%Y-%m-%dT%H:00:00Z")
            if latest_run and str(latest_run) >= run_iso:
                continue
            avail_dt = run_dt + timedelta(hours=delay_h)
            if avail_dt > now_utc_naive:
                candidates.append((avail_dt, run_iso))
    candidates.sort(key=lambda x: x[0])
    if not candidates:
        return {"run": None, "expected_utc": None, "eta_sec": None}
    avail_dt, run_iso = candidates[0]
    return {
        "run": run_iso,
        "expected_utc": avail_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "eta_sec": max(0, int((avail_dt - now_utc_naive).total_seconds())),
    }


def _first_present(st: Dict[str, Any], keys: Sequence[str]) -> Optional[str]:
    for k in keys:
        val = st.get(k)
        if val:
            return str(val)
    return None


def _collect_runs_dashboard(state_dir: Path) -> Dict[str, Any]:
    state_file = state_dir / ".pipeline_state.json"
    st = _read_json_safe(state_file) or {}
    now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)

    models: List[Dict[str, Any]] = []
    for key, label, parsed_keys, fallback_keys, parsed_at_keys, schedule in _MODEL_DASHBOARD_SPECS:
        parsed_run = _first_present(st, parsed_keys)
        fallback_run = _first_present(st, fallback_keys)
        parsed_at = _first_present(st, parsed_at_keys)
        if parsed_run and fallback_run and fallback_run > parsed_run:
            run_val = fallback_run
            parsed_at = None
        else:
            run_val = parsed_run or fallback_run
        models.append({
            "key": key,
            "label": label,
            "run": run_val,
            "parsed_at_utc": parsed_at,
            "next_expected": _next_expected_run(schedule, now_utc_naive, latest_run=run_val),
        })

    ext_run = st.get("ifs_latest_run")
    if ext_run:
        models.append({
            "key": "extended",
            "label": "Global Extended",
            "run": str(ext_run),
            "parsed_at_utc": st.get("ifs_med_parsed_at_utc") or st.get("ifs_medium_0p1_parsed_at_utc") or st.get("last_success_utc"),
            "next_expected": _next_expected_run(_EXTENDED_SCHEDULE, now_utc_naive, latest_run=str(ext_run)),
        })

    return {
        "state_file": str(state_file),
        "state_exists": state_file.is_file(),
        "last_status": st.get("last_status"),
        "last_success_utc": st.get("last_success_utc"),
        "last_error": st.get("last_error"),
        "last_error_utc": st.get("last_error_utc"),
        "models": models,
    }


def _read_telemetry_api_url(conf_path: Path) -> str:
    """Extrait uniquement api_url de telemetry.conf (ne lit jamais ingest_api_token)."""
    if not conf_path.is_file():
        return ""
    try:
        for raw_line in conf_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "api_url":
                return v.strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def _read_live_scaling_max_ghz() -> float:
    files = glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_max_freq")
    if files:
        try:
            return round(int(Path(files[0]).read_text(encoding="utf-8").strip()) / 1_000_000, 2)
        except Exception:
            pass
    return 0.0


def _collect_frequencyconf_dashboard(ext_meta: Dict[str, Any], is_isolated: bool = False) -> Dict[str, Any]:
    ext_dir = Path(ext_meta["dir"]) if ext_meta.get("dir") else None
    status_path = ISO_FREQ_STATUS_PATH if is_isolated else (ext_dir / "status.json" if ext_dir else None)
    override_path = ISO_FREQ_OVERRIDE_PATH if is_isolated else (ext_dir / "override.json" if ext_dir else None)
    conf_path = ISO_FREQ_CONFIG_PATH if is_isolated else (ext_dir / "freq.conf" if ext_dir else None)

    sdata = _read_json_safe(status_path) if status_path else None
    override = _read_json_safe(override_path) if override_path else None
    unit = _check_systemd_unit("cpu-frequency.service", system=True)

    schedule_lines: List[str] = []
    if conf_path and conf_path.is_file():
        try:
            for ln in conf_path.read_text(encoding="utf-8").splitlines():
                st = ln.strip()
                if st and not st.startswith("#"):
                    schedule_lines.append(st)
        except Exception:
            pass

    ov_info: Optional[Dict[str, Any]] = None
    if override:
        exp = override.get("expires_at")
        now_ts = time.time()
        active = bool(exp and now_ts < float(exp))
        ov_info = {
            "active": active,
            "expired": bool(exp and now_ts >= float(exp)),
            "target_power": override.get("target_power") or override.get("target_freq"),
            "inhibit_sleep": bool(override.get("inhibit_sleep", True)),
            "expires_at_iso": override.get("expires_at_iso"),
            "remaining_sec": max(0, int(float(exp) - now_ts)) if active else 0,
        }

    status_out: Dict[str, Any] = dict(sdata or {})
    if not status_out.get("current_scaling_max_ghz"):
        live_ghz = _read_live_scaling_max_ghz()
        if live_ghz > 0:
            status_out["current_scaling_max_ghz"] = live_ghz

    return {
        "dir": str(ext_dir) if ext_dir else None,
        "unit": unit,
        "status_available": sdata is not None,
        "status": status_out,
        "override": ov_info,
        "schedule_lines": schedule_lines,
    }


def _collect_rtcwake_dashboard(ext_meta: Dict[str, Any], is_isolated: bool = False) -> Dict[str, Any]:
    ext_dir = Path(ext_meta["dir"]) if ext_meta.get("dir") else None
    status_path = ISO_RTCWAKE_STATUS_PATH if is_isolated else (ext_dir / "status.json" if ext_dir else None)
    sdata = _read_json_safe(status_path) if status_path else None
    unit = _check_systemd_unit("themeteo-rtcwake.service", system=bool(is_isolated or ext_meta.get("is_system_unit")))
    return {
        "dir": str(ext_dir) if ext_dir else None,
        "unit": unit,
        "status_available": sdata is not None,
        "status": sdata or {},
    }


def _collect_telemetry_dashboard(ext_meta: Dict[str, Any], is_isolated: bool = False) -> Dict[str, Any]:
    ext_dir = Path(ext_meta["dir"]) if ext_meta.get("dir") else None
    status_path = ISO_TELEMETRY_STATUS_PATH if is_isolated else (ext_dir / "status.json" if ext_dir else None)
    sdata = _read_json_safe(status_path) if status_path else None
    unit = _check_systemd_unit("themeteo-telemetry.service", system=bool(is_isolated or ext_meta.get("is_system_unit")))
    if is_isolated:
        pub_meta = _read_json_safe(ISO_TELEMETRY_PUBLIC_PATH) or {}
        api_url = str(pub_meta.get("api_url") or "")
    else:
        api_url = _read_telemetry_api_url(ext_dir / "telemetry.conf") if ext_dir else ""

    outbox_count = 0
    if not is_isolated and ext_dir and (ext_dir / "outbox.json").is_file():
        try:
            ob = json.loads((ext_dir / "outbox.json").read_text(encoding="utf-8"))
            if isinstance(ob, list):
                outbox_count = len(ob)
        except Exception:
            pass

    return {
        "dir": str(ext_dir) if ext_dir else None,
        "unit": unit,
        "api_url": api_url or None,
        "outbox_count": outbox_count,
        "status_available": sdata is not None,
        "status": sdata or {},
    }


def _print_runs_section(runs: Dict[str, Any]) -> None:
    print("\n📦 DERNIERS RUNS PARSÉS & PIPELINE :")
    if not runs["state_exists"]:
        print(f"  • Aucun état enregistré ({runs['state_file']} absent)")
        return
    if runs.get("last_status"):
        succ = (
            f" — {_format_local_time_with_age(runs['last_success_utc'])}"
            if runs.get("last_success_utc")
            else ""
        )
        print(f"  • Dernier statut   : {runs['last_status']}{succ}")
    if runs.get("last_error"):
        err_t = f" ({_format_local_time_with_age(runs['last_error_utc'])})" if runs.get("last_error_utc") else ""
        print(f"  • Dernière erreur  : {runs['last_error']}{err_t}")
    for m in runs["models"]:
        if m["run"]:
            age_txt = _format_local_time_with_age(m["parsed_at_utc"], prefix="parsé le ")
        else:
            age_txt = "aucun run parsé"
        nx = m.get("next_expected") or {}
        eta_txt = ""
        if nx.get("eta_sec") is not None:
            eta_txt = f" | prochain dans ~{_format_duration(nx['eta_sec'])}"
        print(f"  • {m['label']:<16} : {_format_run_id(m['run'])} — {age_txt}{eta_txt}")


def _print_frequencyconf_section(fc: Dict[str, Any]) -> None:
    unit = fc["unit"]
    st = fc["status"]
    ov = fc["override"]
    print("\n" + "-" * 72)
    print("⚡ PUISSANCE CPU (frequencyconf) :")
    if unit.get("bus_unavailable"):
        print("  • Service          : cpu-frequency.service (bus D-Bus indisponible)")
    elif unit.get("available"):
        print(f"  • Service          : active={unit['active']} | enabled={unit['enabled']} (cpu-frequency.service)")
    else:
        print("  • Service          : cpu-frequency.service (non détecté)")

    if not fc["status_available"]:
        print("  • État démon       : status.json absent (le démon n'a pas encore publié d'état)")
    else:
        vendor = st.get("cpu_vendor") or "?"
        model = st.get("cpu_model") or "CPU"
        backend = st.get("power_backend") or "CPUFreq"
        hw_max_w = st.get("hw_max_power_w")
        hw_max_src = st.get("hw_max_power_source") or ""
        hw_max_ghz = st.get("hw_max_ghz")
        cur_ghz = st.get("current_scaling_max_ghz")
        pwr_w = st.get("current_power_w")
        target_lbl = st.get("current_target_label") or ""
        epp = st.get("current_epp")
        boost_en = st.get("boost_enabled")
        rapl_wr = st.get("rapl_writable", False)
        u_active = st.get("user_is_active")
        u_idle = float(st.get("user_idle_sec") or 0)
        u_thr = float(st.get("idle_threshold_sec") or 900)

        print(f"  • Processeur       : {model} ({vendor}) — {backend}")
        if hw_max_w is not None:
            print(f"  • Limite matérielle: {float(hw_max_w):.0f} W ({hw_max_src}) | Max {hw_max_ghz} GHz")
        if pwr_w is not None:
            kind = "RAPL" if rapl_wr else f"Consigne {vendor}"
            print(f"  • Puissance ({kind}) : {float(pwr_w):.0f} W -> {target_lbl}")
        if not rapl_wr and (epp is not None or boost_en is not None):
            b_lbl = "ON" if boost_en else "OFF"
            print(f"  • Profil P-State   : EPP={epp or '?'} | Core Boost={b_lbl}")
        if cur_ghz:
            print(f"  • Horloge autorisée: jusqu'à {float(cur_ghz):.2f} GHz")
        if u_active is not None:
            if u_active:
                rem = max(0, int(u_thr - u_idle))
                print(
                    f"  • Activité user    : ACTIF (inactivité {_format_duration(u_idle)} / "
                    f"seuil {_format_duration(u_thr)}, reste {_format_duration(rem)})"
                )
            else:
                print(
                    f"  • Activité user    : ABSENT (inactivité {_format_duration(u_idle)} >= "
                    f"{_format_duration(u_thr)})"
                )
        if st.get("last_updated_iso"):
            print(f"  • Mis à jour       : {st['last_updated_iso']}")

    if ov:
        if ov["active"]:
            tval = ov.get("target_power") or "max"
            sleep_txt = "INTERDITE" if ov.get("inhibit_sleep") else "autorisée"
            print(
                f"  • Dérogation boost : ACTIVE ({tval}) | Veille {sleep_txt} "
                f"jusqu'à {ov.get('expires_at_iso')} (reste {_format_duration(ov['remaining_sec'])})"
            )
        else:
            print("  • Dérogation boost : expirée (mode automatique)")
    else:
        print("  • Dérogation boost : inactive (mode automatique)")

    if fc["schedule_lines"]:
        print("  • Planning absence : " + " | ".join(fc["schedule_lines"]))


def _print_rtcwake_section(rw: Dict[str, Any]) -> None:
    unit = rw["unit"]
    st = rw["status"]
    print("\n" + "-" * 72)
    print("🌙 VEILLE & RÉVEIL MATÉRIEL (themeteo-rtcwake) :")
    if unit.get("bus_unavailable"):
        print("  • Service          : themeteo-rtcwake.service (bus D-Bus indisponible)")
    elif unit.get("available"):
        print(f"  • Service          : active={unit['active']} | enabled={unit['enabled']} (themeteo-rtcwake.service)")
    else:
        print("  • Service          : themeteo-rtcwake.service (non détecté)")

    if not rw["status_available"]:
        print("  • État démon       : status.json absent (le démon n'a pas encore publié d'état)")
        return

    env_lbl = st.get("env_label") or st.get("env_mode") or "Desktop"
    human = st.get("human_presence_detected", False)
    sess_lbl = "Humain présent" if human else "Mode autonome / absence"
    hw_lbl = st.get("sleep_hw_label") or st.get("sleep_hw_mode") or "N/A"
    s3_lbl = "S3 OK" if st.get("s3_supported", True) else "S0ix fallback"
    print(f"  • Profil / Session : {env_lbl} | {sess_lbl}")
    print(f"  • Veille matérielle: {hw_lbl} ({s3_lbl})")
    if st.get("system_uptime_seconds") is not None:
        quiet = int(st.get("net_cpu_quiet_seconds") or 0)
        print(f"  • Uptime / Calme   : {_format_duration(st['system_uptime_seconds'])} | calme CPU/Net {quiet}s")
    u_idle = float(st.get("user_idle_seconds") or 0)
    u_thr = float(st.get("idle_threshold_seconds") or 900)
    if st.get("user_is_active"):
        rem = max(0, int(u_thr - u_idle))
        print(f"  • Activité user    : ACTIF ({_format_duration(u_idle)} / {_format_duration(u_thr)}, reste {_format_duration(rem)})")
    else:
        print(f"  • Activité user    : INACTIF ({_format_duration(u_idle)} >= {_format_duration(u_thr)})")

    snooze = " [SNOOZE]" if st.get("is_snooze") else ""
    print(f"  • Prochain créneau : {st.get('next_run_label', 'inconnu')}{snooze}")
    print(
        f"  • Réveil programmé : {st.get('wake_target_local', 'inconnu')} "
        f"(dans ~{_format_duration(st.get('seconds_until_wake') or 0)})"
    )
    fails = int(st.get("consecutive_failures") or 0)
    backoff = int(st.get("backoff_remaining_seconds") or 0)
    if fails > 0 or backoff > 0:
        print(f"  • Coupe-circuit    : {fails} échec(s) consécutif(s) | backoff {_format_duration(backoff)}")
    if st.get("can_sleep_now"):
        print("  • Décision veille  : ✅ OUI (veille autorisée)")
    else:
        print(f"  • Décision veille  : ⛔ NON — {st.get('block_reason') or 'différée'}")
    if st.get("last_updated_iso"):
        print(f"  • Mis à jour       : {st['last_updated_iso']}")


def _print_telemetry_section(tl: Dict[str, Any]) -> None:
    unit = tl["unit"]
    st = tl["status"]
    print("\n" + "-" * 72)
    print("📡 TÉLÉMÉTRIE CLOUDFLARE (themeteo-telemetry) :")
    if unit.get("bus_unavailable"):
        print("  • Service          : themeteo-telemetry.service (bus D-Bus indisponible)")
    elif unit.get("available"):
        print(f"  • Service          : active={unit['active']} | enabled={unit['enabled']} (themeteo-telemetry.service)")
    else:
        print("  • Service          : themeteo-telemetry.service (non détecté)")

    print(f"  • Endpoint Worker  : {tl.get('api_url') or '(non configuré dans telemetry.conf)'}")
    if tl.get("outbox_count"):
        print(f"  • File hors-ligne  : {tl['outbox_count']} événement(s) en attente (outbox.json)")

    if not tl["status_available"]:
        print("  • Dernier snapshot : status.json absent")
        return

    hw = st.get("hardware") or {}
    net = hw.get("network") or {}
    print(f"  • Serveur / Statut : {st.get('server_id', '?')} ({st.get('status', '?')}) | uptime {_format_duration(st.get('uptime_sec') or 0)}")
    print(f"  • CPU              : {hw.get('cpu_percent')}% | Load {hw.get('load_1m')} | Freq {hw.get('cpu_freq_avg_ghz')} GHz")
    print(
        f"  • Énergie / Temp   : réelle={hw.get('actual_power_w')} W | limite={hw.get('power_limit_w')}/{hw.get('hw_max_power_w')} W "
        f"| CPU {hw.get('cpu_temp_c')} °C | NVMe {hw.get('nvme_temp_c')} °C"
    )
    print(
        f"  • RAM & tmpfs      : {hw.get('ram_used_gb')}/{hw.get('ram_total_gb')} Go ({hw.get('ram_percent')}%) "
        f"| tmpfs {hw.get('tmpfs_themeteo_mb')} Mo"
    )
    print(f"  • Réseau           : {net.get('interface')} ({net.get('operstate')})")
    if st.get("timestamp_utc"):
        print(f"  • Dernier push/snap: {_format_local_time_with_age(st['timestamp_utc'])}")


def cmd_status(cfg: Dict[str, Any], install_dir: Path, args: argparse.Namespace) -> int:
    paths = _resolve_runtime_paths(cfg, install_dir)
    exec_mode = cfg.get("execution_mode", "manual")
    is_iso = _is_isolated(cfg)
    engine = _detect_engine(cfg.get("engine", "auto"))

    # Conteneurs
    containers_state: Dict[str, Dict[str, Any]] = {}
    for role in ("short", "long"):
        cinfo = cfg.get("containers", {}).get(role, {})
        tag = cinfo.get("image_tag", f"themeteo-{role}:latest")
        if engine and not is_iso:
            ready = _image_exists(engine, tag)
            label = "prête" if ready else "absente (lancer 'themeteoctl rebuild')"
        elif is_iso:
            ready = None
            label = f"gérée par themeteo-core ({engine or 'inconnu'})"
        else:
            ready = None
            label = "inconnu (moteur OCI absent)"
        containers_state[role] = {"image_tag": tag, "ready": ready, "status": label}

    # Planification
    scheduling: Dict[str, Any] = {"mode": exec_mode, "system_isolated": is_iso}
    if exec_mode == "systemd":
        scheduling["timer"] = _check_systemd_unit("themeteo.timer", system=is_iso)
        scheduling["service"] = _check_systemd_unit("themeteo.service", system=is_iso)
    elif exec_mode == "cron":
        scheduling["cron_active"] = _cron_block_active()

    busy_lock = _read_busy_lock_details(cfg)
    runs = _collect_runs_dashboard(paths["state_dir"])

    ext_presence = _detect_extension_presence(cfg)
    ext_sections: Dict[str, Any] = {}
    if ext_presence["frequencyconf"]["present"]:
        ext_sections["frequencyconf"] = _collect_frequencyconf_dashboard(ext_presence["frequencyconf"], is_isolated=is_iso)
    if ext_presence["themeteo-rtcwake"]["present"]:
        ext_sections["themeteo-rtcwake"] = _collect_rtcwake_dashboard(ext_presence["themeteo-rtcwake"], is_isolated=is_iso)
    if ext_presence["themeteo-telemetry"]["present"]:
        ext_sections["themeteo-telemetry"] = _collect_telemetry_dashboard(ext_presence["themeteo-telemetry"], is_isolated=is_iso)

    dashboard: Dict[str, Any] = {
        "service": {
            "install_dir": str(install_dir),
            "execution_mode": exec_mode,
            "system_isolated": is_iso,
            "installer_user": cfg.get("installer_user"),
            "enable_linger": bool(cfg.get("enable_linger")),
            "upload_provider": cfg.get("upload_provider", "cloudflare"),
            "dedicated_server": bool(cfg.get("dedicated_server")),
            "engine": engine,
            "scheduling": scheduling,
            "containers": containers_state,
            "busy_lock": busy_lock,
        },
        "runs": runs,
        "extensions": ext_sections,
    }

    if getattr(args, "json", False):
        print(json.dumps(dashboard, indent=2, ensure_ascii=False))
        return 0

    print("=" * 72)
    print("📊 THEMETEO — TABLEAU DE BORD (themeteoctl status)")
    print("=" * 72)
    print("🌤️  ÉTAT DU SERVICE & CONTENEURS THEMETEO :")
    print(f"  • Dossier          : {install_dir}")
    if is_iso:
        print(f"  • Isolation        : ACTIVE (user=themeteo-core | contrôle: root & {cfg.get('installer_user', '?')})")
    print(f"  • Exécution        : {exec_mode}" + (" (système)" if is_iso else (" (linger)" if cfg.get("enable_linger") else "")))
    print(f"  • Upload / Serveur : {cfg.get('upload_provider', 'cloudflare')} | {'dédié' if cfg.get('dedicated_server') else 'partagé'}")
    print(f"  • Moteur OCI       : {engine or 'INTROUVABLE'}")

    if exec_mode == "systemd":
        tmr = scheduling["timer"]
        svc = scheduling["service"]
        if tmr.get("bus_unavailable") or svc.get("bus_unavailable"):
            print(f"  • systemd          : bus D-Bus indisponible dans cette session")
        elif tmr.get("available"):
            nx = f" | prochain: {tmr['next_elapse']}" if tmr.get("next_elapse") else ""
            print(f"  • themeteo.timer   : enabled={tmr['enabled']} | active={tmr['active']}{nx}")
            print(f"  • themeteo.service : active={svc['active']}")
        else:
            print("  • systemctl        : introuvable")
    elif exec_mode == "cron":
        act = scheduling["cron_active"]
        lbl = "inconnu (crontab absent)" if act is None else ("actif" if act else "désactivé")
        print(f"  • Cron             : {lbl}")
    else:
        print("  • Planification    : manuel (aucun déclencheur automatique)")

    for role in ("short", "long"):
        ci = containers_state[role]
        print(f"  • Conteneur {role:<6} : {ci['image_tag']} — {ci['status']}")

    if busy_lock["active"]:
        meta_parts = []
        if busy_lock.get("pid") is not None:
            meta_parts.append(f"PID={busy_lock['pid']}")
        if busy_lock.get("stage"):
            meta_parts.append(f"stage={busy_lock['stage']}")
        if busy_lock.get("age_sec") is not None:
            meta_parts.append(f"depuis {_format_duration(busy_lock['age_sec'])}")
        detail = f" ({', '.join(meta_parts)})" if meta_parts else ""
        print(f"  • Verrou / Calculs : 🔒 EN COURS{detail}")
    else:
        print("  • Verrou / Calculs : 💤 libre (en attente)")

    _print_runs_section(runs)

    if "frequencyconf" in ext_sections:
        _print_frequencyconf_section(ext_sections["frequencyconf"])
    if "themeteo-rtcwake" in ext_sections:
        _print_rtcwake_section(ext_sections["themeteo-rtcwake"])
    if "themeteo-telemetry" in ext_sections:
        _print_telemetry_section(ext_sections["themeteo-telemetry"])

    print("=" * 72)
    return 0


def cmd_info(cfg: Dict[str, Any], install_dir: Path, args: argparse.Namespace) -> int:
    paths = _resolve_runtime_paths(cfg, install_dir)
    is_iso = _is_isolated(cfg)
    daemon_info: Dict[str, Any] = {}
    if paths["daemon"].is_file() and not is_iso:
        res = subprocess.run(
            [sys.executable, str(paths["daemon"]), "--info", "--json"],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0 and res.stdout.strip():
            try:
                daemon_info = json.loads(res.stdout)
            except json.JSONDecodeError:
                daemon_info = {}

    ext_detected = _detect_extension_presence(cfg)
    env_keys = sorted(_parse_env_file(paths["env_file"]).keys()) if (paths["env_file"].is_file() and os.access(paths["env_file"], os.R_OK)) else []

    payload: Dict[str, Any] = {
        "mode": cfg.get("mode", "fixed"),
        "execution_mode": cfg.get("execution_mode", "manual"),
        "system_isolated": is_iso,
        "installer_user": cfg.get("installer_user"),
        "enable_linger": bool(cfg.get("enable_linger")),
        "dedicated_server": bool(cfg.get("dedicated_server")),
        "upload_provider": cfg.get("upload_provider", "cloudflare"),
        "engine_configured": cfg.get("engine", "auto"),
        "engine": daemon_info.get("engine") or _detect_engine(cfg.get("engine", "auto")),
        "arch": cfg.get("arch", "native"),
        "schedule": cfg.get("schedule", {}),
        "paths": {
            "install_dir": str(install_dir),
            "state_dir": str(paths["state_dir"]),
            "numba_cache_dir": str(paths["numba_cache_dir"]),
            "env_file": str(paths["env_file"]),
            "busy_lock_path": str(paths["busy_lock_path"]),
            "repo_root": cfg.get("repo_root"),
            "ctl_link": cfg.get("ctl_link"),
        },
        "env_file_exists": paths["env_file"].is_file(),
        "env_keys": env_keys,
        "host_cpus": daemon_info.get("host_cpus"),
        "host_ram_gb": daemon_info.get("host_ram_gb"),
        "host_available_ram_gb": daemon_info.get("host_available_ram_gb"),
        "containers": daemon_info.get("containers") or cfg.get("containers", {}),
        "extensions_configured": list(cfg.get("extensions") or []),
        "extensions_detected": ext_detected,
    }

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print("=" * 72)
    print("ℹ️  THEMETEO — PARAMÈTRES & CONFIGURATION (themeteoctl info)")
    print("=" * 72)
    print(f"  Mode install      : {payload['mode']} ({payload['execution_mode']})" + (" [isolé système]" if is_iso else (" [linger]" if payload["enable_linger"] else "")))
    if is_iso:
        print(f"  Contrôle Polkit   : root & {payload['installer_user'] or '?'} (aucun sudo NOPASSWD)")
        print(f"  Users dédiés      : themeteo-core, themeteo-freq, themeteo-rtcwake, themeteo-telemetry, themeteo-updater")
    print(f"  Serveur dédié     : {'oui' if payload['dedicated_server'] else 'non (ressources limitées)'}")
    print(f"  Upload provider   : {payload['upload_provider']}")
    print(f"  Moteur OCI        : {payload['engine']} (config: {payload['engine_configured']})")
    print(f"  Architecture C    : {payload['arch']}")
    sched = payload["schedule"] or {}
    if sched:
        print(
            f"  Planification     : poll={sched.get('poll_interval_sec', 300)}s | "
            f"max_wait={sched.get('max_wait_sec', 5400)}s | "
            f"{len(sched.get('utc_slots') or [])} créneaux UTC"
        )
    if payload["host_cpus"] is not None:
        avail_txt = (
            f" ({payload['host_available_ram_gb']} Go libre)"
            if payload.get("host_available_ram_gb") is not None
            else ""
        )
        print(f"  Hôte              : {payload['host_cpus']} CPU / {payload['host_ram_gb']} Go RAM{avail_txt}")
    print(f"  Dossier config    : {payload['paths']['install_dir']}")
    print(f"  Dossier état      : {payload['paths']['state_dir']}")
    print(f"  Cache Numba       : {payload['paths']['numba_cache_dir']}")
    print(f"  Dépôt source      : {payload['paths']['repo_root'] or '(inconnu)'}")
    print(f"  Lien CLI          : {payload['paths']['ctl_link'] or '(non défini)'}")
    if is_iso and not env_keys:
        env_lbl = "protégé (0600 themeteo-core)"
    else:
        env_lbl = f"présent, clés: {', '.join(env_keys)}" if (payload["env_file_exists"] and env_keys) else ("présent, vide" if payload["env_file_exists"] else "absent")
    print(f"  Fichier env       : {payload['paths']['env_file']} ({env_lbl})")

    print("\n  Conteneurs :")
    for role, info in (payload["containers"] or {}).items():
        models = ", ".join(info.get("models") or [])
        r = info.get("effective_resources") or {}
        if r:
            cpuset = f" | cpuset {r['cpuset_cpus']}" if r.get("cpuset_cpus") else ""
            ram_lbl = (
                f"tmpfs {r['tmpfs_gb']} Go (RAM)"
                if r.get("ram_mode", "tmpfs") == "tmpfs"
                else "/ram sur disque"
            )
            res_txt = f" -> {r['vcpu']} vCPU / {r['ram_gb']} Go RAM / {ram_lbl}{cpuset}"
        else:
            res_txt = ""
        print(f"    • {role:<6} : {info.get('image_tag')} [{models}]{res_txt}")

    print("\n  Extensions :")
    for ext, meta in ext_detected.items():
        flags = []
        if meta["configured"]:
            flags.append("configurée")
        if meta["unit_installed"]:
            flags.append("service installé")
        if meta["status_file_exists"]:
            flags.append("status.json")
        state_lbl = ("présente (" + ", ".join(flags) + ")") if meta["present"] else "absente"
        print(f"    • {ext:<19} : {state_lbl}")
    print("=" * 72)
    return 0


def cmd_logs(cfg: Dict[str, Any], install_dir: Path, args: argparse.Namespace) -> int:
    paths = _resolve_runtime_paths(cfg, install_dir)
    exec_mode = cfg.get("execution_mode", "manual")
    is_iso = _is_isolated(cfg)
    source = args.source
    if source == "auto":
        source = "systemd" if exec_mode == "systemd" else ("cron" if exec_mode == "cron" else "state")

    if source in ("frequencyconf", "updater"):
        if not shutil.which("journalctl"):
            print("❌ Commande 'journalctl' introuvable.", file=sys.stderr)
            return 1
        unit = "cpu-frequency.service" if source == "frequencyconf" else "themeteo-updater.service"
        jcmd = ["journalctl", "-u", unit, "-n", str(args.lines)]
        if args.since:
            jcmd.extend(["--since", args.since])
        if args.follow:
            jcmd.append("-f")
        return subprocess.run(jcmd).returncode

    if source in ("rtcwake", "telemetry"):
        if not shutil.which("journalctl"):
            print("❌ Commande 'journalctl' introuvable.", file=sys.stderr)
            return 1
        unit_name = "themeteo-rtcwake.service" if source == "rtcwake" else "themeteo-telemetry.service"
        if is_iso:
            jcmd = ["journalctl", "-u", unit_name, "-n", str(args.lines)]
            if args.since:
                jcmd.extend(["--since", args.since])
            if args.follow:
                jcmd.append("-f")
            return subprocess.run(jcmd).returncode
        probe = _run_systemctl(["is-active", unit_name])
        if _is_bus_unavailable(probe.stderr):
            print(f"⚠️  Bus systemd --user indisponible pour lire les logs de {unit_name}.", file=sys.stderr)
            return 1
        jcmd = ["journalctl", "--user", "-u", unit_name, "-n", str(args.lines)]
        if args.since:
            jcmd.extend(["--since", args.since])
        if args.follow:
            jcmd.append("-f")
        return subprocess.run(jcmd, env=_systemd_user_env()).returncode

    if source == "all" and shutil.which("journalctl"):
        if is_iso:
            jcmd = [
                "journalctl",
                "-u", "themeteo.service",
                "-u", "cpu-frequency.service",
                "-u", "themeteo-rtcwake.service",
                "-u", "themeteo-telemetry.service",
                "-u", "themeteo-updater.service",
                "-n", str(args.lines),
            ]
            if args.since:
                jcmd.extend(["--since", args.since])
            if args.follow:
                jcmd.append("-f")
            return subprocess.run(jcmd).returncode
        probe = _run_systemctl(["is-active", "themeteo.timer"])
        if not _is_bus_unavailable(probe.stderr):
            jcmd = [
                "journalctl", "--user",
                "-u", "themeteo.service",
                "-u", "themeteo-rtcwake.service",
                "-u", "themeteo-telemetry.service",
                "-n", str(args.lines),
            ]
            if args.since:
                jcmd.extend(["--since", args.since])
            if args.follow:
                jcmd.append("-f")
            return subprocess.run(jcmd, env=_systemd_user_env()).returncode
        print("⚠️  Bus systemd --user indisponible dans cette session — repli sur les logs locaux.")
        source = "state"

    if source == "systemd" and shutil.which("journalctl"):
        if is_iso:
            jcmd = ["journalctl", "-u", "themeteo.service", "-n", str(args.lines)]
            if args.since:
                jcmd.extend(["--since", args.since])
            if args.follow:
                jcmd.append("-f")
            return subprocess.run(jcmd).returncode
        jcmd = ["journalctl", "--user", "-u", "themeteo.service", "-n", str(args.lines)]
        if args.since:
            jcmd.extend(["--since", args.since])
        if args.follow:
            jcmd.append("-f")
        probe = _run_systemctl(["is-active", "themeteo.timer"])
        if not _is_bus_unavailable(probe.stderr):
            return subprocess.run(jcmd, env=_systemd_user_env()).returncode
        print("⚠️  Bus systemd --user indisponible dans cette session — repli sur les logs locaux.")
        source = "state"

    if source == "cron":
        return _tail_file(paths["state_dir"] / "cron.log", args.lines, args.follow)

    candidates = [
        paths["state_dir"] / "cron.log",
        paths["state_dir"] / "downloader.log",
        paths["state_dir"] / ".pipeline_runs_history.jsonl",
    ]
    existing = [c for c in candidates if c.is_file()]
    if not existing:
        print(f"ℹ️  Aucun log trouvé dans {paths['state_dir']}.")
        return 0
    if args.follow:
        return _tail_file(existing[0], args.lines, True)
    for f in existing:
        print(f"--- {f} ---")
        _tail_file(f, args.lines, False)
    return 0


def _core_daemon_cmd(cfg: Dict[str, Any], paths: Dict[str, Path], extra: Sequence[str]) -> List[str]:
    if _is_isolated(cfg):
        return [
            "sudo",
            "-u",
            "themeteo-core",
            "env",
            f"HOME={ISO_VAR_DIR / 'core'}",
            "XDG_RUNTIME_DIR=/run/themeteo-core-runtime",
            "THEMETEO_ISOLATED=1",
            f"THEMETEO_BUSY_LOCK_PATH={ISO_CORE_BUSY_LOCK_PATH}",
            sys.executable,
            str(paths["daemon"]),
            "--config",
            str(ISO_CONFIG_PATH),
        ] + list(extra)
    return [sys.executable, str(paths["daemon"])] + list(extra)


def cmd_run(cfg: Dict[str, Any], install_dir: Path, args: argparse.Namespace) -> int:
    paths = _resolve_runtime_paths(cfg, install_dir)
    extra = ["--watch-until-run" if args.watch else "--run-now", "--only", args.only]
    if args.models:
        extra.extend(["--models", args.models])
    if args.force:
        extra.append("--force")
    if args.no_upload:
        extra.append("--no-upload")
    if args.dry_run_upload:
        extra.append("--dry-run-upload")
    if args.debug:
        extra.append("--debug")
    return subprocess.run(_core_daemon_cmd(cfg, paths, extra)).returncode


def cmd_probe(cfg: Dict[str, Any], install_dir: Path, args: argparse.Namespace) -> int:
    paths = _resolve_runtime_paths(cfg, install_dir)
    extra = ["--probe-only", "--only", args.only]
    if args.models:
        extra.extend(["--models", args.models])
    if args.fail_if_no_new:
        extra.append("--fail-if-no-new")
    return subprocess.run(_core_daemon_cmd(cfg, paths, extra)).returncode


def _run_system_unit_action_isolated(action: str, unit_name: str, no_block: bool = False) -> int:
    sd_args = [action]
    if action in ("enable", "disable"):
        sd_args.append("--now")
        cmd = ["sudo", "systemctl"] + sd_args + [unit_name]
    else:
        if no_block and action in ("start", "restart"):
            sd_args.append("--no-block")
        # start/stop/restart autorisés via Polkit pour l'utilisateur installateur (zéro sudo)
        cmd = ["systemctl"] + sd_args + [unit_name]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        print(f"❌ Échec {' '.join(cmd)} : {err}", file=sys.stderr)
        return res.returncode
    print(f"✓ {' '.join(cmd)} effectué.")
    return 0


def _run_single_extension_unit_action(action: str, ext: str, is_isolated: bool = False) -> int:
    unit_name, is_system = _EXTENSION_UNITS[ext]
    if not shutil.which("systemctl"):
        print("❌ Commande 'systemctl' introuvable.", file=sys.stderr)
        return 1
    if is_isolated:
        return _run_system_unit_action_isolated(action, unit_name, no_block=False)

    sd_args = [action]
    if action in ("enable", "disable"):
        sd_args.append("--now")
    sd_args.append(unit_name)

    if is_system:
        cmd = ["sudo", "systemctl"] + sd_args
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            print(f"❌ Échec {' '.join(cmd)} : {err}", file=sys.stderr)
            return res.returncode
        print(f"✓ {' '.join(cmd)} effectué.")
        return 0

    res = _run_systemctl(sd_args, capture=True)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        if _is_bus_unavailable(err):
            print(
                f"⚠️  Bus systemd --user indisponible ({err}).\n"
                f"💡 Exécutez depuis une session systemd : systemctl --user {' '.join(sd_args)}",
                file=sys.stderr,
            )
            return 1
        print(f"❌ Échec systemctl --user {' '.join(sd_args)} : {err}", file=sys.stderr)
        return res.returncode
    print(f"✓ systemctl --user {' '.join(sd_args)} effectué.")
    return 0


def _run_themeteo_unit_action(action: str, cfg: Dict[str, Any], install_dir: Path, timer_flag: bool) -> int:
    exec_mode = cfg.get("execution_mode", "manual")
    paths = _resolve_runtime_paths(cfg, install_dir)

    if exec_mode == "manual":
        print("ℹ️  Installation en mode 'manual' : aucun service/timer automatique à piloter.")
        if action in ("start", "restart"):
            print("💡 Lancez un cycle avec : themeteoctl run")
        return 0

    if exec_mode == "cron":
        if action == "enable":
            cron_path = install_dir / "cron" / "themeteo.cron"
            if not cron_path.is_file():
                print(f"❌ Fichier cron introuvable : {cron_path}", file=sys.stderr)
                return 1
            if not shutil.which("crontab"):
                print("❌ Commande 'crontab' introuvable.", file=sys.stderr)
                return 1
            existing = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
            kept: List[str] = []
            in_block = False
            if existing.returncode == 0:
                for ln in existing.stdout.splitlines():
                    if ln.strip() == CRON_BEGIN_MARKER:
                        in_block = True
                        continue
                    if ln.strip() == CRON_END_MARKER:
                        in_block = False
                        continue
                    if not in_block:
                        kept.append(ln)
            new_text = ("\n".join(kept).rstrip() + "\n\n" if kept else "") + cron_path.read_text(encoding="utf-8")
            proc = subprocess.run(["crontab", "-"], input=new_text, text=True, capture_output=True)
            if proc.returncode != 0:
                print(f"❌ {proc.stderr.strip()}", file=sys.stderr)
                return 1
            print("✓ Bloc cron TheMeteo activé.")
            return 0
        if action == "disable":
            ok, msg = _remove_cron_managed()
            print(("✓ " if ok else "❌ ") + msg, file=sys.stdout if ok else sys.stderr)
            return 0 if ok else 1
        if action in ("start", "restart"):
            return subprocess.run([sys.executable, str(paths["daemon"]), "--run-now"]).returncode
        if action == "stop":
            print("ℹ️  En mode cron, arrêtez un run en cours via SIGTERM sur themeteo_daemon.py.")
            return 0

    if not shutil.which("systemctl"):
        print("❌ Commande 'systemctl' introuvable.", file=sys.stderr)
        return 1
    target = "themeteo.timer" if (timer_flag or action in ("enable", "disable")) else "themeteo.service"
    if _is_isolated(cfg):
        return _run_system_unit_action_isolated(action, target, no_block=(target == "themeteo.service"))

    sd_args = [action]
    if action in ("enable", "disable"):
        sd_args.append("--now")
    elif action in ("start", "restart") and target == "themeteo.service":
        sd_args.append("--no-block")
    sd_args.append(target)
    res = _run_systemctl(sd_args, capture=True)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        if _is_bus_unavailable(err):
            print(
                f"⚠️  Bus systemd --user indisponible ({err}).\n"
                f"💡 Exécutez depuis une session systemd : systemctl --user {' '.join(sd_args)}",
                file=sys.stderr,
            )
            return 1
        print(f"❌ Échec systemctl --user {' '.join(sd_args)} : {err}", file=sys.stderr)
        return res.returncode
    print(f"✓ systemctl --user {' '.join(sd_args)} effectué.")
    return 0


def cmd_unit_action(action: str, cfg: Dict[str, Any], install_dir: Path, args: argparse.Namespace) -> int:
    target = getattr(args, "target", "themeteo")
    is_iso = _is_isolated(cfg)
    if target == "themeteo":
        return _run_themeteo_unit_action(action, cfg, install_dir, timer_flag=args.timer)

    if target == "all":
        rc = _run_themeteo_unit_action(action, cfg, install_dir, timer_flag=args.timer)
        presence = _detect_extension_presence(cfg)
        for ext in ALL_EXTENSIONS:
            if presence[ext]["present"]:
                ext_rc = _run_single_extension_unit_action(action, ext, is_isolated=is_iso)
                if rc == 0 and ext_rc != 0:
                    rc = ext_rc
        return rc

    ext_map = {
        "frequencyconf": "frequencyconf",
        "rtcwake": "themeteo-rtcwake",
        "telemetry": "themeteo-telemetry",
    }
    ext_name = ext_map[target]
    return _run_single_extension_unit_action(action, ext_name, is_isolated=is_iso)


def _apply_power_override(cfg: Dict[str, Any], target_power: str, duration_str: str) -> int:
    is_iso = _is_isolated(cfg)
    presence = _detect_extension_presence(cfg)["frequencyconf"]
    ext_dir_raw = presence.get("dir")
    if is_iso:
        ov_path = ISO_FREQ_OVERRIDE_PATH
        status_path = ISO_FREQ_STATUS_PATH
    else:
        if not ext_dir_raw or not Path(ext_dir_raw).is_dir():
            print("❌ Dossier 'frequencyconf' introuvable.", file=sys.stderr)
            return 2
        ov_path = Path(ext_dir_raw) / "override.json"
        status_path = Path(ext_dir_raw) / "status.json"

    if not presence["present"]:
        print("⚠️  'frequencyconf' ne semble pas installée/active sur cette machine (écriture de override.json quand même).")

    dur_sec = _parse_duration_to_seconds(duration_str)
    now_dt = datetime.now()
    expires_dt = now_dt + timedelta(seconds=dur_sec)
    override_data = {
        "target_power": target_power,
        "inhibit_sleep": True,
        "expires_at": time.time() + dur_sec,
        "expires_at_iso": expires_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "duration_str": duration_str,
        "created_at": time.time(),
        "created_at_iso": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _write_json_atomic(ov_path, override_data, mode=0o660 if is_iso else 0o644)

    status_data = _read_json_safe(status_path) or {}
    hw_max_w = status_data.get("hw_max_power_w")
    target_disp = (
        f"max ({float(hw_max_w):.0f} W)" if (target_power == "max" and hw_max_w is not None) else target_power
    )
    print("=" * 72)
    print(f"⚡ Dérogation CPU activée : {target_disp}")
    print(f"🛡️  Veille automatique     : INTERDITE pendant {duration_str} (jusqu'à {expires_dt.strftime('%Y-%m-%d %H:%M:%S')})")
    print(f"📄 Fichier                : {ov_path}")
    print("💡 Pour annuler immédiatement : themeteoctl power restore")
    print("=" * 72)
    return 0


def _restore_power_override(cfg: Dict[str, Any]) -> int:
    is_iso = _is_isolated(cfg)
    if is_iso:
        ov_path = ISO_FREQ_OVERRIDE_PATH
    else:
        presence = _detect_extension_presence(cfg)["frequencyconf"]
        ext_dir_raw = presence.get("dir")
        if not ext_dir_raw or not Path(ext_dir_raw).is_dir():
            print("❌ Dossier 'frequencyconf' introuvable.", file=sys.stderr)
            return 2
        ov_path = Path(ext_dir_raw) / "override.json"

    if ov_path.exists():
        ov_path.unlink()
        print("✓ Dérogation CPU annulée : retour au mode automatique et réautorisation de la veille.")
    else:
        print("ℹ️  Aucune dérogation CPU active (mode automatique déjà en cours).")
    return 0


def cmd_power(cfg: Dict[str, Any], _install_dir: Path, args: argparse.Namespace) -> int:
    act = args.power_action
    if act in ("boost", "max"):
        return _apply_power_override(cfg, "max", args.duration or "1h")
    if act == "set":
        return _apply_power_override(cfg, args.value, args.duration or "1h")
    if act in ("restore", "reset"):
        return _restore_power_override(cfg)
    print(f"❌ Action power inconnue : {act!r}", file=sys.stderr)
    return 2


def cmd_telemetry(cfg: Dict[str, Any], _install_dir: Path, args: argparse.Namespace) -> int:
    if args.telemetry_action == "push":
        if _is_isolated(cfg) or ISO_TELEMETRY_SOCKET_PATH.exists():
            print(f"📡 Envoi d'un snapshot manuel via IPC ({ISO_TELEMETRY_SOCKET_PATH}) ...")
            sock = None
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(12.0)
                sock.connect(str(ISO_TELEMETRY_SOCKET_PATH))
                sock.sendall((json.dumps({"cmd": "push_event", "event_type": "manual", "timeout_sec": 10.0}) + "\n").encode("utf-8"))
                raw = sock.recv(8192).decode("utf-8", errors="replace").strip()
                resp = json.loads(raw) if raw else {}
                if resp.get("ok"):
                    print(f"✅ Succès : {resp.get('msg', 'OK')}")
                    return 0
                print(f"❌ Échec : {resp.get('msg', resp)}", file=sys.stderr)
                return 1
            except Exception as exc:
                print(f"❌ Échec IPC : {exc}", file=sys.stderr)
                return 1
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

        presence = _detect_extension_presence(cfg)["themeteo-telemetry"]
        ext_dir_raw = presence.get("dir")
        if not ext_dir_raw or not (Path(ext_dir_raw) / "telemetry_daemon.py").is_file():
            print("❌ Extension 'themeteo-telemetry' introuvable.", file=sys.stderr)
            return 2
        ext_dir = Path(ext_dir_raw)
        if str(ext_dir) not in sys.path:
            sys.path.insert(0, str(ext_dir))
        from telemetry_daemon import load_config as load_tel_config, push_event
        tcfg = load_tel_config()
        if not tcfg.get("api_url") or not tcfg.get("ingest_api_token"):
            print(
                "❌ api_url et ingest_api_token doivent être renseignés dans "
                f"{ext_dir / 'telemetry.conf'}.",
                file=sys.stderr,
            )
            return 1
        print(f"📡 Envoi d'un snapshot manuel vers {tcfg['api_url']}/api/ingest ...")
        ok, msg = push_event(event_type="manual", timeout_sec=tcfg["http_timeout_sec"])
        if ok:
            print(f"✅ Succès : {msg}")
            return 0
        print(f"❌ Échec : {msg}", file=sys.stderr)
        return 1
    print("❌ Action telemetry inconnue.", file=sys.stderr)
    return 2


def _get_config_key(cfg: Dict[str, Any], key: str) -> Any:
    if key in ("poll_interval_sec", "max_wait_sec"):
        return cfg.get("schedule", {}).get(key)
    if key in (
        "dedicated_server",
        "engine",
        "arch",
        "upload_provider",
        "execution_mode",
        "enable_linger",
        "extensions",
        "system_isolated",
        "installer_user",
    ):
        return cfg.get(key)
    raise KeyError(
        f"Clé inconnue ou non exposée : {key!r}. "
        "Clés valides : dedicated_server, engine, arch, upload_provider, execution_mode, "
        "enable_linger, poll_interval_sec, max_wait_sec, extensions, system_isolated, installer_user"
    )


def _sync_systemd_service(cfg: Dict[str, Any], install_dir: Path) -> List[str]:
    warnings: List[str] = []
    if cfg.get("execution_mode") != "systemd":
        return warnings
    repo_root_raw = cfg.get("repo_root")
    if repo_root_raw and Path(repo_root_raw).is_dir():
        _, _, installer = _import_repo_builder(Path(repo_root_raw))
        if _is_isolated(cfg):
            from buildconfig import security as sec
            python_bin = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
            svc_text = sec.render_core_service(
                bool(cfg.get("dedicated_server")),
                engine=str(cfg.get("engine") or "podman"),
                python_bin=python_bin,
            )
            tmp_fd, tmp_name = tempfile.mkstemp(prefix=".themeteo.", suffix=".service")
            try:
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                    fh.write(svc_text)
                res = subprocess.run(["sudo", "install", "-m", "0644", tmp_name, str(ISO_SYSTEMD_DIR / "themeteo.service")], capture_output=True, text=True)
                if res.returncode == 0:
                    subprocess.run(["sudo", "systemctl", "daemon-reload"], capture_output=True)
                else:
                    warnings.append(f"Impossible de mettre à jour themeteo.service : {(res.stderr or res.stdout).strip()}")
            finally:
                if os.path.exists(tmp_name):
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
            return warnings
        svc_text = installer.render_systemd_service(install_dir, bool(cfg.get("dedicated_server")))
        sd_dir = install_dir / "systemd"
        sd_dir.mkdir(parents=True, exist_ok=True)
        svc_path = sd_dir / "themeteo.service"
        svc_path.write_text(svc_text, encoding="utf-8")
        user_dir = Path.home() / ".config" / "systemd" / "user"
        user_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(svc_path, user_dir / "themeteo.service")
        if shutil.which("systemctl"):
            res = _run_systemctl(["daemon-reload"])
            if res.returncode != 0:
                warnings.append(
                    "Unité themeteo.service mise à jour mais 'systemctl --user daemon-reload' "
                    "n'a pas pu s'exécuter dans cette session."
                )
    return warnings


def cmd_config(cfg: Dict[str, Any], install_dir: Path, cfg_path: Path, args: argparse.Namespace) -> int:
    paths = _resolve_runtime_paths(cfg, install_dir)
    sub = args.config_action

    if sub in (None, "show"):
        safe_cfg = dict(cfg)
        env_keys = sorted(_read_env_file_for_cfg(cfg, paths["env_file"]).keys())
        print(json.dumps(safe_cfg, indent=2, ensure_ascii=False))
        print(f"\nVariables définies dans {paths['env_file']} (valeurs masquées) : {', '.join(env_keys) if env_keys else '(aucune)'}")
        return 0

    if sub == "get":
        try:
            val = _get_config_key(cfg, args.key)
        except KeyError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 2
        print(json.dumps(val, ensure_ascii=False) if isinstance(val, (list, dict, bool)) else val)
        return 0

    if sub == "set":
        need_rebuild = False
        need_systemd_sync = False
        for item in args.assignments:
            if "=" not in item:
                print(f"❌ Format attendu KEY=VALUE (reçu {item!r}).", file=sys.stderr)
                return 2
            key, raw_val = item.split("=", 1)
            key = key.strip()
            raw_val = raw_val.strip()

            try:
                if key == "dedicated_server":
                    cfg["dedicated_server"] = _parse_bool(raw_val)
                    need_systemd_sync = True
                elif key == "engine":
                    if raw_val not in VALID_ENGINES:
                        raise ValueError(f"engine invalide : {raw_val!r} ({', '.join(VALID_ENGINES)})")
                    cfg["engine"] = raw_val
                elif key == "arch":
                    if raw_val not in VALID_ARCHES:
                        raise ValueError(f"arch invalide : {raw_val!r} ({', '.join(VALID_ARCHES)})")
                    if cfg.get("arch") != raw_val:
                        cfg["arch"] = raw_val
                        need_rebuild = True
                elif key == "upload_provider":
                    if raw_val not in VALID_UPLOAD_PROVIDERS:
                        raise ValueError(
                            f"upload_provider invalide : {raw_val!r} ({', '.join(VALID_UPLOAD_PROVIDERS)})"
                        )
                    old_prov = cfg.get("upload_provider")
                    if raw_val != "cloudflare" and "themeteo-telemetry" in (cfg.get("extensions") or []):
                        raise ValueError(
                            "Retirez d'abord 'themeteo-telemetry' des extensions avant de quitter 'cloudflare'."
                        )
                    cfg["upload_provider"] = raw_val
                    env_vals = _read_env_file_for_cfg(cfg, paths["env_file"])
                    env_vals["UPLOAD_PROVIDER"] = raw_val
                    _write_env_for_cfg(cfg, paths["env_file"], env_vals)
                    if old_prov != raw_val and (old_prov == "azure" or raw_val == "azure"):
                        need_rebuild = True
                elif key == "enable_linger":
                    cfg["enable_linger"] = _parse_bool(raw_val)
                elif key == "poll_interval_sec":
                    iv = int(raw_val)
                    if iv < 30:
                        raise ValueError("poll_interval_sec doit être >= 30.")
                    cfg.setdefault("schedule", {})["poll_interval_sec"] = iv
                elif key == "max_wait_sec":
                    mv = int(raw_val)
                    if mv < 60:
                        raise ValueError("max_wait_sec doit être >= 60.")
                    cfg.setdefault("schedule", {})["max_wait_sec"] = mv
                elif key == "extensions":
                    exts = [e.strip().lower() for e in raw_val.split(",") if e.strip()]
                    for e in exts:
                        if e not in ALL_EXTENSIONS:
                            raise ValueError(f"Extension inconnue : {e!r}")
                    if exts and cfg.get("execution_mode") not in ("systemd", "cron"):
                        raise ValueError("Extensions réservées à un mode d'exécution automatique (systemd/cron).")
                    if "themeteo-telemetry" in exts and cfg.get("upload_provider") != "cloudflare":
                        raise ValueError("'themeteo-telemetry' est réservée à 'cloudflare'.")
                    cfg["extensions"] = exts
                else:
                    raise ValueError(f"Clé non modifiable via config set : {key!r}")
            except ValueError as exc:
                print(f"❌ {exc}", file=sys.stderr)
                return 2

        _save_config_atomic(cfg_path, cfg)
        print(f"✓ Configuration enregistrée dans {cfg_path}.")

        if need_systemd_sync:
            for w in _sync_systemd_service(cfg, install_dir):
                print(f"⚠️  {w}")

        if need_rebuild:
            if args.rebuild:
                return _do_rebuild(cfg, install_dir, only="all", run_smoke_test=True, base_image=None)
            print("ℹ️  Changement structurel détecté : lancez 'themeteoctl rebuild' pour mettre à jour les images.")
        return 0

    if sub == "env":
        env_path = paths["env_file"]
        is_iso_env = _is_isolated(cfg) and env_path == ISO_CORE_ENV_PATH
        if args.edit:
            editor = os.environ.get("EDITOR") or shutil.which("nano") or shutil.which("vi")
            if not editor:
                print("❌ Aucun éditeur trouvé ($EDITOR, nano, vi).", file=sys.stderr)
                return 1
            if is_iso_env and os.geteuid() != 0:
                raw_res = subprocess.run(["sudo", "cat", str(env_path)], capture_output=True, text=True)
                tmp_fd, tmp_name = tempfile.mkstemp(prefix=".core.env.edit.", suffix=".tmp")
                try:
                    with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                        if raw_res.returncode == 0:
                            fh.write(raw_res.stdout)
                    os.chmod(tmp_name, 0o600)
                    rc = subprocess.run(shlex.split(editor) + [tmp_name]).returncode
                    if rc == 0:
                        inst = subprocess.run(
                            ["sudo", "install", "-m", "0600", "-o", "themeteo-core", "-g", "themeteo-core", tmp_name, str(env_path)],
                            capture_output=True,
                            text=True,
                        )
                        if inst.returncode != 0:
                            print(f"❌ Échec sauvegarde {env_path} : {(inst.stderr or inst.stdout).strip()}", file=sys.stderr)
                            return 1
                        print(f"✓ Fichier {env_path} mis à jour (0600 themeteo-core:themeteo-core).")
                    return rc
                finally:
                    if os.path.exists(tmp_name):
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
            rc = subprocess.run(shlex.split(editor) + [str(env_path)]).returncode
            if env_path.is_file():
                os.chmod(env_path, stat.S_IRUSR | stat.S_IWUSR)
                if is_iso_env:
                    try:
                        shutil.chown(str(env_path), user="themeteo-core", group="themeteo-core")
                    except (LookupError, OSError):
                        pass
            return rc

        vals = _read_env_file_for_cfg(cfg, env_path)
        changed = False
        for item in args.set_items or []:
            if "=" in item:
                k, v = item.split("=", 1)
                k = k.strip()
            else:
                k = item.strip()
                v = getpass.getpass(f"Nouvelle valeur pour {k} : ")
            if not k:
                print("❌ Nom de variable vide.", file=sys.stderr)
                return 2
            vals[k] = v
            print(f"✓ Variable '{k}' mise à jour (valeur masquée).")
            changed = True

        for k in args.unset_items or []:
            k = k.strip()
            if k in vals:
                del vals[k]
                print(f"✓ Variable '{k}' supprimée.")
                changed = True
            else:
                print(f"ℹ️  Variable '{k}' absente.")

        if changed:
            _write_env_for_cfg(cfg, env_path, vals)
            perm_note = "0600 themeteo-core:themeteo-core" if is_iso_env else "0600"
            print(f"✓ Fichier {env_path} mis à jour (permissions {perm_note}).")
        elif not args.set_items and not args.unset_items:
            keys = sorted(vals.keys())
            print(f"Clés définies dans {env_path} (valeurs masquées) :")
            for k in keys:
                print(f"  • {k}")
        return 0

    print("❌ Sous-commande config inconnue.", file=sys.stderr)
    return 2


def _do_rebuild(
    cfg: Dict[str, Any],
    install_dir: Path,
    only: str,
    run_smoke_test: bool,
    base_image: Optional[str],
) -> int:
    is_iso = _is_isolated(cfg)
    repo_root_raw = cfg.get("repo_root")
    if not repo_root_raw and is_iso and (ISO_VAR_DIR / "updater" / "repo").is_dir():
        repo_root_raw = str(ISO_VAR_DIR / "updater" / "repo")
    if not repo_root_raw:
        print("❌ 'repo_root' absent de config.json — impossible de reconstruire les images.", file=sys.stderr)
        return 1
    repo_root = Path(repo_root_raw)
    catalog, generator, _ = _import_repo_builder(repo_root)

    roles = ["short", "long"] if only == "all" else [only]
    engine_pref = cfg.get("engine", "auto")
    arch = cfg.get("arch", "native")
    upload_provider = cfg.get("upload_provider", "cloudflare")
    img_base = base_image or generator.DEFAULT_BASE_IMAGE
    sudo_prefix: List[str] = [] if os.geteuid() == 0 else ["sudo"]

    if is_iso:
        core_containers_root = ISO_VAR_DIR / "core" / "containers"
        core_ram_disk_root = ISO_VAR_DIR / "core" / "ram_disk"
        subprocess.run(
            sudo_prefix + ["install", "-d", "-m", "0700", "-o", "themeteo-core", "-g", "themeteo-core", "/run/themeteo-core-runtime"],
            capture_output=True,
        )
        with tempfile.TemporaryDirectory(prefix="themeteo-rebuild-") as stage_tmp:
            stage_root = Path(stage_tmp)
            for role in roles:
                stage_bundle_dir = stage_root / role
                core_bundle_dir = core_containers_root / role
                tag = cfg.get("containers", {}).get(role, {}).get("image_tag", f"themeteo-{role}:latest")
                print(f"📦 Régénération du bundle '{role}' ({tag})...", flush=True)
                bundle = generator.generate_bundle(
                    repo_root=repo_root,
                    models=list(catalog.PRESETS[role]),
                    name=role,
                    image_tag=tag,
                    arch=arch,
                    base_image=img_base,
                    output_dir=stage_bundle_dir,
                    upload_provider=upload_provider,
                )
                subprocess.run(
                    sudo_prefix + ["install", "-d", "-m", "0750", "-o", "themeteo-core", "-g", "themeteo-core", str(core_bundle_dir)],
                    check=True,
                )
                subprocess.run(
                    sudo_prefix + ["cp", "-r", f"{stage_bundle_dir}/.", str(core_bundle_dir)],
                    check=True,
                )
                subprocess.run(
                    sudo_prefix + ["chown", "-R", "themeteo-core:themeteo-core", str(core_bundle_dir)],
                    check=True,
                )
                cfg.setdefault("paths", {}).setdefault("ram_disk_dir", str(core_ram_disk_root))
                cfg.setdefault("containers", {})[role] = {
                    "image_tag": tag,
                    "models": list(catalog.PRESETS[role]),
                    "has_numba": "numba" in bundle["manifest"]["python_packages"],
                    "sizing": bundle["manifest"]["sizing"],
                    "local_sizing": bundle["manifest"]["local_sizing"],
                    "ram_mode": bundle["manifest"]["local_sizing"]["ram_mode"],
                    "bundle_dir": str(core_bundle_dir),
                }
                if bundle["manifest"]["local_sizing"]["ram_mode"] == "disk":
                    subprocess.run(
                        sudo_prefix + ["install", "-d", "-m", "0750", "-o", "themeteo-core", "-g", "themeteo-core", str(core_ram_disk_root / role)],
                        check=True,
                    )
                containerfile_path = core_bundle_dir / Path(bundle["files_written"]["containerfile"]).name
                print(f"🔨 Build OCI '{tag}' sous l'utilisateur dédié 'themeteo-core'...", flush=True)
                build_code = (
                    "import sys\n"
                    "from pathlib import Path\n"
                    f"sys.path.insert(0, {str(repo_root)!r})\n"
                    "from buildconfig.generator import build_image\n"
                    "build_image(\n"
                    f"    repo_root=Path({str(repo_root)!r}),\n"
                    f"    containerfile=Path({str(containerfile_path)!r}),\n"
                    f"    image_tag={tag!r},\n"
                    f"    engine={engine_pref!r},\n"
                    f"    run_smoke_test={bool(run_smoke_test)!r},\n"
                    ")\n"
                )
                res = subprocess.run(
                    sudo_prefix
                    + [
                        "env",
                        f"HOME={ISO_VAR_DIR / 'core'}",
                        "XDG_RUNTIME_DIR=/run/themeteo-core-runtime",
                        "runuser",
                        "-u",
                        "themeteo-core",
                        "--",
                        sys.executable,
                        "-c",
                        build_code,
                    ]
                )
                if res.returncode != 0:
                    print(f"❌ Échec du build OCI '{tag}' sous 'themeteo-core'.", file=sys.stderr)
                    return res.returncode
        return 0

    for role in roles:
        bundle_dir = install_dir / "containers" / role
        tag = cfg.get("containers", {}).get(role, {}).get("image_tag", f"themeteo-{role}:latest")
        print(f"📦 Régénération du bundle '{role}' ({tag})...", flush=True)
        bundle = generator.generate_bundle(
            repo_root=repo_root,
            models=list(catalog.PRESETS[role]),
            name=role,
            image_tag=tag,
            arch=arch,
            base_image=img_base,
            output_dir=bundle_dir,
            upload_provider=upload_provider,
        )
        cfg.setdefault("paths", {}).setdefault("ram_disk_dir", str(install_dir / "ram_disk"))
        cfg.setdefault("containers", {})[role] = {
            "image_tag": tag,
            "models": list(catalog.PRESETS[role]),
            "has_numba": "numba" in bundle["manifest"]["python_packages"],
            "sizing": bundle["manifest"]["sizing"],
            "local_sizing": bundle["manifest"]["local_sizing"],
            "ram_mode": bundle["manifest"]["local_sizing"]["ram_mode"],
            "bundle_dir": str(bundle_dir),
        }
        if bundle["manifest"]["local_sizing"]["ram_mode"] == "disk":
            (install_dir / "ram_disk" / role).mkdir(parents=True, exist_ok=True)
        generator.build_image(
            repo_root=repo_root,
            containerfile=bundle["files_written"]["containerfile"],
            image_tag=tag,
            engine=engine_pref,
            run_smoke_test=run_smoke_test,
        )
    return 0


def cmd_rebuild(cfg: Dict[str, Any], install_dir: Path, cfg_path: Path, args: argparse.Namespace) -> int:
    rc = _do_rebuild(
        cfg=cfg,
        install_dir=install_dir,
        only=args.only,
        run_smoke_test=not args.no_smoke_test,
        base_image=args.base_image,
    )
    if rc == 0:
        _save_config_atomic(cfg_path, cfg)
        print("🎉 Reconstruction terminée.")
    return rc


def cmd_update(cfg: Dict[str, Any], install_dir: Path, cfg_path: Path, args: argparse.Namespace) -> int:
    is_iso = _is_isolated(cfg)
    updater_script = ISO_LIB_DIR / "updater" / "themeteo_updater.py"
    updater_apply = ISO_LIB_DIR / "updater" / "themeteo_updater_apply.py"
    updater_conf = ISO_ETC_DIR / "updater.conf"
    updater_repo = ISO_VAR_DIR / "updater" / "repo"
    sudo_prefix: List[str] = [] if os.geteuid() == 0 else ["sudo"]

    if is_iso and not args.check and updater_script.is_file() and updater_apply.is_file() and updater_conf.is_file():
        cmd_id = f"ctl-{int(time.time())}"
        print("🔄 Déclenchement de la mise à jour isolée (phase 1 : themeteo-updater)...", flush=True)
        phase1 = subprocess.run(
            sudo_prefix
            + [
                "runuser",
                "-u",
                "themeteo-updater",
                "--",
                "/usr/bin/python3",
                str(updater_script),
                "--action",
                "GIT_PULL",
                "--cmd-id",
                cmd_id,
            ]
        )
        if phase1.returncode != 0:
            print("❌ Phase 1 (fetch/validation) échouée — aucune modification appliquée.", file=sys.stderr)
            return phase1.returncode
        print("🚀 Application de la mise à jour isolée (phase 2 : build OCI + déploiement RO)...", flush=True)
        phase2 = subprocess.run(sudo_prefix + ["/usr/bin/python3", str(updater_apply)])
        res_path = ISO_RUN_DIR / "updater" / "result.json"
        if res_path.is_file():
            try:
                res_data = json.loads(res_path.read_text(encoding="utf-8"))
                print(f"ℹ️  Statut : {res_data.get('status')} — {res_data.get('message')}")
            except Exception:
                pass
        if phase2.returncode != 0:
            return phase2.returncode
        print("🎉 Mise à jour isolée TheMeteo terminée.")
        return 0

    repo_root_raw = cfg.get("repo_root")
    if is_iso and args.check and updater_repo.is_dir():
        branch = args.branch
        fetch_cmd = sudo_prefix + ["runuser", "-u", "themeteo-updater", "--", "git", "-C", str(updater_repo), "fetch", "--tags", "origin"]
        if branch:
            fetch_cmd.append(branch)
        print(f"🔄 Vérification des mises à jour dans {updater_repo}...", flush=True)
        fres = subprocess.run(fetch_cmd, capture_output=True, text=True)
        if fres.returncode != 0:
            print(f"❌ Échec git fetch : {fres.stderr.strip()}", file=sys.stderr)
            return 1
        target_ref = f"origin/{branch}" if branch else "@{u}"
        log_res = subprocess.run(
            sudo_prefix + ["runuser", "-u", "themeteo-updater", "--", "git", "-C", str(updater_repo), "log", "--oneline", f"HEAD..{target_ref}"],
            capture_output=True,
            text=True,
        )
        if log_res.returncode != 0:
            print(f"❌ Impossible de comparer HEAD avec {target_ref} : {log_res.stderr.strip()}", file=sys.stderr)
            return 1
        pending = [ln for ln in log_res.stdout.splitlines() if ln.strip()]
        if not pending:
            print("✓ Déjà à jour.")
        else:
            print(f"ℹ️  {len(pending)} nouveau(x) commit(s) disponible(s) :")
            for ln in pending:
                print(f"  • {ln}")
        return 0

    if not repo_root_raw:
        print("❌ 'repo_root' absent de config.json — impossible de mettre à jour depuis GitHub.", file=sys.stderr)
        return 1
    repo_root = Path(repo_root_raw)
    if not (repo_root / ".git").exists():
        print(f"❌ {repo_root} n'est pas un dépôt git.", file=sys.stderr)
        return 1

    branch = args.branch
    fetch_cmd = ["git", "-C", str(repo_root), "fetch", "--tags", "origin"]
    if branch:
        fetch_cmd.append(branch)
    print(f"🔄 Récupération des mises à jour depuis GitHub ({repo_root})...", flush=True)
    fres = subprocess.run(fetch_cmd, capture_output=True, text=True)
    if fres.returncode != 0:
        print(f"❌ Échec git fetch : {fres.stderr.strip()}", file=sys.stderr)
        return 1

    target_ref = f"origin/{branch}" if branch else "@{u}"
    log_res = subprocess.run(
        ["git", "-C", str(repo_root), "log", "--oneline", f"HEAD..{target_ref}"],
        capture_output=True,
        text=True,
    )
    if log_res.returncode != 0:
        print(f"❌ Impossible de comparer HEAD avec {target_ref} : {log_res.stderr.strip()}", file=sys.stderr)
        return 1

    pending = [ln for ln in log_res.stdout.splitlines() if ln.strip()]
    if args.check:
        if not pending:
            print("✓ Déjà à jour.")
        else:
            print(f"ℹ️  {len(pending)} nouveau(x) commit(s) disponible(s) :")
            for ln in pending:
                print(f"  • {ln}")
        return 0

    status_res = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain"],
        capture_output=True,
        text=True,
    )
    if status_res.stdout.strip():
        print(
            "❌ Modifications locales non commitées dans le dépôt source — mise à jour annulée pour éviter tout écrasement.",
            file=sys.stderr,
        )
        return 1

    if pending:
        print(f"⬇️  Application de {len(pending)} commit(s) en fast-forward...")
        pull_cmd = ["git", "-C", str(repo_root), "pull", "--ff-only"]
        if branch:
            pull_cmd.extend(["origin", branch])
        pres = subprocess.run(pull_cmd, text=True)
        if pres.returncode != 0:
            return pres.returncode
    else:
        print("✓ Dépôt déjà au dernier commit.")

    if is_iso:
        if updater_apply.is_file():
            py_code = (
                "import sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(ISO_LIB_DIR / 'updater')!r})\n"
                "from themeteo_updater_apply import deploy_readonly_tree\n"
                f"deploy_readonly_tree(Path({str(repo_root)!r}))\n"
            )
            res = subprocess.run(sudo_prefix + ["/usr/bin/python3", "-c", py_code], capture_output=True, text=True)
            if res.returncode != 0:
                print(f"❌ Échec déploiement lecture seule : {(res.stderr or res.stdout).strip()}", file=sys.stderr)
                return 1
            print(f"✓ Arborescence lecture seule {ISO_LIB_DIR} mise à jour.")
    else:
        # Mise à jour atomique du démon et de themeteoctl
        daemon_src = repo_root / "daemon" / "host_daemon.py"
        ctl_src = repo_root / "daemon" / "themeteoctl.py"
        if daemon_src.is_file():
            _copy_exec_atomic(daemon_src, install_dir / "themeteo_daemon.py")
            print("✓ themeteo_daemon.py mis à jour.")
        if ctl_src.is_file():
            _copy_exec_atomic(ctl_src, install_dir / "themeteoctl")
            print("✓ themeteoctl mis à jour.")

    if not args.no_rebuild:
        rc = _do_rebuild(cfg, install_dir, only="all", run_smoke_test=True, base_image=None)
        if rc != 0:
            return rc
        _save_config_atomic(cfg_path, cfg)

    if not args.no_restart:
        for w in _sync_systemd_service(cfg, install_dir):
            print(f"⚠️  {w}")

    exts = cfg.get("extensions") or []
    if exts:
        paths = _resolve_runtime_paths(cfg, install_dir)
        _, _, installer = _import_repo_builder(repo_root)
        for ext in exts:
            if (repo_root / "extensions" / ext).is_dir():
                print(f"🧩 Mise à jour de l'extension '{ext}'...", flush=True)
                ext_warnings = installer.deploy_extension(
                    repo_root=repo_root,
                    ext=ext,
                    state_dir=paths["state_dir"],
                    enable_linger=bool(cfg.get("enable_linger")),
                    system_isolated=is_iso,
                )
                for w in ext_warnings:
                    print(f"⚠️  {w}")

    print("🎉 Mise à jour TheMeteo terminée.")
    return 0


def cmd_uninstall(cfg: Dict[str, Any], install_dir: Path, _cfg_path: Path, args: argparse.Namespace) -> int:
    is_iso = _is_isolated(cfg)
    exec_mode = cfg.get("execution_mode", "manual")
    ctl_link = _ctl_link_path(cfg)
    presence = _detect_extension_presence(cfg)
    present_exts = [ext for ext in ALL_EXTENSIONS if presence[ext]["present"]]
    sudo_prefix: List[str] = [] if os.geteuid() == 0 else ["sudo"]

    if not args.yes and sys.stdin.isatty():
        target_label = str(ISO_LIB_DIR) if is_iso else str(install_dir)
        msg = f"Désinstaller TheMeteo ({target_label})"
        if args.purge:
            msg += " ET supprimer les données/configurations/état (.env inclus)"
        if not _confirm(msg + " ?", default=False):
            print("Annulé.")
            return 0

    if is_iso:
        units = (
            "themeteo.timer",
            "themeteo.service",
            "cpu-frequency.service",
            "themeteo-rtcwake.service",
            "themeteo-telemetry.service",
            "themeteo-updater.service",
        )
        if shutil.which("systemctl"):
            subprocess.run(sudo_prefix + ["systemctl", "disable", "--now"] + list(units), capture_output=True)
        for unit in units:
            subprocess.run(sudo_prefix + ["rm", "-f", str(ISO_SYSTEMD_DIR / unit)], capture_output=True)
        for fpath in (
            ISO_POLKIT_PATH,
            ISO_TMPFILES_PATH,
            ISO_UDEV_PATH,
            ISO_CTL_LINK,
            ISO_TEL_CLI_LINK,
            Path("/etc/sudoers.d/themeteo-rtcwake"),
            Path("/etc/sudoers.d/themeteo-telemetry"),
        ):
            subprocess.run(sudo_prefix + ["rm", "-f", str(fpath)], capture_output=True)
        subprocess.run(sudo_prefix + ["rm", "-rf", str(ISO_LIB_DIR)], capture_output=True)
        if shutil.which("systemctl"):
            subprocess.run(sudo_prefix + ["systemctl", "daemon-reload"], capture_output=True)
            subprocess.run(sudo_prefix + ["systemctl", "reset-failed"], capture_output=True)
        if shutil.which("udevadm"):
            subprocess.run(sudo_prefix + ["udevadm", "control", "--reload-rules"], capture_output=True)
        print("✓ Unités système, règles Polkit/udev/tmpfiles, binaires et code lecture seule supprimés.")

        # Désinstaller également le bridge idle utilisateur si présent
        bridge_unit = Path.home() / ".config" / "systemd" / "user" / "themeteo-desktop-idle.service"
        if bridge_unit.is_file():
            if shutil.which("systemctl"):
                _run_systemctl(["disable", "--now", "themeteo-desktop-idle.service"])
            bridge_unit.unlink(missing_ok=True)
            if shutil.which("systemctl"):
                _run_systemctl(["daemon-reload"])
            print("✓ Bridge de veille bureau (systemd --user) supprimé.")

        if args.purge:
            for dpath in (ISO_ETC_DIR, ISO_VAR_DIR, ISO_RUN_DIR):
                subprocess.run(sudo_prefix + ["rm", "-rf", str(dpath)], capture_output=True)
            print(f"✓ Données et configurations supprimées : {ISO_ETC_DIR}, {ISO_VAR_DIR}, {ISO_RUN_DIR}")
            remove_accounts = False
            if not args.yes and sys.stdin.isatty():
                remove_accounts = _confirm(
                    "Supprimer aussi les comptes système dédiés (themeteo-core, themeteo-freq, themeteo-rtcwake, themeteo-telemetry, themeteo-updater) et les groupes (themeteo, themeteo-power, themeteo-rapl) ?",
                    default=False,
                )
            if remove_accounts:
                for u in ("themeteo-core", "themeteo-freq", "themeteo-rtcwake", "themeteo-telemetry", "themeteo-updater"):
                    subprocess.run(sudo_prefix + ["userdel", u], capture_output=True)
                for g in ("themeteo-power", "themeteo-rapl", "themeteo"):
                    subprocess.run(sudo_prefix + ["groupdel", g], capture_output=True)
                print("✓ Comptes système et groupes dédiés supprimés.")
            else:
                print("ℹ️  Comptes système et groupes conservés (supprimables via userdel/groupdel si nécessaire).")
        else:
            print(f"ℹ️  Configurations et données conservées : {ISO_ETC_DIR}, {ISO_VAR_DIR} (utilisez --purge pour tout supprimer).")
        return 0

    remove_exts = bool(getattr(args, "with_extensions", False))
    if not remove_exts and present_exts and not args.yes and sys.stdin.isatty():
        remove_exts = _confirm(
            f"Désinstaller aussi les extensions détectées ({', '.join(present_exts)}) ?",
            default=False,
        )

    if remove_exts and present_exts:
        for ext in present_exts:
            ext_dir_raw = presence[ext].get("dir")
            if not ext_dir_raw:
                print(f"⚠️  Dossier introuvable pour l'extension '{ext}' — désinstallation ignorée.")
                continue
            un_script = Path(ext_dir_raw) / "uninstall.sh"
            if un_script.is_file():
                print(f"🧩 Désinstallation de l'extension '{ext}' ({un_script})...", flush=True)
                res = subprocess.run(["bash", str(un_script)], cwd=ext_dir_raw, env=_systemd_user_env())
                if res.returncode != 0:
                    print(f"⚠️  Échec désinstallation de '{ext}' (code {res.returncode}).")
            else:
                print(f"ℹ️  Script introuvable : {un_script}")

    if exec_mode == "systemd":
        if shutil.which("systemctl"):
            _run_systemctl(["disable", "--now", "themeteo.timer"])
            _run_systemctl(["stop", "themeteo.service"])
        user_dir = Path.home() / ".config" / "systemd" / "user"
        for unit in (
            user_dir / "themeteo.service",
            user_dir / "themeteo.timer",
            user_dir / "default.target.wants" / "themeteo.service",
            user_dir / "timers.target.wants" / "themeteo.timer",
        ):
            unit.unlink(missing_ok=True)
        if shutil.which("systemctl"):
            _run_systemctl(["daemon-reload"])
            _run_systemctl(["reset-failed"])
        print("✓ Unités systemd --user supprimées.")
    elif exec_mode == "cron":
        ok, msg = _remove_cron_managed()
        print(("✓ " if ok else "⚠️  ") + msg)

    # Supprimer le symlink uniquement s'il pointe vers <install_dir>/themeteoctl
    expected_target = (install_dir / "themeteoctl").resolve()
    if ctl_link.is_symlink():
        try:
            if ctl_link.resolve() == expected_target:
                ctl_link.unlink()
                print(f"✓ Lien supprimé : {ctl_link}")
        except OSError:
            pass

    if args.purge:
        shutil.rmtree(install_dir, ignore_errors=False)
        print(f"✓ Dossier supprimé : {install_dir}")
    else:
        print(f"ℹ️  Dossier conservé : {install_dir} (utilisez 'themeteoctl uninstall --purge' pour tout supprimer).")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="themeteoctl",
        description="CLI de pilotage TheMeteo (installations à chemin fixe uniquement).",
    )
    parser.add_argument("--config", type=str, default=None, help="Chemin explicite vers config.json.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Tableau de bord étendu (service, conteneurs, runs, extensions présentes).")
    p_status.add_argument("--json", action="store_true", help="Sortie JSON.")

    p_info = sub.add_parser("info", help="Affiche les paramètres, ressources et extensions installées.")
    p_info.add_argument("--json", action="store_true", help="Sortie JSON.")

    p_logs = sub.add_parser("logs", help="Affiche ou suit les logs (TheMeteo ou extensions).")
    p_logs.add_argument("-f", "--follow", action="store_true", help="Suit les logs en temps réel.")
    p_logs.add_argument("-n", "--lines", type=int, default=80, help="Nombre de lignes (défaut: 80).")
    p_logs.add_argument("--since", type=str, default=None, help="Filtre temporel journalctl (ex: '1 hour ago').")
    p_logs.add_argument(
        "--source",
        choices=("auto", "systemd", "cron", "state", "frequencyconf", "rtcwake", "telemetry", "updater", "all"),
        default="auto",
        help="Source des logs.",
    )

    p_run = sub.add_parser("run", help="Lance un cycle immédiatement (ou --watch).")
    p_run.add_argument("--only", choices=("all", "short", "long"), default="all")
    p_run.add_argument("--models", type=str, default=None, help="Limiter à un ou plusieurs modèles CSV (ex: arome ou arpege,arome).")
    p_run.add_argument("--force", action="store_true")
    p_run.add_argument("--no-upload", action="store_true")
    p_run.add_argument("--dry-run-upload", action="store_true")
    p_run.add_argument("--debug", action="store_true")
    p_run.add_argument("--watch", action="store_true", help="Mode attente de publication (--watch-until-run).")

    p_probe = sub.add_parser("probe", help="Sonde l'amont pour les modèles actifs.")
    p_probe.add_argument("--only", choices=("all", "short", "long"), default="all")
    p_probe.add_argument("--models", type=str, default=None, help="Limiter la sonde à un ou plusieurs modèles CSV (ex: arome).")
    p_probe.add_argument("--fail-if-no-new", action="store_true")

    for act, help_txt in (
        ("start", "Démarre le service (ou une extension via --target)."),
        ("stop", "Arrête le service (ou une extension via --target)."),
        ("restart", "Redémarre le service (ou une extension via --target)."),
        ("enable", "Active la planification automatique (ou une extension via --target)."),
        ("disable", "Désactive la planification automatique (ou une extension via --target)."),
    ):
        pa = sub.add_parser(act, help=help_txt)
        pa.add_argument("--timer", action="store_true", help="Cible explicitement themeteo.timer.")
        pa.add_argument(
            "--target",
            choices=("themeteo", "frequencyconf", "rtcwake", "telemetry", "all"),
            default="themeteo",
            help="Composant cible (défaut: themeteo).",
        )

    p_boost = sub.add_parser("boost", help="Maintient la puissance CPU maximale et interdit la veille (frequencyconf).")
    p_boost.add_argument("duration", nargs="?", default="1h", help="Durée (ex: 30m, 2h, 1h30 ; défaut: 1h).")

    p_max = sub.add_parser("max", help="Alias de 'boost'.")
    p_max.add_argument("duration", nargs="?", default="1h", help="Durée (défaut: 1h).")

    p_pwr = sub.add_parser("power", help="Contrôle la dérogation de puissance CPU (frequencyconf).")
    pwr_sub = p_pwr.add_subparsers(dest="power_action", required=True)
    p_pb = pwr_sub.add_parser("boost", help="Puissance max + interdiction de veille.")
    p_pb.add_argument("duration", nargs="?", default="1h")
    p_pm = pwr_sub.add_parser("max", help="Alias de 'power boost'.")
    p_pm.add_argument("duration", nargs="?", default="1h")
    p_ps = pwr_sub.add_parser("set", help="Fixe une consigne (ex: 65W) et interdit la veille.")
    p_ps.add_argument("value", help="Consigne cible (ex: 65W, 45W, max).")
    p_ps.add_argument("duration", nargs="?", default="1h")
    pwr_sub.add_parser("restore", help="Annule la dérogation et réautorise la veille.")
    pwr_sub.add_parser("reset", help="Alias de 'power restore'.")

    p_tel = sub.add_parser("telemetry", help="Actions sur l'extension themeteo-telemetry.")
    tel_sub = p_tel.add_subparsers(dest="telemetry_action", required=True)
    tel_sub.add_parser("push", help="Envoie immédiatement un snapshot manuel vers le Worker Cloudflare.")

    p_cfg = sub.add_parser("config", help="Consulte ou modifie les paramètres.")
    cfg_sub = p_cfg.add_subparsers(dest="config_action")
    cfg_sub.add_parser("show", help="Affiche config.json et les clés .env présentes.")
    p_cget = cfg_sub.add_parser("get", help="Lit une clé de configuration non secrète.")
    p_cget.add_argument("key")
    p_cset = cfg_sub.add_parser("set", help="Modifie une ou plusieurs clés (KEY=VALUE).")
    p_cset.add_argument("assignments", nargs="+")
    p_cset.add_argument("--rebuild", action="store_true", help="Reconstruit les images si nécessaire.")
    p_cenv = cfg_sub.add_parser("env", help="Gère le fichier .env (valeurs jamais affichées).")
    p_cenv.add_argument("--edit", action="store_true", help="Ouvre .env dans $EDITOR.")
    p_cenv.add_argument("--set", dest="set_items", action="append", help="Définit KEY=VALUE (ou KEY pour saisie masquée).")
    p_cenv.add_argument("--unset", dest="unset_items", action="append", help="Supprime une clé de .env.")

    p_reb = sub.add_parser("rebuild", help="Régénère les bundles et reconstruit les images OCI.")
    p_reb.add_argument("--only", choices=("all", "short", "long"), default="all")
    p_reb.add_argument("--no-smoke-test", action="store_true")
    p_reb.add_argument("--base-image", type=str, default=None)

    p_upd = sub.add_parser("update", help="Met à jour TheMeteo depuis GitHub (fast-forward).")
    p_upd.add_argument("--check", action="store_true", help="Vérifie uniquement les nouveaux commits.")
    p_upd.add_argument("--branch", type=str, default=None, help="Branche distante cible.")
    p_upd.add_argument("--no-rebuild", action="store_true")
    p_upd.add_argument("--no-restart", action="store_true")

    p_un = sub.add_parser("uninstall", help="Désinstalle services/cron/lien (et dossier avec --purge).")
    p_un.add_argument("--purge", action="store_true", help="Supprime également le dossier d'installation.")
    p_un.add_argument("--with-extensions", action="store_true", help="Désinstalle aussi les extensions présentes.")
    p_un.add_argument("-y", "--yes", action="store_true", help="Ne demande pas de confirmation.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        cfg, install_dir, cfg_path = _load_config(Path(args.config) if args.config else None)
    except Exception as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2

    cmd = args.command
    try:
        if cmd == "status":
            return cmd_status(cfg, install_dir, args)
        if cmd == "info":
            return cmd_info(cfg, install_dir, args)
        if cmd == "logs":
            return cmd_logs(cfg, install_dir, args)
        if cmd == "run":
            return cmd_run(cfg, install_dir, args)
        if cmd == "probe":
            return cmd_probe(cfg, install_dir, args)
        if cmd in ("start", "stop", "restart", "enable", "disable"):
            return cmd_unit_action(cmd, cfg, install_dir, args)
        if cmd in ("boost", "max"):
            return _apply_power_override(cfg, "max", args.duration or "1h")
        if cmd == "power":
            return cmd_power(cfg, install_dir, args)
        if cmd == "telemetry":
            return cmd_telemetry(cfg, install_dir, args)
        if cmd == "config":
            return cmd_config(cfg, install_dir, cfg_path, args)
        if cmd == "rebuild":
            return cmd_rebuild(cfg, install_dir, cfg_path, args)
        if cmd == "update":
            return cmd_update(cfg, install_dir, cfg_path, args)
        if cmd == "uninstall":
            return cmd_uninstall(cfg, install_dir, cfg_path, args)
    except (ValueError, FileNotFoundError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrompu.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
