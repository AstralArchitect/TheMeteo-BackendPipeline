#!/usr/bin/env python3
"""
Point d'entrée runtime pour les conteneurs OCI TheMeteo (Podman / Docker / Google Cloud Batch).

Fonctionnalités :
  - Lit /app/container_manifest.json (ou THEMETEO_MANIFEST_PATH / THEMETEO_MODELS)
  - Expose --info (diagnostic complet : manifeste, CPU cgroup, RAM, tmpfs, libthemeteo.so, imports, secrets)
  - Expose --probe-only (interroge uniquement les sources amont des modèles embarqués/actifs)
  - Synchronise de façon stateless l'état par modèle et les archives d'historique sur S3/R2
    (sans risque de collision entre plusieurs VMs Cloud Batch ou le serveur domestique)
  - Exécute DynamicPipelineOrchestrator avec uniquement les modèles sélectionnés
"""

import argparse
import ctypes
import importlib
import json
import math
import os
import shutil
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

ALL_MODELS: Tuple[str, ...] = ("arpege", "arome", "arome-alt", "ifs-short", "ifs-medium", "aifs")

MODEL_RUNTIME_SPECS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "arpege": {
        "state_keys": ("arpege_latest_run", "arpege_parsed_run", "arpege_parsed_at_utc"),
        "rw_artifacts": ("arpege_short_history.tar.zst",),
        "ro_artifacts": (),
        "cache_artifacts": (),
        "default_imports": (
            "numpy",
            "requests",
            "boto3",
            "zstandard",
            "google.protobuf",
            "src.ARPEGE.create_final_arpege",
            "src.download_scripts.download_arpege",
        ),
    },
    "arome": {
        "state_keys": ("arome_latest_run", "arome_parsed_run", "arome_parsed_at_utc"),
        "rw_artifacts": ("arome_history.tar.zst",),
        "ro_artifacts": ("ifs_0p1_arome_completion.npz",),
        "cache_artifacts": (),
        "default_imports": (
            "numba",
            "scipy",
            "eccodes",
            "cfgrib",
            "xarray",
            "src.AROME.parse_arome",
            "src.AROME.create_final_arome",
            "src.download_scripts.download_arome",
        ),
    },
    "arome-alt": {
        "state_keys": ("arome_alt_latest_run", "arome_alt_parsed_run", "arome_alt_parsed_at_utc"),
        "rw_artifacts": (),
        "ro_artifacts": (),
        "cache_artifacts": (),
        "default_imports": (
            "numpy",
            "requests",
            "boto3",
            "google.protobuf",
            "src.AROME_ALT.create_arome_alt",
            "src.download_scripts.download_arome_alt",
        ),
    },
    "ifs-short": {
        "state_keys": (
            "ifs_0p1_latest_run",
            "ifs_short_latest_run",
            "ifs_0p1_parsed_run",
            "ifs_0p1_parsed_at_utc",
        ),
        "rw_artifacts": ("ifs_short_0p1_history.tar.zst", "ifs_0p1_arome_completion.npz"),
        "ro_artifacts": (),
        "cache_artifacts": ("ifs_0p1_mesh_mask.npz",),
        "default_imports": (
            "eccodes",
            "ecmwf.opendata",
            "tqdm",
            "src.IFS.download_and_run_parse_ifs_0p1",
            "src.IFS.final_ifs_0p1",
        ),
    },
    "ifs-medium": {
        "state_keys": (
            "ifs_medium_0p1_latest_run",
            "ifs_medium_0p1_parsed_run",
            "ifs_medium_0p1_parsed_at_utc",
            "ifs_latest_run",
        ),
        "rw_artifacts": (),
        "ro_artifacts": (),
        "cache_artifacts": ("ifs_0p1_mesh_mask.npz",),
        "default_imports": (
            "eccodes",
            "ecmwf.opendata",
            "tqdm",
            "src.IFS.download_and_run_parse_ifs_medium_0p1",
            "src.IFS.final_ifs_medium_0p1",
        ),
    },
    "aifs": {
        "state_keys": (
            "aifs_latest_run",
            "aifs_parsed_run",
            "aifs_parsed_at_utc",
            "ifs_latest_run",
        ),
        "rw_artifacts": (),
        "ro_artifacts": (),
        "cache_artifacts": (),
        "default_imports": (
            "numba",
            "eccodes",
            "cfgrib",
            "xarray",
            "ecmwf.opendata",
            "src.AIFS.generate_aifs_global_forecast",
        ),
    },
}


