#!/usr/bin/env python3
"""TheMeteo Decoupled Remote Updater — Phase 1 (non-root `themeteo-updater`).

Lit une requête minimale écrite par `themeteo-telemetry` (ou passée en CLI),
revalide strictement l'action et le SHA cible, récupère les commits UNIQUEMENT
depuis l'URL GitHub figée dans `/etc/themeteo/updater.conf`, vérifie optionnellement
la signature SSH/GPG du commit, valide la syntaxe Python puis écrit `staged.json`.

Si cette étape échoue, elle restaure le dépôt et retourne un code != 0 afin
que `ExecStartPost=+themeteo_updater_apply.py` ne soit jamais exécuté.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
VALID_ACTIONS = ("GIT_PULL", "GIT_ROLLBACK")

DEFAULT_UPDATER_CONFIG = Path(os.environ.get("THEMETEO_UPDATER_CONFIG", "/etc/themeteo/updater.conf"))
DEFAULT_REQUEST_PATH = Path(
    os.environ.get("THEMETEO_UPDATE_REQUEST_PATH", "/run/themeteo/telemetry/update-request.json")
)
DEFAULT_BUSY_LOCK_PATH = Path(
    os.environ.get("THEMETEO_UPDATER_BUSY_LOCK_PATH", "/run/themeteo/updater/busy.lock")
)
DEFAULT_STAGED_PATH = Path(
    os.environ.get("THEMETEO_UPDATER_STAGED_PATH", "/run/themeteo/updater/staged.json")
)
DEFAULT_RESULT_PATH = Path(
    os.environ.get("THEMETEO_UPDATE_RESULT_PATH", "/run/themeteo/updater/result.json")
)
DEFAULT_GIT_INFO_PATH = Path(
    os.environ.get("THEMETEO_GIT_INFO_PATH", "/var/lib/themeteo/updater/git_info.json")
)

CmdRunner = Callable[..., Tuple[int, str, str]]


def _non_interactive_git_env() -> Dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_SSH_COMMAND"] = (
        "ssh -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new"
    )
    return env


def run_cmd(
    cmd: List[str],
    cwd: Optional[Path] = None,
    timeout: float = 60.0,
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
    except OSError as exc:
        return 127, "", str(exc)


def atomic_write_json(path: Path, data: Any, mode: int = 0o640) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    tmp.replace(path)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def load_updater_config(path: Path = DEFAULT_UPDATER_CONFIG) -> Dict[str, Any]:
    """Charge /etc/themeteo/updater.conf (JSON ou format key=value)."""
    cfg: Dict[str, Any] = {
        "repo_url": "",
        "branch": "main",
        "repo_dir": "/var/lib/themeteo/updater/repo",
        "require_signed_commits": False,
        "allowed_signers_file": "/etc/themeteo/allowed_signers",
        "engine": "podman",
        "arch": "native",
        "upload_provider": "cloudflare",
        "extensions": [],
    }
    if not path.is_file():
        return cfg

    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return cfg

    if raw.startswith("{"):
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            cfg.update(loaded)
        return cfg

    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key == "require_signed_commits":
            cfg[key] = val.lower() in ("1", "true", "yes", "oui", "on")
        elif key == "extensions":
            cfg[key] = [e.strip().lower() for e in val.split(",") if e.strip()]
        elif key in cfg:
            cfg[key] = val
    return cfg


def validate_update_request(req: Dict[str, Any]) -> Tuple[bool, str, Dict[str, str]]:
    """Valide strictement une requête de mise à jour (ignore tout champ non autorisé)."""
    if not isinstance(req, dict):
        return False, "Requête de mise à jour invalide (objet JSON attendu).", {}
    cmd_id = str(req.get("cmd_id") or "").strip()
    action = str(req.get("action") or "").strip().upper()
    target_ref = str(req.get("target_ref") or "").strip()

    if action not in VALID_ACTIONS:
        return False, f"Action non autorisée : {action!r} (attendu: GIT_PULL ou GIT_ROLLBACK).", {}
    if not cmd_id:
        cmd_id = f"local-{int(time.time())}"
    if action == "GIT_ROLLBACK" and not GIT_SHA_RE.match(target_ref):
        return False, f"SHA de rollback invalide : {target_ref!r}.", {}
    if action == "GIT_PULL":
        target_ref = ""

    return True, "OK", {
        "cmd_id": cmd_id,
        "action": action,
        "target_ref": target_ref,
    }


def collect_git_info(repo_dir: Path, runner: CmdRunner = run_cmd) -> Dict[str, Any]:
    """Collecte l'état Git réel et les 12 derniers commits du dépôt."""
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
    if not (repo_dir / ".git").exists():
        return info

    env = _non_interactive_git_env()
    rc, out, _ = runner(["git", "rev-parse", "HEAD"], cwd=repo_dir, timeout=5.0, env=env)
    if rc != 0 or not out.strip():
        return info

    info["available"] = True
    info["head_sha"] = out.strip()
    info["head_short"] = info["head_sha"][:7]

    rc_br, out_br, _ = runner(
        ["git", "symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, timeout=5.0, env=env
    )
    if rc_br == 0 and out_br.strip():
        info["branch"] = out_br.strip()
        info["detached"] = False
    else:
        info["branch"] = None
        info["detached"] = True

    rc_st, out_st, _ = runner(
        ["git", "status", "--porcelain", "--untracked-files=no"], cwd=repo_dir, timeout=5.0, env=env
    )
    if rc_st == 0:
        dirty_lines = [ln for ln in out_st.splitlines() if ln.strip()]
        info["dirty"] = len(dirty_lines) > 0
        info["dirty_files_count"] = len(dirty_lines)

    rc_hd, out_hd, _ = runner(
        ["git", "show", "-s", "--format=%s%x1f%cI", "HEAD"], cwd=repo_dir, timeout=5.0, env=env
    )
    if rc_hd == 0 and "\x1f" in out_hd:
        subj, cdate = out_hd.strip().split("\x1f", 1)
        info["head_subject"] = subj[:120]
        info["head_committed_utc"] = cdate

    rc_log, out_log, _ = runner(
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
                commits.append({
                    "sha": parts[0],
                    "short": parts[1],
                    "subject": parts[2][:120],
                    "date_utc": parts[3],
                })
        info["recent_commits"] = commits
    return info


def export_git_info(
    repo_dir: Path,
    out_path: Path = DEFAULT_GIT_INFO_PATH,
    mode: int = 0o640,
    runner: CmdRunner = run_cmd,
) -> Dict[str, Any]:
    info = collect_git_info(repo_dir, runner=runner)
    atomic_write_json(out_path, info, mode=mode)
    return info


def _snapshot_telemetry_hashes(repo_dir: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    tel_dir = repo_dir / "extensions" / "themeteo-telemetry"
    if tel_dir.is_dir():
        for p in sorted(tel_dir.glob("*.py")):
            try:
                out[p.name] = hashlib.sha256(p.read_bytes()).hexdigest()
            except OSError:
                pass
    return out


def verify_commit_signature(
    repo_dir: Path,
    commit_sha: str,
    allowed_signers_file: Optional[Path],
    runner: CmdRunner = run_cmd,
) -> Tuple[bool, str]:
    """Vérifie la signature SSH (allowed_signers) ou GPG d'un commit."""
    env = _non_interactive_git_env()
    if allowed_signers_file and allowed_signers_file.is_file():
        cmd = [
            "git",
            "-c",
            "gpg.format=ssh",
            "-c",
            f"gpg.ssh.allowedSignersFile={allowed_signers_file}",
            "verify-commit",
            commit_sha,
        ]
        rc, out, err = runner(cmd, cwd=repo_dir, timeout=15.0, env=env)
        if rc == 0:
            return True, f"Signature SSH valide pour {commit_sha[:7]}."
        # Repli sur GPG uniquement si le fichier n'est manifestement pas au format SSH
        content = allowed_signers_file.read_text(encoding="utf-8", errors="ignore")
        if "ssh-" in content:
            return False, f"Signature SSH invalide ou absente pour {commit_sha[:7]} : {(err or out).strip()}"

    rc_gpg, out_gpg, err_gpg = runner(
        ["git", "verify-commit", commit_sha], cwd=repo_dir, timeout=15.0, env=env
    )
    if rc_gpg == 0:
        return True, f"Signature GPG valide pour {commit_sha[:7]}."
    return False, f"Signature invalide ou absente pour {commit_sha[:7]} : {(err_gpg or out_gpg).strip()}"


def _write_busy_lock(lock_path: Path, stage: str) -> None:
    payload = {"pid": os.getpid(), "stage": stage, "ts": time.time()}
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = lock_path.with_name(f".{lock_path.name}.tmp.{os.getpid()}")
        tmp.write_text(f"{os.getpid()}\n{json.dumps(payload)}\n", encoding="utf-8")
        tmp.replace(lock_path)
        os.chmod(lock_path, 0o640)
    except OSError:
        pass


def _remove_busy_lock(lock_path: Path) -> None:
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def _write_result(
    result_path: Path,
    cmd_id: str,
    status: str,
    message: str,
    logs: List[str],
    old_commit: Optional[str] = None,
    new_commit: Optional[str] = None,
    telemetry_updated: bool = False,
) -> Dict[str, Any]:
    data = {
        "cmd_id": cmd_id,
        "status": status,
        "message": message,
        "output_log": "\n".join(logs)[-8000:],
        "old_commit": old_commit,
        "new_commit": new_commit,
        "telemetry_updated": bool(telemetry_updated),
        "finished_ts": int(time.time()),
    }
    atomic_write_json(result_path, data, mode=0o640)
    return data


def _validate_python_syntax(repo_dir: Path, logs: List[str], runner: CmdRunner) -> Tuple[bool, str]:
    targets = [
        repo_dir / "daemon" / "host_daemon.py",
        repo_dir / "daemon" / "themeteoctl.py",
        repo_dir / "daemon" / "themeteo_updater.py",
        repo_dir / "daemon" / "themeteo_updater_apply.py",
        repo_dir / "extensions" / "frequencyconf" / "cpu_freq_daemon.py",
        repo_dir / "extensions" / "themeteo-rtcwake" / "rtcwake_daemon.py",
        repo_dir / "extensions" / "themeteo-telemetry" / "telemetry_daemon.py",
        repo_dir / "extensions" / "themeteo-telemetry" / "command_executor.py",
    ]
    existing = [str(p) for p in targets if p.is_file()]
    if not existing:
        return True, "OK"
    rc, out, err = runner([sys.executable, "-m", "py_compile", *existing], timeout=30.0)
    if rc != 0:
        msg = f"Échec py_compile : {(err or out).strip()}"
        logs.append(msg)
        return False, msg
    logs.append(f"[py_compile] OK ({len(existing)} fichiers)")
    return True, "OK"


def stage_update(
    cfg: Dict[str, Any],
    raw_request: Dict[str, Any],
    busy_lock_path: Path = DEFAULT_BUSY_LOCK_PATH,
    staged_path: Path = DEFAULT_STAGED_PATH,
    result_path: Path = DEFAULT_RESULT_PATH,
    git_info_path: Path = DEFAULT_GIT_INFO_PATH,
    runner: CmdRunner = run_cmd,
) -> Tuple[bool, Dict[str, Any]]:
    """Exécute la phase 1 (fetch, validation, signature, checkout, py_compile) sans root."""
    logs: List[str] = []
    ok_req, err_req, req = validate_update_request(raw_request)
    if not ok_req:
        cmd_id = str(raw_request.get("cmd_id") or "invalid") if isinstance(raw_request, dict) else "invalid"
        res = _write_result(result_path, cmd_id, "FAILED", err_req, [err_req])
        return False, res

    cmd_id = req["cmd_id"]
    action = req["action"]
    target_ref = req["target_ref"]
    repo_url = str(cfg.get("repo_url") or "").strip()
    branch = str(cfg.get("branch") or "main").strip()
    repo_dir = Path(str(cfg.get("repo_dir") or "/var/lib/themeteo/updater/repo"))
    require_signed = bool(cfg.get("require_signed_commits", False))
    allowed_signers = Path(str(cfg.get("allowed_signers_file") or "/etc/themeteo/allowed_signers"))
    env = _non_interactive_git_env()

    if not repo_url:
        msg = "URL de dépôt absente de updater.conf (mise à jour refusée)."
        res = _write_result(result_path, cmd_id, "FAILED", msg, [msg])
        return False, res

    if not (repo_dir / ".git").exists():
        msg = f"Dépôt updater introuvable : {repo_dir}"
        res = _write_result(result_path, cmd_id, "FAILED", msg, [msg])
        return False, res

    _write_busy_lock(busy_lock_path, f"updater_{action.lower()}")
    prev_head: Optional[str] = None
    try:
        rc_head, out_head, err_head = runner(["git", "rev-parse", "HEAD"], cwd=repo_dir, timeout=5.0, env=env)
        if rc_head != 0 or not out_head.strip():
            msg = f"HEAD illisible dans {repo_dir} : {(err_head or out_head).strip()}"
            res = _write_result(result_path, cmd_id, "FAILED", msg, logs + [msg])
            _remove_busy_lock(busy_lock_path)
            return False, res
        prev_head = out_head.strip()

        rc_br, out_br, _ = runner(
            ["git", "symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, timeout=5.0, env=env
        )
        prev_branch = out_br.strip() if (rc_br == 0 and out_br.strip()) else None

        # Fetch STRICTEMENT depuis l'URL figée dans /etc/themeteo/updater.conf
        rc_fetch, out_fetch, err_fetch = runner(
            ["git", "fetch", "--prune", repo_url, f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
            cwd=repo_dir,
            timeout=60.0,
            env=env,
        )
        if rc_fetch != 0:
            msg = f"Échec git fetch depuis {repo_url} : {(err_fetch or out_fetch).strip()}"
            logs.append(msg)
            if action == "GIT_PULL":
                res = _write_result(result_path, cmd_id, "FAILED", msg, logs, old_commit=prev_head)
                _remove_busy_lock(busy_lock_path)
                return False, res
        else:
            logs.append(f"[git fetch] OK ({repo_url}#{branch})")

        if action == "GIT_ROLLBACK":
            rc_res, out_res, err_res = runner(
                ["git", "rev-parse", "--verify", f"{target_ref}^{{commit}}"],
                cwd=repo_dir,
                timeout=5.0,
                env=env,
            )
            if rc_res != 0 or not out_res.strip():
                msg = f"Commit cible introuvable : {target_ref} ({(err_res or '').strip()})"
                res = _write_result(result_path, cmd_id, "FAILED", msg, logs + [msg], old_commit=prev_head)
                _remove_busy_lock(busy_lock_path)
                return False, res
            resolved_target = out_res.strip()
        else:
            rc_res, out_res, err_res = runner(
                ["git", "rev-parse", "--verify", f"origin/{branch}"],
                cwd=repo_dir,
                timeout=5.0,
                env=env,
            )
            if rc_res != 0 or not out_res.strip():
                msg = f"Branche distante origin/{branch} introuvable ({(err_res or '').strip()})."
                res = _write_result(result_path, cmd_id, "FAILED", msg, logs + [msg], old_commit=prev_head)
                _remove_busy_lock(busy_lock_path)
                return False, res
            resolved_target = out_res.strip()

        if require_signed:
            sig_ok, sig_msg = verify_commit_signature(
                repo_dir, resolved_target, allowed_signers, runner=runner
            )
            logs.append(f"[signature] {sig_msg}")
            if not sig_ok:
                res = _write_result(
                    result_path,
                    cmd_id,
                    "FAILED",
                    f"Mise à jour refusée : {sig_msg}",
                    logs,
                    old_commit=prev_head,
                )
                _remove_busy_lock(busy_lock_path)
                return False, res

        tel_before = _snapshot_telemetry_hashes(repo_dir)

        if action == "GIT_PULL":
            rc_co, out_co, err_co = runner(
                ["git", "checkout", "-f", "-B", branch, resolved_target],
                cwd=repo_dir,
                timeout=30.0,
                env=env,
            )
        else:
            rc_co, out_co, err_co = runner(
                ["git", "checkout", "-f", "--detach", resolved_target],
                cwd=repo_dir,
                timeout=30.0,
                env=env,
            )

        if rc_co != 0:
            runner(["git", "reset", "--hard", prev_head], cwd=repo_dir, timeout=20.0, env=env)
            msg = f"Échec checkout {resolved_target[:7]} : {(err_co or out_co).strip()}"
            res = _write_result(result_path, cmd_id, "FAILED", msg, logs + [msg], old_commit=prev_head, new_commit=prev_head)
            _remove_busy_lock(busy_lock_path)
            return False, res

        runner(["git", "reset", "--hard", resolved_target], cwd=repo_dir, timeout=20.0, env=env)
        logs.append(f"[checkout] {prev_head[:7]} -> {resolved_target[:7]}")

        syn_ok, syn_msg = _validate_python_syntax(repo_dir, logs, runner=runner)
        if not syn_ok:
            if prev_branch:
                runner(["git", "checkout", "-f", "-B", prev_branch, prev_head], cwd=repo_dir, timeout=20.0, env=env)
            else:
                runner(["git", "checkout", "-f", "--detach", prev_head], cwd=repo_dir, timeout=20.0, env=env)
            runner(["git", "reset", "--hard", prev_head], cwd=repo_dir, timeout=20.0, env=env)
            export_git_info(repo_dir, git_info_path, runner=runner)
            msg = f"{syn_msg} — Auto-rollback sur {prev_head[:7]} effectué."
            res = _write_result(result_path, cmd_id, "FAILED", msg, logs, old_commit=prev_head, new_commit=prev_head)
            _remove_busy_lock(busy_lock_path)
            return False, res

        tel_after = _snapshot_telemetry_hashes(repo_dir)
        telemetry_updated = tel_before != tel_after

        export_git_info(repo_dir, git_info_path, runner=runner)

        staged_data = {
            "cmd_id": cmd_id,
            "action": action,
            "prev_head": prev_head,
            "prev_branch": prev_branch,
            "new_commit": resolved_target,
            "telemetry_updated": telemetry_updated,
            "logs": logs,
            "staged_ts": int(time.time()),
        }
        atomic_write_json(staged_path, staged_data, mode=0o640)
        return True, staged_data
    except Exception as exc:
        msg = f"Erreur interne updater : {exc}"
        res = _write_result(result_path, cmd_id, "FAILED", msg, logs + [msg], old_commit=prev_head)
        _remove_busy_lock(busy_lock_path)
        return False, res


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="TheMeteo Decoupled Updater (phase 1 : stage)")
    parser.add_argument("--config", type=str, default=str(DEFAULT_UPDATER_CONFIG))
    parser.add_argument("--request", type=str, default=str(DEFAULT_REQUEST_PATH))
    parser.add_argument("--action", type=str, default=None, choices=VALID_ACTIONS)
    parser.add_argument("--target-ref", type=str, default="")
    parser.add_argument("--cmd-id", type=str, default="")
    args = parser.parse_args(argv)

    cfg = load_updater_config(Path(args.config))
    if args.action:
        raw_req = {
            "cmd_id": args.cmd_id or f"cli-{int(time.time())}",
            "action": args.action,
            "target_ref": args.target_ref,
        }
    else:
        req_path = Path(args.request)
        if not req_path.is_file():
            sys.stderr.write(f"[themeteo-updater] Requête absente : {req_path}\n")
            return 2
        try:
            raw_req = json.loads(req_path.read_text(encoding="utf-8"))
        except Exception as exc:
            _write_result(DEFAULT_RESULT_PATH, "invalid", "FAILED", f"Requête JSON illisible : {exc}", [str(exc)])
            return 2

    ok, data = stage_update(cfg, raw_req)
    if ok:
        print(f"[themeteo-updater] Staged {data['action']} : {data['prev_head'][:7]} -> {data['new_commit'][:7]}")
        return 0
    sys.stderr.write(f"[themeteo-updater] Échec : {data.get('message')}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
