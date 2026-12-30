#!/usr/bin/env python3
"""
Démon hôte autonome TheMeteo (100% stdlib Python).

Orchestre séquentiellement les 2 conteneurs OCI locaux :
  1. short : arpege, arome, ifs-short
  2. long  : ifs-medium, aifs

Compatible mode portable (chemins relatifs), lancement manuel, systemd --user
(.service + .timer) et cron. Gère le verrou d'instance unique (flock), le verrou
/tmp/themeteo_busy.lock compatible avec themeteo-rtcwake / themeteo-telemetry,
et la politique de ressources (serveur dédié vs machine partagée).
"""

import argparse
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

BUSY_LOCK_PATH = Path(os.environ.get("THEMETEO_BUSY_LOCK_PATH", "/tmp/themeteo_busy.lock"))
CONTAINER_SEQUENCE: Tuple[str, ...] = ("short", "long")
LONG_TERM_RAM_TMPFS_THRESHOLD_GB: float = 22.0

_ACTIVE_PROC: Optional[subprocess.Popen] = None
_STOP_REQUESTED = False
_LAST_SIGNAL = 0


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str) -> None:
    print(f"[{_now_utc_iso()}] [TheMeteoDaemon] {msg}", flush=True)


def _handle_signal(signum: int, _frame: Any) -> None:
    global _STOP_REQUESTED, _LAST_SIGNAL
    _STOP_REQUESTED = True
    _LAST_SIGNAL = signum
    _log(f"Signal {signum} reçu — arrêt propre en cours...")
    proc = _ACTIVE_PROC
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass


def _write_busy_lock(stage: str) -> None:
    """Écrit le fichier verrou partagé au format attendu par rtcwake/telemetry."""
    pid = os.getpid()
    payload = {"pid": pid, "stage": stage, "ts": time.time()}
    try:
        BUSY_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = BUSY_LOCK_PATH.with_name(f".{BUSY_LOCK_PATH.name}.tmp.{pid}")
        tmp.write_text(f"{pid}\n{json.dumps(payload)}\n", encoding="utf-8")
        os.replace(tmp, BUSY_LOCK_PATH)
        try:
            os.chmod(BUSY_LOCK_PATH, 0o640)
        except OSError:
            pass
    except OSError as exc:
        _log(f"⚠️ Impossible d'écrire {BUSY_LOCK_PATH} : {exc}")


def _remove_busy_lock() -> None:
    """Supprime le fichier verrou uniquement s'il appartient à ce PID."""
    if not BUSY_LOCK_PATH.exists():
        return
    try:
        first_line = BUSY_LOCK_PATH.read_text(encoding="utf-8").splitlines()[0].strip()
        if first_line == str(os.getpid()):
            BUSY_LOCK_PATH.unlink(missing_ok=True)
    except (OSError, IndexError):
        pass


def load_config(config_path: Optional[Path] = None) -> Tuple[Dict[str, Any], Path]:
    base_dir = Path(__file__).resolve().parent
    path = Path(config_path).resolve() if config_path else (base_dir / "config.json")
    if not path.is_file():
        raise FileNotFoundError(f"Fichier de configuration introuvable : {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Configuration JSON invalide dans {path}")
    return data, path.parent


def resolve_path(base_dir: Path, raw_path: str, portable: bool) -> Path:
    p = Path(raw_path).expanduser()
    if portable or not p.is_absolute():
        return (base_dir / p).resolve()
    return p.resolve()


def resolve_runtime_paths(config: Dict[str, Any], base_dir: Path) -> Dict[str, Path]:
    portable = bool(config.get("portable", False))
    paths_cfg = config.get("paths", {})
    raw_busy = os.environ.get("THEMETEO_BUSY_LOCK_PATH", "").strip() or paths_cfg.get("busy_lock_path", "")
    busy_path = Path(raw_busy) if raw_busy else BUSY_LOCK_PATH
    return {
        "base_dir": base_dir,
        "state_dir": resolve_path(base_dir, paths_cfg.get("state_dir", "state"), portable),
        "numba_cache_dir": resolve_path(base_dir, paths_cfg.get("numba_cache_dir", "numba_cache"), portable),
        "ram_disk_dir": resolve_path(base_dir, paths_cfg.get("ram_disk_dir", "ram_disk"), portable),
        "env_file": resolve_path(base_dir, paths_cfg.get("env_file", ".env"), portable),
        "busy_lock_path": busy_path,
    }