def _parse_models_csv(raw: str) -> List[str]:
    result: List[str] = []
    for part in raw.split(","):
        m = part.strip().lower()
        if m and m not in result:
            result.append(m)
    return result


def load_manifest() -> Optional[Dict[str, Any]]:
    manifest_env = os.environ.get("THEMETEO_MANIFEST_PATH")
    candidates = [Path(manifest_env)] if manifest_env else [
        Path("/app/container_manifest.json"),
        BACKEND_ROOT / "container_manifest.json",
    ]
    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data["_manifest_path"] = str(path)
                    return data
            except Exception as exc:
                print(f"⚠️ [Entrypoint] Impossible de lire le manifeste {path} : {exc}", flush=True)
    return None


def resolve_baked_models(manifest: Optional[Dict[str, Any]]) -> List[str]:
    if manifest and isinstance(manifest.get("models"), list) and manifest["models"]:
        models = [str(m).strip().lower() for m in manifest["models"] if str(m).strip()]
        invalid = [m for m in models if m not in MODEL_RUNTIME_SPECS]
        if invalid:
            raise ValueError(f"Modèle(s) inconnu(s) dans container_manifest.json : {', '.join(invalid)}")
        return models
    env_raw = os.environ.get("THEMETEO_MODELS", "").strip()
    if env_raw:
        models = _parse_models_csv(env_raw)
        invalid = [m for m in models if m not in MODEL_RUNTIME_SPECS]
        if invalid:
            raise ValueError(f"Modèle(s) inconnu(s) dans THEMETEO_MODELS : {', '.join(invalid)}")
        return models
    return list(ALL_MODELS)


def resolve_active_models(baked_models: Sequence[str], requested_csv: Optional[str]) -> List[str]:
    if not requested_csv:
        return list(baked_models)
    requested = _parse_models_csv(requested_csv)
    if not requested:
        raise ValueError("La liste --models ne peut pas être vide.")
    unknown = [m for m in requested if m not in MODEL_RUNTIME_SPECS]
    if unknown:
        raise ValueError(
            f"Modèle(s) inconnu(s) : {', '.join(unknown)}. "
            f"Choix valides : {', '.join(ALL_MODELS)}"
        )
    missing = [m for m in requested if m not in baked_models]
    if missing:
        raise ValueError(
            f"Modèle(s) non embarqué(s) dans cette image : {', '.join(missing)}. "
            f"Modèles embarqués : {', '.join(baked_models)}"
        )
    return requested


def build_orchestrator_flags(active_models: Sequence[str]) -> Dict[str, bool]:
    active = set(active_models)
    no_ifs_0p1 = "ifs-short" not in active
    no_ifs_medium_0p1 = "ifs-medium" not in active
    return {
        "no_arpege": "arpege" not in active,
        "no_arome": "arome" not in active,
        "no_arome_alt": "arome-alt" not in active,
        "no_ifs_0p1": no_ifs_0p1,
        "no_ifs_medium_0p1": no_ifs_medium_0p1,
        "no_aifs": "aifs" not in active,
        "no_ifs": no_ifs_0p1 and no_ifs_medium_0p1,
    }


