#!/usr/bin/env python3
"""
TheMeteo — Daemon Silencieux & Déclencheur Intelligent de Pipeline (Mode Chambre / Basse Priorité)

Fonctionnalités :
1. 🔕 Mode Acoustique Chambre & Régulation CPU :
   - Priorité CPU minimale absolue (nice -n 19).
   - Priorité I/O minimale (ionice -c 3 / Idle).
   - Mode Nuit Automatique (22h00 -> 08h00) : limite stricte à 2 workers (0 bruit de ventilateur à 2GHz).
   - Mode Jour (08h00 -> 22h00) : 4 workers en tâche de fond (0 latence pour l'ordinateur).
2. 🎯 Déclencheur Intelligent Zéro Gaspillage :
   - Ne lance aucun parsing ni téléchargement tant qu'aucun NOUVEAU run n'est publié.
   - Sonde Météo-France S3 et ECMWF toutes les 5 minutes avec des requêtes ultra-légères (0% CPU).
   - Déclenche l'orchestrateur complet dès qu'un run est disponible.
"""

import os
import sys
import time
import json
import signal
import ctypes
import logging
import argparse
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, Any, Optional, Tuple

project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

# Désactivation des barres de progression interactives tierces (multiurl / tqdm)
# pour éviter la pollution du journal systemd par des séquences binaires [blob data]
try:
    import multiurl.base
    multiurl.base.progress_bar = multiurl.base.NoBar
    _orig_dl_init = multiurl.base.DownloaderBase.__init__
    def _silent_dl_init(self, *args, **kwargs):
        kwargs["progress_bar"] = multiurl.base.NoBar
        return _orig_dl_init(self, *args, **kwargs)
    multiurl.base.DownloaderBase.__init__ = _silent_dl_init
except Exception:
    pass

try:
    import tqdm
    _orig_tqdm_init = tqdm.tqdm.__init__
    def _silent_tqdm_init(self, *args, **kwargs):
        kwargs["disable"] = True
        return _orig_tqdm_init(self, *args, **kwargs)
    tqdm.tqdm.__init__ = _silent_tqdm_init
except Exception:
    pass

from src.watcher.upstream_checker import should_trigger_pipeline, save_local_state, get_latest_local_state, get_operational_schedule_status
from src.pipeline_orchestrator import DynamicPipelineOrchestrator, is_server_or_ssh_environment

BUSY_LOCK_PATH = Path("/tmp/themeteo_busy.lock")


def _is_pid_alive(pid: int) -> bool:
    """Vérifie si un processus avec ce PID est actif sous Linux."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return os.path.exists(f"/proc/{pid}")


def acquire_busy_lock(stage: str = "active") -> None:
    """Crée atomiquement /tmp/themeteo_busy.lock avec le PID courant et l'état en JSON."""
    pid = os.getpid()
    payload = json.dumps({"pid": pid, "stage": stage, "ts": time.time()})
    content = f"{pid}\n{payload}\n"
    tmp_path = BUSY_LOCK_PATH.parent / f".themeteo_busy.lock.tmp.{pid}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
        tmp_path.replace(BUSY_LOCK_PATH)
        try:
            os.chmod(BUSY_LOCK_PATH, 0o664)
        except Exception:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


def release_busy_lock() -> None:
    """Supprime /tmp/themeteo_busy.lock s'il appartient au PID courant ou à un processus mort."""
    try:
        if not BUSY_LOCK_PATH.exists():
            return
        raw_lines = BUSY_LOCK_PATH.read_text(encoding="utf-8").splitlines()
        owner_pid = None
        if raw_lines:
            try:
                owner_pid = int(raw_lines[0].strip())
            except ValueError:
                owner_pid = None
        if owner_pid is None or owner_pid == os.getpid() or not _is_pid_alive(owner_pid):
            BUSY_LOCK_PATH.unlink(missing_ok=True)
    except Exception:
        pass


