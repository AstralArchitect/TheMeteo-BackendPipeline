#!/usr/bin/env python3
"""
Script d'upload haute performance vers Cloudflare R2 (S3-compatible) pour TheMeteo.

Transfère les fichiers binaires Protobuf 3 et leurs métadonnées JSON d'accompagnement :
  1. arome_short_term.bin & arome_short_term_metadata.json
  2. ifs_short_term.bin & ifs_short_term_metadata.json
  3. global_extended_forecast.bin & global_extended_forecast_metadata.json

Caractéristiques :
  - Upload Multipart multithreadé optimisé (chunks de 64 Mo, 10 workers).
  - Barre de progression dynamique avec vitesse de transfert en temps réel (Mo/s).
  - Headers HTTP optimisés pour le CDN Cloudflare (Cache-Control, Content-Type).
  - Chargement automatique du fichier .env (avec ou sans python-dotenv).
"""

import os
import sys
import time
import argparse
from pathlib import Path
from typing import Any, Optional, Dict, List, Tuple


def load_env_file(env_path: Path = Path(".env")):
    """Charge les variables d'environnement depuis le fichier .env sans dépendance obligatoire."""
    if not env_path.exists():
        return

    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip("'\"")
            if key not in os.environ:
                os.environ[key] = val


class ProgressPercentage:
    """Callback de progression pour boto3 avec affichage de la vitesse en Mo/s."""
    def __init__(self, filename: str, total_size: int):
        self._filename = filename
        self._total_size = total_size
        self._seen_so_far = 0
        self._start_time = time.time()
        self._last_print_time = 0

    def __call__(self, bytes_amount: int):
        self._seen_so_far += bytes_amount
        now = time.time()
        # Rafraîchissement tous les 0.2s max pour fluidité
        if now - self._last_print_time >= 0.2 or self._seen_so_far == self._total_size:
            self._last_print_time = now
            elapsed = max(0.01, now - self._start_time)
            speed_mbs = (self._seen_so_far / (1024 * 1024)) / elapsed
            pct = (self._seen_so_far / self._total_size) * 100 if self._total_size > 0 else 100
            transferred_mb = self._seen_so_far / (1024 * 1024)
            total_mb = self._total_size / (1024 * 1024)

            bar_len = 30
            filled_len = int(bar_len * self._seen_so_far // self._total_size) if self._total_size > 0 else bar_len
            bar = '█' * filled_len + '-' * (bar_len - filled_len)

            sys.stdout.write(
                f"\r  [{bar}] {pct:5.1f}% | {transferred_mb:7.1f} / {total_mb:.1f} Mo @ {speed_mbs:5.1f} Mo/s"
            )
            sys.stdout.flush()


_PROVIDER_ALIASES = {
    "cloudflare": "cloudflare",
    "r2": "cloudflare",
    "gcp": "gcp",
    "gcs": "gcp",
    "google": "gcp",
    "aws": "aws",
    "s3": "aws",
    "azure": "azure",
    "blob": "azure",
    "none": "none",
}

_PROVIDER_LABELS = {
    "cloudflare": "Cloudflare R2",
    "gcp": "Google Cloud Storage (HMAC S3)",
    "aws": "AWS S3",
    "azure": "Azure Blob Storage",
    "none": "Aucun upload (local uniquement)",
}


def resolve_upload_provider(explicit_provider: Optional[str] = None) -> str:
    """Résout le fournisseur d'upload depuis UPLOAD_PROVIDER (défaut: cloudflare)."""
    raw = (explicit_provider if explicit_provider is not None else os.getenv("UPLOAD_PROVIDER", "cloudflare")).strip().lower()
    if not raw:
        return "cloudflare"
    resolved = _PROVIDER_ALIASES.get(raw)
    if resolved is None:
        raise ValueError(
            f"UPLOAD_PROVIDER invalide : {raw!r} "
            "(valeurs acceptées : cloudflare, gcp, aws, azure, none)"
        )
    return resolved


def get_upload_target_config(provider: Optional[str] = None) -> Dict[str, Any]:
    """Construit la configuration normalisée pour le fournisseur d'upload actif."""
    resolved = resolve_upload_provider(provider)
    max_concurrency = int(os.getenv("UPLOAD_MAX_CONCURRENCY") or os.getenv("R2_MAX_CONCURRENCY") or "6")
    chunksize_mb = int(os.getenv("UPLOAD_MULTIPART_CHUNKSIZE_MB") or os.getenv("R2_MULTIPART_CHUNKSIZE_MB") or "64")

    cfg: Dict[str, Any] = {
        "provider": resolved,
        "label": _PROVIDER_LABELS[resolved],
        "bucket": "",
        "public_domain": "",
        "max_concurrency": max_concurrency,
        "chunksize_mb": chunksize_mb,
        "endpoint_url": None,
        "access_key": None,
        "secret_key": None,
        "region": None,
        "connection_string": None,
    }

    if resolved == "cloudflare":
        account_id = (os.getenv("R2_ACCOUNT_ID") or "").strip()
        endpoint_url = (os.getenv("R2_ENDPOINT_URL") or "").strip() or (
            f"https://{account_id}.r2.cloudflarestorage.com" if account_id else None
        )
        cfg["bucket"] = (os.getenv("R2_BUCKET_NAME") or "themeteo-data").strip()
        cfg["public_domain"] = (os.getenv("R2_PUBLIC_DOMAIN") or "").strip().rstrip("/")
        cfg["endpoint_url"] = endpoint_url
        cfg["access_key"] = os.getenv("R2_ACCESS_KEY_ID")
        cfg["secret_key"] = os.getenv("R2_SECRET_ACCESS_KEY")
        cfg["region"] = "auto"
    elif resolved == "gcp":
        cfg["bucket"] = (os.getenv("GCS_BUCKET_NAME") or os.getenv("R2_BUCKET_NAME") or "").strip()
        cfg["public_domain"] = (os.getenv("GCS_PUBLIC_DOMAIN") or "").strip().rstrip("/")
        cfg["endpoint_url"] = (os.getenv("GCS_ENDPOINT_URL") or "https://storage.googleapis.com").strip()
        cfg["access_key"] = os.getenv("GCS_HMAC_ACCESS_KEY_ID")
        cfg["secret_key"] = os.getenv("GCS_HMAC_SECRET_ACCESS_KEY")
        cfg["region"] = (os.getenv("GCS_REGION") or "auto").strip()
    elif resolved == "aws":
        cfg["bucket"] = (os.getenv("AWS_S3_BUCKET_NAME") or os.getenv("S3_BUCKET_NAME") or "").strip()
        cfg["public_domain"] = (os.getenv("AWS_PUBLIC_DOMAIN") or "").strip().rstrip("/")
        endpoint_url = (os.getenv("AWS_S3_ENDPOINT_URL") or "").strip()
        cfg["endpoint_url"] = endpoint_url or None
        cfg["access_key"] = os.getenv("AWS_ACCESS_KEY_ID")
        cfg["secret_key"] = os.getenv("AWS_SECRET_ACCESS_KEY")
        cfg["region"] = (os.getenv("AWS_DEFAULT_REGION") or os.getenv("AWS_REGION") or "eu-west-3").strip()
    elif resolved == "azure":
        cfg["bucket"] = (os.getenv("AZURE_STORAGE_CONTAINER_NAME") or os.getenv("AZURE_CONTAINER_NAME") or "").strip()
        cfg["public_domain"] = (os.getenv("AZURE_PUBLIC_DOMAIN") or "").strip().rstrip("/")
        cfg["connection_string"] = os.getenv("AZURE_STORAGE_CONNECTION_STRING")

    return cfg


def get_s3_client(target_cfg: Dict[str, Any]):
    """Initialise un client boto3 S3 pour Cloudflare R2, GCP (HMAC) ou AWS S3."""
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        print("\n❌ ERREUR : Le package 'boto3' est requis pour transférer les fichiers vers le stockage S3.")
        print("💡 Installez-le avec : pip install boto3 python-dotenv\n")
        sys.exit(1)

    provider = target_cfg["provider"]
    access_key = target_cfg.get("access_key")
    secret_key = target_cfg.get("secret_key")
    endpoint_url = target_cfg.get("endpoint_url")
    region_name = target_cfg.get("region") or "auto"

    if provider == "cloudflare" and not endpoint_url:
        print("\n❌ ERREUR : R2_ACCOUNT_ID ou R2_ENDPOINT_URL manquant dans les variables d'environnement.")
        print("💡 Renseignez votre fichier .env (voir .env.example).\n")
        sys.exit(1)

    if not access_key or not secret_key:
        if provider == "gcp":
            print("\n❌ ERREUR : GCS_HMAC_ACCESS_KEY_ID ou GCS_HMAC_SECRET_ACCESS_KEY manquant dans l'environnement.")
        elif provider == "aws":
            print("\n❌ ERREUR : AWS_ACCESS_KEY_ID ou AWS_SECRET_ACCESS_KEY manquant dans l'environnement.")
        else:
            print("\n❌ ERREUR : R2_ACCESS_KEY_ID ou R2_SECRET_ACCESS_KEY manquant dans .env.")
            print("💡 Créez vos clés API sur le tableau de bord Cloudflare R2 et complétez votre fichier .env.\n")
        sys.exit(1)

    config_kwargs: Dict[str, Any] = {
        "retries": {"max_attempts": 5, "mode": "adaptive"},
        "max_pool_connections": 20,
    }
    if provider == "gcp":
        config_kwargs["signature_version"] = "s3v4"
        config_kwargs["s3"] = {"addressing_style": "path"}
        try:
            config = Config(
                **config_kwargs,
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            )
        except TypeError:
            config = Config(**config_kwargs)
    else:
        config = Config(**config_kwargs)

    client_kwargs: Dict[str, Any] = {
        "aws_access_key_id": access_key,
        "aws_secret_access_key": secret_key,
        "region_name": region_name,
        "config": config,
    }
    if endpoint_url:
        client_kwargs["endpoint_url"] = endpoint_url

    return boto3.client("s3", **client_kwargs)


def get_r2_client():
    """Initialise le client S3 boto3 configuré pour Cloudflare R2."""
    return get_s3_client(get_upload_target_config("cloudflare"))


def upload_file_to_r2(
    s3_client,
    bucket_name: str,
    local_path: Path,
    s3_key: str,
    content_type: str = "application/octet-stream",
    cache_control: str = "public, max-age=300, stale-while-revalidate=60",
    multipart_chunksize_mb: int = 64,
    max_concurrency: int = 6,
    uri_scheme: str = "s3",
):
    """Téléverse un fichier vers un stockage S3-compatible avec multipart et progression."""
    from boto3.s3.transfer import TransferConfig

    file_size = local_path.stat().st_size
    file_size_mb = file_size / (1024 * 1024)

    print(f"\n📤 Téléversement de [{local_path.name}] -> {uri_scheme}://{bucket_name}/{s3_key}")
    print(f"   Taille : {file_size_mb:.2f} Mo ({file_size:,} octets)")

    transfer_config = TransferConfig(
        multipart_threshold=multipart_chunksize_mb * 1024 * 1024,
        multipart_chunksize=multipart_chunksize_mb * 1024 * 1024,
        max_concurrency=max_concurrency,
        use_threads=True
    )

    extra_args = {
        'ContentType': content_type,
        'CacheControl': cache_control
    }

    progress = ProgressPercentage(local_path.name, file_size)
    t0 = time.time()

    s3_client.upload_file(
        Filename=str(local_path),
        Bucket=bucket_name,
        Key=s3_key,
        ExtraArgs=extra_args,
        Config=transfer_config,
        Callback=progress
    )

    elapsed = max(0.01, time.time() - t0)
    avg_speed = (file_size / (1024 * 1024)) / elapsed
    print(f"\n   ✓ Terminé en {elapsed:.2f}s (vitesse moyenne : {avg_speed:.1f} Mo/s)")


def upload_file_to_azure(
    connection_string: str,
    container_name: str,
    local_path: Path,
    blob_name: str,
    content_type: str = "application/octet-stream",
    cache_control: str = "public, max-age=300, stale-while-revalidate=60",
    max_concurrency: int = 6,
):
    """Téléverse un fichier vers Azure Blob Storage."""
    try:
        from azure.storage.blob import BlobServiceClient, ContentSettings
    except ImportError as exc:
        raise RuntimeError(
            "Le package 'azure-storage-blob' est requis pour UPLOAD_PROVIDER=azure."
        ) from exc

    file_size = local_path.stat().st_size
    file_size_mb = file_size / (1024 * 1024)
    print(f"\n📤 Téléversement de [{local_path.name}] -> azure://{container_name}/{blob_name}")
    print(f"   Taille : {file_size_mb:.2f} Mo ({file_size:,} octets)")

    service_client = BlobServiceClient.from_connection_string(connection_string)
    blob_client = service_client.get_blob_client(container=container_name, blob=blob_name)
    t0 = time.time()
    with open(local_path, "rb") as data:
        blob_client.upload_blob(
            data,
            overwrite=True,
            max_concurrency=max_concurrency,
            content_settings=ContentSettings(
                content_type=content_type,
                cache_control=cache_control,
            ),
        )
    elapsed = max(0.01, time.time() - t0)
    avg_speed = (file_size / (1024 * 1024)) / elapsed
    print(f"   ✓ Terminé en {elapsed:.2f}s (vitesse moyenne : {avg_speed:.1f} Mo/s)")


def run_r2_upload(
    data_dir: Path = Path("data"),
    only_products: Optional[List[str]] = None,
    custom_products: Optional[List[Dict[str, Any]]] = None,
    dry_run: bool = False
) -> bool:
    """Exécute l'upload complet de tous les produits météo disponibles (R2, GCP HMAC, AWS S3, Azure Blob)."""
    load_env_file()

    from src.utils.ram_storage import get_ram_base_dir
    ram_base = get_ram_base_dir()

    target_cfg = get_upload_target_config()
    provider = target_cfg["provider"]
    bucket_name = target_cfg["bucket"]
    public_domain = target_cfg["public_domain"]
    max_concurrency = target_cfg["max_concurrency"]
    chunksize_mb = target_cfg["chunksize_mb"]
    uri_scheme = "gs" if provider == "gcp" else ("azure" if provider == "azure" else "s3")

    if provider == "none":
        print("💤 UPLOAD_PROVIDER=none : téléversement désactivé (mode local uniquement).")
        return True

    print("=" * 88)
    print(f"🚀 THEMETEO — TÉLÉVERSEMENT VERS {target_cfg['label'].upper()}")
    print(f"📁 Dossier local : {data_dir.resolve()}")
    print(f"🪣 Cible         : {uri_scheme}://{bucket_name}")
    if public_domain:
        print(f"🌐 Domaine CDN   : {public_domain}")
    print("=" * 88)

    # Définition des packages météo (avec support direct des fichiers 100% en RAM tmpfs)
    if custom_products:
        products = custom_products
    else:
        ram_ext_bin = ram_base / "global_extended_forecast.bin"
        ram_ext_json = ram_base / "global_extended_forecast_metadata.json"
        disk_ext_bin = data_dir / "global_extended_forecast.bin"
        disk_ext_json = data_dir / "global_extended_forecast_metadata.json"

        ext_bin = ram_ext_bin if ram_ext_bin.exists() else disk_ext_bin
        ext_json = ram_ext_json if ram_ext_json.exists() else disk_ext_json

        ram_ifs_bin = ram_base / "ifs_short_term.bin"
        ram_ifs_json = ram_base / "ifs_short_term_metadata.json"
        disk_ifs_bin = data_dir / "ifs_short_term.bin"
        disk_ifs_json = data_dir / "ifs_short_term_metadata.json"

        ifs_bin = ram_ifs_bin if ram_ifs_bin.exists() else disk_ifs_bin
        ifs_json = ram_ifs_json if ram_ifs_json.exists() else disk_ifs_json

        ram_arome_bin = ram_base / "arome_short_term.bin"
        ram_arome_json = ram_base / "arome_short_term_metadata.json"
        disk_arome_bin = data_dir / "arome_short_term.bin"
        disk_arome_json = data_dir / "arome_short_term_metadata.json"

        arome_bin = ram_arome_bin if ram_arome_bin.exists() else disk_arome_bin
        arome_json = ram_arome_json if ram_arome_json.exists() else disk_arome_json

        ram_arpege_bin = ram_base / "arpege_short_term.bin"
        ram_arpege_json = ram_base / "arpege_short_term_metadata.json"
        disk_arpege_bin = data_dir / "arpege_short_term.bin"
        disk_arpege_json = data_dir / "arpege_short_term_metadata.json"

        arpege_bin = ram_arpege_bin if ram_arpege_bin.exists() else disk_arpege_bin
        arpege_json = ram_arpege_json if ram_arpege_json.exists() else disk_arpege_json

        ram_ifs01_bin = ram_base / "ifs_short_term_0p1.bin"
        ram_ifs01_json = ram_base / "ifs_short_term_0p1_metadata.json"
        disk_ifs01_bin = data_dir / "ifs_short_term_0p1.bin"
        disk_ifs01_json = data_dir / "ifs_short_term_0p1_metadata.json"

        ifs01_bin = ram_ifs01_bin if ram_ifs01_bin.exists() else disk_ifs01_bin
        ifs01_json = ram_ifs01_json if ram_ifs01_json.exists() else disk_ifs01_json

        ram_ifs_med01_bin = ram_base / "ifs_medium_term_0p1.bin"
        ram_ifs_med01_json = ram_base / "ifs_medium_term_0p1_metadata.json"
        disk_ifs_med01_bin = data_dir / "ifs_medium_term_0p1.bin"
        disk_ifs_med01_json = data_dir / "ifs_medium_term_0p1_metadata.json"

        ifs_med01_bin = ram_ifs_med01_bin if ram_ifs_med01_bin.exists() else disk_ifs_med01_bin
        ifs_med01_json = ram_ifs_med01_json if ram_ifs_med01_json.exists() else disk_ifs_med01_json

        ram_aifs_bin = ram_base / "aifs_long_term.bin"
        ram_aifs_json = ram_base / "aifs_long_term_metadata.json"
        disk_aifs_bin = data_dir / "aifs_long_term.bin"
        disk_aifs_json = data_dir / "aifs_long_term_metadata.json"

        aifs_bin = ram_aifs_bin if ram_aifs_bin.exists() else disk_aifs_bin
        aifs_json = ram_aifs_json if ram_aifs_json.exists() else disk_aifs_json

        products = [
            {
                "name": "ifs_short_term",
                "tag": "IFS Court Terme (Monde 9 km)",
                "bin": ifs_bin,
                "json": ifs_json,
                "bin_key": "ifs_short_term.bin",
                "json_key": "ifs_short_term_metadata.json"
            },
            {
                "name": "global_extended_forecast",
                "tag": "Prévision Étendue Mondiale (Moyen + Long Terme)",
                "bin": ext_bin,
                "json": ext_json,
                "bin_key": "global_extended_forecast.bin",
                "json_key": "global_extended_forecast_metadata.json"
            }
        ]
        if (only_products and "ifs_short_term_0p1" in only_products) or (only_products is None and ifs01_bin.exists()):
            products.append({
                "name": "ifs_short_term_0p1",
                "tag": "IFS Court Terme 0.1° (Maillage Variable)",
                "bin": ifs01_bin,
                "json": ifs01_json,
                "bin_key": "ifs_short_term_0p1.bin",
                "json_key": "ifs_short_term_0p1_metadata.json"
            })
        if (only_products and "ifs_medium_term_0p1" in only_products) or (only_products is None and ifs_med01_bin.exists()):
            products.append({
                "name": "ifs_medium_term_0p1",
                "tag": "IFS Moyen Terme 0.1° (Maillage Variable)",
                "bin": ifs_med01_bin,
                "json": ifs_med01_json,
                "bin_key": "ifs_medium_term_0p1.bin",
                "json_key": "ifs_medium_term_0p1_metadata.json"
            })
        if (only_products and "aifs_long_term" in only_products) or (only_products is None and aifs_bin.exists()):
            products.append({
                "name": "aifs_long_term",
                "tag": "AIFS Long Terme (Standalone J+8..J+14)",
                "bin": aifs_bin,
                "json": aifs_json,
                "bin_key": "aifs_long_term.bin",
                "json_key": "aifs_long_term_metadata.json"
            })
        if (only_products and "arome_short_term" in only_products) or (only_products is None and arome_bin.exists()):
            products.append({
                "name": "arome_short_term",
                "tag": "AROME Court Terme (France 2.5 km)",
                "bin": arome_bin,
                "json": arome_json,
                "bin_key": "arome_short_term.bin",
                "json_key": "arome_short_term_metadata.json"
            })
        ram_arome_alt_bin = ram_base / "arome_alt.bin"
        ram_arome_alt_json = ram_base / "arome_alt_metadata.json"
        disk_arome_alt_bin = data_dir / "arome_alt.bin"
        disk_arome_alt_json = data_dir / "arome_alt_metadata.json"
        arome_alt_bin = ram_arome_alt_bin if ram_arome_alt_bin.exists() else disk_arome_alt_bin
        arome_alt_json = ram_arome_alt_json if ram_arome_alt_json.exists() else disk_arome_alt_json
        if (only_products and "arome_alt" in only_products) or (only_products is None and arome_alt_bin.exists()):
            products.append({
                "name": "arome_alt",
                "tag": "AROME Altitude (LOW 0.025° + HIGH 0.1°, Émagramme + Aero)",
                "bin": arome_alt_bin,
                "json": arome_alt_json,
                "bin_key": "arome_alt.bin",
                "json_key": "arome_alt_metadata.json"
            })
        if (only_products and "arpege_short_term" in only_products) or (only_products is None and arpege_bin.exists()):
            products.append({
                "name": "arpege_short_term",
                "tag": "ARPEGE Court Terme (Europe 0.1°)",
                "bin": arpege_bin,
                "json": arpege_json,
                "bin_key": "arpege_short_term.bin",
                "json_key": "arpege_short_term_metadata.json"
            })

    files_to_upload: List[Tuple[Path, str, str]] = []

    for prod in products:
        if only_products and prod["name"] not in only_products:
            continue

        if not prod["bin"].exists():
            print(f"⚠️ Produit ignoré (fichier introuvable) : {prod['bin']}")
            continue

        # Binaire (.bin)
        files_to_upload.append((
            prod["bin"],
            prod["bin_key"],
            "application/octet-stream"
        ))

        # Métadonnées (.json)
        if prod["json"].exists():
            files_to_upload.append((
                prod["json"],
                prod["json_key"],
                "application/json"
            ))
        else:
            print(f"⚠️ ATTENTION : Binaire [{prod['bin'].name}] présent mais métadonnées [{prod['json'].name}] introuvables !")

    if not files_to_upload:
        print("\n❌ Aucun fichier binaire à téléverser.")
        print("💡 Exécutez d'abord le parsing pour générer les fichiers binaires.\n")
        return False

    total_bytes = sum(f[0].stat().st_size for f in files_to_upload)
    print(f"\n📦 {len(files_to_upload)} fichier(s) à téléverser | Volume total : {total_bytes / (1024**3):.2f} Go ({total_bytes:,} octets)")

    if dry_run:
        print("\n🔍 Mode Dry-Run : aucun fichier ne sera transféré.")
        for path, key, ctype in files_to_upload:
            print(f"  • {path.name} ({path.stat().st_size / (1024*1024):.1f} Mo) -> {uri_scheme}://{bucket_name}/{key} [{ctype}]")
        return True

    if provider == "azure":
        if not target_cfg.get("connection_string") or not bucket_name:
            print("\n❌ ERREUR : AZURE_STORAGE_CONNECTION_STRING ou AZURE_STORAGE_CONTAINER_NAME manquant dans l'environnement.")
            return False
        s3_client = None
    else:
        if not bucket_name:
            print(f"\n❌ ERREUR : nom de bucket manquant pour {target_cfg['label']}.")
            return False
        s3_client = get_s3_client(target_cfg)

    t_global_start = time.time()

    # Cache-control : les fichiers binaires sont cachés quelques minutes,
    # les métadonnées JSON sont cachées 60s côté CDN pour éviter les lectures Class B R2 directes.
    bin_cache_control = "public, max-age=300, stale-while-revalidate=60"
    json_cache_control = "public, max-age=15, s-maxage=60, stale-while-revalidate=30"

    # Téléversement des fichiers binaires (.bin) en premier
    for local_path, target_key, ctype in files_to_upload:
        if ctype == "application/octet-stream":
            if provider == "azure":
                upload_file_to_azure(
                    connection_string=target_cfg["connection_string"],
                    container_name=bucket_name,
                    local_path=local_path,
                    blob_name=target_key,
                    content_type=ctype,
                    cache_control=bin_cache_control,
                    max_concurrency=max_concurrency,
                )
            else:
                upload_file_to_r2(
                    s3_client=s3_client,
                    bucket_name=bucket_name,
                    local_path=local_path,
                    s3_key=target_key,
                    content_type=ctype,
                    cache_control=bin_cache_control,
                    multipart_chunksize_mb=chunksize_mb,
                    max_concurrency=max_concurrency,
                    uri_scheme=uri_scheme,
                )

    # Téléversement des fichiers de métadonnées (.json) en second (atomicité)
    for local_path, target_key, ctype in files_to_upload:
        if ctype == "application/json":
            if provider == "azure":
                upload_file_to_azure(
                    connection_string=target_cfg["connection_string"],
                    container_name=bucket_name,
                    local_path=local_path,
                    blob_name=target_key,
                    content_type=ctype,
                    cache_control=json_cache_control,
                    max_concurrency=max_concurrency,
                )
            else:
                upload_file_to_r2(
                    s3_client=s3_client,
                    bucket_name=bucket_name,
                    local_path=local_path,
                    s3_key=target_key,
                    content_type=ctype,
                    cache_control=json_cache_control,
                    multipart_chunksize_mb=chunksize_mb,
                    max_concurrency=max_concurrency,
                    uri_scheme=uri_scheme,
                )

    total_elapsed = max(0.01, time.time() - t_global_start)
    overall_speed = (total_bytes / (1024 * 1024)) / total_elapsed

    print("\n" + "=" * 88)
    print(f"🎉 TOUS LES FICHIERS ONT ÉTÉ TÉLÉVERSÉS AVEC SUCCÈS SUR {target_cfg['label'].upper()} !")
    print(f"⏱️ Temps total de transfert : {total_elapsed:.2f}s (vitesse moyenne : {overall_speed:.1f} Mo/s)")
    print(f"🪣 Cible : {uri_scheme}://{bucket_name}")
    if public_domain:
        print("\n🔗 URLs Publiques Disponibles :")
        for _, key, _ in files_to_upload:
            print(f"  • {public_domain}/{key}")
    print("=" * 88)
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Téléverse les fichiers binaires TheMeteo (Cloudflare R2, GCP HMAC, AWS S3, Azure Blob)")
    parser.add_argument(
        "--only",
        nargs="+",
        choices=[
            "arome_short_term",
            "arpege_short_term",
            "ifs_short_term",
            "ifs_short_term_0p1",
            "ifs_medium_term_0p1",
            "aifs_long_term",
            "global_extended_forecast",
        ],
        help="Téléverse uniquement certains produits",
    )
    parser.add_argument("--dry-run", action="store_true", help="Affiche les fichiers à téléverser sans exécuter le transfert")
    args = parser.parse_args()

    run_r2_upload(only_products=args.only, dry_run=args.dry_run)