def detect_host_cpus() -> int:
    return max(1, os.cpu_count() or 1)


def detect_host_ram_gb() -> float:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return round(kb / (1024 * 1024), 2)
        except Exception:
            pass
    return 4.0


def detect_host_available_ram_gb() -> float:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return round(kb / (1024 * 1024), 2)
        except Exception:
            pass
    return detect_host_ram_gb()


def detect_engine(preferred: str = "auto") -> str:
    env_override = os.environ.get("CONTAINER_ENGINE", "").strip().lower()
    pref = env_override or (preferred or "auto").strip().lower()
    if pref == "auto":
        for cand in ("podman", "docker"):
            if shutil.which(cand):
                return cand
        raise RuntimeError("Aucun moteur OCI trouvé dans PATH (podman ou docker requis).")
    if pref not in ("podman", "docker"):
        raise ValueError(f"Moteur OCI invalide : {pref!r} (auto, podman, docker).")
    if not shutil.which(pref):
        raise RuntimeError(f"Le moteur OCI '{pref}' est introuvable dans PATH.")
    return pref


def is_selinux_enforcing() -> bool:
    getenforce = shutil.which("getenforce")
    if not getenforce:
        return False
    try:
        res = subprocess.run([getenforce], capture_output=True, text=True, timeout=3)
        return res.returncode == 0 and res.stdout.strip() == "Enforcing"
    except Exception:
        return False


def compute_role_resources(
    config: Dict[str, Any],
    role: str,
    host_cpus: Optional[int] = None,
    host_ram_gb: Optional[float] = None,
    host_available_ram_gb: Optional[float] = None,
) -> Dict[str, Any]:
    """En mode local, les conteneurs prennent toute la machine ; long passe sur disque si RAM libre < 22 Go, short toujours en RAM."""
    cpus = max(1, host_cpus if host_cpus is not None else detect_host_cpus())
    ram_total_gb = max(1.0, host_ram_gb if host_ram_gb is not None else detect_host_ram_gb())
    ram_avail_gb = max(
        0.0,
        host_available_ram_gb if host_available_ram_gb is not None else detect_host_available_ram_gb(),
    )
    dedicated = bool(config.get("dedicated_server", False))

    role_cfg = config.get("containers", {}).get(role, {})
    models = [str(m).strip().lower() for m in role_cfg.get("models", [])]
    is_long = role == "long" or any(m in ("ifs-medium", "aifs") for m in models)

    eff_cpus = cpus
    eff_ram_gb = max(1, int(ram_total_gb))
    cpuset_cpus: Optional[str] = None
    low_prio = not dedicated

    if is_long and ram_avail_gb < LONG_TERM_RAM_TMPFS_THRESHOLD_GB:
        ram_mode = "disk"
        eff_tmpfs_gb = 0
    else:
        ram_mode = "tmpfs"
        safe_host_tmpfs = max(4, min(32, int(ram_total_gb * 0.70)))
        eff_tmpfs_gb = max(1, min(safe_host_tmpfs, max(1, eff_ram_gb - 1)))

    return {
        "dedicated": dedicated,
        "vcpu": eff_cpus,
        "ram_gb": eff_ram_gb,
        "tmpfs_gb": eff_tmpfs_gb,
        "ram_mode": ram_mode,
        "ram_threshold_gb": LONG_TERM_RAM_TMPFS_THRESHOLD_GB,
        "cpuset_cpus": cpuset_cpus,
        "low_priority": low_prio,
        "host_cpus": cpus,
        "host_ram_gb": ram_total_gb,
        "host_available_ram_gb": ram_avail_gb,
    }


