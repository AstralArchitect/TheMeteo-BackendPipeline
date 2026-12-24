"""Installeur interactif et scriptable TheMeteo pour machine physique persistante (100% stdlib)."""

import argparse
import base64
import getpass
import hashlib
import hmac
import importlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .catalog import (
    PRESETS,
    UPLOAD_PROVIDERS,
    UPLOAD_PROVIDER_LABELS,
    collect_files,
    compute_sizing,
    normalize_upload_provider,
)
from .generator import (
    DEFAULT_BASE_IMAGE,
    build_image,
    detect_engine,
    generate_bundle,
)

ALL_EXTENSIONS: Tuple[str, ...] = (
    "frequencyconf",
    "themeteo-rtcwake",
    "themeteo-telemetry",
)

EXTENSION_LABELS: Dict[str, str] = {
    "frequencyconf": "Ajustement dynamique des fréquences CPU",
    "themeteo-rtcwake": "Mise en veille / réveil automatique (rtcwake)",
    "themeteo-telemetry": "Télémétrie vers Cloudflare (Cloudflare uniquement)",
}

# 16 fenêtres UTC (légèrement avant publication amont ARPEGE/AROME/IFS/AIFS)
SCHEDULE_UTC_SLOTS: Tuple[str, ...] = (
    "00:40", "01:40", "03:05", "04:10",
    "06:40", "07:40", "09:40", "10:10",
    "12:40", "13:40", "15:05", "16:10",
    "18:40", "19:40", "21:40", "22:10",
)

PROVIDER_ENV_SPECS: Dict[str, List[Tuple[str, str, bool, str]]] = {
    # (env_key, prompt_label, is_secret, default_value)
    "cloudflare": [
        ("R2_ACCOUNT_ID", "Cloudflare Account ID", False, ""),
        ("R2_ACCESS_KEY_ID", "R2 Access Key ID", True, ""),
        ("R2_SECRET_ACCESS_KEY", "R2 Secret Access Key", True, ""),
        ("R2_BUCKET_NAME", "Nom du bucket R2", False, "themeteo-server-database"),
        ("R2_PUBLIC_DOMAIN", "Domaine public / CDN (optionnel)", False, ""),
    ],
    "gcp": [
        ("GCS_HMAC_ACCESS_KEY_ID", "GCS HMAC Access Key ID", True, ""),
        ("GCS_HMAC_SECRET_ACCESS_KEY", "GCS HMAC Secret Access Key", True, ""),
        ("GCS_BUCKET_NAME", "Nom du bucket GCS", False, ""),
        ("GCS_ENDPOINT_URL", "Endpoint S3 GCS", False, "https://storage.googleapis.com"),
        ("GCS_REGION", "Région GCS (défaut: auto)", False, "auto"),
        ("GCS_PUBLIC_DOMAIN", "Domaine public / CDN (optionnel)", False, ""),
    ],
    "aws": [
        ("AWS_ACCESS_KEY_ID", "AWS Access Key ID", True, ""),
        ("AWS_SECRET_ACCESS_KEY", "AWS Secret Access Key", True, ""),
        ("AWS_S3_BUCKET_NAME", "Nom du bucket AWS S3", False, ""),
        ("AWS_DEFAULT_REGION", "Région AWS", False, "eu-west-3"),
        ("AWS_PUBLIC_DOMAIN", "Domaine public / CDN (optionnel)", False, ""),
    ],
    "azure": [
        ("AZURE_STORAGE_CONNECTION_STRING", "Azure Storage Connection String", True, ""),
        ("AZURE_STORAGE_CONTAINER_NAME", "Nom du conteneur Azure Blob", False, ""),
        ("AZURE_PUBLIC_DOMAIN", "Domaine public / CDN (optionnel)", False, ""),
    ],
    "none": [],
}

CRON_BEGIN_MARKER = "# BEGIN THEMETEO MANAGED"
CRON_END_MARKER = "# END THEMETEO MANAGED"

MIN_PYTHON_VERSION: Tuple[int, int] = (3, 8)

REQUIRED_STDLIB_MODULES: Tuple[str, ...] = (
    "argparse",
    "base64",
    "ctypes",
    "datetime",
    "fcntl",
    "getpass",
    "glob",
    "hashlib",
    "importlib",
    "json",
    "logging",
    "os",
    "pathlib",
    "re",
    "shlex",
    "shutil",
    "signal",
    "socket",
    "ssl",
    "stat",
    "subprocess",
    "sys",
    "tempfile",
    "time",
    "typing",
    "urllib.error",
    "urllib.request",
)

REQUIRED_BASE_COMMANDS: Tuple[Tuple[str, str], ...] = (
    ("python3", "exécution de run.sh, du démon hôte et des extensions"),
    ("bash", "exécution des scripts run.sh / uninstall.sh / run_local.sh"),
    ("sh", "redémarrage différé des services"),
    ("id", "désinstallation (uninstall.sh)"),
    ("mktemp", "désinstallation cron (uninstall.sh)"),
    ("rm", "désinstallation et nettoyage"),
    ("ln", "création de liens symboliques système"),
    ("readlink", "vérification du lien themeteoctl (uninstall.sh)"),
    ("sed", "mise à jour de crontab (uninstall.sh)"),
)

SHARED_MODE_COMMANDS: Tuple[Tuple[str, str], ...] = (
    ("nice", "priorité CPU basse en mode machine partagée"),
    ("ionice", "priorité I/O idle en mode machine partagée"),
    ("chrt", "ordonnancement SCHED_IDLE en mode machine partagée"),
)

EXTENSION_COMMANDS: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "frequencyconf": (
        ("sudo", "installation et contrôle du service système cpu-frequency.service"),
        ("install", "copie de l'unité systemd système avec permissions 0644"),
        ("systemctl", "activation et gestion de cpu-frequency.service"),
    ),
    "themeteo-rtcwake": (
        ("sudo", "configuration sudoers et appel à rtcwake"),
        ("visudo", "validation de /etc/sudoers.d/themeteo-rtcwake"),
        ("install", "installation de la règle sudoers (0440)"),
        ("systemctl", "gestion de themeteo-rtcwake.service"),
        ("rtcwake", "programmation de la veille / réveil RTC matériel"),
        ("pgrep", "détection des processus du pipeline actifs"),
    ),
    "themeteo-telemetry": (
        ("sudo", "configuration sudoers et lien /usr/local/bin/themeteo-telemetry"),
        ("visudo", "validation de /etc/sudoers.d/themeteo-telemetry"),
        ("install", "installation de la règle sudoers (0440)"),
        ("ln", "création du lien /usr/local/bin/themeteo-telemetry"),
        ("systemctl", "gestion de themeteo-telemetry.service"),
        ("journalctl", "collecte des journaux pour la télémétrie"),
        ("sh", "redémarrage différé du service de télémétrie"),
    ),
}

EXTENSION_SOURCE_FILES: Dict[str, Tuple[str, ...]] = {
    "frequencyconf": ("extensions/frequencyconf/cpu_freq_daemon.py",),
    "themeteo-rtcwake": ("extensions/themeteo-rtcwake/rtcwake_daemon.py",),
    "themeteo-telemetry": (
        "extensions/themeteo-telemetry/telemetry_daemon.py",
        "extensions/themeteo-telemetry/command_executor.py",
        "extensions/themeteo-telemetry/themeteo-telemetry",
        "extensions/themeteo-telemetry/telemetry.conf.example",
    ),
}

COMMAND_EXTRA_PATHS: Dict[str, Tuple[str, ...]] = {
    "visudo": ("/usr/sbin/visudo", "/sbin/visudo"),
    "rtcwake": ("/usr/sbin/rtcwake", "/usr/bin/rtcwake", "/sbin/rtcwake"),
}

_CMD_PACKAGES_APT: Dict[str, str] = {
    "python3": "python3",
    "bash": "bash",
    "sh": "dash",
    "id": "coreutils",
    "mktemp": "coreutils",
    "rm": "coreutils",
    "ln": "coreutils",
    "readlink": "coreutils",
    "sed": "sed",
    "nice": "coreutils",
    "install": "coreutils",
    "ionice": "util-linux",
    "chrt": "util-linux",
    "rtcwake": "util-linux",
    "systemctl": "systemd",
    "loginctl": "systemd",
    "journalctl": "systemd",
    "crontab": "cron",
    "sudo": "sudo",
    "visudo": "sudo",
    "pgrep": "procps",
    "git": "git",
    "podman": "podman",
    "docker": "docker.io",
    "tail": "coreutils",
}

_CMD_PACKAGES_DNF: Dict[str, str] = {
    "python3": "python3",
    "bash": "bash",
    "id": "coreutils",
    "mktemp": "coreutils",
    "rm": "coreutils",
    "ln": "coreutils",
    "readlink": "coreutils",
    "sed": "sed",
    "nice": "coreutils",
    "install": "coreutils",
    "ionice": "util-linux",
    "chrt": "util-linux",
    "rtcwake": "util-linux",
    "systemctl": "systemd",
    "loginctl": "systemd",
    "journalctl": "systemd",
    "crontab": "cronie",
    "sudo": "sudo",
    "visudo": "sudo",
    "pgrep": "procps-ng",
    "git": "git",
    "podman": "podman",
    "docker": "docker",
    "tail": "coreutils",
}

_CMD_PACKAGES_PACMAN: Dict[str, str] = {
    "python3": "python",
    "bash": "bash",
    "id": "coreutils",
    "mktemp": "coreutils",
    "rm": "coreutils",
    "ln": "coreutils",
    "readlink": "coreutils",
    "sed": "sed",
    "nice": "coreutils",
    "install": "coreutils",
    "ionice": "util-linux",
    "chrt": "util-linux",
    "rtcwake": "util-linux",
    "systemctl": "systemd",
    "loginctl": "systemd",
    "journalctl": "systemd",
    "crontab": "cronie",
    "sudo": "sudo",
    "visudo": "sudo",
    "pgrep": "procps-ng",
    "git": "git",
    "podman": "podman",
    "docker": "docker",
    "tail": "coreutils",
}