def apply_low_priority(logger=None):
    """
    Applique la priorité CPU minimale (nice 19) et I/O minimale (ionice Idle / Class 3)
    afin de garantir que le pipeline ne ralentisse JAMAIS l'ordinateur de l'utilisateur.
    """
    # 0. Politique d'ordonnancement SCHED_IDLE (chrt --idle 0 sans root)
    try:
        if hasattr(os, "SCHED_IDLE") and hasattr(os, "sched_setscheduler"):
            os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
            if logger:
                logger.info("🛡️ [SCHEDULER] Politique SCHED_IDLE activée (chrt --idle 0)")
    except Exception:
        try:
            os.system(f"chrt -i 0 -p {os.getpid()} 2>/dev/null")
        except Exception:
            print("⚠️ Impossible d'appliquer SCHED_IDLE (chrt --idle 0) — le processus restera en SCHED_OTHER par défaut.")
            pass

    # 1. Priorité CPU (nice 19)
    try:
        current_nice = os.nice(0)
        target_increase = 19 - current_nice
        if target_increase > 0:
            os.nice(target_increase)
        if logger:
            logger.info(f"🛡️ [PRIORITÉ CPU] Processus configuré en basse priorité (nice={os.nice(0)})")
    except Exception as e:
        if logger:
            logger.debug(f"Impossible d'ajuster le nice : {e}")

    # 2. Priorité I/O (ionice -c 3 / IOPRIO_CLASS_IDLE)
    try:
        # Syscall Linux ioprio_set(IOPRIO_WHO_PROCESS, pid, IOPRIO_PRIO_VALUE(IOPRIO_CLASS_IDLE, 0))
        # IOPRIO_CLASS_IDLE = 3, (3 << 13) | 0 = 24576
        IOPRIO_WHO_PROCESS = 1
        IOPRIO_CLASS_IDLE = 3
        ioprio_val = (IOPRIO_CLASS_IDLE << 13) | 0
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        # syscall 251 = ioprio_set sur x86_64 Linux
        ret = libc.syscall(251, IOPRIO_WHO_PROCESS, os.getpid(), ioprio_val)
        if ret == 0 and logger:
            logger.info("🛡️ [PRIORITÉ I/O] I/O configurées en classe IDLE (zéro impact sur les disques)")
    except Exception:
        # Fallback commande système
        try:
            os.system(f"ionice -c 3 -p {os.getpid()} 2>/dev/null")
        except Exception:
            print("⚠️ Impossible d'appliquer IOPRIO_CLASS_IDLE (ionice -c 3) — le processus restera en IOPRIO_CLASS_BELOW_NORMAL par défaut.")
            pass
    # 3. Exclusion stricte du CPU 0 (100% faisable en mode utilisateur sans root)
    try:
        if hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity"):
            current_affinity = os.sched_getaffinity(0)
            allowed_cpus = {cpu for cpu in current_affinity if cpu != 0}
            if allowed_cpus:
                os.sched_setaffinity(0, allowed_cpus)
                if logger:
                    logger.info(f"🛡️ [AFFINITÉ CPU] CPU 0 exclu avec succès (cœurs autorisés : {len(allowed_cpus)}/{len(current_affinity)})")
    except Exception as e:
        if logger:
            logger.debug(f"Impossible de modifier l'affinité CPU : {e}")


def is_night_time(start_hour: int = 22, end_hour: int = 8) -> bool:
    """Retourne True si l'heure locale actuelle est comprise dans la plage nocturne."""
    now_local = datetime.now()
    h = now_local.hour
    if start_hour > end_hour:
        return h >= start_hour or h < end_hour
    else:
        return start_hour <= h < end_hour


