#!/usr/bin/env python3
"""TheMeteo Decoupled Remote Updater — Phase 2 (ExecStartPost=+, application).

Exécuté UNIQUEMENT si `themeteo_updater.py` a réussi :
1. Relit `staged.json` et revérifie `HEAD == new_commit` (+ signature si exigée).
2. Régénère les bundles et reconstruit les images OCI sous `themeteo-core` (smoke test).
3. En cas d'échec, rollback atomique du dépôt vers `prev_head` et écriture `FAILED`.
4. En cas de succès, copie les scripts en lecture seule (`root:root`) dans `/usr/local/lib/themeteo/`,
   redémarre `cpu-frequency.service` / `themeteo-rtcwake.service` (sans tuer `themeteo-telemetry`
   pour qu'il puisse acquitter Cloudflare puis redémarrer proprement si `telemetry_updated=True`).
"""

import grp
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from themeteo_updater import (  # noqa: E402
    DEFAULT_BUSY_LOCK_PATH,
    DEFAULT_GIT_INFO_PATH,
    DEFAULT_RESULT_PATH,
    DEFAULT_STAGED_PATH,
    DEFAULT_UPDATER_CONFIG,
    atomic_write_json,
    export_git_info,
    load_updater_config,
    run_cmd,
    verify_commit_signature,
)

LIB_DIR = Path("/usr/local/lib/themeteo")
CORE_CONFIG_PATH = Path("/etc/themeteo/config.json")
VAR_CORE_DIR = Path("/var/lib/themeteo/core")
USER_CORE = "themeteo-core"
USER_UPDATER = "themeteo-updater"
GROUP_SHARED = "themeteo"

CmdRunner = Callable[..., Tuple[int, str, str]]


def _chown_shared(path: Path, owner: str = USER_UPDATER, group: str = GROUP_SHARED) -> None:
    try:
        import pwd
        uid = pwd.getpwnam(owner).pw_uid
        gid = grp.getgrnam(group).gr_gid
        os.chown(path, uid, gid)
    except (KeyError, OSError):
        pass


def _write_final_result(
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
    _chown_shared(result_path, USER_UPDATER, GROUP_SHARED)
    return data


def _copy_file_ro(src: Path, dst: Path, executable: bool = False) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = src.read_bytes()
    if executable or src.suffix in (".py", ".sh"):
        data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
    try:
        with os.fdopen(tmp_fd, "wb") as fh:
            fh.write(data)
        mode = 0o755 if executable else 0o644
        os.chmod(tmp_name, mode)
        try:
            os.chown(tmp_name, 0, 0)
        except OSError:
            pass
        os.replace(tmp_name, dst)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def deploy_readonly_tree(repo_dir: Path, lib_dir: Path = LIB_DIR) -> None:
    """Installe les scripts TheMeteo en lecture seule (root:root) dans /usr/local/lib/themeteo."""
    # Core daemons & CLI
    for src_name, dst_name in (
        ("host_daemon.py", "themeteo_daemon.py"),
        ("themeteoctl.py", "themeteoctl"),
    ):
        src = repo_dir / "daemon" / src_name
        if src.is_file():
            _copy_file_ro(src, lib_dir / "core" / dst_name, executable=True)

    # Updater scripts
    for name in ("themeteo_updater.py", "themeteo_updater_apply.py"):
        src = repo_dir / "daemon" / name
        if src.is_file():
            _copy_file_ro(src, lib_dir / "updater" / name, executable=True)

    # buildconfig (pour rebuild/update depuis themeteoctl et updater)
    bc_dir = repo_dir / "buildconfig"
    if bc_dir.is_dir():
        for py_file in sorted(bc_dir.glob("*.py")):
            _copy_file_ro(py_file, lib_dir / "buildconfig" / py_file.name, executable=False)

    # Helpers sysfs & desktop idle
    helpers_dir = repo_dir / "extensions" / "helpers"
    if helpers_dir.is_dir():
        for py_file in sorted(helpers_dir.glob("*.py")):
            _copy_file_ro(py_file, lib_dir / "helpers" / py_file.name, executable=True)

    # Extensions
    ext_files = {
        "frequencyconf": [("cpu_freq_daemon.py", True)],
        "themeteo-rtcwake": [("rtcwake_daemon.py", True)],
        "themeteo-telemetry": [
            ("telemetry_daemon.py", True),
            ("command_executor.py", False),
            ("themeteo-telemetry", True),
        ],
    }
    for ext, specs in ext_files.items():
        for filename, is_exec in specs:
            src = repo_dir / "extensions" / ext / filename
            if src.is_file():
                _copy_file_ro(src, lib_dir / "extensions" / ext / filename, executable=is_exec)


def _rollback_repo(
    repo_dir: Path,
    prev_head: str,
    prev_branch: Optional[str],
    git_info_path: Path,
    runner: CmdRunner,
) -> None:
    prefix = ["runuser", "-u", USER_UPDATER, "--"] if (os.geteuid() == 0 and shutil.which("runuser")) else []
    if prev_branch:
        runner(prefix + ["git", "checkout", "-f", "-B", prev_branch, prev_head], cwd=repo_dir, timeout=20.0)
    else:
        runner(prefix + ["git", "checkout", "-f", "--detach", prev_head], cwd=repo_dir, timeout=20.0)
    runner(prefix + ["git", "reset", "--hard", prev_head], cwd=repo_dir, timeout=20.0)
    export_git_info(repo_dir, git_info_path, runner=runner)
    _chown_shared(git_info_path, USER_UPDATER, GROUP_SHARED)


def _rebuild_images_as_core(
    repo_dir: Path,
    cfg: Dict[str, Any],
    logs: List[str],
    runner: CmdRunner,
) -> Tuple[bool, str]:
    """Régénère les bundles et reconstruit les images short/long sous themeteo-core."""
    if not (repo_dir / "buildconfig" / "generator.py").is_file():
        logs.append("[rebuild] buildconfig absent — étape ignorée")
        return True, "OK"

    engine = str(cfg.get("engine") or "podman")
    arch = str(cfg.get("arch") or "native")
    upload_provider = str(cfg.get("upload_provider") or "cloudflare")
    containers_dir = VAR_CORE_DIR / "containers"

    # Vérifie si le moteur OCI est disponible
    if not shutil.which(engine):
        msg = f"Moteur OCI '{engine}' introuvable pour le rebuild."
        logs.append(msg)
        return False, msg

    # Génération des bundles et build exécutés sous themeteo-core via runuser
    build_code = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(repo_dir)!r})
