"""Registre déclaratif des modèles météo TheMeteo, presets, fichiers minimaux et dimensionnement."""

import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

LONG_TERM_RAM_TMPFS_THRESHOLD_GB: float = 22.0

BASE_PYTHON_PACKAGES: Tuple[str, ...] = (
    "numpy",
    "requests",
    "boto3",
    "zstandard",
    "protobuf",
)

COMMON_FILES: Tuple[str, ...] = (
    "core/src/__init__.py",
    "core/src/container_entrypoint.py",
    "core/src/pipeline_orchestrator.py",
    "core/src/orchestrator/",
    "core/src/c_bridge/",
    "core/src/proto/",
    "core/src/upload_scripts/",
    "core/src/watcher/",
    "core/src/download_scripts/__init__.py",
    "core/src/utils/cleanup_runs.py",
    "core/src/utils/ram_storage.py",
    "core/src/utils/rounding.py",
    "core/src/utils/short_term_history.py",
)

MODEL_CATALOG: Dict[str, Dict[str, Any]] = {
    "arpege": {
        "label": "ARPEGE Europe 0.1° (100% C, OVH S3 SP1+SP2)",
        "group": "short",
        "extra_packages": (),
        "files": (
            "core/src/ARPEGE/",
            "core/src/download_scripts/download_arpege.py",
        ),
        "vcpu": 4,
        "ram_gb": 4,
        "tmpfs_gb": 2,
        "timeout_s": 900,
        "secrets": (),
        "import_checks": (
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
        "label": "AROME France 0.025° + PE-AROME WCS",
        "group": "short",
        "extra_packages": ("numba", "scipy", "eccodes", "cfgrib", "xarray"),
        "files": (
            "core/src/AROME/",
            "core/src/download_scripts/download_arome.py",
            "core/src/utils/variable_mesh_0p1.py",
        ),
        "vcpu": 8,
        "ram_gb": 12,
        "tmpfs_gb": 8,
        "timeout_s": 1200,
        "secrets": ("METEOFRANCE_API_KEY",),
        "import_checks": (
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
        "label": "AROME Altitude 0.025°/0.1° (C mmap, OVH S3 SP2/HP1/HP2/IP1/IP2/IP4)",
        "group": "short",
        "extra_packages": (),
        "files": (
            "core/src/AROME_ALT/",
            "core/src/download_scripts/download_arome_alt.py",
        ),
        "vcpu": 4,
        "ram_gb": 8,
        "tmpfs_gb": 6,
        "timeout_s": 1800,
        "secrets": (),
        "import_checks": (
            "numpy",
            "requests",
            "boto3",
            "google.protobuf",
            "src.AROME_ALT.create_arome_alt",
            "src.download_scripts.download_arome_alt",
        ),
    },
    "ifs-short": {
        "label": "IFS Short 0.1° maillage variable + downscale 0.25°",
        "group": "short",
        "extra_packages": ("eccodes", "ecmwf-opendata", "tqdm"),
        "files": (
            "core/src/IFS/__init__.py",
            "core/src/IFS/download_and_run_parse_ifs_0p1.py",
            "core/src/IFS/final_ifs_0p1.py",
            "core/src/download_scripts/download_ifs.py",
            "core/src/download_scripts/download_ifs_short_0p1.py",
            "core/src/utils/variable_mesh_0p1.py",
        ),
        "vcpu": 8,
        "ram_gb": 16,
        "tmpfs_gb": 10,
        "timeout_s": 1200,
        "secrets": (),
        "import_checks": (
            "eccodes",
            "ecmwf.opendata",
            "tqdm",
            "src.IFS.download_and_run_parse_ifs_0p1",
            "src.IFS.final_ifs_0p1",
        ),
    },
    "ifs-medium": {
        "label": "IFS Medium 0.1° maillage variable (50 membres, streaming C)",
        "group": "long",
        "extra_packages": ("eccodes", "ecmwf-opendata", "tqdm"),
        "files": (
            "core/src/IFS/__init__.py",
            "core/src/IFS/download_and_run_parse_ifs_medium_0p1.py",
            "core/src/IFS/final_ifs_medium_0p1.py",
            "core/src/download_scripts/download_ifs.py",
            "core/src/download_scripts/download_ifs_medium.py",
            "core/src/utils/variable_mesh_0p1.py",
        ),
        "vcpu": 16,
        "ram_gb": 24,
        "tmpfs_gb": 16,
        "timeout_s": 2100,
        "secrets": (),
        "import_checks": (
            "eccodes",
            "ecmwf.opendata",
            "tqdm",
            "src.IFS.download_and_run_parse_ifs_medium_0p1",
            "src.IFS.final_ifs_medium_0p1",
        ),
    },
    "aifs": {
        "label": "AIFS-ENS Long Terme standalone (J+8..J+14)",
        "group": "long",
        "extra_packages": ("numba", "eccodes", "cfgrib", "xarray", "ecmwf-opendata", "tqdm"),
        "files": (
            "core/src/AIFS/__init__.py",
            "core/src/AIFS/generate_aifs_global_forecast.py",
            "core/src/IFS/__init__.py",
            "core/src/IFS/extended_stream_writer.py",
            "core/src/IFS/parse_ifs_utils.py",
            "core/src/download_scripts/download_ifs.py",
        ),
        "vcpu": 16,
        "ram_gb": 24,
        "tmpfs_gb": 16,
        "timeout_s": 2100,
        "secrets": (),
        "import_checks": (
            "numba",
            "eccodes",
            "cfgrib",
            "xarray",
            "ecmwf.opendata",
            "src.AIFS.generate_aifs_global_forecast",
        ),
    },
}

MODEL_ORDER: Tuple[str, ...] = ("arpege", "arome", "ifs-short", "ifs-medium", "aifs")

PRESETS: Dict[str, Tuple[str, ...]] = {
    "short": ("arpege", "arome", "ifs-short"),
    "long": ("ifs-medium", "aifs"),
    "meteofrance": ("arpege", "arome"),
    "ecmwf": ("ifs-short", "ifs-medium", "aifs"),
    "all": MODEL_ORDER,
}

UPLOAD_PROVIDERS: Tuple[str, ...] = ("cloudflare", "gcp", "aws", "azure", "none")

UPLOAD_PROVIDER_EXTRA_PACKAGES: Dict[str, Tuple[str, ...]] = {
    "azure": ("azure-storage-blob",),
}

UPLOAD_PROVIDER_IMPORT_CHECKS: Dict[str, Tuple[str, ...]] = {
    "azure": ("azure.storage.blob",),
}

UPLOAD_PROVIDER_LABELS: Dict[str, str] = {
    "cloudflare": "Cloudflare R2",
    "gcp": "Google Cloud Storage (HMAC S3)",
    "aws": "AWS S3",
    "azure": "Azure Blob Storage",
    "none": "Aucun (local uniquement)",
}

UPLOAD_PROVIDER_SECRETS: Dict[str, Tuple[str, ...]] = {
    "cloudflare": ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"),
    "gcp": ("GCS_HMAC_ACCESS_KEY_ID", "GCS_HMAC_SECRET_ACCESS_KEY"),
    "aws": ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
    "azure": ("AZURE_STORAGE_CONNECTION_STRING",),
    "none": (),
}

ARCH_FLAGS_MAP: Dict[str, str] = {
    "portable": "-march=x86-64-v3",
    "native": "-march=native",
}


def normalize_upload_provider(raw: Optional[str]) -> str:
    """Valide et normalise le fournisseur d'upload."""
    val = (raw or "cloudflare").strip().lower()
    if val not in UPLOAD_PROVIDERS:
        raise ValueError(
            f"Fournisseur d'upload inconnu : {raw!r}. "
            f"Valeurs acceptées : {', '.join(UPLOAD_PROVIDERS)}"
        )
    return val


def resolve_models(raw_spec: str) -> List[str]:
    """Résout une liste de modèles/presets séparés par virgules en liste ordonnée dédoublonnée."""
    tokens = [t.strip().lower() for t in raw_spec.split(",") if t.strip()]
    if not tokens:
        raise ValueError("Aucun modèle spécifié.")

    selected: List[str] = []
    unknown: List[str] = []
    for tok in tokens:
        if tok in PRESETS:
            for m in PRESETS[tok]:
                if m not in selected:
                    selected.append(m)
        elif tok in MODEL_CATALOG:
            if tok not in selected:
                selected.append(tok)
        else:
            unknown.append(tok)

    if unknown:
        valid = ", ".join(list(MODEL_ORDER) + list(PRESETS.keys()))
        raise ValueError(
            f"Modèle(s) ou preset(s) inconnu(s) : {', '.join(unknown)}. "
            f"Valeurs acceptées : {valid}"
        )

    return [m for m in MODEL_ORDER if m in selected]


def collect_python_packages(models: Sequence[str], upload_provider: str = "cloudflare") -> List[str]:
    provider = normalize_upload_provider(upload_provider)
    pkgs: List[str] = list(BASE_PYTHON_PACKAGES)
    for m in models:
        for pkg in MODEL_CATALOG[m]["extra_packages"]:
            if pkg not in pkgs:
                pkgs.append(pkg)
    for pkg in UPLOAD_PROVIDER_EXTRA_PACKAGES.get(provider, ()):
        if pkg not in pkgs:
            pkgs.append(pkg)
    return pkgs


def collect_files(models: Sequence[str]) -> List[str]:
    items: List[str] = list(COMMON_FILES)
    for m in models:
        for rel in MODEL_CATALOG[m]["files"]:
            if rel not in items:
                items.append(rel)
    return items


def collect_required_secrets(models: Sequence[str]) -> List[str]:
    secrets: List[str] = []
    for m in models:
        for s in MODEL_CATALOG[m]["secrets"]:
            if s not in secrets:
                secrets.append(s)
    return secrets


def collect_import_checks(models: Sequence[str], upload_provider: str = "cloudflare") -> List[str]:
    provider = normalize_upload_provider(upload_provider)
    checks: List[str] = []
    for m in models:
        for mod in MODEL_CATALOG[m]["import_checks"]:
            if mod not in checks:
                checks.append(mod)
    for mod in UPLOAD_PROVIDER_IMPORT_CHECKS.get(provider, ()):
        if mod not in checks:
            checks.append(mod)
    return checks


def default_bundle_name(models: Sequence[str]) -> str:
    models_tuple = tuple(models)
    for preset_name, preset_models in PRESETS.items():
        if models_tuple == preset_models:
            return preset_name
    return "-".join(models_tuple)


def format_gcp_e2_machine_type(vcpu: int, ram_gb: int) -> str:
    """Retourne un machineType Google Cloud E2 valide pour (vcpu, ram_gb)."""
    if vcpu < 2:
        raise ValueError(f"vcpu doit être >= 2 pour GCP E2 (reçu {vcpu}).")
    if vcpu > 2 and vcpu % 2 != 0:
        raise ValueError(f"vcpu doit être pair (> 2) pour GCP E2 custom (reçu {vcpu}).")
    min_ram = max(1, int(vcpu * 0.5))
    max_ram = int(vcpu * 8)
    if ram_gb < min_ram or ram_gb > max_ram:
        raise ValueError(
            f"RAM {ram_gb} Go hors limites GCP E2 pour {vcpu} vCPU ({min_ram}..{max_ram} Go)."
        )
    if ram_gb == 4 * vcpu and vcpu in (2, 4, 8, 16, 32):
        return f"e2-standard-{vcpu}"
    return f"e2-custom-{vcpu}-{ram_gb * 1024}"


def detect_host_cpus() -> int:
    """Retourne le nombre total de CPUs logiques de la machine locale."""
    return max(1, os.cpu_count() or 1)


def detect_host_ram_gb() -> float:
    """Retourne la RAM totale de la machine locale en Go (via /proc/meminfo sous Linux)."""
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
    """Retourne la RAM libre/disponible de la machine locale en Go (MemAvailable sous Linux)."""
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


def compute_local_sizing(
    models: Sequence[str],
    host_cpus: Optional[int] = None,
    host_ram_gb: Optional[float] = None,
    host_available_ram_gb: Optional[float] = None,
) -> Dict[str, Any]:
    """Dimensionnement local : toute la machine (CPU/RAM), long sur disque si RAM libre < 22 Go, short toujours en tmpfs RAM."""
    if not models:
        raise ValueError("La liste des modèles ne peut pas être vide.")

    cpus = max(1, int(host_cpus) if host_cpus is not None else detect_host_cpus())
    ram_total_gb = max(1.0, float(host_ram_gb) if host_ram_gb is not None else detect_host_ram_gb())
    ram_avail_gb = max(
        0.0,
        float(host_available_ram_gb) if host_available_ram_gb is not None else detect_host_available_ram_gb(),
    )
    eff_ram_gb = max(1, int(ram_total_gb))
    has_long = any(MODEL_CATALOG[m]["group"] == "long" for m in models)

    if has_long and ram_avail_gb < LONG_TERM_RAM_TMPFS_THRESHOLD_GB:
        ram_mode = "disk"
        tmpfs_gb = 0
    else:
        ram_mode = "tmpfs"
        safe_host_tmpfs = max(4, min(32, int(ram_total_gb * 0.70)))
        tmpfs_gb = max(1, min(safe_host_tmpfs, max(1, eff_ram_gb - 1)))

    return {
        "vcpu": cpus,
        "ram_gb": eff_ram_gb,
        "tmpfs_gb": tmpfs_gb,
        "ram_mode": ram_mode,
        "ram_threshold_gb": LONG_TERM_RAM_TMPFS_THRESHOLD_GB,
        "host_cpus": cpus,
        "host_ram_gb": ram_total_gb,
        "host_available_ram_gb": ram_avail_gb,
    }


def compute_sizing(
    models: Sequence[str],
    vcpu_override: Optional[int] = None,
    ram_gb_override: Optional[int] = None,
    tmpfs_gb_override: Optional[int] = None,
) -> Dict[str, Any]:
    """Calcule le dimensionnement CPU/RAM/tmpfs/timeout et machineType GCP recommandé."""
    if not models:
        raise ValueError("La liste des modèles ne peut pas être vide.")

    max_vcpu = max(int(MODEL_CATALOG[m]["vcpu"]) for m in models)
    max_ram = max(int(MODEL_CATALOG[m]["ram_gb"]) for m in models)
    max_tmpfs = max(int(MODEL_CATALOG[m]["tmpfs_gb"]) for m in models)
    has_short = any(MODEL_CATALOG[m]["group"] == "short" for m in models)
    has_long = any(MODEL_CATALOG[m]["group"] == "long" for m in models)

    if len(models) == 1:
        vcpu = max_vcpu
        ram_gb = max_ram
        tmpfs_gb = max_tmpfs
        timeout_s = int(MODEL_CATALOG[models[0]]["timeout_s"])
    else:
        vcpu = max_vcpu
        if set(models) == set(PRESETS["short"]):
            ram_gb = 16
            tmpfs_gb = 12
        elif has_short and has_long:
            ram_gb = max(32, max_ram)
            tmpfs_gb = min(20, max_tmpfs + 4)
        elif has_long and len(models) >= 2:
            ram_gb = max(32, max_ram)
            tmpfs_gb = min(20, max_tmpfs + 4)
        else:
            ram_gb = max_ram + 2
            tmpfs_gb = min(ram_gb - 2, max_tmpfs + 2)
        timeout_s = min(5400, sum(int(MODEL_CATALOG[m]["timeout_s"]) for m in models))

    if vcpu_override is not None:
        vcpu = int(vcpu_override)
    if ram_gb_override is not None:
        ram_gb = int(ram_gb_override)
    if tmpfs_gb_override is not None:
        tmpfs_gb = int(tmpfs_gb_override)
        if tmpfs_gb < 1 or tmpfs_gb >= ram_gb:
            raise ValueError(
                f"tmpfs-gb ({tmpfs_gb} Go) doit être >= 1 et strictement inférieur à ram-gb ({ram_gb} Go)."
            )
    else:
        tmpfs_gb = max(1, min(tmpfs_gb, max(1, ram_gb - 2)))

    machine_type = format_gcp_e2_machine_type(vcpu, ram_gb)

    return {
        "vcpu": vcpu,
        "ram_gb": ram_gb,
        "tmpfs_gb": tmpfs_gb,
        "max_run_duration_s": timeout_s,
        "gcp_machine_type": machine_type,
    }