def get_current_profile_workers(night_workers: Optional[int] = None, day_workers: Optional[int] = None, dl_threads: int = 10) -> Tuple[int, int, str]:
    """
    Détermine le nombre de workers CPU (numproc - 1) et threads de téléchargement.
    Le CPU 0 reste 100% libre pour l'OS et les applications interactives.
    Note : Le réseau / Internet n'est JAMAIS bridé la nuit (100% de la bande passante),
    seule l'allocation CPU est régulée pour le confort thermique et acoustique.
    """
    total_cpus = os.cpu_count() or 4
    default_workers = max(1, total_cpus - 1)  # numproc - 1

    if is_night_time():
        w = night_workers if (night_workers is not None and night_workers > 0) else default_workers
        mode_str = f"🌙 MODE NUIT (Régulation CPU — {w} workers [numproc-1, CPU0 exclu] / nice 19 | Réseau Plein Débit : {dl_threads} threads)"
        return w, dl_threads, mode_str
    else:
        w = day_workers if (day_workers is not None and day_workers > 0) else default_workers
        mode_str = f"☀️ MODE JOUR (Activité de fond — {w} workers [numproc-1, CPU0 exclu] / nice 19 | Réseau Plein Débit : {dl_threads} threads)"
        return w, dl_threads, mode_str