def detect_cgroup_vcpus() -> int:
    # cgroups v2
    v2_path = Path("/sys/fs/cgroup/cpu.max")
    if v2_path.is_file():
        try:
            parts = v2_path.read_text(encoding="utf-8").strip().split()
            if len(parts) == 2 and parts[0] != "max":
                quota, period = int(parts[0]), int(parts[1])
                if quota > 0 and period > 0:
                    return max(1, math.ceil(quota / period))
        except Exception:
            pass
    # cgroups v1
    v1_quota = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
    v1_period = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
    if v1_quota.is_file() and v1_period.is_file():
        try:
            quota = int(v1_quota.read_text(encoding="utf-8").strip())
            period = int(v1_period.read_text(encoding="utf-8").strip())
            if quota > 0 and period > 0:
                return max(1, math.ceil(quota / period))
        except Exception:
            pass
    host_cpus = os.cpu_count()
    if host_cpus and host_cpus > 0:
        return int(host_cpus)
    env_workers = os.environ.get("THEMETEO_MAX_WORKERS", "").strip()
    if env_workers.isdigit() and int(env_workers) > 0:
        return int(env_workers)
    return 4


def _read_meminfo_gb() -> Dict[str, Optional[float]]:
    info: Dict[str, Optional[float]] = {"total_gb": None, "available_gb": None}
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return info
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                info["total_gb"] = round(int(line.split()[1]) / (1024 * 1024), 2)
            elif line.startswith("MemAvailable:"):
                info["available_gb"] = round(int(line.split()[1]) / (1024 * 1024), 2)
    except Exception:
        pass
    return info


def _get_ram_info() -> Dict[str, Any]:
    ram_dir = Path(os.environ.get("THEMETEO_RAM_DIR", "/tmp/themeteo_ram")).resolve()
    try:
        from src.utils.ram_storage import get_ram_storage_stats
        return get_ram_storage_stats()
    except Exception:
        data: Dict[str, Any] = {"ram_storage_dir": str(ram_dir), "exists": ram_dir.exists()}
        target = ram_dir if ram_dir.exists() else ram_dir.parent
        try:
            usage = shutil.disk_usage(target)
            data["total_gb"] = round(usage.total / (1024 ** 3), 2)
            data["free_gb"] = round(usage.free / (1024 ** 3), 2)
        except Exception:
            pass
        return data


def _check_libthemeteo() -> Dict[str, Any]:
    so_path = BACKEND_ROOT / "c_core" / "libthemeteo.so"
    if not so_path.is_file():
        return {"ok": False, "path": str(so_path), "error": "Fichier introuvable"}
    try:
        ctypes.CDLL(str(so_path))
        return {"ok": True, "path": str(so_path), "size_bytes": so_path.stat().st_size}
    except Exception as exc:
        return {"ok": False, "path": str(so_path), "error": str(exc)}


def _collect_import_checks(manifest: Optional[Dict[str, Any]], active_models: Sequence[str]) -> List[str]:
    if manifest and isinstance(manifest.get("import_checks"), list) and manifest["import_checks"]:
        return [str(x) for x in manifest["import_checks"]]
    checks: List[str] = []
    for model in active_models:
        for mod_name in MODEL_RUNTIME_SPECS[model]["default_imports"]:
            if mod_name not in checks:
                checks.append(mod_name)
    return checks


def _check_imports(modules: Sequence[str]) -> Tuple[bool, Dict[str, Dict[str, Any]]]:
    results: Dict[str, Dict[str, Any]] = {}
    all_ok = True
    for mod in modules:
        try:
            importlib.import_module(mod)
            results[mod] = {"ok": True}
        except Exception as exc:
            all_ok = False
            results[mod] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return all_ok, results


def _env_presence() -> Dict[str, bool]:
    keys = (
        "UPLOAD_PROVIDER",
        "R2_ACCOUNT_ID",
        "R2_ENDPOINT_URL",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET_NAME",
        "GCS_HMAC_ACCESS_KEY_ID",
        "GCS_HMAC_SECRET_ACCESS_KEY",
        "GCS_BUCKET_NAME",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_S3_BUCKET_NAME",
        "AZURE_STORAGE_CONNECTION_STRING",
        "AZURE_STORAGE_CONTAINER_NAME",
        "METEOFRANCE_API_KEY",
        "THEMETEO_STATE_URI",
        "THEMETEO_STATE_BUCKET",
    )
    return {k: bool(os.environ.get(k)) for k in keys}