def _find_executable(name: str) -> Optional[str]:
    """Localise un exécutable dans PATH puis dans les chemins système standards (ex: /usr/sbin)."""
    found = shutil.which(name)
    if found:
        return found
    for candidate in COMMAND_EXTRA_PATHS.get(name, ()):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _probe_oci_engine_binary(binary: str, check_daemon: bool) -> Tuple[bool, Optional[str], Optional[str]]:
    """Vérifie qu'un moteur OCI répond à --version (et info si check_daemon)."""
    path = _find_executable(binary)
    if not path:
        return False, f"Binaire '{binary}' introuvable dans PATH.", None

    try:
        ver_res = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Impossible d'exécuter '{binary} --version' ({exc}).", None

    if ver_res.returncode != 0:
        detail = (ver_res.stderr or ver_res.stdout or f"code {ver_res.returncode}").strip()
        return False, f"'{binary} --version' a échoué ({detail}).", None

    warning_msg: Optional[str] = None
    if os.name == "posix":
        try:
            info_res = subprocess.run(
                [path, "info"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if info_res.returncode != 0:
                detail = (info_res.stderr or info_res.stdout or f"code {info_res.returncode}").strip()
                first_line = detail.splitlines()[0] if detail else f"code {info_res.returncode}"
                msg = (
                    f"'{binary} info' a échoué ({first_line}). "
                    f"Vérifiez que le démon/stockage {binary} est actif et accessible."
                )
                if check_daemon:
                    return False, msg, None
                warning_msg = msg
        except subprocess.TimeoutExpired:
            msg = f"Délai dépassé lors de '{binary} info' (moteur {binary} non réactif)."
            if check_daemon:
                return False, msg, None
            warning_msg = msg
        except OSError as exc:
            msg = f"Erreur lors de '{binary} info' ({exc})."
            if check_daemon:
                return False, msg, None
            warning_msg = msg

    return True, None, warning_msg


def _check_oci_engine_prerequisite(
    preferred: str,
    check_daemon: bool,
) -> Tuple[Optional[str], List[str], List[str], List[str]]:
    """Vérifie la disponibilité et le fonctionnement du moteur OCI (podman/docker)."""
    pref = (preferred or "auto").strip().lower()
    if pref not in ("auto", "podman", "docker"):
        return None, [f"Moteur OCI invalide : {preferred!r} (attendu: auto, podman, docker)."], [], []

    candidates = ("podman", "docker") if pref == "auto" else (pref,)
    errors: List[str] = []
    warnings: List[str] = []
    missing_cmds: List[str] = []

    for cand in candidates:
        ok, err, warn = _probe_oci_engine_binary(cand, check_daemon=check_daemon)
        if ok:
            if warn:
                warnings.append(warn)
            if errors:
                warnings.append(f"Repli sur '{cand}' ({'; '.join(errors)}).")
            return cand, [], warnings, []
        if err:
            errors.append(err)
            if "introuvable" in err:
                missing_cmds.append(cand)

    if pref == "auto":
        return (
            None,
            ["Aucun moteur OCI fonctionnel trouvé (podman ou docker requis) : " + " | ".join(errors)],
            warnings,
            ["podman"],
        )
    return None, [errors[0]], warnings, missing_cmds or [pref]


def _check_repo_sources(
    repo_root: Path,
    mode: Optional[str],
    extensions: Sequence[str],
) -> List[str]:
    """Vérifie la présence des fichiers sources du dépôt nécessaires au build et au démon."""
    missing: List[str] = []
    required_paths: List[str] = []

    for role in ("short", "long"):
        for rel in collect_files(PRESETS[role]):
            if rel not in required_paths:
                required_paths.append(rel)

    for rel in (
        "core/c_core/Makefile",
        "core/c_core/include/",
        "core/c_core/src/",
        "daemon/host_daemon.py",
    ):
        if rel not in required_paths:
            required_paths.append(rel)

    if mode != "portable":
        required_paths.append("daemon/themeteoctl.py")

    for ext in extensions:
        for rel in EXTENSION_SOURCE_FILES.get(ext, ()):
            if rel not in required_paths:
                required_paths.append(rel)

    for rel in required_paths:
        target = repo_root / rel.rstrip("/")
        if rel.endswith("/"):
            if not target.is_dir():
                missing.append(f"Dossier source manquant : {rel}")
        else:
            if not target.is_file():
                missing.append(f"Fichier source manquant : {rel}")
    return missing


def _build_install_hints(missing_cmds: Sequence[str]) -> List[str]:
    """Génère des commandes d'installation apt/dnf/pacman dédoublonnées."""
    def _unique_pkgs(mapping: Dict[str, str]) -> List[str]:
        pkgs: List[str] = []
        for cmd in missing_cmds:
            pkg = mapping.get(cmd)
            if pkg and pkg not in pkgs:
                pkgs.append(pkg)
        return pkgs

    hints: List[str] = []
    apt_pkgs = _unique_pkgs(_CMD_PACKAGES_APT)
    dnf_pkgs = _unique_pkgs(_CMD_PACKAGES_DNF)
    pac_pkgs = _unique_pkgs(_CMD_PACKAGES_PACMAN)
    if apt_pkgs:
        hints.append(f"Debian/Ubuntu : sudo apt install -y {' '.join(apt_pkgs)}")
    if dnf_pkgs:
        hints.append(f"Fedora/RHEL   : sudo dnf install -y {' '.join(dnf_pkgs)}")
    if pac_pkgs:
        hints.append(f"Arch Linux    : sudo pacman -S {' '.join(pac_pkgs)}")
    return hints


def check_prerequisites(
    repo_root: Path,
    engine: str = "auto",
    mode: Optional[str] = None,
    execution_mode: Optional[str] = None,
    extensions: Optional[Sequence[str]] = None,
    dedicated_server: Optional[bool] = None,
    enable_linger: Optional[bool] = None,
    do_build: bool = True,
) -> Dict[str, Any]:
    """Garde-fou vérifiant TOUS les programmes, modules Python et sources requis."""
    missing: List[str] = []
    warnings: List[str] = []
    missing_cmds: List[str] = []
    required_cmds_checked = set()

    def _record_missing_cmd(cmd: str, reason: str, blocking: bool = True) -> None:
        if cmd in required_cmds_checked:
            return
        if _find_executable(cmd):
            required_cmds_checked.add(cmd)
            return
        label = f"Programme manquant : '{cmd}' ({reason})"
        if blocking:
            missing.append(label)
            if cmd not in missing_cmds:
                missing_cmds.append(cmd)
        else:
            warnings.append(label)
        required_cmds_checked.add(cmd)

    # 1. Système d'exploitation POSIX / Linux
    is_posix = os.name == "posix" and hasattr(os, "getuid") and hasattr(os, "geteuid")
    if not is_posix:
        missing.append(
            f"Système non supporté : {sys.platform} (Linux/POSIX requis pour fcntl, os.getuid, systemd/cron et les scripts bash)."
        )
    elif not sys.platform.startswith("linux"):
        warnings.append(
            f"Plateforme détectée : {sys.platform} (TheMeteo cible principalement Linux)."
        )

    # 2. Version Python >= 3.8
    if sys.version_info < MIN_PYTHON_VERSION:
        missing.append(
            f"Python >= {MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]} requis "
            f"(version actuelle : {sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]})."
        )

    # 3. Modules Python stdlib utilisés par l'installeur, le démon, themeteoctl et les extensions
    missing_stdlib: List[str] = []
    for mod_name in REQUIRED_STDLIB_MODULES:
        try:
            importlib.import_module(mod_name)
        except Exception as exc:
            missing_stdlib.append(f"{mod_name} ({type(exc).__name__})")
    if missing_stdlib:
        missing.append(
            "Module(s) Python stdlib manquant(s) ou cassé(s) : " + ", ".join(missing_stdlib)
        )

    # 4. Programmes de base requis par l'installeur, le démon et les scripts générés
    for cmd, reason in REQUIRED_BASE_COMMANDS:
        _record_missing_cmd(cmd, reason, blocking=True)

    # 5. Moteur OCI (podman / docker) indispensable pour builder et exécuter le pipeline
    resolved_engine, oci_errors, oci_warnings, oci_missing_cmds = _check_oci_engine_prerequisite(
        preferred=engine,
        check_daemon=do_build,
    )
    missing.extend(oci_errors)
    warnings.extend(oci_warnings)
    for c in oci_missing_cmds:
        if c not in missing_cmds:
            missing_cmds.append(c)

    # 6. Utilitaires de priorité (mode machine partagée : défaut = False)
    if dedicated_server is False:
        for cmd, reason in SHARED_MODE_COMMANDS:
            _record_missing_cmd(cmd, reason, blocking=True)
    elif dedicated_server is None:
        for cmd, reason in SHARED_MODE_COMMANDS:
            _record_missing_cmd(cmd, f"{reason} — requis si machine non dédiée", blocking=False)

    # 7. Dépendances liées au mode d'exécution et à linger
    if execution_mode == "systemd":
        _record_missing_cmd("systemctl", "planification systemd --user (.service + .timer)", blocking=True)
        if enable_linger:
            _record_missing_cmd("loginctl", "activation de 'loginctl enable-linger'", blocking=True)
        elif enable_linger is None:
            _record_missing_cmd("loginctl", "activation optionnelle de linger", blocking=False)
    elif execution_mode == "cron":
        _record_missing_cmd("crontab", "planification cron utilisateur", blocking=True)
    elif execution_mode is None:
        if not _find_executable("systemctl") and not _find_executable("crontab"):
            warnings.append(
                "Ni 'systemctl' ni 'crontab' n'est disponible : seul le mode 'manual' pourra être utilisé."
            )

    # 8. Dépendances liées aux extensions sélectionnées (validées si connues)
    valid_exts = [
        e.strip().lower()
        for e in (extensions or ())
        if e and e.strip().lower() in EXTENSION_COMMANDS
    ]
    for ext in valid_exts:
        for cmd, reason in EXTENSION_COMMANDS[ext]:
            _record_missing_cmd(cmd, f"extension '{ext}' — {reason}", blocking=True)

    # Certificats CA TLS (requis pour appels HTTPS de themeteo-telemetry)
    if "ssl" not in [m.split()[0] for m in missing_stdlib]:
        try:
            import ssl as _ssl
            verify_paths = _ssl.get_default_verify_paths()
            has_ca = bool(
                (verify_paths.cafile and Path(verify_paths.cafile).is_file())
                or (verify_paths.capath and Path(verify_paths.capath).is_dir())
            )
            if not has_ca:
                msg = "Aucun magasin de certificats CA TLS détecté (requis pour les appels HTTPS)."
                if "themeteo-telemetry" in valid_exts:
                    missing.append(msg)
                else:
                    warnings.append(msg)
        except Exception:
            pass

    # 9. Outils recommandés pour themeteoctl (en mode fixe ou non encore décidé)
    if mode != "portable":
        _record_missing_cmd("git", "recommandé pour 'themeteoctl update' et le suivi de commit", blocking=False)
        _record_missing_cmd("tail", "recommandé pour 'themeteoctl logs -f'", blocking=False)
        if execution_mode in ("systemd", None):
            _record_missing_cmd("journalctl", "recommandé pour 'themeteoctl logs'", blocking=False)

    # 10. Fichiers sources du dépôt nécessaires pour générer les conteneurs short/long et le démon
    missing.extend(_check_repo_sources(Path(repo_root).resolve(), mode=mode, extensions=valid_exts))

    return {
        "ok": len(missing) == 0,
        "missing": missing,
        "warnings": warnings,
        "engine": resolved_engine,
        "install_hints": _build_install_hints(missing_cmds),
    }


def format_prerequisites_report(report: Dict[str, Any], phase: str = "initial") -> str:
    """Formate le résultat du garde-fou de prérequis."""
    lines: List[str] = []
    if report["ok"]:
        engine_lbl = report.get("engine") or "inconnu"
        label = "Vérification des prérequis OK" if phase == "initial" else "Vérification finale des prérequis OK"
        lines.append(f"✅ {label} (moteur OCI : {engine_lbl}).")
        if report["warnings"]:
            lines.append("⚠️  Avertissements (non bloquants) :")
            for w in report["warnings"]:
                lines.append(f"  • {w}")
        return "\n".join(lines)

    lines.append("=" * 72)
    lines.append("❌ Garde-fou prérequis : programmes / bibliothèques / fichiers manquants")
    lines.append("=" * 72)
    for item in report["missing"]:
        lines.append(f"  • {item}")
    if report["warnings"]:
        lines.append("\n⚠️  Avertissements supplémentaires :")
        for w in report["warnings"]:
            lines.append(f"  • {w}")
    if report["install_hints"]:
        lines.append("\n💡 Installation rapide des paquets système manquants :")
        for hint in report["install_hints"]:
            lines.append(f"  {hint}")
    lines.append(
        "\nℹ️  Note : les bibliothèques métier du pipeline (gcc, eccodes, libaec, numpy, numba, ...) "
        "sont installées automatiquement dans les conteneurs OCI lors du build."
    )
    lines.append("=" * 72)
    return "\n".join(lines)


def _chmod_exec(path: Path) -> None:
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _copy_exec_lf(src: Path, dst: Path) -> None:
    """Copie un script exécutable en normalisant les fins de ligne en LF (compatibilité Linux/WSL)."""
    data = src.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    dst.write_bytes(data)
    _chmod_exec(dst)


def _chmod_secret(path: Path) -> None:
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def parse_env_file(env_path: Path) -> Dict[str, str]:
    """Parse un fichier .env simple (KEY=VALUE) sans dépendances externes."""
    values: Dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _escape_env_value(val: str) -> str:
    val = str(val)
    if any(ch in val for ch in (' ', '\t', '"', "'", '#', '$', '`')):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return val


def render_env_file(upload_provider: str, env_values: Dict[str, str]) -> str:
    lines = [
        "# Configuration générée par TheMeteo install.py",
        "# Ne pas committer ce fichier (permissions 0600).",
        f"UPLOAD_PROVIDER={upload_provider}",
    ]
    ordered_keys = [spec[0] for spec in PROVIDER_ENV_SPECS.get(upload_provider, ())]
    if "METEOFRANCE_API_KEY" not in ordered_keys:
        ordered_keys.append("METEOFRANCE_API_KEY")

    for k in ordered_keys:
        if k in env_values and env_values[k] != "":
            lines.append(f"{k}={_escape_env_value(env_values[k])}")

    for k in sorted(env_values.keys()):
        if k == "UPLOAD_PROVIDER" or k in ordered_keys:
            continue
        if env_values[k] != "":
            lines.append(f"{k}={_escape_env_value(env_values[k])}")
    return "\n".join(lines) + "\n"


def get_allowed_extensions(mode: str, execution_mode: str, upload_provider: str) -> List[str]:
    """Retourne les extensions autorisées selon le mode, l'exécution et le fournisseur d'upload."""
    if mode != "fixed" or execution_mode not in ("systemd", "cron"):
        return []
    allowed = ["frequencyconf", "themeteo-rtcwake"]
    if upload_provider == "cloudflare":
        allowed.append("themeteo-telemetry")
    return allowed


def validate_install_options(
    mode: str,
    execution_mode: str,
    upload_provider: str,
    extensions: Sequence[str],
    enable_linger: bool,
) -> Dict[str, Any]:
    """Valide toutes les règles métier de l'installation et retourne les valeurs normalisées."""
    norm_mode = (mode or "").strip().lower()
    if norm_mode not in ("fixed", "portable"):
        raise ValueError(f"Mode d'installation invalide : {mode!r} (attendu 'fixed' ou 'portable').")

    norm_exec = (execution_mode or "").strip().lower()
    if norm_exec not in ("manual", "systemd", "cron"):
        raise ValueError(f"Mode d'exécution invalide : {execution_mode!r} (attendu 'manual', 'systemd' ou 'cron').")

    if norm_mode == "portable" and norm_exec != "manual":
        raise ValueError("Le mode portable impose une exécution manuelle ('manual').")

    norm_provider = normalize_upload_provider(upload_provider)

    cleaned_exts: List[str] = []
    for ext in extensions:
        e = ext.strip().lower()
        if not e:
            continue
        if e not in ALL_EXTENSIONS:
            raise ValueError(
                f"Extension inconnue : {e!r}. Choix valides : {', '.join(ALL_EXTENSIONS)}"
            )
        if e not in cleaned_exts:
            cleaned_exts.append(e)

    if cleaned_exts:
        if norm_mode != "fixed" or norm_exec not in ("systemd", "cron"):
            raise ValueError(
                "Les extensions ne sont autorisées qu'en installation fixe avec exécution automatique (systemd ou cron)."
            )
        if "themeteo-telemetry" in cleaned_exts and norm_provider != "cloudflare":
            raise ValueError(
                "L'extension 'themeteo-telemetry' est réservée au fournisseur d'upload 'cloudflare'."
            )

    norm_linger = bool(enable_linger and norm_mode == "fixed" and norm_exec == "systemd")

    return {
        "mode": norm_mode,
        "execution_mode": norm_exec,
        "upload_provider": norm_provider,
        "extensions": cleaned_exts,
        "enable_linger": norm_linger,
    }


def _cron_schedule_lines(daemon_cmd: str) -> List[str]:
    """Regroupe les 16 fenêtres UTC en lignes cron propres et lisibles."""
    by_minute: Dict[int, List[int]] = {}
    for slot in SCHEDULE_UTC_SLOTS:
        hh_s, mm_s = slot.split(":")
        hh, mm = int(hh_s), int(mm_s)
        by_minute.setdefault(mm, []).append(hh)
    lines: List[str] = []
    for mm in sorted(by_minute.keys()):
        hours_csv = ",".join(str(h) for h in sorted(set(by_minute[mm])))
        lines.append(f"{mm:02d} {hours_csv} * * * {daemon_cmd}")
    return lines


def render_systemd_service(install_dir: Path, dedicated_server: bool) -> str:
    daemon_py = install_dir / "themeteo_daemon.py"
    lines = [
        "[Unit]",
        "Description=TheMeteo Pipeline Host Daemon (short -> long containers)",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        f"WorkingDirectory={install_dir}",
        f"ExecStart={shlex.quote(sys.executable)} {shlex.quote(str(daemon_py))} --watch-until-run",
        "TimeoutStartSec=7200",
        "KillMode=mixed",
        "StandardOutput=journal",
        "StandardError=journal",
    ]
    if not dedicated_server:
        lines.extend([
            "Nice=19",
            "IOSchedulingClass=idle",
            "CPUSchedulingPolicy=idle",
        ])
    lines.extend([
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])
    return "\n".join(lines)


def render_systemd_timer() -> str:
    lines = [
        "[Unit]",
        "Description=TheMeteo UTC Run Windows Timer (16 slots/day)",
        "",
        "[Timer]",
    ]
    for slot in SCHEDULE_UTC_SLOTS:
        lines.append(f"OnCalendar=*-*-* {slot}:00 UTC")
    lines.extend([
        "Persistent=true",
        "AccuracySec=1min",
        "Unit=themeteo.service",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])
    return "\n".join(lines)


def render_cron_block(install_dir: Path) -> str:
    daemon_py = install_dir / "themeteo_daemon.py"
    log_file = install_dir / "state" / "cron.log"
    daemon_cmd = (
        f"{shlex.quote(sys.executable)} {shlex.quote(str(daemon_py))} --watch-until-run "
        f">> {shlex.quote(str(log_file))} 2>&1"
    )
    lines = [
        CRON_BEGIN_MARKER,
        "CRON_TZ=UTC",
    ]
    lines.extend(_cron_schedule_lines(daemon_cmd))
    lines.append(CRON_END_MARKER)
    return "\n".join(lines) + "\n"


def _render_run_sh(portable: bool, install_dir: Path) -> str:
    if portable:
        header = 'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\nDAEMON="${SCRIPT_DIR}/themeteo_daemon.py"\n'
    else:
        header = f'SCRIPT_DIR="{install_dir}"\nDAEMON="${{SCRIPT_DIR}}/themeteo_daemon.py"\n'
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n\n"
        f"{header}"
        "if [[ $# -eq 0 ]]; then\n"
        '    exec python3 "${DAEMON}" --run-now\n'
        "fi\n"
        'exec python3 "${DAEMON}" "$@"\n'
    )


def _render_uninstall_sh(
    install_dir: Path,
    execution_mode: str,
    ctl_link: Optional[Path] = None,
) -> str:
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        f'INSTALL_DIR="{install_dir}"',
        'REMOVE_FILES=0',
        'if [[ "${1:-}" == "--purge" ]]; then REMOVE_FILES=1; fi',
        "",
    ]
    if execution_mode == "systemd":
        lines.extend([
            '_UID="$(id -u)"',
            'if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$_UID" ]; then',
            '    export XDG_RUNTIME_DIR="/run/user/$_UID"',
            'fi',
            'if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "/run/user/$_UID/bus" ]; then',
            '    export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$_UID/bus"',
            'fi',
            "if command -v systemctl >/dev/null 2>&1; then",
            "    systemctl --user disable --now themeteo.timer 2>/dev/null || true",
            "    systemctl --user stop themeteo.service 2>/dev/null || true",
            "fi",
            'rm -f "${HOME}/.config/systemd/user/themeteo.service" "${HOME}/.config/systemd/user/themeteo.timer" \\',
            '    "${HOME}/.config/systemd/user/default.target.wants/themeteo.service" \\',
            '    "${HOME}/.config/systemd/user/timers.target.wants/themeteo.timer"',
            "if command -v systemctl >/dev/null 2>&1; then",
            "    systemctl --user daemon-reload 2>/dev/null || true",
            "    systemctl --user reset-failed 2>/dev/null || true",
            "fi",
            'echo "✓ Unités systemd --user TheMeteo supprimées."',
            "",
        ])
    elif execution_mode == "cron":
        lines.extend([
            "if command -v crontab >/dev/null 2>&1; then",
            "    TMP_CRON=$(mktemp)",
            "    if crontab -l 2>/dev/null > \"${TMP_CRON}\"; then",
            f"        sed -i '/{CRON_BEGIN_MARKER}/,/{CRON_END_MARKER}/d' \"${{TMP_CRON}}\"",
            '        crontab "${TMP_CRON}"',
            "    fi",
            '    rm -f "${TMP_CRON}"',
            '    echo "✓ Bloc cron TheMeteo supprimé."',
            "fi",
            "",
        ])
    if ctl_link is not None:
        target = install_dir / "themeteoctl"
        lines.extend([
            f'CTL_LINK="{ctl_link}"',
            f'CTL_TARGET="{target}"',
            'if [[ -L "${CTL_LINK}" ]] && [[ "$(readlink -f "${CTL_LINK}")" == "$(readlink -f "${CTL_TARGET}")" ]]; then',
            '    rm -f "${CTL_LINK}"',
            '    echo "✓ Lien supprimé : ${CTL_LINK}"',
            "fi",
            "",
        ])
    lines.extend([
        'if [[ "${REMOVE_FILES}" -eq 1 ]]; then',
        '    rm -rf "${INSTALL_DIR}"',
        '    echo "✓ Dossier supprimé : ${INSTALL_DIR}"',
        "else",
        '    echo "ℹ️  Les fichiers restent dans ${INSTALL_DIR} (relancez avec --purge pour tout supprimer)."',
        "fi",
        "",
    ])
    return "\n".join(lines)