class TheMeteoDaemon:
    def __init__(
        self,
        output_dir: str = "data",
        poll_interval_sec: int = 300,
        day_workers: Optional[int] = None,
        night_workers: Optional[int] = None,
        no_upload: bool = False,
        dry_run_upload: bool = False,
        source: str = "ecmwf",
        threads: int = 10,
        debug: bool = False
    ):
        self.output_dir = Path(output_dir)
        self.poll_interval = poll_interval_sec
        self.day_workers = day_workers
        self.night_workers = night_workers
        self.no_upload = no_upload
        self.dry_run_upload = dry_run_upload
        self.source = source
        self.threads = threads
        self.debug = debug
        self.running = True
        self.current_proc = None
        self.state_file = self.output_dir / ".pipeline_state.json"

        self._setup_logging()
        self._setup_signals()

    def _setup_logging(self):
        level = logging.DEBUG if self.debug else logging.INFO
        logging.basicConfig(
            level=level,
            format="[%(asctime)s] [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
            stream=sys.stdout
        )
        self.logger = logging.getLogger("TheMeteoDaemon")

    def _setup_signals(self):
        def _handle_exit(sig, frame):
            if sig == signal.SIGTERM:
                sig_name = "SIGTERM"
            elif hasattr(signal, "SIGHUP") and sig == signal.SIGHUP:
                sig_name = "SIGHUP (fermeture terminal)"
            else:
                sig_name = "SIGINT (Ctrl+C)"
            self.logger.info(f"\n🛑 [TheMeteo Daemon] Signal {sig_name} reçu, arrêt rapide en cours (< 5s)...")
            self.running = False
            proc = getattr(self, "current_proc", None)
            if proc is not None and proc.poll() is None:
                self.logger.info("🛑 [TheMeteo Daemon] Envoi de SIGTERM au sous-processus orchestrateur...")
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            release_busy_lock()
            self.logger.info("👋 [TheMeteo Daemon] Arrêt terminé avec succès.")
            sys.exit(0)
        signal.signal(signal.SIGINT, _handle_exit)
        signal.signal(signal.SIGTERM, _handle_exit)
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, _handle_exit)

    def print_status_dashboard(self):
        """Affiche un tableau de bord complet de l'état actuel et des prévisions."""
        needs_run, report = should_trigger_pipeline(self.state_file)
        sched = report["schedule"]
        workers, dl_threads, mode_str = get_current_profile_workers(self.night_workers, self.day_workers, self.threads)

        print("\n" + "=" * 80)
        print("🌤️  THEMETEO — TABLEAU DE BORD DE L'ORCHESTRATEUR DE FOND")
        print("=" * 80)
        print(f"⏱️  Horloge Système           : {sched['current_time_local']} (soit {sched['current_time_utc']})")
        print(f"⚙️  Profil Actuel            : {mode_str}")
        print(f"🧵 Concurrence Allouée      : {workers} workers CPU | {dl_threads} threads réseau")
        print("-" * 80)
        print("📡 ÉTAT DES MODÈLES MÉTÉO :")
        print(f"  • AROME France (0.025°)   : Dernier traité = {report['arome_local'] or 'Aucun'} | Disponible amont = {report['arome_upstream'] or 'En attente'}")
        print(f"  • ARPEGE Europe (0.1°)    : Dernier traité = {report.get('arpege_local') or 'Aucun'} | Disponible amont = {report.get('arpege_upstream') or 'En attente'}")
        print(f"  • AIFS Long Terme (0.25°) : Dernier traité = {report.get('aifs_local') or 'Aucun'} | Disponible amont = {report.get('aifs_upstream') or 'En attente'}")
        print(f"  • IFS Court Terme (0.1°)  : Dernier traité = {report['ifs_0p1_local'] or 'Aucun'} | Disponible amont = {report['ifs_0p1_upstream'] or 'En attente'}")
        print(f"  • IFS Moyen Terme (0.1°)  : Dernier traité = {report['ifs_medium_0p1_local'] or 'Aucun'} | Disponible amont = {report['ifs_medium_0p1_upstream'] or 'En attente'}")
        print("-" * 80)
        print("⏳ PROCHAINES PUBLICATIONS ESTIMÉES (Météo-France / ECMWF) :")
        if sched.get("next_arome"):
            print(f"  • Prochain AROME [{sched['next_arome']['run']}] : vers {sched['next_arome']['expected_display']} (dans ~{sched['next_arome']['eta_str']})")
        if sched.get("next_arpege"):
            print(f"  • Prochain ARPEGE 0.1° [{sched['next_arpege']['run']}] : vers {sched['next_arpege']['expected_display']} (dans ~{sched['next_arpege']['eta_str']})")
        if sched.get("next_ecmwf"):
            print(f"  • Prochain AIFS 0.25° [{sched['next_ecmwf']['run']}] : vers {sched['next_ecmwf']['expected_display']} (dans ~{sched['next_ecmwf']['eta_str']})")
        if sched.get("next_ecmwf_0p1"):
            print(f"  • Prochain ECMWF 0.1° Court [{sched['next_ecmwf_0p1']['run']}] : vers {sched['next_ecmwf_0p1']['expected_display']} (dans ~{sched['next_ecmwf_0p1']['eta_str']})")
        if sched.get("next_ecmwf_medium_0p1"):
            print(f"  • Prochain ECMWF 0.1° Moyen [{sched['next_ecmwf_medium_0p1']['run']}] : vers {sched['next_ecmwf_medium_0p1']['expected_display']} (dans ~{sched['next_ecmwf_medium_0p1']['eta_str']})")
        print("-" * 80)
        print(f"🎯 Action Requise            : {'🔔 OUI (Nouveau run à traiter immédiatement !)' if needs_run else '💤 NON (En veille, données déjà à jour)'}")
        print("=" * 80 + "\n")

    def run_pipeline_once(
        self,
        arome_run: Optional[str] = None,
        arpege_run: Optional[str] = None,
        aifs_run: Optional[str] = None,
        ifs_0p1_run: Optional[str] = None,
        ifs_medium_0p1_run: Optional[str] = None,
        force_all: bool = False
    ) -> bool:
        """Exécute une passe ciblée du pipeline (uniquement les modèles ayant de nouvelles données)."""
        workers, dl_threads, mode_str = get_current_profile_workers(self.night_workers, self.day_workers, self.threads)

        no_arome = False if force_all else (arome_run is None)
        no_arpege = False if force_all else (arpege_run is None)
        no_ifs_0p1 = False if force_all else (ifs_0p1_run is None)
        no_ifs_medium_0p1 = False if force_all else (ifs_medium_0p1_run is None)
        # Si IFS Moyen Terme 0.1° est actif, on active AIFS pour reconstruire global_extended_forecast.bin
        no_aifs = False if force_all else (aifs_run is None and no_ifs_medium_0p1)

        targeted_models = []
        if not no_arome:
            targeted_models.append("AROME France 2.5km")
        if not no_arpege:
            targeted_models.append("ARPEGE Europe 0.1°")
        if not no_ifs_0p1:
            targeted_models.append("IFS Court Terme 0.1° (+ downscale 0.25°)")
        if not no_ifs_medium_0p1:
            targeted_models.append("IFS Moyen Terme 0.1° (+ downscale 0.25°)")
        if not no_aifs:
            targeted_models.append("AIFS Long Terme (+ splice Étendu)")

        self.logger.info("=" * 70)
        self.logger.info(f"🚀 [TheMeteo] DÉCLENCHEMENT DU PIPELINE CIBLÉ : {', '.join(targeted_models)}")
        self.logger.info(f"   {mode_str}")
        self.logger.info(f"   Allocation : {workers} cœurs max | {dl_threads} threads de téléchargement")
        self.logger.info("=" * 70)

        # Injection de la variable d'environnement pour tous les sous-processus
        cmd_env = os.environ.copy()
        cmd_env["THEMETEO_MAX_WORKERS"] = str(workers)

        cmd = [
            sys.executable, "-m", "src.pipeline_orchestrator",
            "--output-dir", str(self.output_dir),
            "--source", self.source,
            "--threads", str(dl_threads)
        ]
        if arpege_run and not no_arpege:
            cmd.extend(["--arpege-time", str(arpege_run)])
        if aifs_run and not no_aifs:
            cmd.extend(["--aifs-time", str(aifs_run)])
        if ifs_0p1_run and not no_ifs_0p1:
            cmd.extend(["--ifs-short-time", str(ifs_0p1_run)])
        if ifs_medium_0p1_run and not no_ifs_medium_0p1:
            cmd.extend(["--ifs-medium-time", str(ifs_medium_0p1_run)])
        if no_arome:
            cmd.append("--no-arome")
        if no_arpege:
            cmd.append("--no-arpege")
        if no_ifs_0p1:
            cmd.append("--no-ifs-short")
        if no_ifs_medium_0p1:
            cmd.append("--no-ifs-medium")
        if no_aifs:
            cmd.append("--no-aifs")
        if self.no_upload:
            cmd.append("--no-upload")
        if self.dry_run_upload:
            cmd.append("--dry-run-upload")
        if self.debug:
            cmd.append("--debug")
        if is_server_or_ssh_environment():
            cmd.append("--dedicated-server")

        try:
            import subprocess
            acquire_busy_lock("pipeline_orchestrator")
            self.current_proc = subprocess.Popen(cmd, env=cmd_env)

            # Boucle d'attente réactive avec interruption immédiate si SIGTERM reçu
            while True:
                try:
                    ret = self.current_proc.wait(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    if not self.running:
                        self.logger.info("🛑 [TheMeteo Daemon] Arrêt système : attente de l'orchestrateur (max 3s)...")
                        try:
                            self.current_proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            self.logger.warning("⚠️ [TheMeteo Daemon] Délai dépassé, arrêt forcé de l'orchestrateur (SIGKILL)...")
                            self.current_proc.kill()
                            self.current_proc.wait(timeout=1.0)
                        return False

            if ret != 0:
                if not self.running:
                    self.logger.info("🛑 [TheMeteo Daemon] Orchestrateur arrêté suite à un signal système.")
                    return False
                raise subprocess.CalledProcessError(ret, cmd)

            # Rechargement de l'état local (validé à 100% par l'upload de l'orchestrateur)
            current_state = get_latest_local_state(self.state_file)
            if self.no_upload:
                if arome_run:
                    current_state["arome_latest_run"] = arome_run
                if arpege_run:
                    current_state["arpege_latest_run"] = arpege_run
                if aifs_run:
                    current_state["aifs_latest_run"] = aifs_run
                if ifs_0p1_run:
                    current_state["ifs_0p1_latest_run"] = ifs_0p1_run
                if ifs_medium_0p1_run:
                    current_state["ifs_medium_0p1_latest_run"] = ifs_medium_0p1_run
                if ifs_medium_0p1_run and aifs_run:
                    current_state["ifs_latest_run"] = ifs_medium_0p1_run
                current_state["last_success_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                current_state["last_status"] = "SUCCESS"
                save_local_state(current_state, self.state_file)

            self.logger.info(
                f"✅ [TheMeteo] Pipeline terminé avec succès ! Derniers runs validés : "
                f"AROME={current_state.get('arome_latest_run') or 'N/A'}, "
                f"ARPEGE={current_state.get('arpege_latest_run') or 'N/A'}, "
                f"IFS/AIFS={current_state.get('ifs_latest_run') or 'N/A'}, "
                f"IFS_0P1={current_state.get('ifs_0p1_latest_run') or 'N/A'}, "
                f"IFS_MED_0P1={current_state.get('ifs_medium_0p1_latest_run') or 'N/A'}"
            )
            return True
        except Exception as e:
            if not self.running:
                self.logger.info("🛑 [TheMeteo Daemon] Fin propre du pipeline sur signal d'arrêt.")
                return False
            self.logger.error(f"❌ [TheMeteo] Erreur lors de l'exécution du pipeline : {e}")
            current_state = get_latest_local_state(self.state_file)
            current_state["last_error"] = str(e)
            current_state["last_error_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            save_local_state(current_state, self.state_file)
            return False
        finally:
            self.current_proc = None
            release_busy_lock()

    def start_watch_loop(self):
        """Boucle principale du démon : veille passive et déclenchement réactif."""
        apply_low_priority(self.logger)

        self.logger.info("🌤️ [TheMeteo Daemon] Démarrage du démon en arrière-plan...")
        self.logger.info(f"   Vérification des nouveaux runs toutes les {self.poll_interval // 60} minutes.")
        self.logger.info("   0% CPU en attente — Priorité nice 19 / I/O idle.")

        from src.utils.ram_storage import purge_all_orphaned_tmp_files
        purge_all_orphaned_tmp_files()

        while self.running:
            try:
                acquire_busy_lock("upstream_probe")
                needs_run, report = should_trigger_pipeline(self.state_file)

                if needs_run:
                    self.logger.info("🔔 [NOUVEAU RUN DÉTECTÉ EN AMONT] Démarrage du traitement...")
                    if report["arome_is_new"]:
                        self.logger.info(f"   • AROME : Nouveau run disponible [{report['arome_upstream']}] (précédent : {report['arome_local']})")
                    if report.get("arpege_is_new"):
                        self.logger.info(f"   • ARPEGE 0.1° : Nouveau run disponible [{report['arpege_upstream']}] (précédent : {report['arpege_local']})")
                    if report.get("aifs_is_new"):
                        self.logger.info(f"   • AIFS Long Terme (0.25°) : Nouveau run disponible [{report['aifs_upstream']}] (précédent : {report['aifs_local']})")
                    if report.get("ifs_0p1_is_new"):
                        self.logger.info(f"   • IFS Short 0.1° : Nouveau run disponible [{report['ifs_0p1_upstream']}] (précédent : {report['ifs_0p1_local']})")
                    if report.get("ifs_medium_0p1_is_new"):
                        self.logger.info(f"   • IFS Medium 0.1° : Nouveau run disponible [{report['ifs_medium_0p1_upstream']}] (précédent : {report['ifs_medium_0p1_local']})")

                    self.run_pipeline_once(
                        arome_run=report["arome_upstream"] if report["arome_is_new"] else None,
                        arpege_run=report["arpege_upstream"] if report.get("arpege_is_new") else None,
                        aifs_run=report["aifs_upstream"] if report.get("aifs_is_new") else None,
                        ifs_0p1_run=report["ifs_0p1_upstream"] if report.get("ifs_0p1_is_new") else None,
                        ifs_medium_0p1_run=report["ifs_medium_0p1_upstream"] if report.get("ifs_medium_0p1_is_new") else None,
                    )
                else:
                    sched = report["schedule"]
                    next_eta_info = []
                    if sched.get("next_arome"):
                        next_eta_info.append(f"AROME {sched['next_arome']['run']} vers {sched['next_arome']['expected_display']} (~{sched['next_arome']['eta_str']})")
                    if sched.get("next_arpege"):
                        next_eta_info.append(f"ARPEGE 0.1° {sched['next_arpege']['run']} vers {sched['next_arpege']['expected_display']} (~{sched['next_arpege']['eta_str']})")
                    if sched.get("next_ecmwf"):
                        next_eta_info.append(f"AIFS 0.25° {sched['next_ecmwf']['run']} vers {sched['next_ecmwf']['expected_display']} (~{sched['next_ecmwf']['eta_str']})")
                    if sched.get("next_ecmwf_0p1"):
                        next_eta_info.append(f"ECMWF 0.1° Court {sched['next_ecmwf_0p1']['run']} vers {sched['next_ecmwf_0p1']['expected_display']} (~{sched['next_ecmwf_0p1']['eta_str']})")
                    if sched.get("next_ecmwf_medium_0p1"):
                        next_eta_info.append(f"ECMWF 0.1° Moyen {sched['next_ecmwf_medium_0p1']['run']} vers {sched['next_ecmwf_medium_0p1']['expected_display']} (~{sched['next_ecmwf_medium_0p1']['eta_str']})")

                    eta_str = " | ".join(next_eta_info)
                    self.logger.info(f"💤 [Veille] Données déjà à jour. Prochains runs attendus : {eta_str}. Pause {self.poll_interval}s...")

            except Exception as ex:
                self.logger.error(f"⚠️ Erreur lors du sondage amont : {ex}")
            finally:
                release_busy_lock()

            # Sommeil réactif interruptible par SIGINT/SIGTERM
            for _ in range(self.poll_interval):
                if not self.running:
                    break
                time.sleep(1.0)

        self.logger.info("👋 [TheMeteo Daemon] Arrêt propre terminé en toute sécurité.")

def main():
    parser = argparse.ArgumentParser(description="TheMeteo — Daemon Silencieux & Déclencheur Intelligent")
    parser.add_argument("--watch", action="store_true", help="Lancer la boucle de surveillance continue")
    parser.add_argument("--status", action="store_true", help="Afficher le statut et les prévisions de publication sans exécuter")
    parser.add_argument("--force-run", action="store_true", help="Forcer une exécution immédiate du pipeline")
    parser.add_argument("--poll-interval", type=int, default=300, help="Intervalle de sondage amont en secondes (défaut: 300s = 5 min)")
    parser.add_argument("--day-workers", type=int, default=None, help="Nombre max de cœurs en journée (défaut: tous les cœurs)")
    parser.add_argument("--night-workers", type=int, default=None, help="Nombre max de cœurs la nuit (défaut: tous les cœurs bridés à 2.0 GHz)")
    parser.add_argument("--no-upload", action="store_true", help="Désactiver l'upload Cloudflare R2")
    parser.add_argument("--dry-run-upload", action="store_true", help="Simuler l'upload R2")
    parser.add_argument("--source", type=str, default="ecmwf", choices=["azure", "aws", "google", "ecmwf"], help="Miroir ECMWF (défaut: ecmwf - Data Center Bologne)")
    parser.add_argument("--threads", type=int, default=10, help="Threads de téléchargement par modèle (défaut: 10, aucun bridage la nuit)")
    parser.add_argument("--debug", action="store_true", help="Activer les logs détaillés")
    args = parser.parse_args()

    daemon = TheMeteoDaemon(
        output_dir="data",
        poll_interval_sec=args.poll_interval,
        day_workers=args.day_workers,
        night_workers=args.night_workers,
        no_upload=args.no_upload,
        dry_run_upload=args.dry_run_upload,
        source=args.source,
        threads=args.threads,
        debug=args.debug
    )

    if args.status:
        daemon.print_status_dashboard()
    elif args.force_run:
        apply_low_priority()
        daemon.run_pipeline_once(force_all=True)
    else:
        # Mode par défaut : surveillance continue
        daemon.start_watch_loop()


if __name__ == "__main__":
    main()