def parse_state_uri(raw_uri: Optional[str]) -> Optional[Tuple[str, str]]:
    uri = (raw_uri or os.environ.get("THEMETEO_STATE_URI") or "").strip()
    if not uri:
        bucket = os.environ.get("THEMETEO_STATE_BUCKET", "").strip()
        if not bucket:
            return None
        prefix = os.environ.get("THEMETEO_STATE_PREFIX", "_state").strip().strip("/")
        return bucket, prefix
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme not in ("s3", "r2"):
        raise ValueError(
            f"Schéma THEMETEO_STATE_URI invalide : {uri!r} (attendu s3://<bucket>/<prefix> ou r2://<bucket>/<prefix>)"
        )
    bucket = parsed.netloc.strip()
    if not bucket:
        raise ValueError(f"Bucket manquant dans THEMETEO_STATE_URI : {uri!r}")
    prefix = parsed.path.strip("/")
    return bucket, prefix


def _join_key(prefix: str, *parts: str) -> str:
    clean_parts = [p.strip("/") for p in parts if p and p.strip("/")]
    if prefix:
        return "/".join([prefix.strip("/")] + clean_parts)
    return "/".join(clean_parts)


def _create_state_s3_client():
    import boto3
    from botocore.config import Config

    endpoint_url = (
        os.environ.get("THEMETEO_STATE_ENDPOINT_URL")
        or os.environ.get("R2_ENDPOINT_URL")
    )
    if not endpoint_url:
        account_id = os.environ.get("R2_ACCOUNT_ID", "").strip()
        if account_id:
            endpoint_url = f"https://{account_id}.r2.cloudflarestorage.com"
    access_key = os.environ.get("THEMETEO_STATE_ACCESS_KEY_ID") or os.environ.get("R2_ACCESS_KEY_ID")
    secret_key = os.environ.get("THEMETEO_STATE_SECRET_ACCESS_KEY") or os.environ.get("R2_SECRET_ACCESS_KEY")
    if not access_key or not secret_key:
        raise RuntimeError(
            "Identifiants S3/R2 manquants pour THEMETEO_STATE_URI "
            "(R2_ACCESS_KEY_ID/R2_SECRET_ACCESS_KEY ou THEMETEO_STATE_ACCESS_KEY_ID/THEMETEO_STATE_SECRET_ACCESS_KEY)."
        )
    region = os.environ.get("THEMETEO_STATE_REGION") or ("auto" if (endpoint_url and "r2.cloudflarestorage.com" in endpoint_url) else "us-east-1")
    kwargs: Dict[str, Any] = {
        "aws_access_key_id": access_key,
        "aws_secret_access_key": secret_key,
        "region_name": region,
        "config": Config(retries={"max_attempts": 3, "mode": "standard"}),
    }
    if endpoint_url:
        kwargs["endpoint_url"] = endpoint_url
    return boto3.client("s3", **kwargs)


def _is_not_found_error(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        code = str(resp.get("Error", {}).get("Code", ""))
        status = resp.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in ("404", "NoSuchKey", "NotFound") or status == 404:
            return True
    return False


def _file_sig(path: Path) -> Optional[Tuple[int, int]]:
    if not path.is_file():
        return None
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)


