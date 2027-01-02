#!/usr/bin/env python3
"""
Façade CLI de l'orchestrateur TheMeteo.
Délègue l'exécution à src.orchestrator.DynamicPipelineOrchestrator.
"""

import argparse
import sys
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from src.orchestrator.config import is_server_or_ssh_environment  # noqa: E402
from src.orchestrator.runner import DynamicPipelineOrchestrator  # noqa: E402

__all__ = [
    "DynamicPipelineOrchestrator",
    "is_server_or_ssh_environment",
    "main",
]


def main():
    parser = argparse.ArgumentParser(
        description="Orchestrateur unifié TheMeteo (IFS 0.1° + ARPEGE 0.1° + AROME -> IFS Medium 0.1° -> AIFS -> Splice Étendu)"
    )
    parser.add_argument("--output-dir", type=str, default="data", help="Répertoire de données (défaut: data)")
    parser.add_argument("--time", type=int, default=None, choices=[0, 6, 12, 18], help="Heure du run UTC (0, 6, 12, 18)")
    parser.add_argument(
        "--arome-alt-time",
        dest="arome_alt_time",
        type=str,
        default=None,
        help="Run cible AROME Altitude (ISO 8601 ou heure UTC)",
    )
    parser.add_argument(
        "--arpege-time",
        dest="arpege_time",
        type=str,
        default=None,
        help="Run cible ARPEGE Europe 0.1° (ISO 8601 ou heure UTC 0, 6, 12, 18)",
    )
    parser.add_argument(
        "--ifs-short-time",
        "--ifs-0p1-time",
        dest="ifs_0p1_time",
        type=str,
        default=None,
        help="Run cible IFS Court Terme 0.1° (ISO 8601 ou heure UTC 0, 6, 12, 18)",
    )
    parser.add_argument(
        "--ifs-medium-time",
        "--ifs-medium-0p1-time",
        dest="ifs_medium_0p1_time",
        type=str,
        default=None,
        help="Run cible IFS Moyen Terme 0.1° (ISO 8601 ou heure UTC 0, 6, 12, 18)",
    )
    parser.add_argument(
        "--aifs-time",
        "--ifs-time",
        dest="aifs_time",
        type=str,
        default=None,
        help="Run cible AIFS Long Terme 0.25° (ISO 8601 ou heure UTC 0, 6, 12, 18)",
    )
    parser.add_argument(
        "--source",
        type=str,
        default="ecmwf",
        choices=["azure", "aws", "google", "ecmwf"],
        help="Miroir ECMWF (défaut: ecmwf - Data Center Bologne)",
    )
    parser.add_argument("--threads", type=int, default=10, help="Threads de téléchargement par modèle (défaut: 10)")
    parser.add_argument("--no-arome", action="store_true", help="Désactiver AROME (France 0.025°)")
    parser.add_argument("--no-arome-alt", action="store_true", help="Désactiver AROME Altitude (LOW 0.025° + HIGH 0.1°)")
    parser.add_argument("--no-arpege", action="store_true", help="Désactiver ARPEGE (Europe 0.1°)")
    parser.add_argument(
        "--no-ifs",
        action="store_true",
        help="Désactiver tout IFS 0.1° (Court Terme + Moyen Terme + downscales 0.25°)",
    )
    parser.add_argument(
        "--no-ifs-short",
        "--no-ifs-0p1",
        dest="no_ifs_0p1",
        action="store_true",
        help="Désactiver IFS Court Terme 0.1° (+ downscale 0.25°)",
    )
    parser.add_argument(
        "--no-ifs-medium",
        "--no-ifs-medium-0p1",
        dest="no_ifs_medium_0p1",
        action="store_true",
        help="Désactiver IFS Moyen Terme 0.1° (+ downscale 0.25°)",
    )
    parser.add_argument("--no-aifs", action="store_true", help="Désactiver AIFS Long Terme (+ assemblage binaire étendu)")
    parser.add_argument("--no-upload", action="store_true", help="Désactiver l'upload Cloudflare R2")
    parser.add_argument("--dry-run-upload", action="store_true", help="Simuler l'upload R2 sans transférer")
    parser.add_argument("--max-age-hours", type=float, default=60.0, help="Âge maximal pour le nettoyage des runs")
    parser.add_argument("--debug", action="store_true", help="Activer les logs détaillés de debug")
    parser.add_argument("--keep-bin", action="store_true", help="Conserver les fichiers binaires et JSON en RAM après la fin du pipeline")
    parser.add_argument(
        "--dedicated-server",
        "--dedicated_server",
        "--dedicated",
        action="store_true",
        dest="dedicated_server",
        help="Mode serveur dédié : utilise 100%% des cœurs CPU (y compris le cœur 0) et priorité normale",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Forcer le re-téléchargement et le re-parsing même si le run est déjà validé localement",
    )
    args = parser.parse_args()

    orchestrator = DynamicPipelineOrchestrator(
        output_dir=args.output_dir,
        run_time=args.time,
        source=args.source,
        threads=args.threads,
        no_arome=args.no_arome,
        no_arome_alt=args.no_arome_alt,
        no_arpege=args.no_arpege,
        no_ifs=args.no_ifs,
        no_ifs_0p1=args.no_ifs_0p1,
        no_ifs_medium_0p1=args.no_ifs_medium_0p1,
        no_aifs=args.no_aifs,
        no_upload=args.no_upload,
        dry_run_upload=args.dry_run_upload,
        max_age_hours=args.max_age_hours,
        debug=args.debug,
        dedicated_server=args.dedicated_server,
        keep_bin=args.keep_bin,
        force=args.force,
        arome_alt_run_time=args.arome_alt_time,
        arpege_run_time=args.arpege_time,
        ifs_run_time=args.aifs_time,
        ifs_0p1_run_time=args.ifs_0p1_time,
        ifs_medium_0p1_run_time=args.ifs_medium_0p1_time,
    )
    orchestrator.run()


if __name__ == "__main__":
    main()