from buildconfig import catalog, generator
for role in ("short", "long"):
    bundle_dir = Path({str(containers_dir)!r}) / role
    tag = f"themeteo-{{role}}:latest"
    bundle = generator.generate_bundle(
        repo_root=Path({str(repo_dir)!r}),
        models=list(catalog.PRESETS[role]),
        name=role,
        image_tag=tag,
        arch={arch!r},
        base_image=generator.DEFAULT_BASE_IMAGE,
        output_dir=bundle_dir,
        upload_provider={upload_provider!r},
    )
    generator.build_image(
        repo_root=Path({str(repo_dir)!r}),
        containerfile=bundle["files_written"]["containerfile"],
        image_tag=tag,
        engine={engine!r},
        run_smoke_test=True,
    )
"""
    env = os.environ.copy()
    env["HOME"] = str(VAR_CORE_DIR)
    env["XDG_RUNTIME_DIR"] = "/run/themeteo-core-runtime"
    Path("/run/themeteo-core-runtime").mkdir(parents=True, exist_ok=True)
    _chown_shared(Path("/run/themeteo-core-runtime"), USER_CORE, USER_CORE)

    cmd = ["runuser", "-u", USER_CORE, "--", sys.executable, "-c", build_code]
    rc, out, err = runner(cmd, cwd=VAR_CORE_DIR, timeout=1500.0, env=env)
    if rc != 0:
        msg = f"Échec rebuild OCI ({engine}) : {(err or out).strip()[-1000:]}"
        logs.append(msg)
        return False, msg
    logs.append(f"[rebuild] Images short & long reconstruites sous {USER_CORE}")
    return True, "OK"


def _restart_services_after_apply(logs: List[str], runner: CmdRunner) -> None:
    if not shutil.which("systemctl"):
        return
    runner(["systemctl", "daemon-reload"], timeout=20.0)
    # On ne redémarre PAS themeteo-telemetry ici : il lit result.json, acquitte Cloudflare,
    # puis quitte proprement pour que systemd Restart=always relance le nouveau code.
    for svc in ("cpu-frequency.service", "themeteo-rtcwake.service"):
        rc_en, _, _ = runner(["systemctl", "is-enabled", "--quiet", svc], timeout=10.0)
        rc_act, _, _ = runner(["systemctl", "is-active", "--quiet", svc], timeout=10.0)
        if rc_en == 0 or rc_act == 0:
            rc_r, out_r, err_r = runner(["systemctl", "restart", svc], timeout=20.0)
            logs.append(f"[restart {svc}] rc={rc_r} {(err_r or out_r).strip()}")


def apply_staged_update(
    cfg: Dict[str, Any],
    staged_path: Path = DEFAULT_STAGED_PATH,
    busy_lock_path: Path = DEFAULT_BUSY_LOCK_PATH,
    result_path: Path = DEFAULT_RESULT_PATH,
    git_info_path: Path = DEFAULT_GIT_INFO_PATH,
    lib_dir: Path = LIB_DIR,
    skip_rebuild: bool = False,
    runner: CmdRunner = run_cmd,
) -> Tuple[bool, Dict[str, Any]]:
    if not staged_path.is_file():
        return False, {"message": f"Fichier staged absent : {staged_path}"}

    staged = json.loads(staged_path.read_text(encoding="utf-8"))
    cmd_id = str(staged["cmd_id"])
    action = str(staged["action"])
    prev_head = str(staged["prev_head"])
    prev_branch = staged.get("prev_branch")
    new_commit = str(staged["new_commit"])
    telemetry_updated = bool(staged.get("telemetry_updated", False))
    logs: List[str] = list(staged.get("logs") or [])
    repo_dir = Path(str(cfg.get("repo_dir") or "/var/lib/themeteo/updater/repo"))

    try:
        # Revérification de sécurité : HEAD doit correspondre exactement au commit stagé
        rc_head, out_head, _ = runner(["git", "rev-parse", "HEAD"], cwd=repo_dir, timeout=5.0)
        if rc_head != 0 or out_head.strip() != new_commit:
            msg = f"Divergence HEAD ({out_head.strip()}) vs staged ({new_commit}) — application annulée."
            res = _write_final_result(result_path, cmd_id, "FAILED", msg, logs + [msg], prev_head, prev_head)
            return False, res

        if bool(cfg.get("require_signed_commits", False)):
            allowed_signers = Path(str(cfg.get("allowed_signers_file") or "/etc/themeteo/allowed_signers"))
            sig_ok, sig_msg = verify_commit_signature(repo_dir, new_commit, allowed_signers, runner=runner)
            if not sig_ok:
                _rollback_repo(repo_dir, prev_head, prev_branch, git_info_path, runner)
                msg = f"Re-vérification signature échouée : {sig_msg}"
                res = _write_final_result(result_path, cmd_id, "FAILED", msg, logs + [msg], prev_head, prev_head)
                return False, res

        if not skip_rebuild:
            rb_ok, rb_msg = _rebuild_images_as_core(repo_dir, cfg, logs, runner=runner)
            if not rb_ok:
                _rollback_repo(repo_dir, prev_head, prev_branch, git_info_path, runner)
                msg = f"{rb_msg} — Auto-rollback vers {prev_head[:7]} effectué."
                res = _write_final_result(result_path, cmd_id, "FAILED", msg, logs, prev_head, prev_head)
                return False, res

        deploy_readonly_tree(repo_dir, lib_dir=lib_dir)
        logs.append(f"[deploy] Arborescence RO mise à jour dans {lib_dir}")

        _restart_services_after_apply(logs, runner=runner)

        final_msg = f"{action} réussi : {prev_head[:7]} → {new_commit[:7]}"
        res = _write_final_result(
            result_path,
            cmd_id,
            "SUCCEEDED",
            final_msg,
            logs,
            old_commit=prev_head,
            new_commit=new_commit,
            telemetry_updated=telemetry_updated,
        )
        return True, res
    finally:
        try:
            staged_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            busy_lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def main() -> int:
    cfg = load_updater_config(DEFAULT_UPDATER_CONFIG)
    if CORE_CONFIG_PATH.is_file():
        try:
            core_cfg = json.loads(CORE_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(core_cfg, dict):
                cfg.setdefault("engine", core_cfg.get("engine", "podman"))
                cfg.setdefault("arch", core_cfg.get("arch", "native"))
                cfg.setdefault("upload_provider", core_cfg.get("upload_provider", "cloudflare"))
        except Exception:
            pass

    skip_rebuild = os.environ.get("THEMETEO_UPDATER_SKIP_REBUILD") == "1"
    ok, data = apply_staged_update(cfg, skip_rebuild=skip_rebuild)
    if ok:
        print(f"[themeteo-updater-apply] {data.get('message')}")
        return 0
    sys.stderr.write(f"[themeteo-updater-apply] Échec : {data.get('message')}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
