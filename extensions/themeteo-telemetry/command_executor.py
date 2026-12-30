#!/usr/bin/env python3
"""
TheMeteo Telemetry — Exécuteur de Commandes Distantes (REBOOT, GIT_PULL, GIT_ROLLBACK).

Conçu pour une fiabilité maximale en autonomie totale :
- Triple verrou anti-boucle de reboot (uptime boot_ts, journal persistant SSD, claim D1).
- Transaction Git atomique en 6 étapes avec auto-rollback en cas d'erreur de compilation,
  de syntaxe Python ou de crash du service au démarrage.
- Protection "Lifeline" : préserve toujours le module themeteo-telemetry/ et telemetry.conf
  même lors d'un rollback vers un commit antérieur.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

REMOTE_CONTROL_VERSION = 1

DIR = Path(__file__).resolve().parent
REPO_DIR = DIR.parent.parent
IS_ISOLATED = os.environ.get("THEMETEO_ISOLATED") == "1"
EXECUTED_COMMANDS_PATH = Path(
    os.environ.get(
        "THEMETEO_TELEMETRY_EXECUTED_PATH",
        "/var/lib/themeteo/telemetry/executed_commands.json" if IS_ISOLATED else str(DIR / "executed_commands.json"),
    )
)
GIT_INFO_PATH = Path(os.environ.get("THEMETEO_GIT_INFO_PATH", "/var/lib/themeteo/updater/git_info.json"))
UPDATE_REQUEST_PATH = Path(
    os.environ.get("THEMETEO_UPDATE_REQUEST_PATH", "/run/themeteo/telemetry/update-request.json")
)
UPDATE_RESULT_PATH = Path(
    os.environ.get("THEMETEO_UPDATE_RESULT_PATH", "/run/themeteo/updater/result.json")
)
POLKIT_RULES_PATH = Path("/etc/polkit-1/rules.d/50-themeteo.rules")

GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

LIFELINE_SKIP_NAMES = {
    "status.json",
    "outbox.json",
    "executed_commands.json",
    "__pycache__",
}


def _non_interactive_git_env() -> Dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_SSH_COMMAND"] = (
        "ssh -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new"
    )
    return env


def _run_cmd(
    cmd: List[str],
    cwd: Optional[Path] = None,
    timeout: float = 30.0,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    try:
        res = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return res.returncode, res.stdout or "", res.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"Timeout ({timeout}s) sur : {' '.join(cmd)}"
    except Exception as e:
        return 127, "", str(e)


def collect_git_info(repo_dir: Path = REPO_DIR, git_info_path: Optional[Path] = None) -> Dict[str, Any]:
    """Lit git_info.json (mode isolé, zéro appel git) ou interroge le dépôt Git (mode legacy)."""
    info_file = git_info_path if git_info_path is not None else GIT_INFO_PATH
    if info_file.is_file():
        try:
            loaded = json.loads(info_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and "available" in loaded:
                return loaded
        except Exception:
            pass

    info: Dict[str, Any] = {
        "available": False,
        "head_sha": None,
        "head_short": None,
        "branch": None,
        "detached": False,
        "dirty": False,
        "dirty_files_count": 0,
        "head_subject": None,
        "head_committed_utc": None,
        "recent_commits": [],
    }
    if IS_ISOLATED or not (repo_dir / ".git").exists():
        return info

    env = _non_interactive_git_env()
    rc, out, _ = _run_cmd(["git", "rev-parse", "HEAD"], cwd=repo_dir, timeout=5.0, env=env)
    if rc != 0 or not out.strip():
        return info

    info["available"] = True
    info["head_sha"] = out.strip()
    info["head_short"] = info["head_sha"][:7]

    rc_br, out_br, _ = _run_cmd(
        ["git", "symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, timeout=5.0, env=env
    )
    if rc_br == 0 and out_br.strip():
        info["branch"] = out_br.strip()
        info["detached"] = False
    else:
        info["branch"] = None
        info["detached"] = True

    rc_st, out_st, _ = _run_cmd(
        ["git", "status", "--porcelain", "--untracked-files=no"], cwd=repo_dir, timeout=5.0, env=env
    )
    if rc_st == 0:
        dirty_lines = [ln for ln in out_st.splitlines() if ln.strip()]
        info["dirty"] = len(dirty_lines) > 0
        info["dirty_files_count"] = len(dirty_lines)

    rc_hd, out_hd, _ = _run_cmd(
        ["git", "show", "-s", "--format=%s%x1f%cI", "HEAD"], cwd=repo_dir, timeout=5.0, env=env
    )
    if rc_hd == 0 and "\x1f" in out_hd:
        subj, cdate = out_hd.strip().split("\x1f", 1)
        info["head_subject"] = subj[:120]
        info["head_committed_utc"] = cdate

    rc_log, out_log, _ = _run_cmd(
        ["git", "log", "-n", "12", "--format=%H%x1f%h%x1f%s%x1f%cI"],
        cwd=repo_dir,
        timeout=5.0,
        env=env,
    )
    if rc_log == 0 and out_log:
        commits: List[Dict[str, str]] = []
        for line in out_log.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 4:
                commits.append(
                    {
                        "sha": parts[0],
                        "short": parts[1],
                        "subject": parts[2][:120],
                        "date_utc": parts[3],
                    }
                )
        info["recent_commits"] = commits

    return info


def check_reboot_capability() -> bool:
    """Vérifie sans bloquer si le reboot est autorisé via Polkit (isolé) ou sudoers (legacy)."""
    if IS_ISOLATED:
        return POLKIT_RULES_PATH.is_file()
    rc, out, _ = _run_cmd(["sudo", "-n", "-l"], timeout=2.0)
    if rc == 0 and ("reboot" in out or "ALL" in out):
        return True
    return False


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


def is_other_process_busy(lock_path: Path) -> Tuple[bool, Optional[str]]:
    """Retourne (True, stage) si un autre processus vivant détient le busy lock."""
    if not lock_path.exists():
        return False, None
    try:
        lines = lock_path.read_text(encoding="utf-8").splitlines()
        if not lines:
            return False, None
        pid = int(lines[0].strip())
        if pid == os.getpid():
            return False, None
        if not _is_pid_alive(pid):
            return False, None
        meta = json.loads(lines[1]) if len(lines) > 1 else {}
        return True, str(meta.get("stage") or "busy")
    except Exception:
        return False, None


def acquire_command_busy_lock(lock_path: Path, stage: str = "remote_command") -> bool:
    """Acquiert atomiquement le verrou pour bloquer rtcwake pendant une opération critique."""
    busy, _ = is_other_process_busy(lock_path)
    if busy:
        return False
    pid = os.getpid()
    payload = json.dumps({"pid": pid, "stage": stage, "ts": time.time()})
    tmp_path = lock_path.parent / f".themeteo_busy.lock.tmp.{pid}"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(f"{pid}\n{payload}\n", encoding="utf-8")
        tmp_path.replace(lock_path)
        try:
            os.chmod(lock_path, 0o640 if IS_ISOLATED else 0o664)
        except Exception:
            pass
        return True
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def release_command_busy_lock(lock_path: Path) -> None:
    """Libère le verrou uniquement s'il appartient au PID courant."""
    try:
        if not lock_path.exists():
            return
        lines = lock_path.read_text(encoding="utf-8").splitlines()
        if not lines:
            return
        owner_pid = int(lines[0].strip())
        if owner_pid == os.getpid() or not _is_pid_alive(owner_pid):
            lock_path.unlink(missing_ok=True)
    except Exception:
        pass