def _read_json_file(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


class RemoteStateSync:
    """Synchronisation S3/R2 stateless par modèle (aucun verrou global, zéro écrasement croisé)."""

    def __init__(self, bucket: str, prefix: str, output_dir: Path, models: Sequence[str], client: Any = None):
        self.bucket = bucket
        self.prefix = prefix
        self.output_dir = Path(output_dir)
        self.models = list(models)
        self.client = client
        self._artifact_sigs_before: Dict[str, Optional[Tuple[int, int]]] = {}
        self._cache_existed_remote: Dict[str, bool] = {}

    def _ensure_client(self):
        if self.client is None:
            self.client = _create_state_s3_client()
        return self.client

    def _collect_artifacts(self) -> Tuple[List[str], List[str], List[str]]:
        rw: List[str] = []
        ro: List[str] = []
        cache: List[str] = []
        for m in self.models:
            spec = MODEL_RUNTIME_SPECS[m]
            for f in spec["rw_artifacts"]:
                if f not in rw:
                    rw.append(f)
            for f in spec["ro_artifacts"]:
                if f not in ro and f not in rw:
                    ro.append(f)
            for f in spec["cache_artifacts"]:
                if f not in cache and f not in rw:
                    cache.append(f)
        return rw, ro, cache

    def pull(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        client = self._ensure_client()
        state_file = self.output_dir / ".pipeline_state.json"
        merged_state = _read_json_file(state_file)

        print(f"☁️ [StateSync] Pull depuis s3://{self.bucket}/{self.prefix or ''} pour {self.models}...", flush=True)
        for model in self.models:
            key = _join_key(self.prefix, "state", f"{model}.json")
            try:
                resp = client.get_object(Bucket=self.bucket, Key=key)
                raw = resp["Body"].read().decode("utf-8")
                model_state = json.loads(raw)
                if isinstance(model_state, dict):
                    for sk in MODEL_RUNTIME_SPECS[model]["state_keys"]:
                        if sk in model_state and model_state[sk] is not None:
                            merged_state[sk] = model_state[sk]
                print(f"  ✓ État {model} chargé ({key})", flush=True)
            except Exception as exc:
                if _is_not_found_error(exc):
                    print(f"  ℹ️ État {model} absent (cold start) : {key}", flush=True)
                else:
                    raise

        _write_json_atomic(state_file, merged_state)

        rw, ro, cache = self._collect_artifacts()
        for fname in rw + ro + cache:
            key = _join_key(self.prefix, "artifacts", fname)
            dst = self.output_dir / fname
            try:
                client.download_file(self.bucket, key, str(dst))
                if fname in cache:
                    self._cache_existed_remote[fname] = True
                print(f"  ✓ Artefact téléchargé : {fname}", flush=True)
            except Exception as exc:
                if _is_not_found_error(exc):
                    if fname in cache:
                        self._cache_existed_remote[fname] = False
                    print(f"  ℹ️ Artefact absent (cold start) : {fname}", flush=True)
                else:
                    raise
            self._artifact_sigs_before[fname] = _file_sig(dst)

    def push(self) -> None:
        client = self._ensure_client()
        state_file = self.output_dir / ".pipeline_state.json"
        cur_state = _read_json_file(state_file)
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        host_tag = os.environ.get("HOSTNAME", "container")

        print(f"☁️ [StateSync] Push vers s3://{self.bucket}/{self.prefix or ''} pour {self.models}...", flush=True)
        for model in self.models:
            payload: Dict[str, Any] = {
                "model": model,
                "last_success_utc": cur_state.get("last_success_utc") or now_utc,
                "last_status": cur_state.get("last_status") or "SUCCESS",
                "updated_by_container": host_tag,
                "synced_at_utc": now_utc,
            }
            for sk in MODEL_RUNTIME_SPECS[model]["state_keys"]:
                if sk in cur_state:
                    payload[sk] = cur_state[sk]
            key = _join_key(self.prefix, "state", f"{model}.json")
            body = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=body,
                ContentType="application/json",
            )
            print(f"  ✓ État {model} synchronisé ({key})", flush=True)

        rw, _ro, cache = self._collect_artifacts()
        for fname in rw:
            src = self.output_dir / fname
            sig_after = _file_sig(src)
            if sig_after is not None and sig_after != self._artifact_sigs_before.get(fname):
                key = _join_key(self.prefix, "artifacts", fname)
                client.upload_file(str(src), self.bucket, key)
                print(f"  ✓ Artefact R/W synchronisé : {fname}", flush=True)

        for fname in cache:
            src = self.output_dir / fname
            sig_after = _file_sig(src)
            if sig_after is None:
                continue
            need_upload = (not self._cache_existed_remote.get(fname, False)) or (
                sig_after != self._artifact_sigs_before.get(fname)
            )
            if need_upload:
                key = _join_key(self.prefix, "artifacts", fname)
                client.upload_file(str(src), self.bucket, key)
                print(f"  ✓ Cache synchronisé : {fname}", flush=True)


def run_info(manifest: Optional[Dict[str, Any]], active_models: Sequence[str], as_json: bool) -> int:
    c_lib = _check_libthemeteo()
    imports_to_check = _collect_import_checks(manifest, active_models)
    imports_ok, import_results = _check_imports(imports_to_check)
    report: Dict[str, Any] = {
        "manifest_loaded": manifest is not None,
        "manifest_path": manifest.get("_manifest_path") if manifest else None,
        "name": manifest.get("name") if manifest else None,
        "image_tag": manifest.get("image_tag") if manifest else None,
        "git_commit": manifest.get("git_commit") if manifest else None,
        "baked_models": manifest.get("models") if manifest else list(active_models),
        "active_models": list(active_models),
        "orchestrator_flags": build_orchestrator_flags(active_models),
        "python_version": sys.version.split()[0],
        "vcpu_cgroup": detect_cgroup_vcpus(),
        "memory": _read_meminfo_gb(),
        "ram_tmpfs": _get_ram_info(),
        "libthemeteo": c_lib,
        "imports_ok": imports_ok,
        "imports": import_results,
        "upload_provider": (os.environ.get("UPLOAD_PROVIDER") or "cloudflare").strip().lower(),
        "env_present": _env_presence(),
    }
    healthy = bool(c_lib["ok"] and imports_ok)
    report["healthy"] = healthy

    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print("=" * 72)
        print("ℹ️  TheMeteo Container — Diagnostic runtime")
        print("=" * 72)
        print(f"  Manifeste        : {report['manifest_path'] or '(absent — mode hors-manifeste)'}")
        print(f"  Modèles actifs   : {', '.join(active_models)}")
        print(f"  Upload provider  : {report['upload_provider']}")
        print(f"  Python / vCPUs   : {report['python_version']} / {report['vcpu_cgroup']} vCPU")
        print(f"  RAM système      : {report['memory'].get('available_gb')} / {report['memory'].get('total_gb')} Go")
        print(f"  RAM tmpfs        : {report['ram_tmpfs'].get('ram_storage_dir')} (libre={report['ram_tmpfs'].get('free_gb')} Go)")
        c_status = "OK" if c_lib["ok"] else f"ERREUR ({c_lib.get('error')})"
        print(f"  libthemeteo.so   : {c_status}")
        print(f"  Imports requis   : {'OK' if imports_ok else 'INCOMPLET'}")
        for mod, res in import_results.items():
            if not res["ok"]:
                print(f"    ❌ {mod} : {res['error']}")
        print("  Variables env    : " + ", ".join(f"{k}={'oui' if v else 'non'}" for k, v in report["env_present"].items()))
        print("=" * 72)

    return 0 if healthy else 1


def run_probe_only(active_models: Sequence[str], output_dir: Path) -> Dict[str, Any]:
    from src.watcher.upstream_checker import (
        check_aifs_upstream,
        check_arome_upstream,
        check_arpege_upstream,
        check_ecmwf_0p1_upstream,
        get_latest_local_state,
        is_strictly_newer_run,
    )

    state_file = Path(output_dir) / ".pipeline_state.json"
    local_state = get_latest_local_state(state_file)
    details: Dict[str, Any] = {}
    has_new = False

    if "arpege" in active_models:
        latest, ok, detail = check_arpege_upstream()
        local_rt = local_state.get("arpege_latest_run")
        is_new = bool(ok and is_strictly_newer_run(latest, local_rt))
        has_new = has_new or is_new
        details["arpege"] = {"latest": latest, "local": local_rt, "ok": ok, "is_new": is_new, "detail": detail}

    if "arome" in active_models:
        latest, ok, detail = check_arome_upstream()
        local_rt = local_state.get("arome_latest_run")
        is_new = bool(ok and is_strictly_newer_run(latest, local_rt))
        has_new = has_new or is_new
        details["arome"] = {"latest": latest, "local": local_rt, "ok": ok, "is_new": is_new, "detail": detail}

    if "ifs-short" in active_models or "ifs-medium" in active_models:
        short_rt, med_rt, detail = check_ecmwf_0p1_upstream()
        if "ifs-short" in active_models:
            local_rt = local_state.get("ifs_0p1_latest_run")
            is_new = bool(is_strictly_newer_run(short_rt, local_rt))
            has_new = has_new or is_new
            details["ifs-short"] = {"latest": short_rt, "local": local_rt, "is_new": is_new, "detail": detail}
        if "ifs-medium" in active_models:
            local_rt = local_state.get("ifs_medium_0p1_latest_run")
            is_new = bool(is_strictly_newer_run(med_rt, local_rt))
            has_new = has_new or is_new
            details["ifs-medium"] = {"latest": med_rt, "local": local_rt, "is_new": is_new, "detail": detail}

    if "aifs" in active_models:
        latest, detail = check_aifs_upstream()
        local_rt = local_state.get("aifs_latest_run")
        is_new = bool(is_strictly_newer_run(latest, local_rt))
        has_new = has_new or is_new
        details["aifs"] = {"latest": latest, "local": local_rt, "is_new": is_new, "detail": detail}

    return {
        "models": list(active_models),
        "has_new_run": has_new,
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "details": details,
    }


def _parse_int_or_str(val: Optional[str]) -> Optional[Any]:
    if val is None:
        return None
    s = val.strip()
    if not s:
        return None
    return int(s) if s.isdigit() else s


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Point d'entrée conteneur TheMeteo (exécution isolée, diagnostic, sonde amont, synchro état S3/R2)."
    )
    parser.add_argument("--info", action="store_true", help="Affiche le diagnostic du conteneur et quitte.")
    parser.add_argument("--json", action="store_true", help="Sortie JSON pour --info.")
    parser.add_argument("--probe-only", action="store_true", help="Sonde uniquement l'amont pour les modèles actifs.")
    parser.add_argument("--fail-if-no-new", action="store_true", help="Avec --probe-only, retourne le code 10 si aucun nouveau run.")
    parser.add_argument("--models", type=str, default=None, help="Sous-ensemble CSV des modèles embarqués à exécuter.")
    parser.add_argument("--output-dir", type=str, default=None, help="Dossier d'état local (défaut: THEMETEO_DATA_DIR ou /state).")
    parser.add_argument("--threads", type=int, default=None, help="Nombre de threads réseau/calcul (défaut: vCPUs cgroup).")
    parser.add_argument("--source", type=str, default="ecmwf", help="Miroir ECMWF préféré (défaut: ecmwf).")
    parser.add_argument("--no-upload", action="store_true", help="Désactive l'upload Cloudflare R2.")
    parser.add_argument("--dry-run-upload", action="store_true", help="Simule l'upload Cloudflare R2.")
    parser.add_argument("--force", action="store_true", help="Force le retraitement même si le run existe déjà dans l'état.")
    parser.add_argument("--keep-bin", action="store_true", help="Conserve les fichiers .bin générés dans THEMETEO_RAM_DIR.")
    parser.add_argument("--debug", action="store_true", help="Active les logs de téléchargement détaillés.")
    parser.add_argument("--time", type=int, default=None, help="Heure de run globale forcée (ex: 0, 6, 12, 18).")
    parser.add_argument("--arpege-time", type=str, default=None, help="Run ARPEGE forcé (ex: 0 ou ISO UTC).")
    parser.add_argument("--ifs-short-time", type=str, default=None, help="Run IFS Short 0.1° forcé.")
    parser.add_argument("--ifs-medium-time", type=str, default=None, help="Run IFS Medium 0.1° forcé.")
    parser.add_argument("--aifs-time", type=str, default=None, help="Run AIFS forcé.")
    parser.add_argument("--state-uri", type=str, default=None, help="URI S3/R2 pour synchro d'état (s3://bucket/prefix).")
    parser.add_argument("--sync-state", action="store_true", help="Force la synchro d'état retour même avec --no-upload.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    os.environ.setdefault("THEMETEO_DEDICATED", "1")
    os.environ.setdefault("THEMETEO_NO_BUSY_LOCK", "1")

    manifest = load_manifest()
    try:
        baked_models = resolve_baked_models(manifest)
        active_models = resolve_active_models(baked_models, args.models)
    except ValueError as exc:
        print(f"❌ [Entrypoint] {exc}", file=sys.stderr, flush=True)
        return 2

    if args.info:
        return run_info(manifest, active_models, as_json=args.json)

    output_dir = Path(args.output_dir or os.environ.get("THEMETEO_DATA_DIR") or "/state")
    output_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("THEMETEO_DATA_DIR", str(output_dir))

    threads = args.threads if args.threads and args.threads > 0 else detect_cgroup_vcpus()
    os.environ["THEMETEO_MAX_WORKERS"] = str(threads)

    try:
        state_target = parse_state_uri(args.state_uri)
    except ValueError as exc:
        print(f"❌ [Entrypoint] {exc}", file=sys.stderr, flush=True)
        return 2

    sync: Optional[RemoteStateSync] = None
    if state_target is not None:
        bucket, prefix = state_target
        sync = RemoteStateSync(bucket=bucket, prefix=prefix, output_dir=output_dir, models=active_models)
        sync.pull()

    if args.probe_only:
        probe_res = run_probe_only(active_models, output_dir)
        print(json.dumps(probe_res, indent=2, ensure_ascii=False))
        if args.fail_if_no_new and not probe_res["has_new_run"]:
            return 10
        return 0

    flags = build_orchestrator_flags(active_models)
    dedicated_server = os.environ.get("THEMETEO_DEDICATED", "1").strip().lower() in ("1", "true", "yes", "oui")
    upload_provider = (os.environ.get("UPLOAD_PROVIDER") or "cloudflare").strip().lower()
    effective_no_upload = bool(args.no_upload or upload_provider == "none")

    print(
        f"🚀 [Entrypoint] Démarrage orchestrateur | modèles={active_models} | threads={threads} "
        f"| dedicated={dedicated_server} | upload={upload_provider if not effective_no_upload else 'disabled'} "
        f"| output_dir={output_dir}",
        flush=True,
    )

    from src.orchestrator.runner import DynamicPipelineOrchestrator

    orchestrator = DynamicPipelineOrchestrator(
        output_dir=str(output_dir),
        run_time=args.time,
        source=args.source,
        threads=threads,
        no_arome=flags["no_arome"],
        no_arpege=flags["no_arpege"],
        no_ifs=flags["no_ifs"],
        no_ifs_0p1=flags["no_ifs_0p1"],
        no_ifs_medium_0p1=flags["no_ifs_medium_0p1"],
        no_aifs=flags["no_aifs"],
        no_upload=effective_no_upload,
        dry_run_upload=args.dry_run_upload,
        debug=args.debug,
        dedicated_server=dedicated_server,
        keep_bin=args.keep_bin,
        force=args.force,
        arpege_run_time=_parse_int_or_str(args.arpege_time),
        ifs_run_time=_parse_int_or_str(args.aifs_time),
        ifs_0p1_run_time=_parse_int_or_str(args.ifs_short_time),
        ifs_medium_0p1_run_time=_parse_int_or_str(args.ifs_medium_time),
    )

    exit_code = 0
    try:
        orchestrator.run()
    except SystemExit as exc:
        if exc.code is None:
            exit_code = 0
        elif isinstance(exc.code, int):
            exit_code = exc.code
        else:
            print(str(exc.code), file=sys.stderr, flush=True)
            exit_code = 1

    if sync is not None and exit_code == 0 and (not args.no_upload or args.sync_state):
        sync.push()

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