def _render_install_readme(
    install_dir: Path,
    mode: str,
    execution_mode: str,
    upload_provider: str,
    extensions: Sequence[str],
    dedicated_server: bool,
    engine: str,
) -> str:
    ext_txt = ", ".join(extensions) if extensions else "aucune"
    ded_txt = "oui (priorité normale)" if dedicated_server else "non (nice 19, ionice idle, SCHED_IDLE ; toute la machine reste accessible)"
    if mode == "fixed":
        commands_block = """```bash
# Tableau de bord étendu (service, conteneurs, runs météo, extensions présentes)
themeteoctl status
themeteoctl status --json

# Paramètres, ressources et extensions installées
themeteoctl info
themeteoctl info --json

# Logs (TheMeteo et/ou extensions)
themeteoctl logs -f
themeteoctl logs -f --source all
themeteoctl logs --source frequencyconf
themeteoctl logs --source rtcwake
themeteoctl logs --source telemetry

# Lancement forcé / immédiat (short -> long)
themeteoctl run --force
themeteoctl run --only short --no-upload

# Contrôle des services (TheMeteo et extensions)
themeteoctl restart --target themeteo
themeteoctl restart --target all

# Puissance CPU & interdiction de veille (si frequencyconf installée)
themeteoctl boost 2h
themeteoctl power set 65W 30m
themeteoctl power restore

# Configuration & secrets (.env en 0600, valeurs masquées)
themeteoctl config show
themeteoctl config set dedicated_server=true
themeteoctl config env --set R2_BUCKET_NAME=mon-bucket

# Mise à jour depuis GitHub & reconstruction
themeteoctl update --check
themeteoctl update
themeteoctl rebuild

# Désinstallation
themeteoctl uninstall
themeteoctl uninstall --with-extensions --purge
```"""
    else:
        commands_block = """*Mode portable : `themeteoctl` n'est pas installé (pilotage manuel uniquement).*

```bash
# Diagnostic démon + limites effectives
./run.sh --info

# État courant et dernier verrou
./run.sh --status

# Sonde amont uniquement
./run.sh --probe-only

# Exécution manuelle complète (short -> long)
./run.sh --run-now

# Test sans upload
./run.sh --run-now --no-upload --force

# Désinstallation
./uninstall.sh --purge
```"""
    return f"""# Installation TheMeteo

- **Dossier** : `{install_dir}`
- **Mode** : `{mode}` (`{'chemins relatifs' if mode == 'portable' else 'chemins absolus'}`)
- **Exécution** : `{execution_mode}`
- **Fournisseur d'upload** : `{upload_provider}` ({UPLOAD_PROVIDER_LABELS[upload_provider]})
- **Moteur OCI** : `{engine}`
- **Serveur dédié** : {ded_txt}
- **Extensions** : {ext_txt}

## Conteneurs installés (séquencés `short` -> `long`)

1. `themeteo-short:latest` — `arpege`, `arome`, `ifs-short`
2. `themeteo-long:latest` — `ifs-medium`, `aifs`

## Commandes utiles

{commands_block}

## Fenêtres de vérification UTC (16 créneaux/jour)

`{", ".join(SCHEDULE_UTC_SLOTS)}`

## Sécurité

Le fichier `.env` est créé en permissions `0600` et contient vos identifiants d'upload.
"""


