"""Interface CLI interactive et scriptable pour create_container.py."""

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence, Tuple

from .catalog import (
    MODEL_CATALOG,
    MODEL_ORDER,
    PRESETS,
    UPLOAD_PROVIDERS,
    compute_sizing,
    resolve_models,
)
from .generator import (
    DEFAULT_BASE_IMAGE,
    DEFAULT_GCP_PROJECT_PLACEHOLDER,
    DEFAULT_GCP_REGION,
    DEFAULT_GCP_REPO,
    DEFAULT_GCS_STATE_BUCKET_PLACEHOLDER,
    DEFAULT_R2_BUCKET,
    DEFAULT_STATE_PREFIX,
    build_image,
    generate_bundle,
)


def print_catalog() -> None:
    print("=" * 72)
    print("🌤️  TheMeteo — Modèles disponibles pour la génération de conteneur")
    print("=" * 72)
    for m in MODEL_ORDER:
        spec = MODEL_CATALOG[m]
        pkgs = ", ".join(spec["extra_packages"]) if spec["extra_packages"] else "base 5 uniquement"
        sec = f" | secret: {', '.join(spec['secrets'])}" if spec["secrets"] else ""
        print(
            f"  • {m:<11} {spec['label']}\n"
            f"                {spec['vcpu']} vCPU / {spec['ram_gb']} Go RAM / tmpfs {spec['tmpfs_gb']} Go"
            f" | deps extra: {pkgs}{sec}"
        )
    print("\nPresets :")
    for pname, pmodels in PRESETS.items():
        sz = compute_sizing(pmodels)
        print(
            f"  • {pname:<11} -> {', '.join(pmodels)} "
            f"({sz['vcpu']} vCPU / {sz['ram_gb']} Go RAM / {sz['gcp_machine_type']})"
        )
    print("=" * 72)


