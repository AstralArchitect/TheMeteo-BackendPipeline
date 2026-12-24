"""Génération des artefacts OCI (Containerfile, manifeste, scripts Podman/Docker, Google Cloud Batch)."""

import base64
import json
import os
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .catalog import (
    ARCH_FLAGS_MAP,
    LONG_TERM_RAM_TMPFS_THRESHOLD_GB,
    MODEL_CATALOG,
    UPLOAD_PROVIDER_SECRETS,
    collect_files,
    collect_import_checks,
    collect_python_packages,
    collect_required_secrets,
    compute_local_sizing,
    compute_sizing,
    default_bundle_name,
    normalize_upload_provider,
)

DEFAULT_BASE_IMAGE = "python:3.12-slim-trixie"
DEFAULT_GCP_REGION = "europe-west9"
DEFAULT_GCP_REPO = "themeteo"
DEFAULT_GCP_PROJECT_PLACEHOLDER = "YOUR_GCP_PROJECT_ID"
DEFAULT_GCS_STATE_BUCKET_PLACEHOLDER = "YOUR_GCS_STATE_BUCKET"
DEFAULT_R2_BUCKET = "themeteo-server-database"
DEFAULT_STATE_PREFIX = "_state"


def _detect_git_commit(repo_root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        commit = res.stdout.strip()
        return commit if commit else "unknown"
    except Exception:
        return "unknown"


def _map_source_to_container_dest(rel_path: str) -> Tuple[str, str]:
    """Mappe 'core/src/...' vers '/app/src/...' en préservant les dossiers."""
    prefix = "core/"
    if not rel_path.startswith(prefix):
        raise ValueError(f"Chemin source inattendu hors {prefix} : {rel_path}")
    inner = rel_path[len(prefix):]
    if rel_path.endswith("/"):
        return rel_path, f"/app/{inner}"
    return rel_path, f"/app/{inner}"


def _validate_copy_sources(repo_root: Path, files: Sequence[str]) -> None:
    missing: List[str] = []
    for rel in files:
        target = repo_root / rel.rstrip("/")
        if rel.endswith("/"):
            if not target.is_dir():
                missing.append(rel)
        else:
            if not target.is_file():
                missing.append(rel)
    if missing:
        raise FileNotFoundError(
            "Fichiers sources requis introuvables dans le dépôt : " + ", ".join(missing)
        )


def _render_containerfile(
    base_image: str,
    arch_flags: str,
    packages: Sequence[str],
    files: Sequence[str],
    manifest_json: str,
    models: Sequence[str],
    sizing: Dict[str, Any],
) -> str:
    has_numba = "numba" in packages
    pkg_str = " ".join(packages)
    manifest_b64 = base64.b64encode(manifest_json.encode("utf-8")).decode("ascii")

    copy_lines = []
    for rel in files:
        src, dst = _map_source_to_container_dest(rel)
        copy_lines.append(f"COPY {src} {dst}")

    mkdir_dirs = ["/ram", "/state"]
    if has_numba:
        mkdir_dirs.append("/cache/numba")
    mkdir_cmd = " ".join(mkdir_dirs)

    env_lines = [
        '    PATH="/opt/venv/bin:$PATH" \\',
        '    PYTHONPATH="/app" \\',
        '    PYTHONUNBUFFERED="1" \\',
        '    THEMETEO_RAM_DIR="/ram" \\',
        '    THEMETEO_DATA_DIR="/state" \\',
        '    THEMETEO_DEDICATED="1" \\',
        '    THEMETEO_NO_BUSY_LOCK="1" \\',
        f'    THEMETEO_MODELS="{",".join(models)}" \\',
        f'    THEMETEO_MAX_WORKERS="{sizing["vcpu"]}" \\',
        f'    OMP_NUM_THREADS="{sizing["vcpu"]}"',
    ]
    if has_numba:
        env_lines[-1] = env_lines[-1] + " \\"
        env_lines.append('    NUMBA_CACHE_DIR="/cache/numba"')

    lines = [
        "# syntax=docker/dockerfile:1",
        f"ARG BASE_IMAGE={base_image}",
        "",
        "FROM ${BASE_IMAGE} AS builder",
        "COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv",
        "RUN apt-get update && apt-get install -y --no-install-recommends \\",
        "        gcc \\",
        "        make \\",
        "        pkg-config \\",
        "        libeccodes-dev \\",
        "        libaec-dev \\",
        "    && rm -rf /var/lib/apt/lists/*",
        "COPY core/c_core /build/c_core",
        f'RUN make -C /build/c_core clean && make -C /build/c_core ARCH_FLAGS="{arch_flags}"',
        f"RUN uv venv /opt/venv && uv pip install --python /opt/venv/bin/python --no-cache {pkg_str}",
        "",
        "FROM ${BASE_IMAGE} AS runtime",
        "RUN apt-get update && apt-get install -y --no-install-recommends \\",
        "        libeccodes-tools \\",
        "        libaec0 \\",
        "        libgomp1 \\",
        "        ca-certificates \\",
        "    && rm -rf /var/lib/apt/lists/*",
        "COPY --from=builder /opt/venv /opt/venv",
        "WORKDIR /app",
        "COPY --from=builder /build/c_core/libthemeteo.so /app/c_core/libthemeteo.so",
    ]
    lines.extend(copy_lines)
    lines.extend([
        f'RUN python -c "import base64, pathlib; pathlib.Path(\'/app/container_manifest.json\').write_bytes(base64.b64decode(\'{manifest_b64}\'))"',
        f"RUN mkdir -p {mkdir_cmd}",
        "ENV \\",
    ])
    lines.extend(env_lines)
    lines.extend([
        'ENTRYPOINT ["python", "-m", "src.container_entrypoint"]',
        "CMD []",
        "",
    ])
    return "\n".join(lines)


def _render_run_local_sh(
    image_tag: str,
    local_sizing: Dict[str, Any],
    has_numba: bool,
    is_long: bool,
) -> str:
    numba_setup = ""
    numba_mount = ""
    if has_numba:
        numba_setup = (
            'NUMBA_CACHE_HOST="${NUMBA_CACHE_HOST:-${SCRIPT_DIR}/numba_cache}"\n'
            'mkdir -p "${NUMBA_CACHE_HOST}"\n'
        )
        numba_mount = '    -v "${NUMBA_CACHE_HOST}:/cache/numba${VOL_SUFFIX}" \\\n'

    threshold_kb = int(LONG_TERM_RAM_TMPFS_THRESHOLD_GB * 1024 * 1024)
    if is_long:
        ram_mode_block = f"""if [[ -z "${{RAM_MODE:-}}" ]]; then
    if [[ "${{HOST_RAM_AVAIL_KB}}" =~ ^[0-9]+$ ]] && (( HOST_RAM_AVAIL_KB >= {threshold_kb} )); then
        RAM_MODE="tmpfs"
    elif [[ "${{HOST_RAM_AVAIL_KB}}" == "0" ]] && (( HOST_RAM_GB >= {int(LONG_TERM_RAM_TMPFS_THRESHOLD_GB)} )); then
        RAM_MODE="tmpfs"
    else
        RAM_MODE="disk"
    fi
fi
"""
    else:
        ram_mode_block = 'RAM_MODE="${RAM_MODE:-tmpfs}"\n'

    return f"""#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
REPO_ROOT="$(cd "${{SCRIPT_DIR}}/../../.." && pwd)"

# En mode local, le conteneur prend toute la machine (détection dynamique hôte)
HOST_CPUS="$(nproc 2>/dev/null || echo {local_sizing["vcpu"]})"
HOST_RAM_KB="$(awk '/^MemTotal:/ {{print $2}}' /proc/meminfo 2>/dev/null || echo 0)"
HOST_RAM_AVAIL_KB="$(awk '/^MemAvailable:/ {{print $2}}' /proc/meminfo 2>/dev/null || echo 0)"
if [[ "${{HOST_RAM_KB}}" =~ ^[0-9]+$ ]] && (( HOST_RAM_KB > 0 )); then
    HOST_RAM_GB="$(( HOST_RAM_KB / 1024 / 1024 ))"
    if (( HOST_RAM_GB < 1 )); then HOST_RAM_GB=1; fi
else
    HOST_RAM_GB="{local_sizing["ram_gb"]}"
fi

IMAGE_TAG="${{IMAGE_TAG:-{image_tag}}}"
VCPU="${{VCPU:-${{HOST_CPUS}}}}"
RAM_GB="${{RAM_GB:-${{HOST_RAM_GB}}}}"
SAFE_TMPFS_GB="$(( HOST_RAM_GB * 70 / 100 ))"
if (( SAFE_TMPFS_GB < 4 )); then SAFE_TMPFS_GB=4; fi
if (( SAFE_TMPFS_GB > 32 )); then SAFE_TMPFS_GB=32; fi
MAX_TMPFS_GB="$(( RAM_GB > 1 ? RAM_GB - 1 : 1 ))"
if (( SAFE_TMPFS_GB > MAX_TMPFS_GB )); then SAFE_TMPFS_GB="${{MAX_TMPFS_GB}}"; fi
TMPFS_GB="${{TMPFS_GB:-${{SAFE_TMPFS_GB}}}}"
THEMETEO_DEDICATED="${{THEMETEO_DEDICATED:-1}}"
CPUSET_CPUS="${{CPUSET_CPUS:-}}"
STATE_DIR="${{STATE_DIR:-${{SCRIPT_DIR}}/state}}"
RAM_DISK_DIR="${{RAM_DISK_DIR:-${{SCRIPT_DIR}}/ram_disk}}"
ENV_FILE="${{ENV_FILE:-${{REPO_ROOT}}/core/.env}}"

{ram_mode_block}
if [[ -n "${{CONTAINER_ENGINE:-}}" ]]; then
    ENGINE="${{CONTAINER_ENGINE}}"
elif command -v podman >/dev/null 2>&1; then
    ENGINE="podman"
elif command -v docker >/dev/null 2>&1; then
    ENGINE="docker"
else
    echo "❌ Ni podman ni docker n'est disponible dans PATH." >&2
    exit 1
fi

mkdir -p "${{STATE_DIR}}"
{numba_setup}
VOL_SUFFIX=""
if command -v getenforce >/dev/null 2>&1 && [[ "$(getenforce 2>/dev/null || true)" == "Enforcing" ]]; then
    VOL_SUFFIX=":Z"
fi

RAM_MOUNT_ARGS=()
if [[ "${{RAM_MODE}}" == "tmpfs" ]]; then
    RAM_MOUNT_ARGS=(--mount "type=tmpfs,destination=/ram,tmpfs-size=${{TMPFS_GB}}g")
else
    mkdir -p "${{RAM_DISK_DIR}}"
    RAM_MOUNT_ARGS=(-v "${{RAM_DISK_DIR}}:/ram${{VOL_SUFFIX}}")
fi

ENV_ARGS=()
if [[ -f "${{ENV_FILE}}" ]]; then
    ENV_ARGS+=(--env-file "${{ENV_FILE}}")
fi

EXTRA_CPU_ARGS=()
if [[ -n "${{CPUSET_CPUS}}" ]]; then
    EXTRA_CPU_ARGS+=(--cpuset-cpus "${{CPUSET_CPUS}}")
fi

exec "${{ENGINE}}" run --rm \\
    --cpus "${{VCPU}}" \\
    "${{EXTRA_CPU_ARGS[@]}}" \\
    --memory "${{RAM_GB}}g" \\
    "${{RAM_MOUNT_ARGS[@]}}" \\
    -e "THEMETEO_DEDICATED=${{THEMETEO_DEDICATED}}" \\
    -e "THEMETEO_MAX_WORKERS=${{VCPU}}" \\
    -e "OMP_NUM_THREADS=${{VCPU}}" \\
    -v "${{STATE_DIR}}:/state${{VOL_SUFFIX}}" \\
{numba_mount}    "${{ENV_ARGS[@]}}" \\
    "${{IMAGE_TAG}}" \\
    "$@"
"""


def _build_cloud_batch_spec(
    name: str,
    models: Sequence[str],
    sizing: Dict[str, Any],
    required_secrets: Sequence[str],
    gcp_project: str,
    gcp_region: str,
    gcp_repo: str,
    r2_bucket: str,
    gcs_state_bucket: str,
    state_prefix: str,
    upload_provider: str = "cloudflare",
    gcp_service_account: Optional[str] = None,
    gcp_instance_template: Optional[str] = None,
) -> Dict[str, Any]:
    provider = normalize_upload_provider(upload_provider)
    image_uri = f"{gcp_region}-docker.pkg.dev/{gcp_project}/{gcp_repo}/themeteo-{name}:latest"
    secret_names = list(UPLOAD_PROVIDER_SECRETS.get(provider, ()))
    for s in required_secrets:
        if s not in secret_names:
            secret_names.append(s)

    secret_vars = {
        key: f"projects/{gcp_project}/secrets/{key}/versions/latest"
        for key in secret_names
    }

    clean_prefix = state_prefix.strip("/")
    remote_parts = [gcs_state_bucket.strip("/")]
    if clean_prefix:
        remote_parts.append(clean_prefix)
    remote_parts.append(name)
    gcs_remote_path = "/".join(remote_parts)

    env_vars: Dict[str, str] = {
        "UPLOAD_PROVIDER": provider,
        "THEMETEO_RAM_DIR": "/ram",
        "THEMETEO_DATA_DIR": "/state",
        "THEMETEO_DEDICATED": "1",
        "THEMETEO_NO_BUSY_LOCK": "1",
        "THEMETEO_MODELS": ",".join(models),
        "THEMETEO_MAX_WORKERS": str(sizing["vcpu"]),
        "OMP_NUM_THREADS": str(sizing["vcpu"]),
    }
    if provider == "cloudflare":
        env_vars["R2_BUCKET_NAME"] = r2_bucket

    if gcp_instance_template:
        instances_entry: Dict[str, Any] = {
            "instanceTemplate": gcp_instance_template,
        }
    else:
        instances_entry = {
            "policy": {
                "machineType": sizing["gcp_machine_type"],
                "provisioningModel": "SPOT",
                "bootDisk": {
                    "type": "pd-balanced",
                    "sizeGb": 30,
                },
            }
        }

    allocation_policy: Dict[str, Any] = {
        "instances": [instances_entry],
    }
    if gcp_service_account:
        allocation_policy["serviceAccount"] = {"email": gcp_service_account}

    return {
        "taskGroups": [
            {
                "taskCount": 1,
                "taskSpec": {
                    "volumes": [
                        {
                            "gcs": {
                                "remotePath": gcs_remote_path,
                            },
                            "mountPath": "/mnt/disks/state",
                        }
                    ],
                    "runnables": [
                        {
                            "container": {
                                "imageUri": image_uri,
                                "volumes": [
                                    "/mnt/disks/state:/state:rw",
                                ],
                                "options": f"--tmpfs /ram:rw,size={sizing['tmpfs_gb']}g",
                            },
                            "environment": {
                                "variables": env_vars,
                                "secretVariables": secret_vars,
                            },
                        }
                    ],
                    "computeResource": {
                        "cpuMilli": sizing["vcpu"] * 1000,
                        "memoryMib": sizing["ram_gb"] * 1024,
                    },
                    "maxRetryCount": 2,
                    "maxRunDuration": f"{sizing['max_run_duration_s']}s",
                },
            }
        ],
        "allocationPolicy": allocation_policy,
        "logsPolicy": {
            "destination": "CLOUD_LOGGING",
        },
    }


def _render_deploy_cloud_batch_sh(
    name: str,
    image_tag: str,
    gcp_project: str,
    gcp_region: str,
    gcp_repo: str,
) -> str:
    return f"""#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
GCP_PROJECT="${{GCP_PROJECT:-{gcp_project}}}"
GCP_REGION="${{GCP_REGION:-{gcp_region}}}"
GCP_REPO="${{GCP_REPO:-{gcp_repo}}}"
LOCAL_TAG="${{IMAGE_TAG:-{image_tag}}}"
REMOTE_URI="${{GCP_REGION}}-docker.pkg.dev/${{GCP_PROJECT}}/${{GCP_REPO}}/themeteo-{name}:latest"
JOB_CONFIG="${{SCRIPT_DIR}}/cloud_batch_job.json"

PUSH_ONLY=0
SUBMIT_ONLY=0
for arg in "$@"; do
    case "${{arg}}" in
        --push-only) PUSH_ONLY=1 ;;
        --submit-only) SUBMIT_ONLY=1 ;;
        -h|--help)
            echo "Usage : $0 [--push-only | --submit-only]"
            exit 0
            ;;
        *)
            echo "Option inconnue : ${{arg}}" >&2
            exit 2
            ;;
    esac
done

if [[ "${{GCP_PROJECT}}" == "{DEFAULT_GCP_PROJECT_PLACEHOLDER}" || -z "${{GCP_PROJECT}}" ]]; then
    echo "❌ Définissez GCP_PROJECT (ou régénérez le bundle avec --gcp-project <id>)." >&2
    exit 1
fi

if [[ "${{SUBMIT_ONLY}}" -eq 0 ]]; then
    if [[ -n "${{CONTAINER_ENGINE:-}}" ]]; then
        ENGINE="${{CONTAINER_ENGINE}}"
    elif command -v podman >/dev/null 2>&1; then
        ENGINE="podman"
    elif command -v docker >/dev/null 2>&1; then
        ENGINE="docker"
    else
        echo "❌ Ni podman ni docker n'est disponible dans PATH." >&2
        exit 1
    fi

    echo "🔑 Authentification Artifact Registry (${{GCP_REGION}})..."
    gcloud auth configure-docker "${{GCP_REGION}}-docker.pkg.dev" --quiet

    echo "🏷️  Tag & push : ${{LOCAL_TAG}} -> ${{REMOTE_URI}}"
    "${{ENGINE}}" tag "${{LOCAL_TAG}}" "${{REMOTE_URI}}"
    "${{ENGINE}}" push "${{REMOTE_URI}}"
fi

if [[ "${{PUSH_ONLY}}" -eq 0 ]]; then
    if grep -q "{DEFAULT_GCS_STATE_BUCKET_PLACEHOLDER}" "${{JOB_CONFIG}}"; then
        echo "❌ Définissez le bucket GCS d'état (régénérez le bundle avec --gcs-state-bucket <bucket>)." >&2
        exit 1
    fi
    JOB_NAME="themeteo-{name}-$(date -u +%Y%m%d-%H%M%S)"
    echo "🚀 Soumission du job Google Cloud Batch : ${{JOB_NAME}}"
    gcloud batch jobs submit "${{JOB_NAME}}" \\
        --location "${{GCP_REGION}}" \\
        --project "${{GCP_PROJECT}}" \\
        --config "${{JOB_CONFIG}}"
fi
"""


def _render_bundle_readme(
    name: str,
    image_tag: str,
    models: Sequence[str],
    packages: Sequence[str],
    sizing: Dict[str, Any],
    required_secrets: Sequence[str],
    gcp_project: str,
    gcp_region: str,
    gcp_repo: str,
    r2_bucket: str,
    gcs_state_bucket: str,
    state_prefix: str,
    arch_flags: str,
    upload_provider: str = "cloudflare",
) -> str:
    provider = normalize_upload_provider(upload_provider)
    models_md = "\n".join(f"- `{m}` — {MODEL_CATALOG[m]['label']}" for m in models)
    secrets_list = list(UPLOAD_PROVIDER_SECRETS.get(provider, ())) + [
        s for s in required_secrets if s not in UPLOAD_PROVIDER_SECRETS.get(provider, ())
    ]
    secrets_md = "\n".join(
        f"gcloud secrets create {s} --project=\"{gcp_project}\" --data-file=-"
        for s in secrets_list
    ) or "# Aucun secret requis"
    clean_prefix = state_prefix.strip("/")
    remote_parts = [gcs_state_bucket.strip("/")]
    if clean_prefix:
        remote_parts.append(clean_prefix)
    remote_parts.append(name)
    gcs_remote_path = "/".join(remote_parts)
    return f"""# Bundle conteneur TheMeteo — `{name}`

Image locale : `{image_tag}`
Fournisseur d'upload : `{provider}`
Architecture C : `{arch_flags}`
Dimensionnement : **{sizing["vcpu"]} vCPU**, **{sizing["ram_gb"]} Go RAM**, **tmpfs `/ram` = {sizing["tmpfs_gb"]} Go**, timeout `{sizing["max_run_duration_s"]}s`
Type de VM GCP : `{sizing["gcp_machine_type"]}` (`SPOT`)

## Modèles embarqués

{models_md}

## Dépendances Python ({len(packages)})

`{", ".join(packages)}`

## Tests et exécution locale (Podman prioritaire, repli Docker)

Le mode local reste inchangé : `./run_local.sh` monte le dossier local `./state` sur `/state` et lit `core/.env`.

```bash
# Diagnostic complet (manifeste, libthemeteo.so, imports Python, RAM/tmpfs)
./run_local.sh --info

# Sonde amont uniquement pour les modèles embarqués
./run_local.sh --probe-only

# Exécution complète locale sans upload
./run_local.sh --no-upload --force
```

## Déploiement Google Cloud Batch (state & history sur GCS)

- **State & history** : bucket GCS `gs://{gcs_remote_path}` monté nativement sur `/state` (même région `{gcp_region}` = 0 € d'egress, accès via IAM sans clé GCS).
- **Uploads produits finaux** : `{provider}` (cible R2 par défaut : `{r2_bucket}`).

1. Créer le bucket GCS d'état/historique dans la même région que Cloud Batch (une seule fois) :

```bash
gcloud storage buckets create gs://{gcs_state_bucket} \\
    --project={gcp_project} \\
    --location={gcp_region} \\
    --uniform-bucket-level-access
```

2. Créer les secrets nécessaires dans Secret Manager :

```bash
{secrets_md}
```

3. Donner au compte de service Compute/Batch l'accès aux secrets et au bucket GCS :

```bash
PROJECT_NUM=$(gcloud projects describe "{gcp_project}" --format='value(projectNumber)')
SA="serviceAccount:${{PROJECT_NUM}}-compute@developer.gserviceaccount.com"

gcloud projects add-iam-policy-binding "{gcp_project}" \\
    --member="${{SA}}" \\
    --role="roles/secretmanager.secretAccessor"

gcloud storage buckets add-iam-policy-binding gs://{gcs_state_bucket} \\
    --member="${{SA}}" \\
    --role="roles/storage.objectAdmin"
```

4. Créer le dépôt Artifact Registry (une seule fois) :

```bash
gcloud artifacts repositories create {gcp_repo} \\
    --repository-format=docker \\
    --location={gcp_region} \\
    --project={gcp_project}
```

5. Pousser l'image et soumettre le job :

```bash
./deploy_cloud_batch.sh
# ou séparément :
./deploy_cloud_batch.sh --push-only
./deploy_cloud_batch.sh --submit-only
```
"""


def _chmod_exec(path: Path) -> None:
    mode = path.stat().st_mode
    path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def generate_bundle(
    repo_root: Path,
    models: Sequence[str],
    name: Optional[str] = None,
    image_tag: Optional[str] = None,
    arch: str = "portable",
    base_image: str = DEFAULT_BASE_IMAGE,
    vcpu_override: Optional[int] = None,
    ram_gb_override: Optional[int] = None,
    tmpfs_gb_override: Optional[int] = None,
    output_dir: Optional[Path] = None,
    gcp_project: str = DEFAULT_GCP_PROJECT_PLACEHOLDER,
    gcp_region: str = DEFAULT_GCP_REGION,
    gcp_repo: str = DEFAULT_GCP_REPO,
    r2_bucket: str = DEFAULT_R2_BUCKET,
    gcs_state_bucket: str = DEFAULT_GCS_STATE_BUCKET_PLACEHOLDER,
    state_prefix: str = DEFAULT_STATE_PREFIX,
    upload_provider: str = "cloudflare",
    gcp_service_account: Optional[str] = None,
    gcp_instance_template: Optional[str] = None,
) -> Dict[str, Any]:
    """Génère le bundle complet dans build/containers/<name>/ (ou output_dir)."""
    if arch not in ARCH_FLAGS_MAP:
        raise ValueError(f"Architecture invalide : {arch!r} (attendu 'portable' ou 'native').")
    provider = normalize_upload_provider(upload_provider)

    repo_root = Path(repo_root).resolve()
    bundle_name = name or default_bundle_name(models)
    tag = image_tag or f"themeteo-{bundle_name}:latest"
    arch_flags = ARCH_FLAGS_MAP[arch]
    packages = collect_python_packages(models, upload_provider=provider)
    files = collect_files(models)
    required_secrets = collect_required_secrets(models)
    import_checks = collect_import_checks(models, upload_provider=provider)
    sizing = compute_sizing(
        models,
        vcpu_override=vcpu_override,
        ram_gb_override=ram_gb_override,
        tmpfs_gb_override=tmpfs_gb_override,
    )
    local_sizing = compute_local_sizing(models)
    is_long_bundle = any(MODEL_CATALOG[m]["group"] == "long" for m in models)

    _validate_copy_sources(repo_root, files)

    target_dir = Path(output_dir).resolve() if output_dir else (repo_root / "build" / "containers" / bundle_name)
    target_dir.mkdir(parents=True, exist_ok=True)

    manifest: Dict[str, Any] = {
        "schema_version": 1,
        "name": bundle_name,
        "image_tag": tag,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_commit": _detect_git_commit(repo_root),
        "models": list(models),
        "upload_provider": provider,
        "python_packages": packages,
        "arch": arch,
        "arch_flags": arch_flags,
        "base_image": base_image,
        "sizing": sizing,
        "local_sizing": local_sizing,
        "required_secrets": required_secrets,
        "import_checks": import_checks,
    }
    manifest_json = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"

    containerfile_text = _render_containerfile(
        base_image=base_image,
        arch_flags=arch_flags,
        packages=packages,
        files=files,
        manifest_json=manifest_json,
        models=models,
        sizing=sizing,
    )
    run_local_text = _render_run_local_sh(
        image_tag=tag,
        local_sizing=local_sizing,
        has_numba=("numba" in packages),
        is_long=is_long_bundle,
    )
    cloud_batch_spec = _build_cloud_batch_spec(
        name=bundle_name,
        models=models,
        sizing=sizing,
        required_secrets=required_secrets,
        gcp_project=gcp_project,
        gcp_region=gcp_region,
        gcp_repo=gcp_repo,
        r2_bucket=r2_bucket,
        gcs_state_bucket=gcs_state_bucket,
        state_prefix=state_prefix,
        upload_provider=provider,
        gcp_service_account=gcp_service_account,
        gcp_instance_template=gcp_instance_template,
    )
    deploy_sh_text = _render_deploy_cloud_batch_sh(
        name=bundle_name,
        image_tag=tag,
        gcp_project=gcp_project,
        gcp_region=gcp_region,
        gcp_repo=gcp_repo,
    )
    readme_text = _render_bundle_readme(
        name=bundle_name,
        image_tag=tag,
        models=models,
        packages=packages,
        sizing=sizing,
        required_secrets=required_secrets,
        gcp_project=gcp_project,
        gcp_region=gcp_region,
        gcp_repo=gcp_repo,
        r2_bucket=r2_bucket,
        gcs_state_bucket=gcs_state_bucket,
        state_prefix=state_prefix,
        arch_flags=arch_flags,
        upload_provider=provider,
    )

    manifest_path = target_dir / "container_manifest.json"
    containerfile_path = target_dir / "Containerfile"
    run_local_path = target_dir / "run_local.sh"
    cloud_batch_path = target_dir / "cloud_batch_job.json"
    deploy_sh_path = target_dir / "deploy_cloud_batch.sh"
    readme_path = target_dir / "README.md"

    manifest_path.write_text(manifest_json, encoding="utf-8")
    containerfile_path.write_text(containerfile_text, encoding="utf-8")
    run_local_path.write_text(run_local_text, encoding="utf-8")
    _chmod_exec(run_local_path)
    cloud_batch_path.write_text(json.dumps(cloud_batch_spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    deploy_sh_path.write_text(deploy_sh_text, encoding="utf-8")
    _chmod_exec(deploy_sh_path)
    readme_path.write_text(readme_text, encoding="utf-8")

    return {
        "name": bundle_name,
        "image_tag": tag,
        "bundle_dir": target_dir,
        "manifest": manifest,
        "files_written": {
            "manifest": manifest_path,
            "containerfile": containerfile_path,
            "run_local": run_local_path,
            "cloud_batch_job": cloud_batch_path,
            "deploy_cloud_batch": deploy_sh_path,
            "readme": readme_path,
        },
    }


def detect_engine(preferred: str = "auto") -> str:
    """Détecte podman en priorité, puis docker."""
    pref = (preferred or "auto").strip().lower()
    if pref == "auto":
        for cand in ("podman", "docker"):
            if shutil.which(cand):
                return cand
        raise RuntimeError("Aucun moteur OCI détecté (installez podman ou docker).")
    if pref not in ("podman", "docker"):
        raise ValueError(f"Moteur OCI invalide : {preferred!r} (auto, podman, docker).")
    if not shutil.which(pref):
        raise RuntimeError(f"Le moteur OCI demandé '{pref}' est introuvable dans PATH.")
    return pref


def build_image(
    repo_root: Path,
    containerfile: Path,
    image_tag: str,
    engine: str = "auto",
    run_smoke_test: bool = True,
) -> Dict[str, Any]:
    """Construit l'image OCI localement puis exécute le smoke test --info."""
    resolved_engine = detect_engine(engine)
    cmd = [
        resolved_engine,
        "build",
        "-f",
        str(containerfile),
        "-t",
        image_tag,
        str(repo_root),
    ]
    print(f"🔨 Construction ({resolved_engine}) : {' '.join(cmd)}", flush=True)
    build_res = subprocess.run(cmd, cwd=str(repo_root))
    if build_res.returncode != 0:
        raise RuntimeError(f"Échec de construction de l'image '{image_tag}' (code {build_res.returncode}).")

    smoke_ok: Optional[bool] = None
    if run_smoke_test:
        smoke_cmd = [resolved_engine, "run", "--rm", image_tag, "--info"]
        print(f"🧪 Smoke test : {' '.join(smoke_cmd)}", flush=True)
        smoke_res = subprocess.run(smoke_cmd, cwd=str(repo_root))
        smoke_ok = smoke_res.returncode == 0
        if not smoke_ok:
            raise RuntimeError(f"Le smoke test '{image_tag} --info' a échoué (code {smoke_res.returncode}).")

    return {"engine": resolved_engine, "image_tag": image_tag, "smoke_test_ok": smoke_ok}