def _is_systemd_bus_unavailable(stderr_text: str) -> bool:
    low = (stderr_text or "").lower()
    markers = (
        "failed to connect to bus",
        "no medium found",
        "system has not been booted with systemd",
        "failed to get d-bus connection",
        "cannot autolaunch d-bus",
        "transport endpoint is not connected",
    )
    return any(m in low for m in markers)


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


_SYSTEMD_CMD_TIMEOUT = 30
_CRON_CMD_TIMEOUT = 15


def _install_systemd_units(
    service_src: Path,
    timer_src: Path,
    enable_linger: bool,
) -> List[str]:
    warnings: List[str] = []
    user_name = os.environ.get("USER") or getpass.getuser()
    user_systemd_dir = Path.home() / ".config" / "systemd" / "user"
    user_systemd_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(service_src, user_systemd_dir / "themeteo.service")
    shutil.copy2(timer_src, user_systemd_dir / "themeteo.timer")

    # Tenter loginctl enable-linger en premier (sur systemd, peut créer /run/user/<uid>)
    if enable_linger:
        if not shutil.which("loginctl"):
            warnings.append(
                f"Commande 'loginctl' introuvable : impossible d'activer linger (exécutez manuellement : sudo loginctl enable-linger {user_name})."
            )
        else:
            try:
                linger_res = subprocess.run(
                    ["loginctl", "enable-linger", user_name],
                    capture_output=True,
                    text=True,
                    timeout=_SYSTEMD_CMD_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                warnings.append(
                    f"Délai dépassé ({_SYSTEMD_CMD_TIMEOUT}s) lors de 'loginctl enable-linger {user_name}'. "
                    f"Exécutez manuellement : sudo loginctl enable-linger {user_name}"
                )
            else:
                if linger_res.returncode != 0:
                    detail = (linger_res.stderr or linger_res.stdout or "").strip()
                    warnings.append(
                        f"Impossible d'activer 'loginctl enable-linger {user_name}'"
                        + (f" ({detail})" if detail else "")
                        + f". Exécutez manuellement : sudo loginctl enable-linger {user_name}"
                    )

    if not shutil.which("systemctl"):
        warnings.append(
            "Commande 'systemctl' introuvable : unités copiées dans "
            f"{user_systemd_dir}, activez-les manuellement sur une session systemd."
        )
        return warnings

    sd_env = _systemd_user_env()
    manual_hint = (
        f"systemctl --user daemon-reload && systemctl --user enable --now themeteo.timer"
    )
    try:
        reload_res = subprocess.run(
            ["systemctl", "--user", "daemon-reload"],
            capture_output=True,
            text=True,
            env=sd_env,
            timeout=_SYSTEMD_CMD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        warnings.append(
            f"Délai dépassé ({_SYSTEMD_CMD_TIMEOUT}s) lors de 'systemctl --user daemon-reload'. "
            f"Les unités ont bien été copiées dans {user_systemd_dir}. "
            f"Activez-les manuellement avec : {manual_hint}"
        )
        return warnings
    if reload_res.returncode != 0:
        err = (reload_res.stderr or reload_res.stdout or "").strip()
        if _is_systemd_bus_unavailable(err):
            warnings.append(
                f"Session systemd --user indisponible ({err}). "
                f"Les unités ont bien été copiées dans {user_systemd_dir}. "
                f"Activez-les depuis une session utilisateur systemd avec : {manual_hint}"
            )
            return warnings
        raise RuntimeError(f"Échec de 'systemctl --user daemon-reload' : {err}")

    try:
        enable_res = subprocess.run(
            ["systemctl", "--user", "enable", "--now", "themeteo.timer"],
            capture_output=True,
            text=True,
            env=sd_env,
            timeout=_SYSTEMD_CMD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        warnings.append(
            f"Délai dépassé ({_SYSTEMD_CMD_TIMEOUT}s) lors de 'systemctl --user enable --now themeteo.timer'. "
            f"Exécutez manuellement : {manual_hint}"
        )
        return warnings
    if enable_res.returncode != 0:
        err = (enable_res.stderr or enable_res.stdout or "").strip()
        if _is_systemd_bus_unavailable(err):
            warnings.append(
                f"Session systemd --user indisponible lors de l'activation du timer ({err}). "
                f"Exécutez plus tard : {manual_hint}"
            )
            return warnings
        raise RuntimeError(f"Échec de 'systemctl --user enable --now themeteo.timer' : {err}")

    try:
        subprocess.run(
            ["systemctl", "--user", "reset-failed", "themeteo.service"],
            capture_output=True,
            text=True,
            env=sd_env,
            timeout=_SYSTEMD_CMD_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass

    return warnings


def _install_cron_block(cron_block: str) -> List[str]:
    if not shutil.which("crontab"):
        return [
            "Commande 'crontab' introuvable : le bloc cron a été écrit dans cron/themeteo.cron "
            "mais n'a pas pu être chargé automatiquement."
        ]

    existing = ""
    try:
        res = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            text=True,
            timeout=_CRON_CMD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return [
            f"Délai dépassé ({_CRON_CMD_TIMEOUT}s) lors de 'crontab -l' : "
            "le bloc cron a été écrit dans cron/themeteo.cron mais n'a pas pu être chargé."
        ]
    if res.returncode == 0:
        existing = res.stdout

    kept_lines: List[str] = []
    in_block = False
    for line in existing.splitlines():
        stripped = line.strip()
        if stripped == CRON_BEGIN_MARKER:
            in_block = True
            continue
        if stripped == CRON_END_MARKER:
            in_block = False
            continue
        if not in_block:
            kept_lines.append(line)

    new_content = "\n".join(kept_lines).rstrip()
    if new_content:
        new_content += "\n\n"
    new_content += cron_block

    try:
        proc = subprocess.run(
            ["crontab", "-"],
            input=new_content,
            text=True,
            capture_output=True,
            timeout=_CRON_CMD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return [
            f"Délai dépassé ({_CRON_CMD_TIMEOUT}s) lors de l'installation de crontab : "
            "chargez manuellement cron/themeteo.cron."
        ]
    if proc.returncode != 0:
        raise RuntimeError(f"Échec installation crontab : {proc.stderr.strip()}")
    return []


def _sudo_prefix() -> List[str]:
    return ["sudo"] if sys.stdin.isatty() else ["sudo", "-n"]


def _run_sudo(args: Sequence[str]) -> Tuple[bool, str]:
    if not shutil.which("sudo"):
        return False, "Commande 'sudo' introuvable."
    cmd_ni = ["sudo", "-n"] + list(args)
    try:
        res = subprocess.run(
            cmd_ni,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_SYSTEMD_CMD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, f"Délai dépassé ({_SYSTEMD_CMD_TIMEOUT}s) pour 'sudo {' '.join(args)}'."

    if res.returncode == 0:
        return True, (res.stdout or "").strip()

    err = (res.stderr or res.stdout or f"code {res.returncode}").strip()
    needs_auth = any(
        needle in err.lower()
        for needle in ("password is required", "a password", "mot de passe", "terminal is required")
    )
    if needs_auth and sys.stdin.isatty():
        auth_res = subprocess.run(["sudo", "-v"])
        if auth_res.returncode != 0:
            return False, "Authentification sudo annulée ou refusée."
        try:
            res_retry = subprocess.run(
                cmd_ni,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_SYSTEMD_CMD_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return False, f"Délai dépassé ({_SYSTEMD_CMD_TIMEOUT}s) pour 'sudo {' '.join(args)}'."
        if res_retry.returncode == 0:
            return True, (res_retry.stdout or "").strip()
        return False, (res_retry.stderr or res_retry.stdout or f"code {res_retry.returncode}").strip()

    return False, err


def _install_sudoers_rule(sudoers_path: str, rule_line: str, warnings: List[str]) -> None:
    visudo_bin = shutil.which("visudo") or ("/usr/sbin/visudo" if Path("/usr/sbin/visudo").is_file() else None)
    if not visudo_bin:
        warnings.append(
            f"Commande 'visudo' introuvable : règle sudoers {sudoers_path} non installée."
        )
        return
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".themeteo-sudoers.")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(rule_line.rstrip("\n") + "\n")
        ok_chk, err_chk = _run_sudo([visudo_bin, "-cf", tmp_name])
        if not ok_chk:
            warnings.append(
                f"Impossible de valider/installer {sudoers_path} ({err_chk}). "
                f"Ajoutez manuellement la règle : {rule_line}"
            )
            return
        ok_inst, err_inst = _run_sudo(["install", "-m", "0440", "-o", "root", "-g", "root", tmp_name, sudoers_path])
        if not ok_inst:
            warnings.append(
                f"Impossible d'installer {sudoers_path} ({err_inst}). "
                f"Ajoutez manuellement la règle : {rule_line}"
            )
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def _restart_user_service(unit_name: str, enable_linger: bool = False) -> List[str]:
    warnings: List[str] = []
    user_name = os.environ.get("USER") or getpass.getuser()
    if enable_linger and shutil.which("loginctl"):
        try:
            linger_res = subprocess.run(
                ["loginctl", "enable-linger", user_name],
                capture_output=True,
                text=True,
                timeout=_SYSTEMD_CMD_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            warnings.append(
                f"Délai dépassé ({_SYSTEMD_CMD_TIMEOUT}s) lors de 'loginctl enable-linger {user_name}'. "
                f"Exécutez manuellement : sudo loginctl enable-linger {user_name}"
            )
        else:
            if linger_res.returncode != 0:
                detail = (linger_res.stderr or linger_res.stdout or "").strip()
                warnings.append(
                    f"Impossible d'activer 'loginctl enable-linger {user_name}'"
                    + (f" ({detail})" if detail else "")
                    + f". Exécutez manuellement : sudo loginctl enable-linger {user_name}"
                )
    if not shutil.which("systemctl"):
        warnings.append(
            f"Commande 'systemctl' introuvable : activez {unit_name} manuellement."
        )
        return warnings

    sd_env = _systemd_user_env()
    manual_hint = f"systemctl --user daemon-reload && systemctl --user enable --now {unit_name}"
    for sd_args in (["daemon-reload"], ["enable", unit_name], ["restart", unit_name]):
        try:
            res = subprocess.run(
                ["systemctl", "--user"] + sd_args,
                capture_output=True,
                text=True,
                env=sd_env,
                timeout=_SYSTEMD_CMD_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            warnings.append(
                f"Délai dépassé ({_SYSTEMD_CMD_TIMEOUT}s) lors de 'systemctl --user {' '.join(sd_args)}' "
                f"pour {unit_name}. Activez-le manuellement avec : {manual_hint}"
            )
            return warnings
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            if _is_systemd_bus_unavailable(err):
                warnings.append(
                    f"Session systemd --user indisponible pour {unit_name} ({err}). "
                    f"Activez-le plus tard avec : {manual_hint}"
                )
                return warnings
            warnings.append(f"Échec de 'systemctl --user {' '.join(sd_args)}' : {err}")
            return warnings
    return warnings


def deploy_extension(
    repo_root: Path,
    ext: str,
    state_dir: Optional[Path] = None,
    enable_linger: bool = False,
) -> List[str]:
    """Déploie nativement une extension TheMeteo (100% Python stdlib)."""
    repo_root = Path(repo_root).resolve()
    ext_dir = repo_root / "extensions" / ext
    if not ext_dir.is_dir():
        raise FileNotFoundError(f"Dossier d'extension introuvable : {ext_dir}")

    warnings: List[str] = []
    user_name = os.environ.get("USER") or getpass.getuser()
    user_systemd_dir = Path.home() / ".config" / "systemd" / "user"
    python_bin = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
    print(f"🧩 Déploiement de l'extension '{ext}' ({ext_dir})...", flush=True)

    if ext == "frequencyconf":
        daemon_py = ext_dir / "cpu_freq_daemon.py"
        if daemon_py.is_file():
            _chmod_exec(daemon_py)
        legacy_cli = Path("/usr/local/bin/frequencyconf")
        if legacy_cli.is_symlink():
            ok_rm, err_rm = _run_sudo(["rm", "-f", str(legacy_cli)])
            if not ok_rm:
                warnings.append(f"Impossible de supprimer l'ancien lien {legacy_cli} ({err_rm}).")

        unit_content = (
            "[Unit]\n"
            "Description=CPU Frequency Governor Daemon (Plages Horaires — TheMeteo Acoustique)\n"
            "After=multi-user.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            "User=root\n"
            "Group=root\n"
            f"ExecStart={python_bin} {daemon_py}\n"
            "Restart=always\n"
            "RestartSec=10\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".cpu-frequency.", suffix=".service")
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                fh.write(unit_content)
            ok_inst, err_inst = _run_sudo(
                ["install", "-m", "0644", tmp_name, "/etc/systemd/system/cpu-frequency.service"]
            )
            if not ok_inst:
                warnings.append(
                    f"Impossible d'installer /etc/systemd/system/cpu-frequency.service ({err_inst}). "
                    f"Installez-le manuellement avec sudo puis activez cpu-frequency.service."
                )
            else:
                for sd_cmd in (
                    ["systemctl", "daemon-reload"],
                    ["systemctl", "enable", "cpu-frequency.service"],
                    ["systemctl", "restart", "cpu-frequency.service"],
                ):
                    ok_sd, err_sd = _run_sudo(sd_cmd)
                    if not ok_sd:
                        warnings.append(f"Échec de 'sudo {' '.join(sd_cmd)}' ({err_sd}).")
                        break
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        return warnings

    if ext == "themeteo-rtcwake":
        daemon_py = ext_dir / "rtcwake_daemon.py"
        if daemon_py.is_file():
            _chmod_exec(daemon_py)
        legacy_cli = Path("/usr/local/bin/themeteo-rtcwake")
        if legacy_cli.is_symlink():
            ok_rm, err_rm = _run_sudo(["rm", "-f", str(legacy_cli)])
            if not ok_rm:
                warnings.append(f"Impossible de supprimer l'ancien lien {legacy_cli} ({err_rm}).")

        env_lines = ['Environment="PYTHONUNBUFFERED=1"']
        if state_dir is not None:
            env_lines.append(f'Environment="THEMETEO_STATE_PATH={Path(state_dir).resolve() / ".pipeline_state.json"}"')
        unit_content = (
            "[Unit]\n"
            "Description=TheMeteo RTCWake — Gestionnaire de Veille et Réveil Prédictif (Mode Bureautique & Chambre)\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"WorkingDirectory={ext_dir}\n"
            f"ExecStart={python_bin} {daemon_py}\n"
            "Restart=always\n"
            "RestartSec=10\n"
            + "\n".join(env_lines)
            + "\n\n[Install]\n"
            "WantedBy=default.target\n"
        )
        user_systemd_dir.mkdir(parents=True, exist_ok=True)
        (user_systemd_dir / "themeteo-rtcwake.service").write_text(unit_content, encoding="utf-8")

        sudoers_file = "/etc/sudoers.d/themeteo-rtcwake"
        if not Path(sudoers_file).exists():
            rule = f"{user_name} ALL=(ALL) NOPASSWD: /usr/sbin/rtcwake, /usr/bin/rtcwake"
            _install_sudoers_rule(sudoers_file, rule, warnings)

        warnings.extend(_restart_user_service("themeteo-rtcwake.service", enable_linger=enable_linger))
        return warnings

    if ext == "themeteo-telemetry":
        for name in ("telemetry_daemon.py", "themeteo-telemetry"):
            fpath = ext_dir / name
            if fpath.is_file():
                _chmod_exec(fpath)

        conf_path = ext_dir / "telemetry.conf"
        conf_example = ext_dir / "telemetry.conf.example"
        if not conf_path.exists() and conf_example.is_file():
            conf_text = conf_example.read_text(encoding="utf-8")
            if state_dir is not None:
                conf_text = conf_text.replace(
                    "/home/matth/Documents/TheMeteo/TheMeteoBackend/data",
                    str(Path(state_dir).resolve()),
                )
                conf_text = conf_text.replace(
                    "/home/matth/Documents/TheMeteo/core/data",
                    str(Path(state_dir).resolve()),
                )
            conf_text = conf_text.replace(
                "/home/matth/Documents/TheMeteo/extensions/themeteo-rtcwake/status.json",
                str(repo_root / "extensions" / "themeteo-rtcwake" / "status.json"),
            )
            conf_text = conf_text.replace(
                "/home/matth/Documents/TheMeteo/themeteo-rtcwake/status.json",
                str(repo_root / "extensions" / "themeteo-rtcwake" / "status.json"),
            )
            conf_text = conf_text.replace(
                "/home/matth/Documents/TheMeteo/extensions/frequencyconf/status.json",
                str(repo_root / "extensions" / "frequencyconf" / "status.json"),
            )
            conf_text = conf_text.replace(
                "/home/matth/Documents/TheMeteo/frequencyconf/status.json",
                str(repo_root / "extensions" / "frequencyconf" / "status.json"),
            )
            conf_path.write_text(conf_text, encoding="utf-8")
            _chmod_secret(conf_path)

        env_lines = ['Environment="PYTHONUNBUFFERED=1"']
        if state_dir is not None:
            env_lines.append(f'Environment="THEMETEO_DATA_DIR={Path(state_dir).resolve()}"')
        daemon_py = ext_dir / "telemetry_daemon.py"
        unit_content = (
            "[Unit]\n"
            "Description=TheMeteo Telemetry — Agent de supervision distante (Cloudflare Worker + D1)\n"
            "After=network-online.target\n"
            "Wants=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"WorkingDirectory={ext_dir}\n"
            f"ExecStart={python_bin} {daemon_py}\n"
            "Restart=always\n"
            "RestartSec=15\n"
            "SuccessExitStatus=0 143 SIGTERM\n"
            + "\n".join(env_lines)
            + "\n\n[Install]\n"
            "WantedBy=default.target\n"
        )
        user_systemd_dir.mkdir(parents=True, exist_ok=True)
        (user_systemd_dir / "themeteo-telemetry.service").write_text(unit_content, encoding="utf-8")

        cli_bin = ext_dir / "themeteo-telemetry"
        if Path("/usr/local/bin").is_dir() and cli_bin.is_file():
            ok_ln, err_ln = _run_sudo(["ln", "-sf", str(cli_bin), "/usr/local/bin/themeteo-telemetry"])
            if not ok_ln:
                warnings.append(
                    f"Impossible de créer /usr/local/bin/themeteo-telemetry ({err_ln}). "
                    f"Utilisez 'themeteoctl telemetry push' ou {cli_bin}."
                )

        rule = (
            f"{user_name} ALL=(ALL) NOPASSWD: /usr/bin/systemctl reboot, /bin/systemctl reboot, "
            "/usr/sbin/reboot, /sbin/reboot, /usr/bin/systemctl restart cpu-frequency.service"
        )
        _install_sudoers_rule("/etc/sudoers.d/themeteo-telemetry", rule, warnings)

        warnings.extend(_restart_user_service("themeteo-telemetry.service", enable_linger=enable_linger))
        return warnings

    raise ValueError(f"Extension inconnue : {ext!r}")


def _run_extensions(
    repo_root: Path,
    extensions: Sequence[str],
    state_dir: Optional[Path] = None,
    enable_linger: bool = False,
) -> List[str]:
    all_warnings: List[str] = []
    for ext in extensions:
        all_warnings.extend(
            deploy_extension(
                repo_root=repo_root,
                ext=ext,
                state_dir=state_dir,
                enable_linger=enable_linger,
            )
        )
    return all_warnings


def _prompt_choice(title: str, options: Sequence[Tuple[str, str]], default_key: str) -> str:
    print(f"\n{title}")
    keys = [k for k, _ in options]
    for idx, (k, desc) in enumerate(options, start=1):
        marker = " (défaut)" if k == default_key else ""
        print(f"  {idx}) {k:<12} — {desc}{marker}")
    while True:
        raw = input(f"Choix [{default_key}] : ").strip().lower()
        if not raw:
            return default_key
        if raw in keys:
            return raw
        if raw.isdigit() and 1 <= int(raw) <= len(keys):
            return keys[int(raw) - 1]
        print(f"  ⚠️ Choix invalide : {raw!r}. Réessayez.")


def _prompt_yes_no(prompt: str, default: bool = False) -> bool:
    suffix = "[O/n]" if default else "[o/N]"
    raw = input(f"{prompt} {suffix} : ").strip().lower()
    if not raw:
        return default
    return raw in ("o", "oui", "y", "yes", "1", "true")


def _prompt_credentials(
    upload_provider: str,
    preloaded: Dict[str, str],
    include_meteofrance: bool = True,
) -> Dict[str, str]:
    env_values = dict(preloaded)
    specs = PROVIDER_ENV_SPECS.get(upload_provider, [])
    if specs:
        print(f"\nIdentifiants pour {UPLOAD_PROVIDER_LABELS[upload_provider]} (laisser vide pour conserver/ignorer) :")
    for key, label, is_secret, default in specs:
        existing = env_values.get(key, "")
        hint = " (déjà défini)" if existing else (f" [{default}]" if default else "")
        prompt_text = f"  • {label} ({key}){hint} : "
        if is_secret:
            entered = getpass.getpass(prompt_text) if sys.stdin.isatty() else input(prompt_text)
        else:
            entered = input(prompt_text)
        entered = entered.strip()
        if entered:
            env_values[key] = entered
        elif not existing and default:
            env_values[key] = default

    if include_meteofrance:
        mf_existing = env_values.get("METEOFRANCE_API_KEY", "")
        mf_hint = " (déjà défini)" if mf_existing else " (optionnel — PE-AROME WCS)"
        mf_prompt = f"  • Clé API Météo-France (METEOFRANCE_API_KEY){mf_hint} : "
        mf_val = (getpass.getpass(mf_prompt) if sys.stdin.isatty() else input(mf_prompt)).strip()
        if mf_val:
            env_values["METEOFRANCE_API_KEY"] = mf_val

    return env_values


_PLACEHOLDER_PREFIXES = (
    "votre_",
    "your_",
    "change_me",
    "changeme",
    "replace_",
    "todo",
    "xxx",
    "example",
    "dummy",
    "placeholder",
)


def _is_placeholder_value(val: str) -> bool:
    s = (val or "").strip()
    if not s:
        return True
    low = s.lower()
    if low in ("none", "null", "n/a", "na", "test", "changeme", "todo", "xxx"):
        return True
    if low.startswith("<") and low.endswith(">"):
        return True
    if any(low.startswith(p) for p in _PLACEHOLDER_PREFIXES):
        return True
    if len(set(low)) == 1 and len(low) >= 4:
        return True
    return False


def _is_valid_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc) and not any(ch.isspace() for ch in url)
    except Exception:
        return False


def _is_valid_s3_bucket(name: str, allow_underscore: bool = False) -> bool:
    s = (name or "").strip()
    if not (3 <= len(s) <= 63):
        return False
    pattern = r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$" if allow_underscore else r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$"
    return bool(re.match(pattern, s))


def _sigv4_sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _check_s3_credentials_remote(
    provider: str,
    endpoint_url: Optional[str],
    bucket: str,
    access_key: str,
    secret_key: str,
    region: str,
    timeout_s: float = 8.0,
) -> Tuple[List[str], List[str]]:
    """Vérifie les identifiants S3/R2/GCS via un HEAD signé AWS SigV4 (100% stdlib)."""
    errors: List[str] = []
    warnings: List[str] = []

    if endpoint_url:
        base = endpoint_url.strip().rstrip("/")
        parsed = urllib.parse.urlparse(base)
        host = parsed.netloc
        canonical_uri = "/" + urllib.parse.quote(bucket, safe="-_.~")
        target_url = f"{base}{canonical_uri}"
    else:
        host = f"{bucket}.s3.{region}.amazonaws.com"
        canonical_uri = "/"
        target_url = f"https://{host}/"

    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(b"").hexdigest()

    canonical_headers = (
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = "\n".join([
        "HEAD",
        canonical_uri,
        "",
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        credential_scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    k_date = _sigv4_sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sigv4_sign(k_date, region)
    k_service = _sigv4_sign(k_region, "s3")
    k_signing = _sigv4_sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    req = urllib.request.Request(
        target_url,
        method="HEAD",
        headers={
            "Host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": auth_header,
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout_s):
            return errors, warnings
    except urllib.error.HTTPError as exc:
        code = exc.code
        if code in (200, 204):
            return errors, warnings
        if code in (301, 307):
            warnings.append(
                f"Le serveur {provider} a répondu HTTP {code} (vérifiez éventuellement la région pour le bucket '{bucket}')."
            )
            return errors, warnings
        if code in (401, 403):
            errors.append(
                f"Authentification refusée par {UPLOAD_PROVIDER_LABELS.get(provider, provider)} "
                f"(HTTP {code}) : clés d'accès invalides, expirées ou sans droits sur '{bucket}'."
            )
            return errors, warnings
        if code == 404:
            errors.append(
                f"Bucket '{bucket}' introuvable sur {UPLOAD_PROVIDER_LABELS.get(provider, provider)} (HTTP 404)."
            )
            return errors, warnings
        if code == 400:
            errors.append(
                f"Requête rejetée par {UPLOAD_PROVIDER_LABELS.get(provider, provider)} "
                f"(HTTP 400) : vérifiez l'endpoint/Account ID, la région et le nom du bucket."
            )
            return errors, warnings
        warnings.append(
            f"Réponse inattendue HTTP {code} lors de la vérification distante ({UPLOAD_PROVIDER_LABELS.get(provider, provider)})."
        )
        return errors, warnings
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        warnings.append(
            f"Impossible de joindre {target_url} pour vérifier les clés en ligne ({exc})."
        )
        return errors, warnings


def validate_upload_credentials(
    upload_provider: str,
    env_values: Dict[str, str],
    verify_remote: bool = True,
) -> Dict[str, Any]:
    """Valide la présence, le format et (si joignable) l'authenticité des clés d'upload."""
    provider = normalize_upload_provider(upload_provider)
    if provider == "none":
        return {"ok": True, "provider": provider, "errors": [], "warnings": []}

    errors: List[str] = []
    warnings: List[str] = []

    def _check_key(env_key: str, min_len: int = 16) -> str:
        val = (env_values.get(env_key) or "").strip()
        if not val:
            errors.append(f"Clé manquante ou vide : '{env_key}'.")
            return ""
        if _is_placeholder_value(val):
            errors.append(f"Valeur factice/placeholder détectée pour '{env_key}'.")
            return ""
        if any(ch.isspace() for ch in val):
            errors.append(f"Format invalide pour '{env_key}' : ne doit pas contenir d'espaces.")
            return ""
        if len(val) < min_len:
            errors.append(f"Format invalide pour '{env_key}' : longueur trop courte ({len(val)} < {min_len} caractères).")
            return ""
        return val

    if provider == "cloudflare":
        account_id = (env_values.get("R2_ACCOUNT_ID") or "").strip()
        endpoint_override = (env_values.get("R2_ENDPOINT_URL") or "").strip()
        if endpoint_override:
            if not _is_valid_http_url(endpoint_override):
                errors.append(f"URL invalide pour 'R2_ENDPOINT_URL' : {endpoint_override!r}.")
            endpoint_url: Optional[str] = endpoint_override
        elif not account_id:
            errors.append("Identifiant manquant ou vide : 'R2_ACCOUNT_ID' (ou 'R2_ENDPOINT_URL').")
            endpoint_url = None
        elif _is_placeholder_value(account_id) or not re.fullmatch(r"[0-9a-fA-F]{32}", account_id):
            errors.append("Format invalide pour 'R2_ACCOUNT_ID' (attendu : 32 caractères hexadécimaux).")
            endpoint_url = None
        else:
            endpoint_url = f"https://{account_id}.r2.cloudflarestorage.com"

        access_key = _check_key("R2_ACCESS_KEY_ID", min_len=16)
        secret_key = _check_key("R2_SECRET_ACCESS_KEY", min_len=16)
        bucket = (env_values.get("R2_BUCKET_NAME") or "").strip()
        if not bucket or _is_placeholder_value(bucket):
            errors.append("Nom de bucket manquant ou vide : 'R2_BUCKET_NAME'.")
        elif not _is_valid_s3_bucket(bucket):
            errors.append(f"Nom de bucket invalide pour 'R2_BUCKET_NAME' : {bucket!r}.")

        pub_domain = (env_values.get("R2_PUBLIC_DOMAIN") or "").strip()
        if pub_domain and any(ch.isspace() for ch in pub_domain):
            errors.append("Format invalide pour 'R2_PUBLIC_DOMAIN' (ne doit pas contenir d'espaces).")

        if not errors and verify_remote and endpoint_url:
            rem_err, rem_warn = _check_s3_credentials_remote(
                provider="cloudflare",
                endpoint_url=endpoint_url,
                bucket=bucket,
                access_key=access_key,
                secret_key=secret_key,
                region="auto",
            )
            errors.extend(rem_err)
            warnings.extend(rem_warn)

    elif provider == "gcp":
        access_key = _check_key("GCS_HMAC_ACCESS_KEY_ID", min_len=16)
        secret_key = _check_key("GCS_HMAC_SECRET_ACCESS_KEY", min_len=16)
        bucket = (env_values.get("GCS_BUCKET_NAME") or "").strip()
        if not bucket or _is_placeholder_value(bucket):
            errors.append("Nom de bucket manquant ou vide : 'GCS_BUCKET_NAME'.")
        elif not _is_valid_s3_bucket(bucket, allow_underscore=True):
            errors.append(f"Nom de bucket invalide pour 'GCS_BUCKET_NAME' : {bucket!r}.")
        endpoint_url = (env_values.get("GCS_ENDPOINT_URL") or "https://storage.googleapis.com").strip()
        if not _is_valid_http_url(endpoint_url):
            errors.append(f"URL invalide pour 'GCS_ENDPOINT_URL' : {endpoint_url!r}.")
        region = (env_values.get("GCS_REGION") or "auto").strip()
        if not errors and verify_remote:
            rem_err, rem_warn = _check_s3_credentials_remote(
                provider="gcp",
                endpoint_url=endpoint_url,
                bucket=bucket,
                access_key=access_key,
                secret_key=secret_key,
                region=region,
            )
            errors.extend(rem_err)
            warnings.extend(rem_warn)

    elif provider == "aws":
        access_key = _check_key("AWS_ACCESS_KEY_ID", min_len=16)
        secret_key = _check_key("AWS_SECRET_ACCESS_KEY", min_len=16)
        bucket = (env_values.get("AWS_S3_BUCKET_NAME") or "").strip()
        if not bucket or _is_placeholder_value(bucket):
            errors.append("Nom de bucket manquant ou vide : 'AWS_S3_BUCKET_NAME'.")
        elif not _is_valid_s3_bucket(bucket):
            errors.append(f"Nom de bucket invalide pour 'AWS_S3_BUCKET_NAME' : {bucket!r}.")
        endpoint_override = (env_values.get("AWS_S3_ENDPOINT_URL") or "").strip()
        if endpoint_override and not _is_valid_http_url(endpoint_override):
            errors.append(f"URL invalide pour 'AWS_S3_ENDPOINT_URL' : {endpoint_override!r}.")
        region = (env_values.get("AWS_DEFAULT_REGION") or "eu-west-3").strip()
        if not errors and verify_remote:
            rem_err, rem_warn = _check_s3_credentials_remote(
                provider="aws",
                endpoint_url=endpoint_override or None,
                bucket=bucket,
                access_key=access_key,
                secret_key=secret_key,
                region=region,
            )
            errors.extend(rem_err)
            warnings.extend(rem_warn)

    elif provider == "azure":
        conn_str = (env_values.get("AZURE_STORAGE_CONNECTION_STRING") or "").strip()
        if not conn_str or _is_placeholder_value(conn_str):
            errors.append("Chaîne de connexion manquante ou vide : 'AZURE_STORAGE_CONNECTION_STRING'.")
        else:
            parts: Dict[str, str] = {}
            for chunk in conn_str.split(";"):
                chunk = chunk.strip()
                if not chunk:
                    continue
                if "=" not in chunk:
                    errors.append("Format invalide pour 'AZURE_STORAGE_CONNECTION_STRING' (attendu : Clé=Valeur;...).")
                    break
                k, v = chunk.split("=", 1)
                parts[k.strip()] = v.strip()
            acc_name = parts.get("AccountName", "")
            acc_key = parts.get("AccountKey", "")
            sas = parts.get("SharedAccessSignature", "")
            if not acc_name or _is_placeholder_value(acc_name):
                errors.append("'AccountName' manquant ou invalide dans 'AZURE_STORAGE_CONNECTION_STRING'.")
            if not acc_key and not sas:
                errors.append("'AccountKey' ou 'SharedAccessSignature' manquant dans 'AZURE_STORAGE_CONNECTION_STRING'.")
            elif acc_key:
                try:
                    decoded = base64.b64decode(acc_key, validate=True)
                    if len(decoded) < 16:
                        errors.append("'AccountKey' trop courte dans 'AZURE_STORAGE_CONNECTION_STRING'.")
                except Exception:
                    errors.append("'AccountKey' n'est pas en base64 valide dans 'AZURE_STORAGE_CONNECTION_STRING'.")

        container = (env_values.get("AZURE_STORAGE_CONTAINER_NAME") or "").strip()
        if not container or _is_placeholder_value(container):
            errors.append("Nom de conteneur manquant ou vide : 'AZURE_STORAGE_CONTAINER_NAME'.")
        elif not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", container):
            errors.append(f"Nom de conteneur invalide pour 'AZURE_STORAGE_CONTAINER_NAME' : {container!r}.")

    return {
        "ok": len(errors) == 0,
        "provider": provider,
        "errors": errors,
        "warnings": warnings,
    }


def format_upload_credentials_report(report: Dict[str, Any]) -> str:
    provider = report["provider"]
    label = UPLOAD_PROVIDER_LABELS.get(provider, provider)
    if report["ok"]:
        if provider == "none":
            return "ℹ️  Mode sans upload sélectionné ('none') : aucune clé d'upload vérifiée."
        lines = [f"✅ Identifiants d'upload valides ({label})."]
        for w in report.get("warnings") or []:
            lines.append(f"⚠️  {w}")
        return "\n".join(lines)

    lines = [
        "=" * 72,
        f"❌ Identifiants d'upload manquants, vides ou invalides ({label})",
        "=" * 72,
    ]
    for err in report.get("errors") or []:
        lines.append(f"  • {err}")
    for w in report.get("warnings") or []:
        lines.append(f"  ⚠️  {w}")
    lines.append("=" * 72)
    return "\n".join(lines)


def _resolve_upload_credentials_interactive(
    upload_provider: str,
    preloaded_env: Dict[str, str],
) -> Tuple[str, Dict[str, str], bool]:
    """Demande et valide les clés d'upload avec choix : ressaisir, passer en no-upload ou annuler."""
    if upload_provider == "none":
        env_values = _prompt_credentials(upload_provider, preloaded_env, include_meteofrance=True)
        return "none", env_values, True

    env_values = _prompt_credentials(upload_provider, preloaded_env, include_meteofrance=True)
    while True:
        print(f"\n🔎 Vérification des identifiants {UPLOAD_PROVIDER_LABELS[upload_provider]}...")
        report = validate_upload_credentials(upload_provider, env_values, verify_remote=True)
        if report["ok"]:
            print(format_upload_credentials_report(report))
            return upload_provider, env_values, True

        print(format_upload_credentials_report(report), file=sys.stderr)
        print("\n⚠️  L'installation est interrompue tant que les identifiants d'upload ne sont pas valides.")
        action = _prompt_choice(
            "Que souhaitez-vous faire ?",
            [
                ("retry", "Ressaisir les clés d'upload"),
                ("no_upload", "Passer en pipeline sans upload (UPLOAD_PROVIDER=none)"),
                ("cancel", "Annuler l'installation"),
            ],
            default_key="cancel",
        )
        if action == "retry":
            env_values = _prompt_credentials(upload_provider, env_values, include_meteofrance=False)
            continue
        if action == "no_upload":
            print("ℹ️  Bascule en mode sans upload ('none'). Les fichiers resteront uniquement en local.")
            return "none", env_values, True
        return upload_provider, env_values, False


def _prompt_interactive_config(
    args: argparse.Namespace,
    preloaded_env: Dict[str, str],
) -> Dict[str, Any]:
    print("=" * 72)
    print("🌤️  TheMeteo — Assistant d'installation (2 conteneurs : short -> long)")
    print("=" * 72)

    # Q1 : Chemin d'installation
    mode = args.mode or _prompt_choice(
        "Q1/5 — Où installer TheMeteo ?",
        [
            ("fixed", "Installation fixe sur la machine (chemins absolus, permet systemd/cron)"),
            ("portable", "Dossier portable autonome (chemins relatifs, exécution manuelle uniquement)"),
        ],
        default_key="fixed",
    )
    if args.install_dir:
        install_dir = Path(args.install_dir).expanduser().resolve()
    else:
        default_dir = (
            str(Path.home() / ".local" / "share" / "themeteo")
            if mode == "fixed"
            else str(Path.cwd() / "themeteo-portable")
        )
        raw_dir = input(f"Chemin d'installation [{default_dir}] : ").strip()
        install_dir = Path(raw_dir or default_dir).expanduser().resolve()

    # Q2 : Mode d'exécution
    enable_linger = False
    if mode == "portable":
        execution_mode = "manual"
        print("\nQ2/5 — Mode d'exécution : 'manual' (imposé en mode portable).")
    else:
        execution_mode = args.exec_mode or _prompt_choice(
            "Q2/5 — Mode d'exécution ?",
            [
                ("systemd", "Service systemd --user + .timer (recommandé, reste actif jusqu'au run)"),
                ("cron", "Crontab utilisateur (processus normal aux 16 fenêtres UTC)"),
                ("manual", "Manuel uniquement (./run.sh)"),
            ],
            default_key="systemd",
        )
        if execution_mode == "systemd":
            if args.enable_linger is not None:
                enable_linger = args.enable_linger
            else:
                enable_linger = _prompt_yes_no(
                    "Activer 'loginctl enable-linger' (pour que le timer tourne même déconnecté) ?",
                    default=True,
                )

    # Q3 : Upload & credentials (avec garde-fou et choix ressaisir / no-upload / annuler)
    upload_provider = args.upload or _prompt_choice(
        "Q3/5 — Où envoyer les fichiers météo générés ?",
        [(p, UPLOAD_PROVIDER_LABELS[p]) for p in UPLOAD_PROVIDERS],
        default_key="cloudflare",
    )
    upload_provider, env_values, creds_ok = _resolve_upload_credentials_interactive(
        upload_provider,
        preloaded_env,
    )
    if not creds_ok:
        raise RuntimeError("Installation annulée : identifiants d'upload manquants ou invalides.")

    # Q4 : Extensions (uniquement si fixe + systemd/cron)
    allowed_exts = get_allowed_extensions(mode, execution_mode, upload_provider)
    selected_exts: List[str] = []
    if allowed_exts:
        print("\nQ4/5 — Extensions optionnelles à installer :")
        if upload_provider != "cloudflare":
            print("  ℹ️  Note : 'themeteo-telemetry' est masquée car réservée à Cloudflare.")
        for ext in allowed_exts:
            if _prompt_yes_no(f"  Installer '{ext}' ({EXTENSION_LABELS[ext]}) ?", default=False):
                selected_exts.append(ext)
    else:
        print("\nQ4/5 — Extensions : non proposées (réservées au mode fixe + exécution automatique).")

    # Q5 : Serveur dédié
    if args.dedicated is not None:
        dedicated_server = args.dedicated
    else:
        dedicated_server = _prompt_yes_no(
            "\nQ5/5 — Cette machine est-elle un serveur dédié à TheMeteo (pleines ressources CPU/RAM) ?",
            default=False,
        )

    return {
        "mode": mode,
        "install_dir": install_dir,
        "execution_mode": execution_mode,
        "enable_linger": enable_linger,
        "upload_provider": upload_provider,
        "env_values": env_values,
        "extensions": selected_exts,
        "dedicated_server": dedicated_server,
    }


def _print_summary(cfg: Dict[str, Any], engine: str, do_build: bool) -> None:
    env_present = [k for k, v in cfg["env_values"].items() if v]
    print("\n" + "=" * 72)
    print("📋 Récapitulatif de l'installation TheMeteo")
    print("=" * 72)
    print(f"  Dossier cible    : {cfg['install_dir']}")
    print(f"  Mode             : {cfg['mode']}")
    print(f"  Exécution        : {cfg['execution_mode']}" + (" (linger activé)" if cfg["enable_linger"] else ""))
    print(f"  Upload           : {cfg['upload_provider']} ({UPLOAD_PROVIDER_LABELS[cfg['upload_provider']]})")
    print(f"  Variables .env   : {', '.join(sorted(env_present)) if env_present else '(aucune)'}")
    print(f"  Extensions       : {', '.join(cfg['extensions']) if cfg['extensions'] else 'aucune'}")
    print(f"  Serveur dédié    : {'oui' if cfg['dedicated_server'] else 'non (ressources limitées)'}")
    print(f"  Conteneurs       : short -> long (toujours les 2)")
    print(f"  Moteur OCI       : {engine}")
    print(f"  Build images     : {'oui' if do_build else 'non (--no-build)'}")
    print("=" * 72)


def perform_install(
    repo_root: Path,
    install_dir: Path,
    mode: str,
    execution_mode: str,
    upload_provider: str,
    env_values: Dict[str, str],
    extensions: Sequence[str],
    dedicated_server: bool,
    enable_linger: bool = False,
    engine: str = "auto",
    arch: str = "native",
    base_image: str = DEFAULT_BASE_IMAGE,
    do_build: bool = True,
    skip_systemd_reload: bool = False,
    skip_cron_install: bool = False,
    skip_extensions_run: bool = False,
) -> Dict[str, Any]:
    """Exécute l'installation complète (génération bundles, config, démon, scripts, scheduling, extensions)."""
    validated = validate_install_options(
        mode=mode,
        execution_mode=execution_mode,
        upload_provider=upload_provider,
        extensions=extensions,
        enable_linger=enable_linger,
    )
    mode = validated["mode"]
    execution_mode = validated["execution_mode"]
    upload_provider = validated["upload_provider"]
    extensions_list: List[str] = validated["extensions"]
    enable_linger = validated["enable_linger"]
    portable = mode == "portable"

    repo_root = Path(repo_root).resolve()
    install_dir = Path(install_dir).expanduser().resolve()
    install_dir.mkdir(parents=True, exist_ok=True)
    (install_dir / "state").mkdir(parents=True, exist_ok=True)
    (install_dir / "numba_cache").mkdir(parents=True, exist_ok=True)

    # Détection moteur OCI (si pas de build, on garde une détection best-effort sans bloquer)
    resolved_engine = engine
    if do_build:
        resolved_engine = detect_engine(engine)
    else:
        try:
            resolved_engine = detect_engine(engine)
        except Exception:
            resolved_engine = engine

    # 1. Génération des 2 bundles (short et long)
    containers_meta: Dict[str, Any] = {}
    bundles: Dict[str, Any] = {}
    for role in ("short", "long"):
        models = list(PRESETS[role])
        bundle_dir = install_dir / "containers" / role
        image_tag = f"themeteo-{role}:latest"
        bundle = generate_bundle(
            repo_root=repo_root,
            models=models,
            name=role,
            image_tag=image_tag,
            arch=arch,
            base_image=base_image,
            output_dir=bundle_dir,
            upload_provider=upload_provider,
        )
        bundles[role] = bundle
        manifest = bundle["manifest"]
        containers_meta[role] = {
            "image_tag": image_tag,
            "models": models,
            "has_numba": "numba" in manifest["python_packages"],
            "sizing": manifest["sizing"],
            "local_sizing": manifest["local_sizing"],
            "ram_mode": manifest["local_sizing"]["ram_mode"],
            "bundle_dir": f"containers/{role}" if portable else str(bundle_dir),
        }
        if manifest["local_sizing"]["ram_mode"] == "disk":
            (install_dir / "ram_disk" / role).mkdir(parents=True, exist_ok=True)

    warnings: List[str] = []

    # 2. Copie du démon hôte standalone (+ themeteoctl uniquement en mode fixe)
    daemon_dir = repo_root / "daemon"
    daemon_src = daemon_dir / "host_daemon.py"
    daemon_dst = install_dir / "themeteo_daemon.py"
    _copy_exec_lf(daemon_src, daemon_dst)

    ctl_dst: Optional[Path] = None
    ctl_link: Optional[Path] = None
    if not portable:
        ctl_src = daemon_dir / "themeteoctl.py"
        ctl_dst = install_dir / "themeteoctl"
        _copy_exec_lf(ctl_src, ctl_dst)

        local_bin = Path.home() / ".local" / "bin"
        candidate_link = local_bin / "themeteoctl"
        try:
            local_bin.mkdir(parents=True, exist_ok=True)
            if candidate_link.exists() and not candidate_link.is_symlink():
                warnings.append(
                    f"Impossible de créer le lien {candidate_link} (un fichier régulier existe déjà). "
                    f"Utilisez directement : {ctl_dst}"
                )
            else:
                if candidate_link.is_symlink() or candidate_link.exists():
                    candidate_link.unlink()
                candidate_link.symlink_to(ctl_dst)
                ctl_link = candidate_link
                path_entries = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
                if str(local_bin) not in path_entries:
                    warnings.append(
                        f"{local_bin} n'est pas dans PATH : ajoutez 'export PATH=\"$HOME/.local/bin:$PATH\"' "
                        f"à votre shell ou appelez {ctl_dst}."
                    )
        except OSError as exc:
            warnings.append(
                f"Impossible de créer le lien symbolique {candidate_link} ({exc}). "
                f"Utilisez directement : {ctl_dst}"
            )

    # 3. Écriture de config.json (aucun secret)
    config_data: Dict[str, Any] = {
        "schema_version": 1,
        "portable": portable,
        "mode": mode,
        "execution_mode": execution_mode,
        "enable_linger": enable_linger,
        "dedicated_server": bool(dedicated_server),
        "upload_provider": upload_provider,
        "engine": engine if engine in ("auto", "podman", "docker") else "auto",
        "arch": arch,
        "extensions": extensions_list,
        "paths": {
            "state_dir": "state" if portable else str(install_dir / "state"),
            "numba_cache_dir": "numba_cache" if portable else str(install_dir / "numba_cache"),
            "ram_disk_dir": "ram_disk" if portable else str(install_dir / "ram_disk"),
            "env_file": ".env" if portable else str(install_dir / ".env"),
        },
        "schedule": {
            "utc_slots": list(SCHEDULE_UTC_SLOTS),
            "poll_interval_sec": 300,
            "max_wait_sec": 5400,
        },
        "containers": containers_meta,
    }
    if not portable:
        config_data["repo_root"] = str(repo_root)
        config_data["ctl_link"] = str(ctl_link or (Path.home() / ".local" / "bin" / "themeteoctl"))

    config_path = install_dir / "config.json"
    config_path.write_text(json.dumps(config_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # 4. Écriture de .env en permissions 0600
    env_path = install_dir / ".env"
    env_path.write_text(render_env_file(upload_provider, env_values), encoding="utf-8")
    _chmod_secret(env_path)

    # 5. Scripts run.sh, uninstall.sh et README.md
    run_sh_path = install_dir / "run.sh"
    run_sh_path.write_text(_render_run_sh(portable=portable, install_dir=install_dir), encoding="utf-8")
    _chmod_exec(run_sh_path)

    uninstall_sh_path = install_dir / "uninstall.sh"
    uninstall_sh_path.write_text(
        _render_uninstall_sh(install_dir, execution_mode, ctl_link=(Path.home() / ".local" / "bin" / "themeteoctl") if not portable else None),
        encoding="utf-8",
    )
    _chmod_exec(uninstall_sh_path)

    readme_path = install_dir / "README.md"
    readme_path.write_text(
        _render_install_readme(
            install_dir=install_dir,
            mode=mode,
            execution_mode=execution_mode,
            upload_provider=upload_provider,
            extensions=extensions_list,
            dedicated_server=bool(dedicated_server),
            engine=resolved_engine,
        ),
        encoding="utf-8",
    )

    written_files: Dict[str, Any] = {
        "install_dir": install_dir,
        "config": config_path,
        "env": env_path,
        "daemon": daemon_dst,
        "run_sh": run_sh_path,
        "uninstall_sh": uninstall_sh_path,
        "readme": readme_path,
        "containers": bundles,
    }
    if ctl_dst is not None:
        written_files["themeteoctl"] = ctl_dst
    if ctl_link is not None:
        written_files["themeteoctl_link"] = ctl_link

    # 6. Génération des fichiers systemd ou cron (activation après build des images)
    service_path: Optional[Path] = None
    timer_path: Optional[Path] = None
    cron_block: Optional[str] = None
    if execution_mode == "systemd":
        sd_dir = install_dir / "systemd"
        sd_dir.mkdir(parents=True, exist_ok=True)
        service_path = sd_dir / "themeteo.service"
        timer_path = sd_dir / "themeteo.timer"
        service_path.write_text(render_systemd_service(install_dir, bool(dedicated_server)), encoding="utf-8")
        timer_path.write_text(render_systemd_timer(), encoding="utf-8")
        written_files["systemd_service"] = service_path
        written_files["systemd_timer"] = timer_path
    elif execution_mode == "cron":
        cron_dir = install_dir / "cron"
        cron_dir.mkdir(parents=True, exist_ok=True)
        cron_path = cron_dir / "themeteo.cron"
        cron_block = render_cron_block(install_dir)
        cron_path.write_text(cron_block, encoding="utf-8")
        written_files["cron_file"] = cron_path

    # 7. Build des 2 images OCI (short puis long) avant d'activer le planning
    if do_build:
        for role in ("short", "long"):
            build_image(
                repo_root=repo_root,
                containerfile=bundles[role]["files_written"]["containerfile"],
                image_tag=bundles[role]["image_tag"],
                engine=resolved_engine,
                run_smoke_test=True,
            )

    # 8. Activation systemd ou cron (sans interrompre l'installation si D-Bus/crontab absent)
    if execution_mode == "systemd" and service_path and timer_path and not skip_systemd_reload:
        warnings.extend(_install_systemd_units(service_path, timer_path, enable_linger=enable_linger))
    elif execution_mode == "cron" and cron_block and not skip_cron_install:
        warnings.extend(_install_cron_block(cron_block))

    # 9. Extensions (déploiement Python natif)
    if extensions_list and not skip_extensions_run:
        warnings.extend(
            _run_extensions(
                repo_root,
                extensions_list,
                state_dir=install_dir / "state",
                enable_linger=enable_linger,
            )
        )

    return {"config": config_data, "files": written_files, "engine": resolved_engine, "warnings": warnings}


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install.py",
        description="Installeur TheMeteo pour machine physique persistante (conteneurs short -> long).",
    )
    parser.add_argument("--non-interactive", action="store_true", help="Désactive les prompts interactifs.")
    parser.add_argument("-y", "--yes", action="store_true", help="Valide automatiquement le récapitulatif.")
    parser.add_argument("--mode", choices=("fixed", "portable"), default=None, help="Type d'installation (fixed ou portable).")
    parser.add_argument("--install-dir", type=str, default=None, help="Dossier d'installation cible.")
    parser.add_argument("--exec", dest="exec_mode", choices=("manual", "systemd", "cron"), default=None, help="Mode d'exécution.")

    linger_grp = parser.add_mutually_exclusive_group()
    linger_grp.add_argument("--enable-linger", dest="enable_linger", action="store_true", default=None, help="Active loginctl enable-linger (systemd).")
    linger_grp.add_argument("--no-linger", dest="enable_linger", action="store_false", default=None, help="N'active pas loginctl enable-linger.")

    parser.add_argument("--upload", choices=UPLOAD_PROVIDERS, default=None, help="Fournisseur de stockage d'upload.")
    parser.add_argument("--env-file", type=str, default=None, help="Fichier .env source pour précharger les identifiants.")
    parser.add_argument("--extensions", type=str, default=None, help="Extensions CSV (frequencyconf,themeteo-rtcwake,themeteo-telemetry).")

    ded_grp = parser.add_mutually_exclusive_group()
    ded_grp.add_argument("--dedicated", dest="dedicated", action="store_true", default=None, help="Serveur dédié (priorité normale, pleines ressources hôte).")
    ded_grp.add_argument("--shared", dest="dedicated", action="store_false", default=None, help="Machine partagée (priorité basse nice/ionice/SCHED_IDLE, pleines ressources hôte).")

    parser.add_argument("--engine", choices=("auto", "podman", "docker"), default="auto", help="Moteur OCI (auto: podman puis docker).")
    parser.add_argument("--arch", choices=("native", "portable"), default="native", help="Architecture de compilation C (défaut: native).")
    parser.add_argument("--base-image", type=str, default=DEFAULT_BASE_IMAGE, help=f"Image de base OCI (défaut: {DEFAULT_BASE_IMAGE}).")
    parser.add_argument("--no-build", action="store_true", help="Génère tout sans construire les images OCI.")
    parser.add_argument("--skip-systemd-reload", action="store_true", help="Génère les fichiers systemd sans les activer.")
    parser.add_argument("--skip-cron-install", action="store_true", help="Génère le fichier cron sans modifier crontab.")
    parser.add_argument("--skip-extensions-run", action="store_true", help="Ignore le déploiement système des extensions.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]

    non_interactive = bool(args.non_interactive or not sys.stdin.isatty())
    do_build = not args.no_build
    cli_exts = (
        [e.strip() for e in args.extensions.split(",") if e.strip()]
        if args.extensions is not None
        else None
    )

    # Garde-fou tout au début : vérifie tous les programmes, libs stdlib et sources requis
    init_mode = args.mode or ("fixed" if non_interactive else None)
    init_exec = args.exec_mode
    if non_interactive and init_exec is None:
        init_exec = "manual" if init_mode == "portable" else "systemd"
    init_dedicated = args.dedicated if args.dedicated is not None else (False if non_interactive else None)
    init_linger = args.enable_linger if args.enable_linger is not None else (False if non_interactive else None)

    prereq_initial = check_prerequisites(
        repo_root=repo_root,
        engine=args.engine,
        mode=init_mode,
        execution_mode=init_exec,
        extensions=cli_exts or (),
        dedicated_server=init_dedicated,
        enable_linger=init_linger,
        do_build=do_build,
    )
    if not prereq_initial["ok"]:
        print(format_prerequisites_report(prereq_initial, phase="initial"), file=sys.stderr)
        return 2
    print(format_prerequisites_report(prereq_initial, phase="initial"))

    preloaded_env: Dict[str, str] = {}
    if args.env_file:
        env_src = Path(args.env_file).expanduser().resolve()
        if not env_src.is_file():
            print(f"❌ Fichier --env-file introuvable : {env_src}", file=sys.stderr)
            return 2
        preloaded_env = parse_env_file(env_src)

    try:
        if non_interactive:
            mode = args.mode or "fixed"
            default_dir = (
                Path.home() / ".local" / "share" / "themeteo"
                if mode == "fixed"
                else Path.cwd() / "themeteo-portable"
            )
            install_dir = Path(args.install_dir).expanduser().resolve() if args.install_dir else default_dir.resolve()
            execution_mode = args.exec_mode or ("manual" if mode == "portable" else "systemd")
            upload_provider = args.upload or preloaded_env.get("UPLOAD_PROVIDER") or "cloudflare"
            raw_exts = cli_exts or []
            dedicated_server = bool(args.dedicated) if args.dedicated is not None else False
            enable_linger = bool(args.enable_linger) if args.enable_linger is not None else False
            cfg = {
                "mode": mode,
                "install_dir": install_dir,
                "execution_mode": execution_mode,
                "enable_linger": enable_linger,
                "upload_provider": upload_provider,
                "env_values": preloaded_env,
                "extensions": raw_exts,
                "dedicated_server": dedicated_server,
            }
            # Garde-fou clés d'upload en mode non interactif
            if upload_provider != "none":
                cred_report = validate_upload_credentials(upload_provider, preloaded_env, verify_remote=True)
                if not cred_report["ok"]:
                    print(format_upload_credentials_report(cred_report), file=sys.stderr)
                    print(
                        "💡 Fournissez des identifiants valides via --env-file <fichier>, "
                        "ou relancez avec --upload none pour installer un pipeline sans upload.",
                        file=sys.stderr,
                    )
                    return 2
                print(format_upload_credentials_report(cred_report))
        else:
            cfg = _prompt_interactive_config(args, preloaded_env)
            if args.extensions is not None:
                selected_cli_exts = list(cli_exts or [])
                if cfg["upload_provider"] != "cloudflare" and "themeteo-telemetry" in selected_cli_exts:
                    selected_cli_exts = [e for e in selected_cli_exts if e != "themeteo-telemetry"]
                    print(
                        "⚠️  Extension 'themeteo-telemetry' retirée car le mode d'upload n'est plus 'cloudflare'."
                    )
                cfg["extensions"] = selected_cli_exts

        # Validation métier avant confirmation
        validated = validate_install_options(
            mode=cfg["mode"],
            execution_mode=cfg["execution_mode"],
            upload_provider=cfg["upload_provider"],
            extensions=cfg["extensions"],
            enable_linger=cfg["enable_linger"],
        )
        cfg.update(validated)

        # En mode interactif, revérifie les prérequis conditionnels des choix effectués
        if not non_interactive:
            prereq_final = check_prerequisites(
                repo_root=repo_root,
                engine=args.engine,
                mode=cfg["mode"],
                execution_mode=cfg["execution_mode"],
                extensions=cfg["extensions"],
                dedicated_server=cfg["dedicated_server"],
                enable_linger=cfg["enable_linger"],
                do_build=do_build,
            )
            if not prereq_final["ok"]:
                print(format_prerequisites_report(prereq_final, phase="final"), file=sys.stderr)
                return 2

        try:
            engine_preview = detect_engine(args.engine)
        except Exception:
            engine_preview = prereq_initial.get("engine") or f"{args.engine} (introuvable pour l'instant)"

        _print_summary(cfg, engine=engine_preview, do_build=do_build)

        if not args.yes and not non_interactive:
            if not _prompt_yes_no("Confirmer et lancer l'installation ?", default=True):
                print("Annulé.")
                return 0

        res = perform_install(
            repo_root=repo_root,
            install_dir=cfg["install_dir"],
            mode=cfg["mode"],
            execution_mode=cfg["execution_mode"],
            upload_provider=cfg["upload_provider"],
            env_values=cfg["env_values"],
            extensions=cfg["extensions"],
            dedicated_server=cfg["dedicated_server"],
            enable_linger=cfg["enable_linger"],
            engine=args.engine,
            arch=args.arch,
            base_image=args.base_image,
            do_build=do_build,
            skip_systemd_reload=args.skip_systemd_reload,
            skip_cron_install=args.skip_cron_install,
            skip_extensions_run=args.skip_extensions_run,
        )
    except (EOFError, KeyboardInterrupt):
        print("\nAnnulé.", file=sys.stderr)
        return 130
    except (ValueError, FileNotFoundError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2

    files = res["files"]
    warnings = res.get("warnings") or []
    print("\n🎉 Installation TheMeteo terminée !")
    print(f"  • Dossier   : {files['install_dir']}")
    print(f"  • Config    : {files['config']}")
    print(f"  • Démon     : {files['daemon']}")
    if "themeteoctl" in files:
        link_txt = f" (lien : {files['themeteoctl_link']})" if "themeteoctl_link" in files else ""
        print(f"  • Pilotage  : {files['themeteoctl']}{link_txt}")
    print(f"  • Lancer    : {files['run_sh']}")
    print(f"  • Supprimer : {files['uninstall_sh']}")
    if warnings:
        print("\n⚠️  Points à finaliser manuellement :")
        for w in warnings:
            print(f"  • {w}")
    return 0