def _prompt_interactive() -> Tuple[str, str, bool]:
    print_catalog()
    print("\nEntrez les modèles ou presets à embarquer (séparés par des virgules).")
    print("Exemples : arpege | arpege,arome | short | long | all")
    raw_models = input("Modèles [arpege] : ").strip() or "arpege"
    raw_arch = input("Architecture C (portable / native) [portable] : ").strip().lower() or "portable"
    if raw_arch not in ("portable", "native"):
        raise ValueError(f"Architecture invalide : {raw_arch!r}")
    raw_build = input("Construire l'image immédiatement ? [O/n] : ").strip().lower()
    do_build = raw_build not in ("n", "no", "non")
    return raw_models, raw_arch, do_build


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="buildconfig/create_container.py",
        description="Créateur de conteneurs/VMs TheMeteo à la volée (Podman/Docker & Google Cloud Batch).",
    )
    parser.add_argument(
        "-m", "--models",
        type=str,
        default=None,
        help="Modèles ou presets séparés par des virgules (ex: arpege, arpege,arome, short, long, all).",
    )
    parser.add_argument(
        "-l", "--list",
        action="store_true",
        help="Affiche la liste des modèles et presets disponibles.",
    )
    parser.add_argument("--name", type=str, default=None, help="Nom personnalisé du bundle (défaut: preset ou liste).")
    parser.add_argument("-t", "--tag", type=str, default=None, help="Tag de l'image OCI (défaut: themeteo-<name>:latest).")
    parser.add_argument(
        "--arch",
        choices=("portable", "native"),
        default="portable",
        help="Drapeaux CPU de libthemeteo.so : portable (-march=x86-64-v3) ou native (-march=native).",
    )
    parser.add_argument(
        "--engine",
        choices=("auto", "podman", "docker"),
        default="auto",
        help="Moteur OCI (auto détecte podman puis docker).",
    )
    parser.add_argument(
        "--upload-provider",
        choices=UPLOAD_PROVIDERS,
        default="cloudflare",
        help="Fournisseur de stockage d'upload (défaut: cloudflare).",
    )
    parser.add_argument("--base-image", type=str, default=DEFAULT_BASE_IMAGE, help=f"Image de base (défaut: {DEFAULT_BASE_IMAGE}).")
    parser.add_argument("--vcpu", type=int, default=None, help="Surcharge vCPU.")
    parser.add_argument("--ram-gb", type=int, default=None, help="Surcharge RAM en Go.")
    parser.add_argument("--tmpfs-gb", type=int, default=None, help="Surcharge tmpfs /ram en Go.")
    parser.add_argument("-o", "--output-dir", type=str, default=None, help="Dossier de sortie du bundle (défaut: build/containers/<name>).")
    parser.add_argument("--gcp-project", type=str, default=DEFAULT_GCP_PROJECT_PLACEHOLDER, help="ID du projet Google Cloud.")
    parser.add_argument("--gcp-region", type=str, default=DEFAULT_GCP_REGION, help=f"Région GCP (défaut: {DEFAULT_GCP_REGION}).")
    parser.add_argument("--gcp-repo", type=str, default=DEFAULT_GCP_REPO, help=f"Dépôt Artifact Registry (défaut: {DEFAULT_GCP_REPO}).")
    parser.add_argument("--gcp-service-account", type=str, default=None, help="Email du compte de service Cloud Batch (optionnel).")
    parser.add_argument("--gcp-instance-template", type=str, default=None, help="Instance template GCP (ex: pour network-tier STANDARD).")
    parser.add_argument("--r2-bucket", type=str, default=DEFAULT_R2_BUCKET, help=f"Bucket Cloudflare R2 de publication finale (défaut: {DEFAULT_R2_BUCKET}).")
    parser.add_argument("--gcs-state-bucket", type=str, default=DEFAULT_GCS_STATE_BUCKET_PLACEHOLDER, help="Bucket Google Cloud Storage monté sur /state pour states & history sur Cloud Batch.")
    parser.add_argument("--state-prefix", type=str, default=DEFAULT_STATE_PREFIX, help=f"Sous-préfixe dans le bucket GCS (défaut: {DEFAULT_STATE_PREFIX}).")
    parser.add_argument("--no-build", action="store_true", help="Génère le bundle sans construire l'image OCI.")
    parser.add_argument("--no-smoke-test", action="store_true", help="Ignore le test '<engine> run --rm <tag> --info' après le build.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]

    if args.list:
        print_catalog()
        return 0

    models_spec = args.models
    arch = args.arch
    do_build = not args.no_build

    if not models_spec:
        if sys.stdin.isatty():
            try:
                models_spec, arch, do_build = _prompt_interactive()
            except (EOFError, KeyboardInterrupt):
                print("\nAnnulé.", file=sys.stderr)
                return 130
            except ValueError as exc:
                print(f"❌ {exc}", file=sys.stderr)
                return 2
        else:
            parser.print_help(sys.stderr)
            return 2

    try:
        models = resolve_models(models_spec)
        bundle = generate_bundle(
            repo_root=repo_root,
            models=models,
            name=args.name,
            image_tag=args.tag,
            arch=arch,
            base_image=args.base_image,
            vcpu_override=args.vcpu,
            ram_gb_override=args.ram_gb,
            tmpfs_gb_override=args.tmpfs_gb,
            output_dir=Path(args.output_dir) if args.output_dir else None,
            gcp_project=args.gcp_project,
            gcp_region=args.gcp_region,
            gcp_repo=args.gcp_repo,
            r2_bucket=args.r2_bucket,
            gcs_state_bucket=args.gcs_state_bucket,
            state_prefix=args.state_prefix,
            upload_provider=args.upload_provider,
            gcp_service_account=args.gcp_service_account,
            gcp_instance_template=args.gcp_instance_template,
        )
    except (ValueError, FileNotFoundError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2

    manifest = bundle["manifest"]
    sizing = manifest["sizing"]
    print("=" * 72)
    print(f"✅ Bundle généré : {bundle['bundle_dir']}")
    print("=" * 72)
    print(f"  Image tag      : {bundle['image_tag']}")
    print(f"  Modèles        : {', '.join(manifest['models'])}")
    print(f"  Paquets Python : {', '.join(manifest['python_packages'])} ({len(manifest['python_packages'])})")
    print(f"  Arch C         : {manifest['arch']} ({manifest['arch_flags']})")
    print(
        f"  Sizing         : {sizing['vcpu']} vCPU / {sizing['ram_gb']} Go RAM / "
        f"tmpfs {sizing['tmpfs_gb']} Go / {sizing['gcp_machine_type']}"
    )
    if manifest["required_secrets"]:
        print(f"  Secrets extra  : {', '.join(manifest['required_secrets'])}")
    for label, path in bundle["files_written"].items():
        print(f"  • {label:<18}: {path}")
    print("=" * 72)

    if do_build:
        try:
            res = build_image(
                repo_root=repo_root,
                containerfile=bundle["files_written"]["containerfile"],
                image_tag=bundle["image_tag"],
                engine=args.engine,
                run_smoke_test=not args.no_smoke_test,
            )
            smoke_label = "OK" if res["smoke_test_ok"] else ("ignoré" if res["smoke_test_ok"] is None else "ÉCHEC")
            print(f"🎉 Image prête ({res['engine']}) : {res['image_tag']} | smoke test : {smoke_label}")
        except (ValueError, RuntimeError) as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
    else:
        print(
            f"💡 Pour construire l'image :\n"
            f"   podman build -f {bundle['files_written']['containerfile']} -t {bundle['image_tag']} {repo_root}"
        )

    return 0