def ack_command(
    api_url: str,
    token: str,
    server_id: str,
    cmd_id: str,
    status: str,
    result_message: Optional[str] = None,
    output_log: Optional[str] = None,
    old_commit: Optional[str] = None,
    new_commit: Optional[str] = None,
    timeout_sec: float = 8.0,
) -> Tuple[bool, int, Dict[str, Any]]:
    """Envoie un acquittement d'état de commande vers le Worker Cloudflare."""
    if not api_url or not token:
        return False, 0, {"error": "not_configured"}

    url = f"{api_url.rstrip('/')}/api/commands/ack"
    payload = {
        "cmd_id": cmd_id,
        "server_id": server_id,
        "status": status,
        "result_message": result_message,
        "output_log": output_log[-8000:] if output_log else None,
        "old_commit": old_commit,
        "new_commit": new_commit,
    }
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
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
            return 200 <= resp.status < 300, resp.status, data
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {"error": raw[:300]}
        return False, e.code, data
    except Exception as e:
        return False, 0, {"error": str(e)}


def _load_executed_commands(store_path: Path = EXECUTED_COMMANDS_PATH) -> List[str]:
    try:
        if store_path.exists():
            data = json.loads(store_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(x) for x in data]
    except Exception:
        pass
    return []


def _record_executed_command(cmd_id: str, store_path: Path = EXECUTED_COMMANDS_PATH) -> None:
    items = _load_executed_commands(store_path)
    if cmd_id not in items:
        items.append(cmd_id)
    items = items[-100:]
    store_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = store_path.with_name(f".{store_path.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(store_path)
    try:
        os.chmod(store_path, 0o600)
    except OSError:
        pass
    try:
        os.sync()
    except Exception:
        pass


def _remove_executed_command(cmd_id: str, store_path: Path = EXECUTED_COMMANDS_PATH) -> None:
    items = [x for x in _load_executed_commands(store_path) if x != cmd_id]
    tmp = store_path.with_name(f".{store_path.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(store_path)


def _get_uptime_sec() -> Optional[float]:
    try:
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except Exception:
        return None


def execute_reboot(
    cmd: Dict[str, Any],
    cfg: Dict[str, Any],
    ack_fn: Optional[Callable[..., Tuple[bool, int, Dict[str, Any]]]] = None,
    reboot_runner: Optional[Callable[[], Tuple[int, str]]] = None,
    executed_store_path: Path = EXECUTED_COMMANDS_PATH,
    uptime_fn: Optional[Callable[[], Optional[float]]] = None,
) -> Tuple[bool, str]:
    """
    Exécute un REBOOT avec triple verrou anti-boucle infinie.
    En mode isolé, utilise exclusivement `systemctl reboot` (Polkit, zéro sudo).
    """
    ack = ack_fn or ack_command
    cmd_id = str(cmd["cmd_id"])
    server_id = cfg["server_id"]
    api_url = cfg["api_url"]
    token = cfg["ingest_api_token"]
    force = bool(cmd.get("force"))
    created_ts = int(cmd.get("created_ts") or 0)

    # Verrou 1 : Horloge de boot (évite tout re-reboot si la machine a déjà redémarré)
    up = (uptime_fn or _get_uptime_sec)()
    if up is not None and created_ts > 0:
        boot_ts = time.time() - up
        if created_ts < (boot_ts - 5.0):
            msg = "Serveur déjà redémarré après l'émission de la commande."
            ack(api_url, token, server_id, cmd_id, "SUCCEEDED", result_message=msg)
            return True, msg

    # Verrou 2 : Journal persistant sur SSD
    if cmd_id in _load_executed_commands(executed_store_path):
        msg = "Commande REBOOT déjà exécutée localement (protection anti-boucle)."
        ack(api_url, token, server_id, cmd_id, "SUCCEEDED", result_message=msg)
        return True, msg

    # Verrou 3 : Claim atomique D1 obligatoire avant action
    ok, code, data = ack(
        api_url, token, server_id, cmd_id, "EXECUTING", result_message="Redémarrage en cours..."
    )
    if not ok:
        reason = "Commande annulée ou expirée." if (code == 409 or data.get("cancelled")) else f"Claim D1 échoué ({code})"
        return False, reason

    if force and reboot_runner is None and not IS_ISOLATED:
        _run_cmd(["systemctl", "--user", "stop", "themeteo.service"], timeout=8.0)

    _record_executed_command(cmd_id, executed_store_path)

    if reboot_runner is not None:
        rc, err = reboot_runner()
        if rc == 0:
            return True, "Reboot déclenché."
        _remove_executed_command(cmd_id, executed_store_path)
        ack(api_url, token, server_id, cmd_id, "FAILED", result_message=f"Échec reboot : {err}")
        return False, err

    reboot_candidates = (
        (["systemctl", "reboot"],)
        if IS_ISOLATED
        else (
            ["sudo", "-n", "/usr/bin/systemctl", "reboot"],
            ["sudo", "-n", "/usr/sbin/reboot"],
            ["systemctl", "reboot"],
        )
    )
    last_err = ""
    for reboot_cmd in reboot_candidates:
        rc, out, err = _run_cmd(reboot_cmd, timeout=10.0)
        if rc == 0:
            return True, f"Reboot déclenché via {' '.join(reboot_cmd)}"
        last_err = (err or out).strip()

    _remove_executed_command(cmd_id, executed_store_path)
    fail_msg = f"Impossible de redémarrer (Polkit/permissions ?) : {last_err}"
    ack(api_url, token, server_id, cmd_id, "FAILED", result_message=fail_msg)
    return False, fail_msg


def _backup_lifeline_files(repo_dir: Path) -> Dict[Path, bytes]:
    backup: Dict[Path, bytes] = {}
    tel_dir = repo_dir / "extensions" / "themeteo-telemetry"
    if tel_dir.exists():
        for item in tel_dir.rglob("*"):
            if item.is_file() and not any(part in LIFELINE_SKIP_NAMES for part in item.parts):
                try:
                    backup[item] = item.read_bytes()
                except Exception:
                    pass

    # Préserver les fichiers de conf locaux s'ils ont été modifiés sur le serveur
    env = _non_interactive_git_env()
    for rel_conf in ("extensions/frequencyconf/freq.conf", "extensions/themeteo-rtcwake/rtcwake.conf"):
        conf_p = repo_dir / rel_conf
        if conf_p.exists():
            rc, out, _ = _run_cmd(["git", "status", "--porcelain", "--", rel_conf], cwd=repo_dir, env=env)
            if rc == 0 and out.strip():
                try:
                    backup[conf_p] = conf_p.read_bytes()
                except Exception:
                    pass
    return backup


def _restore_lifeline_files(repo_dir: Path, backup: Dict[Path, bytes], force_all_telemetry: bool) -> bool:
    """Restaure telemetry.conf (toujours) et toute la brique telemetry si absente/obsolète."""
    restored = False
    tel_dir = repo_dir / "extensions" / "themeteo-telemetry"
    conf_file = tel_dir / "telemetry.conf"
    if conf_file in backup:
        conf_file.parent.mkdir(parents=True, exist_ok=True)
        conf_file.write_bytes(backup[conf_file])

    tel_daemon = tel_dir / "telemetry_daemon.py"
    cmd_exec = tel_dir / "command_executor.py"
    needs_tel_restore = force_all_telemetry or not tel_daemon.exists() or not cmd_exec.exists()
    if not needs_tel_restore:
        try:
            if "REMOTE_CONTROL_VERSION" not in cmd_exec.read_text(encoding="utf-8"):
                needs_tel_restore = True
        except Exception:
            needs_tel_restore = True

    for path, content in backup.items():
        if path == conf_file:
            continue
        is_tel = tel_dir in path.parents
        if is_tel and not needs_tel_restore:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        if path.suffix in (".py", ".sh") or path.name == "themeteo-telemetry":
            try:
                os.chmod(path, 0o755)
            except Exception:
                pass
        restored = True
    return restored


def _git_fetch_with_fallback(repo_dir: Path, logs: List[str]) -> bool:
    env = _non_interactive_git_env()
    rc, out, err = _run_cmd(["git", "fetch", "origin", "--prune"], cwd=repo_dir, timeout=45.0, env=env)
    if rc == 0:
        logs.append("[git fetch origin] OK")
        return True

    logs.append(f"[git fetch origin] Échec ({rc}): {(err or out).strip()}")
    rc_url, remote_url, _ = _run_cmd(["git", "remote", "get-url", "origin"], cwd=repo_dir, timeout=5.0, env=env)
    remote_url = remote_url.strip()
    m = re.match(r"^(?:ssh://)?git@github\.com[:/](.+?)(?:\.git)?$", remote_url)
    if rc_url == 0 and m:
        https_url = f"https://github.com/{m.group(1)}.git"
        logs.append(f"[git fetch] Tentative fallback HTTPS ({https_url})...")
        rc2, out2, err2 = _run_cmd(
            ["git", "fetch", https_url, "+refs/heads/*:refs/remotes/origin/*", "--prune"],
            cwd=repo_dir,
            timeout=45.0,
            env=env,
        )
        if rc2 == 0:
            logs.append("[git fetch HTTPS] OK")
            return True
        logs.append(f"[git fetch HTTPS] Échec ({rc2}): {(err2 or out2).strip()}")
    return False


def _detect_default_branch(repo_dir: Path, prev_branch: Optional[str]) -> str:
    env = _non_interactive_git_env()
    rc, out, _ = _run_cmd(
        ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=repo_dir, timeout=5.0, env=env
    )
    if rc == 0 and out.strip():
        br = out.strip().split("/", 1)[-1]
        rc_chk, _, _ = _run_cmd(["git", "rev-parse", "--verify", f"origin/{br}"], cwd=repo_dir, env=env)
        if rc_chk == 0:
            return br
    for candidate in ([prev_branch] if prev_branch else []) + ["main", "master"]:
        rc_chk, _, _ = _run_cmd(["git", "rev-parse", "--verify", f"origin/{candidate}"], cwd=repo_dir, env=env)
        if rc_chk == 0:
            return candidate
    return prev_branch or "main"


def _validate_build_and_syntax(repo_dir: Path, logs: List[str]) -> Tuple[bool, str]:
    c_core_dir = repo_dir / "core" / "c_core"
    if (c_core_dir / "Makefile").exists():
        rc, out, err = _run_cmd(["make", "-C", str(c_core_dir)], timeout=120.0)
        if rc != 0:
            msg = f"Échec compilation c_core : {(err or out).strip()}"
            logs.append(msg)
            return False, msg
        logs.append("[make c_core] OK")

    py_targets = [
        repo_dir / "core" / "src" / "pipeline_orchestrator.py",
        repo_dir / "daemon" / "host_daemon.py",
        repo_dir / "extensions" / "themeteo-rtcwake" / "rtcwake_daemon.py",
        repo_dir / "extensions" / "themeteo-telemetry" / "telemetry_daemon.py",
        repo_dir / "extensions" / "themeteo-telemetry" / "command_executor.py",
    ]
    existing_py = [str(p) for p in py_targets if p.exists()]
    if existing_py:
        rc, out, err = _run_cmd([sys.executable, "-m", "py_compile", *existing_py], timeout=30.0)
        if rc != 0:
            msg = f"Échec py_compile : {(err or out).strip()}"
            logs.append(msg)
            return False, msg
        logs.append(f"[py_compile] OK ({len(existing_py)} fichiers)")

    return True, "OK"


def _sync_and_restart_services(
    repo_dir: Path,
    logs: List[str],
    service_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    healthcheck_fn: Optional[Callable[[], Tuple[bool, str]]] = None,
    healthcheck_wait_sec: float = 3.5,
) -> Tuple[bool, str]:
    def _srun(cmd: List[str]) -> Tuple[int, str, str]:
        if service_runner is not None:
            return service_runner(cmd)
        return _run_cmd(cmd, timeout=15.0)

    user_sd = Path.home() / ".config" / "systemd" / "user"
    if service_runner is None:
        user_sd.mkdir(parents=True, exist_ok=True)
        unit_sources = [
            (repo_dir / "extensions" / "themeteo-rtcwake" / "themeteo-rtcwake.service", "themeteo-rtcwake.service"),
            (repo_dir / "extensions" / "themeteo-telemetry" / "themeteo-telemetry.service", "themeteo-telemetry.service"),
        ]
        for src, name in unit_sources:
            if src.exists():
                try:
                    shutil.copy2(src, user_sd / name)
                except Exception:
                    pass

    _srun(["systemctl", "--user", "daemon-reload"])

    rc_active, _, _ = _srun(["systemctl", "--user", "is-active", "--quiet", "themeteo.service"])
    themeteo_was_active = rc_active == 0

    for svc in ("themeteo.service", "themeteo-rtcwake.service"):
        rc_en, _, _ = _srun(["systemctl", "--user", "is-enabled", "--quiet", svc])
        rc_act, _, _ = _srun(["systemctl", "--user", "is-active", "--quiet", svc])
        if rc_en == 0 or rc_act == 0:
            rc_r, out_r, err_r = _srun(["systemctl", "--user", "restart", svc])
            logs.append(f"[restart {svc}] rc={rc_r} {(err_r or out_r).strip()}")

    # Best-effort sans bloquer sur sudo si non autorisé
    _srun(["sudo", "-n", "systemctl", "restart", "cpu-frequency.service"])

    if healthcheck_wait_sec > 0:
        time.sleep(healthcheck_wait_sec)

    if healthcheck_fn is not None:
        ok, detail = healthcheck_fn()
        if not ok:
            logs.append(f"[healthcheck] ÉCHEC : {detail}")
            return False, detail
        logs.append(f"[healthcheck] OK : {detail}")
        return True, "OK"

    if themeteo_was_active:
        rc_chk, out_chk, err_chk = _srun(["systemctl", "--user", "is-active", "themeteo.service"])
        if rc_chk != 0:
            _, j_out, _ = _srun(
                ["journalctl", "--user", "-u", "themeteo.service", "-n", "15", "--no-pager"]
            )
            detail = f"themeteo.service inactif après redémarrage ({(err_chk or out_chk).strip()})\n{j_out.strip()}"
            logs.append(detail)
            return False, detail
        logs.append("[healthcheck] themeteo.service actif")

    return True, "OK"


def _emergency_revert(
    repo_dir: Path,
    prev_head: str,
    prev_branch: Optional[str],
    lifeline_backup: Dict[Path, bytes],
    logs: List[str],
    service_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> None:
    env = _non_interactive_git_env()
    logs.append(f"🚨 Auto-rollback d'urgence vers {prev_head[:7]}...")
    if prev_branch:
        _run_cmd(["git", "checkout", "-f", "-B", prev_branch, prev_head], cwd=repo_dir, timeout=20.0, env=env)
    else:
        _run_cmd(["git", "checkout", "-f", "--detach", prev_head], cwd=repo_dir, timeout=20.0, env=env)
    _run_cmd(["git", "reset", "--hard", prev_head], cwd=repo_dir, timeout=20.0, env=env)
    _restore_lifeline_files(repo_dir, lifeline_backup, force_all_telemetry=False)

    c_core_dir = repo_dir / "core" / "c_core"
    if (c_core_dir / "Makefile").exists():
        _run_cmd(["make", "-C", str(c_core_dir)], timeout=120.0)

    def _srun(cmd: List[str]) -> Tuple[int, str, str]:
        if service_runner is not None:
            return service_runner(cmd)
        return _run_cmd(cmd, timeout=15.0)

    _srun(["systemctl", "--user", "daemon-reload"])
    for svc in ("themeteo.service", "themeteo-rtcwake.service"):
        rc_en, _, _ = _srun(["systemctl", "--user", "is-enabled", "--quiet", svc])
        if rc_en == 0:
            _srun(["systemctl", "--user", "restart", svc])


def _snapshot_telemetry_hashes(repo_dir: Path) -> Dict[str, bytes]:
    out: Dict[str, bytes] = {}
    tel_dir = repo_dir / "extensions" / "themeteo-telemetry"
    if tel_dir.exists():
        for p in sorted(tel_dir.glob("*.py")):
            try:
                out[p.name] = p.read_bytes()
            except Exception:
                pass
    return out


def _execute_git_action_isolated(
    cmd: Dict[str, Any],
    cfg: Dict[str, Any],
    ack_fn: Optional[Callable[..., Tuple[bool, int, Dict[str, Any]]]] = None,
    service_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    request_path: Path = UPDATE_REQUEST_PATH,
    result_path: Path = UPDATE_RESULT_PATH,
    poll_interval_sec: float = 2.0,
    max_wait_sec: float = 1800.0,
) -> Tuple[bool, bool, str]:
    """Délègue GIT_PULL / GIT_ROLLBACK au service oneshot découplé `themeteo-updater.service`."""
    ack = ack_fn or ack_command
    cmd_id = str(cmd["cmd_id"])
    action = str(cmd["action"]).upper()
    target_ref = str(cmd.get("target_ref") or "").strip()
    server_id = cfg["server_id"]
    api_url = cfg["api_url"]
    token = cfg["ingest_api_token"]

    if action == "GIT_ROLLBACK" and not GIT_SHA_RE.match(target_ref):
        msg = f"SHA de rollback invalide : {target_ref!r}"
        ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg)
        return False, False, msg

    ok_claim, code, data = ack(
        api_url,
        token,
        server_id,
        cmd_id,
        "EXECUTING",
        result_message=f"Transmission de {action} à themeteo-updater.service...",
    )
    if not ok_claim:
        reason = "Commande annulée ou expirée." if (code == 409 or data.get("cancelled")) else f"Claim D1 échoué ({code})"
        return False, False, reason

    def _srun(c: List[str]) -> Tuple[int, str, str]:
        if service_runner is not None:
            return service_runner(c)
        return _run_cmd(c, timeout=15.0)

    # Écriture de la requête minimale validée (aucun paramètre arbitraire transmis)
    req_payload = {
        "cmd_id": cmd_id,
        "action": action,
        "target_ref": target_ref if action == "GIT_ROLLBACK" else "",
        "requested_ts": int(time.time()),
    }
    try:
        request_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = request_path.with_name(f".{request_path.name}.tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(req_payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
        tmp.replace(request_path)
        try:
            os.chmod(request_path, 0o640)
        except OSError:
            pass
    except OSError as exc:
        msg = f"Impossible d'écrire la requête updater ({request_path}) : {exc}"
        ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg)
        return False, False, msg

    rc_start, out_start, err_start = _srun(["systemctl", "start", "--no-block", "themeteo-updater.service"])
    if rc_start != 0:
        msg = f"Impossible de démarrer themeteo-updater.service (Polkit ?) : {(err_start or out_start).strip()}"
        ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg)
        return False, False, msg

    deadline = time.monotonic() + max_wait_sec
    saw_inactive_once = False
    while time.monotonic() < deadline:
        if result_path.is_file():
            try:
                res_data = json.loads(result_path.read_text(encoding="utf-8"))
            except Exception:
                res_data = {}
            if isinstance(res_data, dict) and str(res_data.get("cmd_id")) == cmd_id:
                status = str(res_data.get("status") or "FAILED").upper()
                if status not in ("SUCCEEDED", "FAILED"):
                    status = "FAILED"
                msg = str(res_data.get("message") or status)
                out_log = res_data.get("output_log")
                old_c = res_data.get("old_commit")
                new_c = res_data.get("new_commit")
                tel_upd = bool(res_data.get("telemetry_updated", False))
                ack(
                    api_url,
                    token,
                    server_id,
                    cmd_id,
                    status,
                    result_message=msg,
                    output_log=out_log,
                    old_commit=old_c,
                    new_commit=new_c,
                )
                return status == "SUCCEEDED", tel_upd, msg

        rc_act, out_act, _ = _srun(["systemctl", "is-active", "themeteo-updater.service"])
        state = (out_act or "").strip()
        if rc_act != 0 and state in ("inactive", "failed", "dead", ""):
            if saw_inactive_once:
                msg = f"themeteo-updater.service s'est arrêté sans produire de résultat (état={state or 'unknown'})."
                ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg)
                return False, False, msg
            saw_inactive_once = True
        else:
            saw_inactive_once = False

        if poll_interval_sec > 0:
            time.sleep(poll_interval_sec)

    msg = f"Timeout ({int(max_wait_sec)}s) en attente du résultat de themeteo-updater.service."
    ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg)
    return False, False, msg