def _low_priority_prefix() -> List[str]:
    prefix: List[str] = []
    if shutil.which("nice"):
        prefix.extend(["nice", "-n", "19"])
    if shutil.which("ionice"):
        prefix.extend(["ionice", "-c", "3"])
    if shutil.which("chrt"):
        prefix.extend(["chrt", "--idle", "0"])
    return prefix


def build_container_cmd(
    config: Dict[str, Any],
    paths: Dict[str, Path],
    engine: str,
    role: str,
    extra_args: Sequence[str] = (),
    host_cpus: Optional[int] = None,
    host_ram_gb: Optional[float] = None,
    selinux_enforcing: Optional[bool] = None,
) -> Tuple[List[str], Dict[str, Any]]:
    role_cfg = config.get("containers", {}).get(role)
    if not role_cfg:
        raise ValueError(f"Conteneur '{role}' absent de config.json.")

    image_tag = role_cfg["image_tag"]
    has_numba = bool(role_cfg.get("has_numba", False))
    res = compute_role_resources(config, role, host_cpus=host_cpus, host_ram_gb=host_ram_gb)

    vol_suffix = ":Z" if (is_selinux_enforcing() if selinux_enforcing is None else selinux_enforcing) else ""
    cmd: List[str] = []
    if res["low_priority"]:
        cmd.extend(_low_priority_prefix())

    cmd.extend([
        engine,
        "run",
        "--rm",
        "--cpus",
        str(res["vcpu"]),
        "--memory",
        f"{res['ram_gb']}g",
    ])
    if res["ram_mode"] == "tmpfs":
        cmd.extend(["--mount", f"type=tmpfs,destination=/ram,tmpfs-size={res['tmpfs_gb']}g"])
    else:
        ram_disk_path = paths["ram_disk_dir"] / role
        cmd.extend(["-v", f"{ram_disk_path}:/ram{vol_suffix}"])
    if res["cpuset_cpus"]:
        cmd.extend(["--cpuset-cpus", res["cpuset_cpus"]])

    cmd.extend([
        "-e",
        f"THEMETEO_DEDICATED={'1' if res['dedicated'] else '0'}",
        "-e",
        "THEMETEO_NO_BUSY_LOCK=1",
        "-e",
        f"THEMETEO_MAX_WORKERS={res['vcpu']}",
        "-e",
        f"OMP_NUM_THREADS={res['vcpu']}",
        "-e",
        "THEMETEO_RAM_DIR=/ram",
        "-e",
        "THEMETEO_DATA_DIR=/state",
    ])

    upload_provider = (config.get("upload_provider") or "").strip().lower()
    if upload_provider:
        cmd.extend(["-e", f"UPLOAD_PROVIDER={upload_provider}"])

    cmd.extend(["-v", f"{paths['state_dir']}:/state{vol_suffix}"])
    if has_numba:
        cmd.extend(["-v", f"{paths['numba_cache_dir']}:/cache/numba{vol_suffix}"])

    env_file = paths["env_file"]
    if env_file.is_file():
        cmd.extend(["--env-file", str(env_file)])

    cmd.append(image_tag)
    cmd.extend(list(extra_args))
    return cmd, res


