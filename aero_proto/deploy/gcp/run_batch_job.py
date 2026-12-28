#!/usr/bin/env python3
"""Cloud Run Job entrypoint: build AROME 48h O(1) binaries and upload atomically to GCS."""

from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from google.cloud import storage

from aero_proto.constants import (
    PROF_BIN_NAME,
    PROF_META_NAME,
    SFC_BIN_NAME,
    SFC_META_NAME,
)
from aero_proto.grib_stream import download_and_build_aviation_binaries


def _upload_file(bucket: storage.Bucket, local_path: Path, blob_name: str, content_type: str, cache_control: str) -> None:
    size_mb = local_path.stat().st_size / (1024 * 1024)
    t0 = time.monotonic()
    blob = bucket.blob(blob_name)
    blob.cache_control = cache_control
    # Larger chunk size speeds up 360-480 MB binary uploads from europe-west1
    blob.chunk_size = 16 * 1024 * 1024
    blob.upload_from_filename(str(local_path), content_type=content_type, timeout=300)
    dt = time.monotonic() - t0
    print(f"  [GCS] Uploaded {blob_name} ({size_mb:.1f} MB) in {dt:.1f}s (Cache-Control: {cache_control})", flush=True)


def main() -> None:
    bucket_name = os.environ.get("GCS_BUCKET", "").strip()
    if not bucket_name:
        raise SystemExit("ERROR: GCS_BUCKET environment variable is required.")

    prefix = os.environ.get("GCS_PREFIX", "aero").strip().strip("/")
    out_dir = Path(os.environ.get("AERO_OUT_DIR", "/tmp/aero_out"))
    hours = max(6, min(51, int(os.environ.get("AERO_HOURS", "48"))))
    workers = max(1, min(16, int(os.environ.get("AERO_WORKERS", "7"))))
    skip_past_rain = os.environ.get("AERO_SKIP_PAST_RAIN", "0").lower() in ("1", "true", "yes")
    run_override = os.environ.get("AERO_RUN_UTC", "").strip()
    run_dt = None
    if run_override:
        dt = datetime.fromisoformat(run_override.replace("Z", "+00:00"))
        run_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"=== TheMeteo Aero Batch Job starting (hours={hours}, workers={workers}, bucket=gs://{bucket_name}/{prefix}) ===", flush=True)

    meta = download_and_build_aviation_binaries(
        target_hours=hours,
        run_dt=run_dt,
        workers=workers,
        skip_past_rain=skip_past_rain,
        out_dir=out_dir,
        use_cache=False,
    )
    print(f"=== Build complete: run={meta['sfc']['run_utc']} ({meta['stats']['elapsed_s']}s, {meta['stats']['avg_mb_s']} MB/s) ===", flush=True)

    client = storage.Client()
    bucket = client.bucket(bucket_name)

    def bname(fname: str) -> str:
        return f"{prefix}/{fname}" if prefix else fname

    # ATOMIC PUBLISH ORDER:
    # 1. Upload large .bin payloads FIRST so clients never see new metadata pointing to old/missing bins.
    _upload_file(bucket, out_dir / SFC_BIN_NAME, bname(SFC_BIN_NAME), "application/octet-stream", "public, max-age=3600")
    _upload_file(bucket, out_dir / PROF_BIN_NAME, bname(PROF_BIN_NAME), "application/octet-stream", "public, max-age=3600")

    # 2. Upload *_metadata.json LAST with short TTL to flip clients atomically to the new run.
    _upload_file(bucket, out_dir / SFC_META_NAME, bname(SFC_META_NAME), "application/json", "public, max-age=60, must-revalidate")
    _upload_file(bucket, out_dir / PROF_META_NAME, bname(PROF_META_NAME), "application/json", "public, max-age=60, must-revalidate")

    print("=== Atomic GCS publish complete ===", flush=True)


if __name__ == "__main__":
    main()