def execute_git_action(
    cmd: Dict[str, Any],
    cfg: Dict[str, Any],
    repo_dir: Path = REPO_DIR,
    ack_fn: Optional[Callable[..., Tuple[bool, int, Dict[str, Any]]]] = None,
    healthcheck_fn: Optional[Callable[[], Tuple[bool, str]]] = None,
    service_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    healthcheck_wait_sec: float = 3.5,
) -> Tuple[bool, bool, str]:
    """
    Exécute GIT_PULL ou GIT_ROLLBACK :
    - En mode isolé : délègue au service découplé `themeteo-updater.service` (zéro git/make/write code).
    - En mode legacy : transaction Git atomique 6 étapes directe.
    Retourne (success, should_restart_telemetry_self, message).
    """
    if IS_ISOLATED:
        return _execute_git_action_isolated(
            cmd=cmd,
            cfg=cfg,
            ack_fn=ack_fn,
            service_runner=service_runner,
        )

    ack = ack_fn or ack_command
    cmd_id = str(cmd["cmd_id"])
    action = str(cmd["action"])
    target_ref = str(cmd.get("target_ref") or "").strip()
    server_id = cfg["server_id"]
    api_url = cfg["api_url"]
    token = cfg["ingest_api_token"]
    env = _non_interactive_git_env()
    logs: List[str] = []

    if action == "GIT_ROLLBACK" and not GIT_SHA_RE.match(target_ref):
        msg = f"SHA de rollback invalide : {target_ref!r}"
        ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg)
        return False, False, msg

    # Étape 1 : Snapshot pré-opération
    rc_head, out_head, err_head = _run_cmd(["git", "rev-parse", "HEAD"], cwd=repo_dir, timeout=5.0, env=env)
    if rc_head != 0 or not out_head.strip():
        msg = f"Dépôt Git invalide : {(err_head or out_head).strip()}"
        ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg)
        return False, False, msg

    prev_head = out_head.strip()
    rc_br, out_br, _ = _run_cmd(
        ["git", "symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, timeout=5.0, env=env
    )
    prev_branch = out_br.strip() if (rc_br == 0 and out_br.strip()) else None
    lifeline_backup = _backup_lifeline_files(repo_dir)
    tel_before = _snapshot_telemetry_hashes(repo_dir)

    fetched = _git_fetch_with_fallback(repo_dir, logs)
    if not fetched and action == "GIT_PULL":
        msg = "Impossible de contacter origin (git fetch échoué)."
        ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg, output_log="\n".join(logs), old_commit=prev_head)
        return False, False, msg

    resolved_target = ""
    target_branch = _detect_default_branch(repo_dir, prev_branch)
    if action == "GIT_ROLLBACK":
        rc_res, out_res, err_res = _run_cmd(
            ["git", "rev-parse", "--verify", f"{target_ref}^{{commit}}"], cwd=repo_dir, timeout=5.0, env=env
        )
        if rc_res != 0 or not out_res.strip():
            msg = f"Commit cible introuvable : {target_ref} ({(err_res or '').strip()})"
            ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg, output_log="\n".join(logs), old_commit=prev_head)
            return False, False, msg
        resolved_target = out_res.strip()
    else:
        rc_res, out_res, _ = _run_cmd(
            ["git", "rev-parse", "--verify", f"origin/{target_branch}"], cwd=repo_dir, timeout=5.0, env=env
        )
        if rc_res != 0 or not out_res.strip():
            msg = f"Branche distante origin/{target_branch} introuvable."
            ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg, output_log="\n".join(logs), old_commit=prev_head)
            return False, False, msg
        resolved_target = out_res.strip()

    # Étape 2 : Claim EXECUTING auprès du Worker
    ok_claim, code, data = ack(
        api_url,
        token,
        server_id,
        cmd_id,
        "EXECUTING",
        result_message=f"{action} vers {resolved_target[:7]} en cours...",
        old_commit=prev_head,
    )
    if not ok_claim:
        reason = "Commande annulée ou expirée." if (code == 409 or data.get("cancelled")) else f"Claim D1 échoué ({code})"
        return False, False, reason

    # Étape 3 : Application Git + Garde-fou Lifeline
    if action == "GIT_PULL":
        rc_co, out_co, err_co = _run_cmd(
            ["git", "checkout", "-f", "-B", target_branch, f"origin/{target_branch}"],
            cwd=repo_dir,
            timeout=30.0,
            env=env,
        )
        if rc_co != 0:
            _run_cmd(["git", "reset", "--hard", prev_head], cwd=repo_dir, env=env)
            _restore_lifeline_files(repo_dir, lifeline_backup, force_all_telemetry=False)
            msg = f"Échec git checkout -B {target_branch} : {(err_co or out_co).strip()}"
            logs.append(msg)
            ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg, output_log="\n".join(logs), old_commit=prev_head, new_commit=prev_head)
            return False, False, msg
        _run_cmd(["git", "reset", "--hard", f"origin/{target_branch}"], cwd=repo_dir, timeout=20.0, env=env)
        logs.append(f"[git pull] Aligné sur origin/{target_branch} ({resolved_target[:7]})")
    else:
        rc_co, out_co, err_co = _run_cmd(
            ["git", "checkout", "-f", "--detach", resolved_target], cwd=repo_dir, timeout=30.0, env=env
        )
        if rc_co != 0:
            _emergency_revert(repo_dir, prev_head, prev_branch, lifeline_backup, logs, service_runner=service_runner)
            msg = f"Échec git checkout {resolved_target[:7]} : {(err_co or out_co).strip()}"
            logs.append(msg)
            ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg, output_log="\n".join(logs), old_commit=prev_head, new_commit=prev_head)
            return False, False, msg
        _run_cmd(["git", "reset", "--hard", resolved_target], cwd=repo_dir, timeout=20.0, env=env)
        logs.append(f"[git rollback] Positionné sur {resolved_target[:7]} (detached HEAD)")

    lifeline_restored = _restore_lifeline_files(repo_dir, lifeline_backup, force_all_telemetry=False)
    if lifeline_restored:
        logs.append("[lifeline] themeteo-telemetry préservé automatiquement pour maintenir le contrôle distant.")

    # Étape 4 : Gate Compilation C + Validation syntaxique Python
    build_ok, build_msg = _validate_build_and_syntax(repo_dir, logs)
    if not build_ok:
        _emergency_revert(repo_dir, prev_head, prev_branch, lifeline_backup, logs, service_runner=service_runner)
        msg = f"{build_msg} — ✅ Auto-rollback sur {prev_head[:7]} effectué : serveur intact."
        ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg, output_log="\n".join(logs), old_commit=prev_head, new_commit=prev_head)
        return False, False, msg

    # Étape 5 : Sync systemd & Gate de Santé des Services
    svc_ok, svc_msg = _sync_and_restart_services(
        repo_dir,
        logs,
        service_runner=service_runner,
        healthcheck_fn=healthcheck_fn,
        healthcheck_wait_sec=healthcheck_wait_sec,
    )
    if not svc_ok:
        _emergency_revert(repo_dir, prev_head, prev_branch, lifeline_backup, logs, service_runner=service_runner)
        msg = f"Crash service au démarrage ({svc_msg}) — ✅ Auto-rollback sur {prev_head[:7]} effectué : serveur intact."
        ack(api_url, token, server_id, cmd_id, "FAILED", result_message=msg, output_log="\n".join(logs), old_commit=prev_head, new_commit=prev_head)
        return False, False, msg

    # Étape 6 : Acquittement SUCCEEDED
    tel_after = _snapshot_telemetry_hashes(repo_dir)
    should_restart_self = tel_before != tel_after
    final_msg = (
        f"{action} réussi : {prev_head[:7]} → {resolved_target[:7]}"
        + (" (lifeline telemetry préservé)" if lifeline_restored else "")
    )
    ack(
        api_url,
        token,
        server_id,
        cmd_id,
        "SUCCEEDED",
        result_message=final_msg,
        output_log="\n".join(logs),
        old_commit=prev_head,
        new_commit=resolved_target,
    )
    return True, should_restart_self, final_msg