def _run_subprocess(cmd: Sequence[str], capture_output: bool = False) -> subprocess.CompletedProcess:
    global _ACTIVE_PROC
    if capture_output:
        proc = subprocess.Popen(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    else:
        proc = subprocess.Popen(list(cmd))
    _ACTIVE_PROC = proc
    try:
        stdout, stderr = proc.communicate()
        return subprocess.CompletedProcess(list(cmd), proc.returncode, stdout, stderr)
    finally:
        _ACTIVE_PROC = None


def _select_roles(only: str, config: Dict[str, Any]) -> List[str]:
    available = [r for r in CONTAINER_SEQUENCE if r in config.get("containers", {})]
    if only == "all":
        return available
    if only not in available:
        raise ValueError(f"Rôle '{only}' non disponible (disponibles : {', '.join(available)}).")
    return [only]


def _resolve_role_models(
    config: Dict[str, Any],
    roles: Sequence[str],
    models_csv: Optional[str],
) -> Tuple[List[str], Dict[str, List[str]]]:
    """Filtre les rôles et associe à chacun les modèles demandés via --models."""
    if not models_csv:
        return list(roles), {}

    requested: List[str] = []
    for part in models_csv.split(","):
        m = part.strip().lower()
        if m and m not in requested:
            requested.append(m)
    if not requested:
        raise ValueError("La liste --models ne peut pas être vide.")

    containers = config.get("containers", {})
    all_available: List[str] = []
    for r in CONTAINER_SEQUENCE:
        for m in containers.get(r, {}).get("models", []):
            ml = str(m).strip().lower()
            if ml and ml not in all_available:
                all_available.append(ml)

    unknown = [m for m in requested if m not in all_available]
    if unknown:
        raise ValueError(
            f"Modèle(s) inconnu(s) : {', '.join(unknown)}. "
            f"Modèles disponibles : {', '.join(all_available)}"
        )

    role_models: Dict[str, List[str]] = {}
    selected_roles: List[str] = []
    for r in roles:
        baked = [str(m).strip().lower() for m in containers.get(r, {}).get("models", [])]
        matched = [m for m in requested if m in baked]
        if matched:
            selected_roles.append(r)
            role_models[r] = matched

    unmatched = [m for m in requested if not any(m in ms for ms in role_models.values())]
    if unmatched:
        raise ValueError(
            f"Modèle(s) non présent(s) dans les rôles sélectionnés ({', '.join(roles)}) : {', '.join(unmatched)}."
        )

    return selected_roles, role_models


def _probe_role(
    config: Dict[str, Any],
    paths: Dict[str, Path],
    engine: str,
    role: str,
    models: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    extra = ["--probe-only", "--fail-if-no-new"]
    if models:
        extra.extend(["--models", ",".join(models)])
    cmd, res = build_container_cmd(
        config=config,
        paths=paths,
        engine=engine,
        role=role,
        extra_args=extra,
    )
    if res["ram_mode"] == "disk":
        (paths["ram_disk_dir"] / role).mkdir(parents=True, exist_ok=True)
    proc = _run_subprocess(cmd, capture_output=True)
    parsed: Dict[str, Any] = {}
    raw_out = (proc.stdout or "").strip()
    if raw_out:
        start = raw_out.find("{")
        end = raw_out.rfind("}")
        if start != -1 and end != -1 and end >= start:
            try:
                parsed = json.loads(raw_out[start : end + 1])
            except json.JSONDecodeError:
                parsed = {}

    if "has_new_run" in parsed:
        has_new = bool(parsed["has_new_run"])
    else:
        has_new = proc.returncode == 0

    return {
        "role": role,
        "returncode": proc.returncode,
        "has_new_run": has_new,
        "probe": parsed,
        "stderr": (proc.stderr or "").strip()[:500] if proc.returncode not in (0, 10) else "",
    }


def _execute_role(
    config: Dict[str, Any],
    paths: Dict[str, Path],
    engine: str,
    role: str,
    extra_args: Sequence[str],
) -> int:
    _write_busy_lock(f"run_{role}")
    cmd, res = build_container_cmd(
        config=config,
        paths=paths,
        engine=engine,
        role=role,
        extra_args=extra_args,
    )
    if res["ram_mode"] == "disk":
        (paths["ram_disk_dir"] / role).mkdir(parents=True, exist_ok=True)
    mode_lbl = "dédié" if res["dedicated"] else "partagé"
    ram_lbl = (
        f"tmpfs {res['tmpfs_gb']} Go (RAM)"
        if res["ram_mode"] == "tmpfs"
        else f"/ram sur disque ({paths['ram_disk_dir'] / role})"
    )
    _log(
        f"Lancement '{role}' ({mode_lbl} | {engine} | {res['vcpu']} vCPU | "
        f"{res['ram_gb']} Go RAM | {ram_lbl}"
        f"{' | cpuset ' + res['cpuset_cpus'] if res['cpuset_cpus'] else ''})"
    )
    t0 = time.time()
    proc = _run_subprocess(cmd, capture_output=False)
    elapsed = time.time() - t0
    if proc.returncode == 0:
        _log(f"✓ Conteneur '{role}' terminé avec succès en {elapsed:.1f}s.")
    else:
        _log(f"❌ Conteneur '{role}' terminé avec le code {proc.returncode} après {elapsed:.1f}s.")
    return proc.returncode


def _ensure_dirs(paths: Dict[str, Path]) -> None:
    paths["state_dir"].mkdir(parents=True, exist_ok=True)
    paths["numba_cache_dir"].mkdir(parents=True, exist_ok=True)


def _acquire_instance_lock(state_dir: Path):
    lock_path = state_dir / ".themeteo_daemon.lock"
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()} {_now_utc_iso()}\n")
    fh.flush()
    return fh


def _print_info(config: Dict[str, Any], paths: Dict[str, Path], roles: Sequence[str], as_json: bool) -> int:
    try:
        engine = detect_engine(config.get("engine", "auto"))
    except Exception as exc:
        engine = f"INDISPONIBLE ({exc})"

    role_info: Dict[str, Any] = {}
    for role in roles:
        role_cfg = config.get("containers", {}).get(role, {})
        role_info[role] = {
            "image_tag": role_cfg.get("image_tag"),
            "models": role_cfg.get("models", []),
            "has_numba": bool(role_cfg.get("has_numba", False)),
            "effective_resources": compute_role_resources(config, role),
        }

    report: Dict[str, Any] = {
        "portable": bool(config.get("portable", False)),
        "execution_mode": config.get("execution_mode", "manual"),
        "dedicated_server": bool(config.get("dedicated_server", False)),
        "upload_provider": config.get("upload_provider", "cloudflare"),
        "extensions": config.get("extensions", []),
        "engine": engine,
        "paths": {k: str(v) for k, v in paths.items()},
        "env_file_exists": paths["env_file"].is_file(),
        "host_cpus": detect_host_cpus(),
        "host_ram_gb": detect_host_ram_gb(),
        "host_available_ram_gb": detect_host_available_ram_gb(),
        "containers": role_info,
    }

    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    print("=" * 72)
    print("ℹ️  TheMeteo Host Daemon — Informations")
    print("=" * 72)
    print(f"  Mode install    : {'portable' if report['portable'] else 'fixe'} ({report['execution_mode']})")
    print(f"  Serveur dédié   : {'oui' if report['dedicated_server'] else 'non (ressources limitées)'}")
    print(f"  Upload provider : {report['upload_provider']}")
    print(f"  Moteur OCI      : {report['engine']}")
    print(f"  Hôte            : {report['host_cpus']} CPU / {report['host_ram_gb']} Go RAM ({report['host_available_ram_gb']} Go libre)")
    print(f"  Dossier état    : {report['paths']['state_dir']}")
    print(f"  Fichier .env    : {report['paths']['env_file']} ({'présent' if report['env_file_exists'] else 'absent'})")
    print(f"  Extensions      : {', '.join(report['extensions']) if report['extensions'] else 'aucune'}")
    for role, info in role_info.items():
        r = info["effective_resources"]
        ram_lbl = (
            f"tmpfs {r['tmpfs_gb']} Go (RAM)"
            if r.get("ram_mode", "tmpfs") == "tmpfs"
            else f"/ram sur disque ({paths['ram_disk_dir'] / role})"
        )
        print(
            f"  • {role:<6} : {info['image_tag']} [{', '.join(info['models'])}] "
            f"-> {r['vcpu']} vCPU / {r['ram_gb']} Go RAM / {ram_lbl}"
            f"{' / cpuset ' + r['cpuset_cpus'] if r['cpuset_cpus'] else ''}"
        )
    print("=" * 72)
    return 0


def _print_status(paths: Dict[str, Path]) -> int:
    state_file = paths["state_dir"] / ".pipeline_state.json"
    print("=" * 72)
    print("📊 TheMeteo Host Daemon — État")
    print("=" * 72)
    if BUSY_LOCK_PATH.exists():
        print(f"  Verrou actif    : OUI ({BUSY_LOCK_PATH})")
    else:
        print("  Verrou actif    : non")

    if state_file.is_file():
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            print(f"  État pipeline   : {state_file}")
            for k in sorted(state.keys()):
                print(f"    - {k}: {state[k]}")
        except Exception as exc:
            print(f"  ⚠️ Erreur lecture {state_file} : {exc}")
    else:
        print(f"  État pipeline   : aucun ({state_file} absent)")
    print("=" * 72)
    return 0


def _build_extra_run_args(args: argparse.Namespace) -> List[str]:
    extra: List[str] = []
    if args.force:
        extra.append("--force")
    if args.no_upload:
        extra.append("--no-upload")
    if args.dry_run_upload:
        extra.append("--dry-run-upload")
    if args.debug:
        extra.append("--debug")
    return extra


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="themeteo_daemon.py",
        description="Démon hôte TheMeteo pilotant les conteneurs short -> long.",
    )
    parser.add_argument("--config", type=str, default=None, help="Chemin vers config.json.")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--run-now", action="store_true", help="Exécute immédiatement les conteneurs en séquence (short -> long).")
    mode_group.add_argument("--watch-until-run", action="store_true", help="Attend la publication d'un run (polling) puis l'exécute avant de s'arrêter.")
    mode_group.add_argument("--probe-only", action="store_true", help="Sonde l'amont via les conteneurs et affiche le résultat JSON.")
    mode_group.add_argument("--info", action="store_true", help="Affiche la configuration résolue et les limites effectives.")
    mode_group.add_argument("--status", action="store_true", help="Affiche l'état courant du pipeline et du verrou.")

    parser.add_argument("--only", choices=("all", "short", "long"), default="all", help="Limiter aux conteneurs short, long ou all (défaut: all).")
    parser.add_argument("--models", type=str, default=None, help="Limiter à un ou plusieurs modèles CSV (ex: arome ou arpege,arome).")
    parser.add_argument("--poll-interval", type=int, default=None, help="Intervalle de polling en secondes pour --watch-until-run (défaut: config ou 300).")
    parser.add_argument("--max-wait", type=int, default=None, help="Durée max d'attente en secondes pour --watch-until-run (défaut: config ou 5400).")
    parser.add_argument("--fail-if-no-new", action="store_true", help="Avec --probe-only, retourne le code 10 si aucun nouveau run.")
    parser.add_argument("--force", action="store_true", help="Force le retraitement même si déjà traité.")
    parser.add_argument("--no-upload", action="store_true", help="Désactive l'upload vers le stockage distant.")
    parser.add_argument("--dry-run-upload", action="store_true", help="Simule l'upload.")
    parser.add_argument("--debug", action="store_true", help="Active les logs détaillés.")
    parser.add_argument("--json", action="store_true", help="Sortie JSON pour --info.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    global BUSY_LOCK_PATH
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        config, base_dir = load_config(Path(args.config) if args.config else None)
        paths = resolve_runtime_paths(config, base_dir)
        BUSY_LOCK_PATH = paths["busy_lock_path"]
        roles = _select_roles(args.only, config)
        roles, role_models = _resolve_role_models(config, roles, args.models)
    except Exception as exc:
        _log(f"❌ Configuration invalide : {exc}")
        return 2

    if args.info:
        return _print_info(config, paths, roles, as_json=args.json)

    if args.status:
        return _print_status(paths)

    if not (args.run_now or args.watch_until_run or args.probe_only):
        parser.print_help(sys.stderr)
        return 2

    try:
        engine = detect_engine(config.get("engine", "auto"))
    except Exception as exc:
        _log(f"❌ {exc}")
        return 1

    _ensure_dirs(paths)
    lock_fh = _acquire_instance_lock(paths["state_dir"])
    if lock_fh is None:
        _log("Une autre instance du démon TheMeteo est déjà en cours d'exécution — sortie propre (code 0).")
        return 0

    try:
        if args.probe_only:
            results: Dict[str, Any] = {}
            any_new = False
            for role in roles:
                if _STOP_REQUESTED:
                    return 128 + _LAST_SIGNAL
                _write_busy_lock(f"probe_{role}")
                r = _probe_role(config, paths, engine, role, models=role_models.get(role))
                results[role] = r
                if r["has_new_run"]:
                    any_new = True
            payload = {
                "checked_at_utc": _now_utc_iso(),
                "has_new_run": any_new,
                "roles": results,
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            if args.fail_if_no_new and not any_new:
                return 10
            return 0

        extra_args = _build_extra_run_args(args)

        def _role_extra_args(role_name: str) -> List[str]:
            models = role_models.get(role_name)
            if models:
                return ["--models", ",".join(models)] + extra_args
            return list(extra_args)

        if args.run_now:
            for role in roles:
                if _STOP_REQUESTED:
                    return 128 + _LAST_SIGNAL
                rc = _execute_role(config, paths, engine, role, _role_extra_args(role))
                if _STOP_REQUESTED:
                    return 128 + _LAST_SIGNAL
                if rc != 0:
                    return rc
            return 0

        # --watch-until-run
        sched_cfg = config.get("schedule", {})
        poll_interval = int(
            args.poll_interval if args.poll_interval is not None else sched_cfg.get("poll_interval_sec", 300)
        )
        max_wait = int(
            args.max_wait if args.max_wait is not None else sched_cfg.get("max_wait_sec", 5400)
        )
        deadline = time.monotonic() + max(0, max_wait)
        processed_any = False

        _log(
            f"Mode --watch-until-run démarré | rôles={roles}"
            f"{' | modèles=' + args.models if args.models else ''}"
            f" | poll={poll_interval}s | max_wait={max_wait}s"
        )
        while True:
            if _STOP_REQUESTED:
                return 128 + _LAST_SIGNAL

            ready_roles: List[str] = []
            for role in roles:
                if _STOP_REQUESTED:
                    return 128 + _LAST_SIGNAL
                _write_busy_lock(f"probe_{role}")
                probe = _probe_role(config, paths, engine, role, models=role_models.get(role))
                if probe["has_new_run"]:
                    _log(f"Nouveau run détecté pour '{role}'.")
                    ready_roles.append(role)
                elif probe["returncode"] not in (0, 10):
                    _log(f"⚠️ Sonde '{role}' en erreur (code {probe['returncode']}) : {probe['stderr']}")

            if ready_roles:
                for role in ready_roles:
                    if _STOP_REQUESTED:
                        return 128 + _LAST_SIGNAL
                    rc = _execute_role(config, paths, engine, role, _role_extra_args(role))
                    if _STOP_REQUESTED:
                        return 128 + _LAST_SIGNAL
                    if rc != 0:
                        return rc
                    processed_any = True
                _log(f"Cycle(s) traité(s) : {ready_roles}. Arrêt propre du démon.")
                return 0

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _log(
                    f"Fin de la fenêtre d'attente ({max_wait}s) sans nouveau run détecté — arrêt propre."
                )
                return 0 if not processed_any else 0

            _write_busy_lock("waiting")
            sleep_for = min(max(1, poll_interval), remaining)
            _log(f"Aucun nouveau run pour le moment — nouvelle vérification dans {int(sleep_for)}s.")
            sleep_end = time.monotonic() + sleep_for
            while time.monotonic() < sleep_end:
                if _STOP_REQUESTED:
                    return 128 + _LAST_SIGNAL
                time.sleep(min(1.0, max(0.05, sleep_end - time.monotonic())))
    finally:
        _remove_busy_lock()
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()


if __name__ == "__main__":
    sys.exit(main())
