#!/usr/bin/env python3
"""
Moteur d'Orchestration Dynamique Découplé — TheMeteo Pipeline Runner
Découple la phase de Téléchargement (Thread 1) et la phase de Traitement (Thread 2).

Fonctionnement :
  • Thread 1 (Téléchargement Séquentiel Prioritaire) :
      1. AROME (S3 OVH, ~15s) -> Active EVENT_AROME_DOWNLOADED
      2. IFS (ECMWF, ~45s)   -> Active EVENT_IFS_DOWNLOADED
      3. AIFS (ECMWF, ~50s)  -> Active EVENT_AIFS_DOWNLOADED
  • Thread 2 (Consommateur Réactif & Ordonnanceur DAG) :
      - Réordonne dynamiquement ses tâches selon les événements disponibles.
      - Lance immédiatement le parsing et la génération des binaires d'AROME dès que son GRIB est prêt.
      - Parse IFS Short et génère ifs_short_term.bin dès qu'IFS est prêt.
      - Parse IFS Medium et AIFS Long Terme, puis produit global_extended_forecast.bin dès convergence.
      - Se met en veille réactive (0% CPU) lorsqu'il attend un téléchargement.
      - Téléverse vers Cloudflare R2 et purge les anciens runs.
"""

import os
import sys
import json
import time
import signal
import argparse
import logging
import threading
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, List, Dict, Set, Optional, Any, Union, Tuple

project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

BUSY_LOCK_PATH = Path("/tmp/themeteo_busy.lock")


def _is_pid_alive(pid: int) -> bool:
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


class TaskState(Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


@dataclass
class PipelineTask:
    name: str
    action: Callable[[], Any]
    required_events: List[str]
    completion_event: str
    priority: int = 10  # Plus le nombre est petit, plus la tâche est prioritaire
    is_upload: bool = False  # Découplage strict : exécuté par le thread d'upload dédié
    state: TaskState = TaskState.PENDING
    start_time: Optional[float] = None
    end_time: Optional[float] = None
    error: Optional[Exception] = None

    @property
    def duration(self) -> float:
        if self.start_time and self.end_time:
            return round(self.end_time - self.start_time, 2)
        return 0.0


class _SkipSubPipeline(Exception):
    """Signal interne permettant à une tâche de calcul de skipper proprement toute sa sous-chaîne."""

    def __init__(self, events_to_set: List[str], prefix: str = "", reason: str = ""):
        super().__init__(reason)
        self.events_to_set = list(events_to_set)
        self.prefix = prefix
        self.reason = reason


class ThreadLocalStream:
    """
    Redirige les flux stdout/stderr de tous les threads liés au téléchargement vers downloader.log.
    Conserve les sorties terminal propres et intactes pour le thread de traitement et le main.
    """
    def __init__(self, console_stream, log_file_path: Path):
        self.console_stream = console_stream
        self.log_file_path = log_file_path
        self.log_file_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_file = open(self.log_file_path, "a", encoding="utf-8", buffering=1)
        self._lock = threading.Lock()

    def write(self, data):
        t_name = threading.current_thread().name
        if "Upload" in t_name:
            self.console_stream.write(data)
            self.console_stream.flush()
        elif "Downloader" in t_name or "Pearo" in t_name or "ifs_downloader" in t_name or "arome_downloader" in t_name:
            with self._lock:
                self._log_file.write(data)
                self._log_file.flush()
        else:
            self.console_stream.write(data)
            self.console_stream.flush()

    def flush(self):
        t_name = threading.current_thread().name
        if "Upload" in t_name:
            self.console_stream.flush()
        elif "Downloader" in t_name or "Pearo" in t_name or "ifs_downloader" in t_name:
            with self._lock:
                self._log_file.flush()
        else:
            self.console_stream.flush()

    def isatty(self):
        return False

    def close(self):
        try:
            self._log_file.close()
        except Exception:
            pass


def is_server_or_ssh_environment() -> bool:
    """
    Détecte automatiquement si le processus s'exécute sur un serveur ou dans une session distante (SSH) :
      1. Session SSH active (SSH_CONNECTION, SSH_CLIENT, SSH_TTY)
      2. Variable d'environnement explicite (THEMETEO_DEDICATED=1 ou THEMETEO_SERVER=1)
      3. Nom de machine serveur (ex: 'serveur-...', '...-server', 'vps-...', etc.)
    """
    import socket
    if any(os.environ.get(k) for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")):
        return True
    if os.environ.get("THEMETEO_DEDICATED") in ("1", "true", "True") or os.environ.get("THEMETEO_SERVER") in ("1", "true", "True"):
        return True
    try:
        host = socket.gethostname().lower()
        if any(keyword in host for keyword in ("serveur", "server", "vps", "cloud", "dedicated")):
            return True
    except Exception:
        pass
    return False


class DynamicPipelineOrchestrator:
    def __init__(
        self,
        output_dir: str = "data",
        run_time: Optional[int] = None,
        source: str = "ecmwf",
        threads: int = 10,
        no_arome: bool = False,
        no_ifs: bool = False,
        no_ifs_0p1: bool = False,
        no_ifs_medium_0p1: bool = False,
        no_aifs: bool = False,
        no_upload: bool = False,
        dry_run_upload: bool = False,
        max_age_hours: float = 60.0,
        debug: bool = False,
        dedicated_server: bool = False,
        keep_bin: bool = False,
        force: bool = False,
        ifs_run_time: Optional[Union[int, str]] = None,
        ifs_0p1_run_time: Optional[Union[int, str]] = None,
        ifs_medium_0p1_run_time: Optional[Union[int, str]] = None
    ):
        self.output_dir = Path(output_dir)
        self.log_file = self.output_dir / "downloader.log"
        self.run_time = run_time
        self.ifs_run_time = ifs_run_time
        self.ifs_0p1_run_time = ifs_0p1_run_time
        self.ifs_medium_0p1_run_time = ifs_medium_0p1_run_time
        self._resolved_ifs_run: Optional[Tuple[int, str]] = None
        self.source = source
        self.threads = threads
        self.no_arome = bool(no_arome)
        self.no_ifs = bool(no_ifs)
        self.no_ifs_0p1 = bool(no_ifs_0p1 or no_ifs)
        self.no_ifs_medium_0p1 = bool(no_ifs_medium_0p1 or no_ifs)
        self.no_aifs = bool(no_aifs)
        os.environ["THEMETEO_NO_AIFS"] = "1" if self.no_aifs else "0"
        self.no_upload = no_upload
        self.dry_run_upload = dry_run_upload
        self.max_age_hours = max_age_hours
        self.debug = debug
        self.dedicated_server = bool(dedicated_server or is_server_or_ssh_environment())
        self.keep_bin = keep_bin
        self.force = force

        from src.utils.ram_storage import get_ram_base_dir
        self.ram_dir = get_ram_base_dir()
        # Court terme AROME en RAM tmpfs (zéro écriture SSD)
        self.ram_arome_dir = self.ram_dir / "arome"
        self.ram_bin_arome = self.ram_dir / "arome_short_term.bin"
        self.ram_meta_arome = self.ram_dir / "arome_short_term_metadata.json"
        self.latest_arome_runtime: Optional[str] = None
        # Court terme IFS en RAM tmpfs
        self.ram_ifs_short_dir = self.ram_dir / "ifs_short"
        self.ram_bin_ifs_short = self.ram_dir / "ifs_short_term.bin"
        self.ram_meta_ifs_short = self.ram_dir / "ifs_short_term_metadata.json"
        self.latest_ifs_short_runtime: Optional[str] = None
        # Court terme IFS 0.1° (C core + maillage variable) en RAM tmpfs
        self.ram_ifs_0p1_dir = self.ram_dir / "ifs_short_0p1"
        self.ram_bin_ifs_0p1 = self.ram_dir / "ifs_short_term_0p1.bin"
        self.ram_meta_ifs_0p1 = self.ram_dir / "ifs_short_term_0p1_metadata.json"
        self.latest_ifs_0p1_runtime: Optional[str] = None
        # Moyen terme IFS 0.1° (C core + maillage variable) + cache 0.25° en RAM tmpfs
        self.ram_ifs_med_0p1_dir = self.ram_dir / "ifs_medium_0p1"
        self.ram_bin_ifs_med_0p1 = self.ram_dir / "ifs_medium_term_0p1.bin"
        self.ram_meta_ifs_med_0p1 = self.ram_dir / "ifs_medium_term_0p1_metadata.json"
        self.ram_bin_ifs_med_0p25 = self.ram_dir / "ifs_med_0p25_cache.bin"
        self.ram_meta_ifs_med_0p25 = self.ram_dir / "ifs_med_0p25_cache_metadata.json"
        self.latest_ifs_med_0p1_runtime: Optional[str] = None
        # AIFS standalone + Binaire Étendu commun (Splice C) en RAM tmpfs
        self.ram_ifs_med_dir = self.ram_dir / "ifs_medium"
        self.ram_aifs_dir = self.ram_dir / "aifs"
        self.ram_bin_aifs = self.ram_dir / "aifs_long_term.bin"
        self.ram_meta_aifs = self.ram_dir / "aifs_long_term_metadata.json"
        self.latest_aifs_runtime: Optional[str] = None
        self.ram_bin_extended = self.ram_dir / "global_extended_forecast.bin"
        self.ram_meta_extended = self.ram_dir / "global_extended_forecast_metadata.json"
        self.latest_extended_runtime: Optional[str] = None

        self.events: Dict[str, threading.Event] = {}
        self.condition = threading.Condition()
        self.state_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.resume_ifs_medium_event = threading.Event()
        self.tasks: List[PipelineTask] = []
        self.downloader_active = True
        self.downloader_error: Optional[Exception] = None
        self.fatal_error: Optional[Exception] = None

        self._init_events()
        self._init_tasks()
        self._check_resume_ifs_medium()
        self._setup_signals()

    def _get_fast_stream_tmp_dir(self, prefix: str) -> Path:
        """Alloue le dossier de streaming GRIB éphémère sur /dev/shm (vrai tmpfs RAM, 0 écriture SSD) si >= 1.5 Go libres."""
        import shutil
        from src.utils.ram_storage import get_ram_path
        shm_root = Path("/dev/shm")
        try:
            if shm_root.exists() and shm_root.is_dir() and os.access(shm_root, os.W_OK):
                free_bytes = shutil.disk_usage(shm_root).free
                if free_bytes >= int(1.5 * (1024 ** 3)):
                    p = shm_root / f"{prefix}_{int(time.time())}"
                    p.mkdir(parents=True, exist_ok=True)
                    return p
        except Exception:
            pass
        return get_ram_path(f"{prefix}_{int(time.time())}")

    def _check_resume_ifs_medium(self):
        """Autorise la reprise du Moyen Terme IFS dès que les binaires Court Terme (AROME + IFS Short) sont assemblés et purgés."""
        if self.stop_event.is_set():
            self.resume_ifs_medium_event.set()
            return
        arome_ok = self.no_arome or self.events["AROME_BIN_READY"].is_set()
        ifs_short_ok = self.no_ifs or self.events["IFS_SHORT_BIN_READY"].is_set()
        if arome_ok and ifs_short_ok:
            self.resume_ifs_medium_event.set()

    def _setup_signals(self):
        def _handle_exit(sig, frame):
            sig_name = "SIGTERM" if sig == signal.SIGTERM else "SIGINT"
            print(f"\n🛑 [TheMeteo Orchestrator] Signal {sig_name} reçu, arrêt d'urgence immédiat (< 2s)...", file=sys.__stdout__, flush=True)
            self._trigger_emergency_stop(f"Signal système {sig_name} reçu")
        try:
            signal.signal(signal.SIGINT, _handle_exit)
            signal.signal(signal.SIGTERM, _handle_exit)
        except Exception:
            pass

    def _trigger_emergency_stop(self, reason: str):
        with self.condition:
            self.stop_event.set()
            self.resume_ifs_medium_event.set()
            self.condition.notify_all()
        print(f"\n🚨 [ARRÊT D'URGENCE GLOBAL] Interruption immédiate de tous les flux : {reason}", file=sys.__stdout__, flush=True)

    def _init_events(self):
        event_names = [
            "AROME_DOWNLOADED",
            "IFS_DOWNLOADED",
            "AIFS_DOWNLOADED",
            "ALL_DOWNLOADS_DONE",
            "AROME_PARSED",
            "AROME_BIN_READY",
            "IFS_SHORT_PARSED",
            "IFS_SHORT_BIN_READY",
            "IFS_0P1_PARSED",
            "IFS_0P1_BIN_READY",
            "IFS_MED_0P1_PARSED",
            "IFS_MED_0P1_BIN_READY",
            "IFS_MED_PARSED",
            "AIFS_PARSED",
            "AIFS_UPLOAD_DONE",
            "EXTENDED_BIN_READY",
            "AROME_UPLOAD_DONE",
            "IFS_SHORT_UPLOAD_DONE",
            "IFS_0P1_UPLOAD_DONE",
            "IFS_MED_0P1_UPLOAD_DONE",
            "EXTENDED_UPLOAD_DONE",
            "UPLOAD_DONE",
            "CLEANUP_DONE"
        ]
        for ev in event_names:
            self.events[ev] = threading.Event()

    def _set_event(self, event_name: str):
        with self.condition:
            if event_name in self.events:
                self.events[event_name].set()
            self._check_resume_ifs_medium()
            self.condition.notify_all()

    def _init_tasks(self):
        # 1. Pipeline AROME Court Terme (Haute Résolution France 2.5 km)
        if not self.no_arome:
            self.tasks.append(PipelineTask(
                name="Parsing AROME Court Terme",
                action=self._action_parse_arome,
                required_events=["AROME_DOWNLOADED"],
                completion_event="AROME_PARSED",
                priority=1,
                is_upload=False
            ))
            self.tasks.append(PipelineTask(
                name="Génération Binaire AROME (arome_short_term.bin)",
                action=self._action_bin_arome,
                required_events=["AROME_PARSED"],
                completion_event="AROME_BIN_READY",
                priority=2,
                is_upload=False
            ))
            if not self.no_upload:
                self.tasks.append(PipelineTask(
                    name="Téléversement Cloudflare R2 (AROME Court Terme)",
                    action=self._action_upload_arome,
                    required_events=["AROME_BIN_READY"],
                    completion_event="AROME_UPLOAD_DONE",
                    priority=1,
                    is_upload=True
                ))
            else:
                self.events["AROME_UPLOAD_DONE"].set()
        else:
            self.events["AROME_DOWNLOADED"].set()
            self.events["AROME_PARSED"].set()
            self.events["AROME_BIN_READY"].set()
            self.events["AROME_UPLOAD_DONE"].set()

        # 2. Pipeline IFS Short Term 0.1° (C core) + Downscale 0.25° en mémoire
        self.events["IFS_DOWNLOADED"].set()
        self.events["IFS_SHORT_PARSED"].set()
        self.events["IFS_SHORT_BIN_READY"].set()
        self.events["IFS_SHORT_UPLOAD_DONE"].set()
        self.events["IFS_MED_PARSED"].set()

        if not self.no_ifs_0p1:
            self.tasks.append(PipelineTask(
                name="Téléchargement & Parsing IFS 0.1° (C core)",
                action=self._action_parse_ifs_0p1,
                required_events=[],
                completion_event="IFS_0P1_PARSED",
                priority=3,
                is_upload=False
            ))
            self.tasks.append(PipelineTask(
                name="Génération Binaires IFS Court Terme (0.1° + Downscale 0.25°)",
                action=self._action_bin_ifs_0p1,
                required_events=["IFS_0P1_PARSED"],
                completion_event="IFS_0P1_BIN_READY",
                priority=3,
                is_upload=False
            ))
            if not self.no_upload:
                self.tasks.append(PipelineTask(
                    name="Téléversement Cloudflare R2 (IFS Court Terme 0.1° & 0.25°)",
                    action=self._action_upload_ifs_0p1,
                    required_events=["IFS_0P1_BIN_READY"],
                    completion_event="IFS_0P1_UPLOAD_DONE",
                    priority=2,
                    is_upload=True
                ))
            else:
                self.events["IFS_0P1_UPLOAD_DONE"].set()
        else:
            self.events["IFS_0P1_PARSED"].set()
            self.events["IFS_0P1_BIN_READY"].set()
            self.events["IFS_0P1_UPLOAD_DONE"].set()

        # 2C. Pipeline IFS Medium Term 0.1° (Streaming C -> .bin) + Downscale 0.25° en mémoire
        if not self.no_ifs_medium_0p1:
            self.tasks.append(PipelineTask(
                name="Téléchargement & Parsing IFS Moyen Terme 0.1° (C core)",
                action=self._action_parse_ifs_med_0p1,
                required_events=["IFS_0P1_BIN_READY"],
                completion_event="IFS_MED_0P1_PARSED",
                priority=5,
                is_upload=False
            ))
            self.tasks.append(PipelineTask(
                name="Finalisation IFS Moyen Terme 0.1° & Downscale 0.25° en mémoire",
                action=self._action_bin_ifs_med_0p1,
                required_events=["IFS_MED_0P1_PARSED"],
                completion_event="IFS_MED_0P1_BIN_READY",
                priority=5,
                is_upload=False
            ))
            if not self.no_upload:
                self.tasks.append(PipelineTask(
                    name="Téléversement Cloudflare R2 (IFS Moyen Terme 0.1°)",
                    action=self._action_upload_ifs_med_0p1,
                    required_events=["IFS_MED_0P1_BIN_READY"],
                    completion_event="IFS_MED_0P1_UPLOAD_DONE",
                    priority=4,
                    is_upload=True
                ))
            else:
                self.events["IFS_MED_0P1_UPLOAD_DONE"].set()
        else:
            self.events["IFS_MED_0P1_PARSED"].set()
            self.events["IFS_MED_0P1_BIN_READY"].set()
            self.events["IFS_MED_0P1_UPLOAD_DONE"].set()

        # 3. Pipeline AIFS Long Terme (Standalone aifs_long_term.bin -> Upload seul immédiat)
        if self.no_aifs:
            self.events["AIFS_DOWNLOADED"].set()
            self.events["AIFS_PARSED"].set()
            self.events["AIFS_UPLOAD_DONE"].set()
        elif not self.no_upload:
            self.tasks.append(PipelineTask(
                name="Téléversement Cloudflare R2 (AIFS Long Terme Standalone)",
                action=self._action_upload_aifs_standalone,
                required_events=["AIFS_PARSED"],
                completion_event="AIFS_UPLOAD_DONE",
                priority=4,
                is_upload=True
            ))
        else:
            self.events["AIFS_UPLOAD_DONE"].set()

        # 4. Pipeline Binaire Étendu (Splice C : IFS 0.25° downscalé + AIFS Long Terme)
        if not self.no_ifs_medium_0p1 and not self.no_aifs:
            self.tasks.append(PipelineTask(
                name="Génération Binaire Étendu (Splice C IFS 0.25° + AIFS)",
                action=self._action_bin_extended,
                required_events=["IFS_MED_0P1_BIN_READY", "AIFS_UPLOAD_DONE"],
                completion_event="EXTENDED_BIN_READY",
                priority=6,
                is_upload=False
            ))
            if not self.no_upload:
                self.tasks.append(PipelineTask(
                    name="Téléversement Cloudflare R2 (Prévision Étendue Mondiale)",
                    action=self._action_upload_extended,
                    required_events=["EXTENDED_BIN_READY"],
                    completion_event="EXTENDED_UPLOAD_DONE",
                    priority=5,
                    is_upload=True
                ))
            else:
                self.events["EXTENDED_UPLOAD_DONE"].set()
        else:
            self.events["EXTENDED_BIN_READY"].set()
            self.events["EXTENDED_UPLOAD_DONE"].set()

        # 5. Nettoyage des anciens runs (s'exécute quand tous les uploads actifs sont terminés)
        req_clean = []
        if not self.no_arome:
            req_clean.append("AROME_UPLOAD_DONE" if not self.no_upload else "AROME_BIN_READY")
        if not self.no_ifs_0p1:
            req_clean.append("IFS_0P1_UPLOAD_DONE" if not self.no_upload else "IFS_0P1_BIN_READY")
        if not self.no_ifs_medium_0p1:
            req_clean.append("IFS_MED_0P1_UPLOAD_DONE" if not self.no_upload else "IFS_MED_0P1_BIN_READY")
        if not self.no_aifs:
            req_clean.append("AIFS_UPLOAD_DONE" if not self.no_upload else "AIFS_PARSED")
        if not self.no_ifs_medium_0p1 and not self.no_aifs:
            req_clean.append("EXTENDED_UPLOAD_DONE" if not self.no_upload else "EXTENDED_BIN_READY")

        self.tasks.append(PipelineTask(
            name="Nettoyage des anciens runs (> 60h)",
            action=self._action_cleanup,
            required_events=req_clean,
            completion_event="CLEANUP_DONE",
            priority=99,
            is_upload=False
        ))

    def _update_local_state(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        """Met à jour .pipeline_state.json de manière thread-safe et atomique."""
        from src.watcher.upstream_checker import get_latest_local_state, save_local_state
        state_file = self.output_dir / ".pipeline_state.json"
        with self.state_lock:
            st = get_latest_local_state(state_file)
            st.update(updates)
            save_local_state(st, state_file)
            return st

    def _record_parsed_run(self, model_prefix: str, runtime_str: Optional[str]):
        """Enregistre le dernier run parsé et l'horodatage UTC de son parsage dans .pipeline_state.json."""
        try:
            updates: Dict[str, Any] = {
                f"{model_prefix}_parsed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if runtime_str:
                updates[f"{model_prefix}_parsed_run"] = runtime_str
            self._update_local_state(updates)
        except Exception as e:
            print(f"⚠️ [State] Impossible d'enregistrer le parsage {model_prefix} : {e}", flush=True)

    # --- ACTIONS ATOMIQUES DU PIPELINE ---
    def _action_parse_arome(self):
        from src.AROME.parse_arome import parse_arome_full
        from src.utils.ram_storage import cleanup_ram_path
        # 100% en RAM processus : save_to_disk=False (aucun arome_final.npy écrit sur tmpfs/disque !)
        final_data, meta = parse_arome_full(arome_dir=self.ram_arome_dir, save_to_disk=False)
        self.arome_in_memory_data = final_data
        self.arome_in_memory_meta = meta
        if meta and "runtime" in meta:
            self.latest_arome_runtime = meta["runtime"]
        self._record_parsed_run("arome", self.latest_arome_runtime)
        # Purge immédiate des GRIBs bruts AROME en RAM pour libérer ~800 Mo
        cleanup_ram_path(self.ram_arome_dir / "raw")
        print("🧹 [RAM tmpfs] Fichiers GRIB bruts AROME purgés de la RAM avec succès (matrice 100% en RAM processus).", flush=True)

    def _action_bin_arome(self):
        from src.AROME.create_final_arome import create_final_arome_bin
        from src.utils.ram_storage import cleanup_ram_path
        import gc
        # 100% en RAM : passe directement la matrice en mémoire vive (0 npy temporaire écrit ni relu !)
        data = getattr(self, "arome_in_memory_data", None)
        meta = getattr(self, "arome_in_memory_meta", None)
        self.arome_in_memory_data = None  # Déréférence immédiatement dans l'orchestrateur pour permettre le garbage collection
        create_final_arome_bin(
            arome_dir=self.ram_arome_dir,
            ifs_short_npy=self.ram_ifs_short_dir,
            output_bin=self.ram_bin_arome,
            output_meta=self.ram_meta_arome,
            in_memory_data=data,
            in_memory_meta=meta
        )
        # Libération immédiate de la mémoire vive du processus
        del data, meta
        self.arome_in_memory_meta = None
        gc.collect()
        cleanup_ram_path(self.ram_arome_dir)
        print("🧹 [RAM tmpfs] Matrice AROME libérée de la mémoire (binaire prêt, 0 tmpfile utilisé).", flush=True)

    def _cleanup_arome_ram(self):
        """Libère immédiatement 100% de la RAM allouée pour AROME."""
        import gc
        from src.utils.ram_storage import cleanup_ram_path
        self.arome_in_memory_data = None
        self.arome_in_memory_meta = None
        gc.collect()
        if not self.keep_bin:
            cleanup_ram_path(self.ram_bin_arome)
            cleanup_ram_path(self.ram_meta_arome)
        cleanup_ram_path(self.ram_arome_dir)
        print("🧹 [RAM tmpfs] Nettoyage 100% RAM terminé (fichiers temporaires AROME libérés).", flush=True)

    def _action_upload_arome(self):
        from src.upload_scripts.upload_to_r2 import run_r2_upload
        from src.AROME.create_final_arome import find_all_arome_runs

        if not self.ram_bin_arome.exists():
            raise FileNotFoundError(f"Fichier binaire AROME introuvable en RAM : {self.ram_bin_arome}")

        custom_product = [{
            "name": "arome_short_term",
            "tag": "AROME Court Terme (France 2.5 km)",
            "bin": self.ram_bin_arome,
            "json": self.ram_meta_arome,
            "bin_key": "arome_short_term.bin",
            "json_key": "arome_short_term_metadata.json"
        }]

        success = run_r2_upload(
            only_products=["arome_short_term"],
            custom_products=custom_product,
            dry_run=self.dry_run_upload
        )
        if not success and not self.dry_run_upload:
            raise RuntimeError("Échec du téléversement AROME Court Terme vers Cloudflare R2.")
        if success:
            # Enregistrement immédiat dans l'état local pour éviter tout re-run superflu d'AROME
            try:
                latest_run = self.latest_arome_runtime
                if not latest_run and self.ram_arome_dir.exists():
                    runs = find_all_arome_runs(self.ram_arome_dir)
                    if runs:
                        latest_run = runs[-1][0]
                updates: Dict[str, Any] = {
                    "last_success_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "last_status": "SUCCESS",
                }
                if latest_run:
                    updates["arome_latest_run"] = latest_run
                self._update_local_state(updates)
                print(f"✅ [State] État local mis à jour : arome_latest_run = {latest_run}", flush=True)
            except Exception as e:
                print(f"⚠️ [State] Impossible de mettre à jour l'état local : {e}", flush=True)

            # Libération immédiate de la mémoire RAM
            self._cleanup_arome_ram()

    def _skip_tasks_and_events(
        self,
        events_to_set: List[str],
        log_prefix: str = "",
        reason: str = "",
        current_task: Optional[PipelineTask] = None,
    ):
        """Marque atomiquement une sous-chaîne comme SKIPPED et émet ses événements sous verrou."""
        if reason:
            prefix_str = f"[{log_prefix}] " if log_prefix else ""
            print(f"\n💤 {prefix_str}{reason}", file=sys.__stdout__, flush=True)
        event_set = set(events_to_set)
        now = time.time()
        with self.condition:
            if current_task is not None:
                current_task.state = TaskState.SKIPPED
                if current_task.start_time is None:
                    current_task.start_time = now
                current_task.end_time = now
            for t in self.tasks:
                if t.completion_event in event_set and t.state == TaskState.PENDING:
                    t.state = TaskState.SKIPPED
                    t.start_time = now
                    t.end_time = now
            for ev in events_to_set:
                if ev in self.events:
                    self.events[ev].set()
            self._check_resume_ifs_medium()
            self.condition.notify_all()

    def _skip_arome_pipeline(self, reason: str = ""):
        self._skip_tasks_and_events(
            ["AROME_DOWNLOADED", "AROME_PARSED", "AROME_BIN_READY", "AROME_UPLOAD_DONE"],
            log_prefix="AROME",
            reason=reason,
        )

    def _skip_ifs_pipeline(self, reason: str = ""):
        self._skip_tasks_and_events(
            ["IFS_DOWNLOADED", "IFS_SHORT_PARSED", "IFS_SHORT_BIN_READY", "IFS_SHORT_UPLOAD_DONE", "IFS_MED_PARSED"],
            log_prefix="IFS",
            reason=reason,
        )

    def _skip_extended_pipeline(self, reason: str = ""):
        self._skip_tasks_and_events(
            ["AIFS_DOWNLOADED", "AIFS_PARSED", "AIFS_UPLOAD_DONE", "EXTENDED_BIN_READY", "EXTENDED_UPLOAD_DONE"],
            log_prefix="Étendu",
            reason=reason,
        )

    def _cleanup_ifs_0p1_ram(self):
        """Libere 100% de la RAM allouee pour IFS Short 0.1° et son downscale 0.25°."""
        from src.utils.ram_storage import cleanup_ram_path
        if not self.keep_bin:
            cleanup_ram_path(self.ram_bin_ifs_0p1)
            cleanup_ram_path(self.ram_meta_ifs_0p1)
            cleanup_ram_path(self.ram_bin_ifs_short)
            cleanup_ram_path(self.ram_meta_ifs_short)
        cleanup_ram_path(self.ram_ifs_0p1_dir)
        cleanup_ram_path(self.ram_ifs_short_dir)
        print("🧹 [RAM tmpfs] Nettoyage 100% RAM terminé (fichiers temporaires IFS Court Terme 0.1° & 0.25° libérés).", flush=True)

    def _parse_0p1_target_run(self, raw_val: Optional[Union[int, str]] = None) -> Tuple[Optional[str], Optional[int]]:
        """
        Resout (date_ymd, run_hour) pour IFS 0.1° independamment du 0.25°.
        Si None, laisse le resolveur 0.1° trouver le dernier run 0.1° reellement disponible.
        """
        val = raw_val if raw_val is not None else self.ifs_0p1_run_time
        if val is None:
            return None, None
        s = str(val).strip()
        if not s:
            return None, None
        if "T" in s:
            try:
                clean = s.replace(".", ":").replace("Z", "+00:00")
                dt = datetime.fromisoformat(clean)
                return dt.strftime("%Y%m%d"), int(dt.hour)
            except Exception:
                pass
        try:
            return None, int(s)
        except Exception:
            return None, None

    def _action_parse_ifs_0p1(self):
        from src.IFS.download_and_run_parse_ifs_0p1 import download_and_parse_ifs_0p1
        from src.download_scripts.download_ifs import FAST_STRIPED_MIRRORS
        from src.download_scripts.download_ifs_short_0p1 import resolve_latest_complete_0p1_short_run
        from src.watcher.upstream_checker import get_latest_local_state, is_strictly_newer_run

        target_short = self.ifs_0p1_run_time if self.ifs_0p1_run_time is not None else self.run_time
        eff_date, eff_time = self._parse_0p1_target_run(target_short)
        mirrors_pref = [self.source] + [m for m in FAST_STRIPED_MIRRORS if m != self.source]
        try:
            ymd, run_hour = resolve_latest_complete_0p1_short_run(
                date_arg=eff_date,
                time_arg=eff_time,
                mirrors=mirrors_pref,
            )
        except RuntimeError as e:
            raise _SkipSubPipeline(
                ["IFS_0P1_PARSED", "IFS_0P1_BIN_READY", "IFS_0P1_UPLOAD_DONE"],
                prefix="IFS 0.1°",
                reason=f"{e} Skip.",
            )

        detected_iso = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}T{run_hour:02d}:00:00Z"
        latest_local = get_latest_local_state(self.output_dir / ".pipeline_state.json").get("ifs_0p1_latest_run")
        if not self.force and latest_local and not is_strictly_newer_run(detected_iso, latest_local):
            raise _SkipSubPipeline(
                ["IFS_0P1_PARSED", "IFS_0P1_BIN_READY", "IFS_0P1_UPLOAD_DONE"],
                prefix="IFS 0.1°",
                reason=f"Le run détecté ({detected_iso}) a DÉJÀ été traité et validé localement ({latest_local}). Skip.",
            )

        run_out_dir = download_and_parse_ifs_0p1(
            output_root=self.ram_ifs_0p1_dir,
            source=self.source,
            date_arg=ymd,
            time_arg=run_hour,
            threads=self.threads,
            use_variable_mesh=True,
        )
        meta_path = run_out_dir / "metadata.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.latest_ifs_0p1_runtime = meta.get("run_datetime_utc")
        self._record_parsed_run("ifs_0p1", self.latest_ifs_0p1_runtime)

    def _action_bin_ifs_0p1(self):
        from src.IFS.final_ifs_0p1 import create_final_ifs_0p1_bin
        from src.utils.ram_storage import cleanup_ram_path
        create_final_ifs_0p1_bin(
            parsed_root=self.ram_ifs_0p1_dir,
            output_bin=self.ram_bin_ifs_0p1,
            output_meta=self.ram_meta_ifs_0p1,
            data_dir=self.output_dir,
            n_threads=self.threads,
            output_bin_0p25=self.ram_bin_ifs_short,
            output_meta_0p25=self.ram_meta_ifs_short,
        )
        cleanup_ram_path(self.ram_ifs_0p1_dir)
        print("🧹 [RAM tmpfs] Matrice brute IFS 0.1° (data_3h.npy) purgée de la RAM (binaires 0.1° & 0.25° prêts).", flush=True)

    def _action_upload_ifs_0p1(self):
        from src.upload_scripts.upload_to_r2 import run_r2_upload
        if not self.ram_bin_ifs_0p1.exists():
            raise FileNotFoundError(f"Fichier binaire IFS 0.1° introuvable en RAM : {self.ram_bin_ifs_0p1}")

        custom_products = [
            {
                "name": "ifs_short_term_0p1",
                "tag": "IFS Court Terme 0.1° (Maillage Variable)",
                "bin": self.ram_bin_ifs_0p1,
                "json": self.ram_meta_ifs_0p1,
                "bin_key": "ifs_short_term_0p1.bin",
                "json_key": "ifs_short_term_0p1_metadata.json",
            },
            {
                "name": "ifs_short_term",
                "tag": "IFS Court Terme 0.25° (Downscale depuis 0.1°)",
                "bin": self.ram_bin_ifs_short,
                "json": self.ram_meta_ifs_short,
                "bin_key": "ifs_short_term.bin",
                "json_key": "ifs_short_term_metadata.json",
            },
        ]
        success = run_r2_upload(
            dry_run=self.dry_run_upload,
            custom_products=custom_products,
        )
        if not success and not self.dry_run_upload:
            raise RuntimeError("Échec du téléversement IFS Court Terme (0.1° + 0.25°) vers Cloudflare R2.")
        if success:
            try:
                updates: Dict[str, Any] = {
                    "last_success_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "last_status": "SUCCESS",
                }
                if self.latest_ifs_0p1_runtime:
                    updates["ifs_0p1_latest_run"] = self.latest_ifs_0p1_runtime
                    updates["ifs_short_latest_run"] = self.latest_ifs_0p1_runtime
                self._update_local_state(updates)
                print(f"✅ [State] État local mis à jour : ifs_0p1_latest_run & ifs_short_latest_run = {self.latest_ifs_0p1_runtime}", flush=True)
            except Exception as e:
                print(f"⚠️ [State] Impossible de mettre à jour l'état local : {e}", flush=True)

            self._cleanup_ifs_0p1_ram()

    def _resolve_ifs_med_0p1_work_dir(self) -> Tuple[Path, float, float]:
        """
        En mode streaming direct vers .bin, data_mid_raw.npy n'existe plus :
        seul ifs_medium_term_0p1.bin (~3.73 Go) + ~2.5 Go de marge prefetch/tampons sont requis en tmpfs.
        """
        import shutil
        from src.utils.variable_mesh_0p1 import load_or_build_variable_mesh_0p1

        needed_bytes = int(6.5 * (1024 ** 3))
        bin_gb = 3.8
        try:
            mesh = load_or_build_variable_mesh_0p1()
            n_points = int(mesh["active_indices"].size)
            bin_bytes = n_points * 2601
            needed_bytes = bin_bytes + int(2.5 * (1024 ** 3))
            bin_gb = bin_bytes / (1024 ** 3)
        except Exception:
            pass

        needed_gb = needed_bytes / (1024 ** 3)
        try:
            free_bytes = shutil.disk_usage(self.ram_dir).free
            if free_bytes >= needed_bytes:
                return self.ram_dir / "ifs_medium_0p1", needed_gb, bin_gb
        except Exception:
            pass
        disk_tmp = self.output_dir / ".tmp_ifs_medium_0p1"
        disk_tmp.mkdir(parents=True, exist_ok=True)
        return disk_tmp, needed_gb, bin_gb

    def _cleanup_ifs_med_0p1_ram(self):
        """Libere 100% de la RAM/disque temporaire allouee pour IFS Moyen Terme 0.1°."""
        from src.utils.ram_storage import cleanup_ram_path
        if not self.keep_bin:
            cleanup_ram_path(self.ram_bin_ifs_med_0p1)
            cleanup_ram_path(self.ram_meta_ifs_med_0p1)
        cleanup_ram_path(self.ram_ifs_med_0p1_dir)
        cleanup_ram_path(self.output_dir / ".tmp_ifs_medium_0p1")
        print("🧹 [RAM tmpfs] Nettoyage 100% RAM terminé (fichiers temporaires IFS Moyen Terme 0.1° libérés).", flush=True)

    def _action_parse_ifs_med_0p1(self):
        from src.IFS.download_and_run_parse_ifs_medium_0p1 import download_and_parse_ifs_medium_0p1
        from src.download_scripts.download_ifs import FAST_STRIPED_MIRRORS
        from src.download_scripts.download_ifs_medium import resolve_latest_complete_medium_run
        from src.watcher.upstream_checker import get_latest_local_state, is_strictly_newer_run

        target_med_0p1 = (
            self.ifs_medium_0p1_run_time
            if self.ifs_medium_0p1_run_time is not None
            else (self.ifs_0p1_run_time if self.ifs_0p1_run_time is not None else self.run_time)
        )
        eff_date, eff_time = self._parse_0p1_target_run(target_med_0p1)
        mirrors_pref = [self.source] + [m for m in FAST_STRIPED_MIRRORS if m != self.source]
        try:
            ymd, run_hour = resolve_latest_complete_medium_run(
                date_arg=eff_date,
                time_arg=eff_time,
                resolution="0p1",
                mirrors=mirrors_pref,
            )
        except RuntimeError as e:
            raise _SkipSubPipeline(
                ["IFS_MED_0P1_PARSED", "IFS_MED_0P1_BIN_READY", "IFS_MED_0P1_UPLOAD_DONE"],
                prefix="IFS Moyen Terme 0.1°",
                reason=f"{e} Skip.",
            )

        detected_iso = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}T{run_hour:02d}:00:00Z"
        latest_local = get_latest_local_state(self.output_dir / ".pipeline_state.json").get("ifs_medium_0p1_latest_run")
        if not self.force and latest_local and not is_strictly_newer_run(detected_iso, latest_local):
            raise _SkipSubPipeline(
                ["IFS_MED_0P1_PARSED", "IFS_MED_0P1_BIN_READY", "IFS_MED_0P1_UPLOAD_DONE"],
                prefix="IFS Moyen Terme 0.1°",
                reason=f"Le run détecté ({detected_iso}) a DÉJÀ été traité et validé localement ({latest_local}). Skip.",
            )

        self.ram_ifs_med_0p1_dir, needed_gb, bin_gb = self._resolve_ifs_med_0p1_work_dir()
        use_disk_bin = (self.ram_ifs_med_0p1_dir.parent == self.output_dir)
        target_med_bin = (
            (self.ram_ifs_med_0p1_dir / "ifs_medium_term_0p1.bin")
            if use_disk_bin
            else self.ram_bin_ifs_med_0p1
        )
        if use_disk_bin:
            print(
                f"💾 [IFS Moyen Terme 0.1°] tmpfs < {needed_gb:.1f} Go libres : streaming du .bin ({bin_gb:.2f} Go) sur disque ({target_med_bin}).",
                flush=True,
            )

        run_out_dir = download_and_parse_ifs_medium_0p1(
            output_root=self.ram_ifs_med_0p1_dir,
            source=self.source,
            date_arg=ymd,
            time_arg=run_hour,
            dl_threads=min(6, self.threads),
            c_threads=self.threads,
            direct_bin_path=target_med_bin,
            stream_to_bin=True,
        )
        meta_path = run_out_dir / "metadata.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.latest_ifs_med_0p1_runtime = meta.get("run_datetime_utc")
        self._record_parsed_run("ifs_medium_0p1", self.latest_ifs_med_0p1_runtime)

    def _action_bin_ifs_med_0p1(self):
        from src.IFS.final_ifs_medium_0p1 import (
            create_final_ifs_medium_0p1_bin,
            downscale_ifs_medium_0p1_to_0p25,
        )
        from src.utils.ram_storage import cleanup_ram_path
        create_final_ifs_medium_0p1_bin(
            parsed_root=self.ram_ifs_med_0p1_dir,
            output_bin=self.ram_bin_ifs_med_0p1,
            output_meta=self.ram_meta_ifs_med_0p1,
            n_threads=self.threads,
        )
        cleanup_ram_path(self.ram_ifs_med_0p1_dir)
        if not self.no_aifs:
            downscale_ifs_medium_0p1_to_0p25(
                src_bin_0p1=self.ram_bin_ifs_med_0p1,
                src_meta_0p1=self.ram_meta_ifs_med_0p1,
                dst_bin_0p25=self.ram_bin_ifs_med_0p25,
                dst_meta_0p25=self.ram_meta_ifs_med_0p25,
                n_threads=self.threads,
            )
        print("🧹 [RAM tmpfs] Dossier temporaire IFS Moyen Terme 0.1° purgé (binaire prêt).", flush=True)

    def _action_upload_ifs_med_0p1(self):
        from src.upload_scripts.upload_to_r2 import run_r2_upload
        if not self.ram_bin_ifs_med_0p1.exists():
            raise FileNotFoundError(f"Fichier binaire IFS Moyen Terme 0.1° introuvable en RAM : {self.ram_bin_ifs_med_0p1}")

        success = run_r2_upload(
            only_products=["ifs_medium_term_0p1"],
            dry_run=self.dry_run_upload,
            custom_products=[{
                "name": "ifs_medium_term_0p1",
                "tag": "IFS Moyen Terme 0.1° (Maillage Variable)",
                "bin": self.ram_bin_ifs_med_0p1,
                "json": self.ram_meta_ifs_med_0p1,
                "bin_key": "ifs_medium_term_0p1.bin",
                "json_key": "ifs_medium_term_0p1_metadata.json",
            }],
        )
        if not success and not self.dry_run_upload:
            raise RuntimeError("Échec du téléversement IFS Moyen Terme 0.1° vers Cloudflare R2.")
        if success:
            try:
                updates: Dict[str, Any] = {
                    "last_success_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "last_status": "SUCCESS",
                }
                if self.latest_ifs_med_0p1_runtime:
                    updates["ifs_medium_0p1_latest_run"] = self.latest_ifs_med_0p1_runtime
                self._update_local_state(updates)
                print(f"✅ [State] État local mis à jour : ifs_medium_0p1_latest_run = {self.latest_ifs_med_0p1_runtime}", flush=True)
            except Exception as e:
                print(f"⚠️ [State] Impossible de mettre à jour l'état local : {e}", flush=True)

            # Purge immédiate du 0.1° (3.73 Go) ; ifs_med_0p25_cache.bin reste en RAM jusqu'au splice AIFS
            self._cleanup_ifs_med_0p1_ram()

    def _action_upload_aifs_standalone(self):
        from src.upload_scripts.upload_to_r2 import run_r2_upload
        from src.utils.ram_storage import cleanup_ram_path
        if not self.ram_bin_aifs.exists():
            raise FileNotFoundError(f"Fichier binaire AIFS standalone introuvable en RAM : {self.ram_bin_aifs}")
        if not self.ram_meta_aifs.exists():
            raise FileNotFoundError(f"Métadonnées AIFS standalone introuvables en RAM : {self.ram_meta_aifs}")

        success = run_r2_upload(
            only_products=["aifs_long_term"],
            dry_run=self.dry_run_upload,
            custom_products=[{
                "name": "aifs_long_term",
                "tag": "AIFS Long Terme (Standalone J+8..J+14)",
                "bin": self.ram_bin_aifs,
                "json": self.ram_meta_aifs,
                "bin_key": "aifs_long_term.bin",
                "json_key": "aifs_long_term_metadata.json",
            }],
        )
        if not success and not self.dry_run_upload:
            raise RuntimeError("Échec du téléversement AIFS Long Terme standalone vers Cloudflare R2.")
        if success:
            try:
                updates: Dict[str, Any] = {
                    "last_success_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "last_status": "SUCCESS",
                }
                if self.latest_aifs_runtime:
                    updates["aifs_latest_run"] = self.latest_aifs_runtime
                self._update_local_state(updates)
                print(f"✅ [State] État local mis à jour : aifs_latest_run = {self.latest_aifs_runtime}", flush=True)
            except Exception as e:
                print(f"⚠️ [State] Impossible de mettre à jour l'état local : {e}", flush=True)

            if self.no_ifs_medium_0p1 and not self.keep_bin:
                cleanup_ram_path(self.ram_bin_aifs)
                cleanup_ram_path(self.ram_meta_aifs)
                cleanup_ram_path(self.ram_aifs_dir)

    def _on_ifs_short_done(self, path: Path, meta: Dict[str, Any]):
        if meta and "runtime" in meta:
            self.latest_ifs_short_runtime = meta["runtime"]
        self._record_parsed_run("ifs_short", self.latest_ifs_short_runtime)
        self._set_event("IFS_SHORT_PARSED")

    def _on_ifs_med_done(self, path: Path, meta: Dict[str, Any]):
        runtime = meta.get("runtime") if meta else None
        if runtime:
            self.latest_extended_runtime = runtime
        self._record_parsed_run("ifs_med", runtime or self.latest_extended_runtime)
        self._set_event("IFS_MED_PARSED")

    def _compress_and_cleanup_ifs_medium(self):
        """Purge les résidus temporaires (GRIBs orphelins, index) et conserve directement le npy compact Float16 en RAM tmpfs sans surcoût I/O tar.gz."""
        from src.utils.ram_storage import cleanup_and_compress_ifs_medium
        try:
            print("\n🧹 [RAM tmpfs] Préservation directe du npy Moyen Terme Float16 (0 compression tar.gz, 0 I/O superflu) & purge des résidus...", flush=True)
            cleanup_and_compress_ifs_medium(
                ram_ifs_med_dir=self.ram_ifs_med_dir,
                output_dir=self.output_dir,
                ram_ifs_short_dir=None,
                compress_tar=False
            )
            print("✅ [RAM tmpfs] Nettoyage IFS Moyen Terme terminé (matrice compacte préservée en RAM).", flush=True)
        except Exception as e:
            print(f"⚠️ [RAM tmpfs] Erreur lors du nettoyage IFS Moyen Terme : {e}", flush=True)

    def _cleanup_extended_ram(self):
        """Libère immédiatement 100% de la RAM allouée pour le moyen et long terme."""
        from src.utils.ram_storage import cleanup_ram_path
        if not self.keep_bin:
            cleanup_ram_path(self.ram_bin_extended)
            cleanup_ram_path(self.ram_meta_extended)
            cleanup_ram_path(self.ram_bin_aifs)
            cleanup_ram_path(self.ram_meta_aifs)
            cleanup_ram_path(self.ram_bin_ifs_med_0p25)
            cleanup_ram_path(self.ram_meta_ifs_med_0p25)
        cleanup_ram_path(self.ram_ifs_med_dir)
        cleanup_ram_path(self.ram_aifs_dir)
        print("🧹 [RAM tmpfs] Nettoyage 100% RAM terminé (fichiers temporaires moyen/long terme libérés).", flush=True)

    def _on_aifs_done(self, path: Path, meta: Dict[str, Any]):
        runtime = meta.get("runtime") if meta else None
        if runtime:
            self.latest_aifs_runtime = runtime
            if not self.latest_extended_runtime:
                self.latest_extended_runtime = runtime
        self._record_parsed_run("aifs", runtime or self.latest_aifs_runtime)
        self._set_event("AIFS_PARSED")

    def _action_bin_extended(self):
        from src.IFS.final_ifs_medium_0p1 import assemble_spliced_extended_bin
        from src.utils.ram_storage import cleanup_ram_path
        assemble_spliced_extended_bin(
            med_0p25_bin=self.ram_bin_ifs_med_0p25,
            med_0p25_meta=self.ram_meta_ifs_med_0p25,
            aifs_bin=self.ram_bin_aifs,
            aifs_meta=self.ram_meta_aifs,
            output_bin=self.ram_bin_extended,
            output_meta=self.ram_meta_extended,
            consume_inputs=not self.keep_bin,
            n_threads=self.threads,
        )
        if not self.keep_bin:
            cleanup_ram_path(self.ram_bin_ifs_med_0p25)
            cleanup_ram_path(self.ram_meta_ifs_med_0p25)
            cleanup_ram_path(self.ram_bin_aifs)
            cleanup_ram_path(self.ram_meta_aifs)
        cleanup_ram_path(self.ram_aifs_dir)
        print("🧹 [RAM tmpfs] Caches IFS 0.25° & AIFS purgés après splice C (binaire étendu prêt).", flush=True)

    def _action_upload_extended(self):
        from src.upload_scripts.upload_to_r2 import run_r2_upload

        if not self.ram_bin_extended.exists():
            raise FileNotFoundError(f"Fichier binaire étendu introuvable en RAM : {self.ram_bin_extended}")
        if not self.ram_meta_extended.exists():
            raise FileNotFoundError(f"Fichier métadonnées étendu introuvable en RAM : {self.ram_meta_extended}")

        custom_product = [{
            "name": "global_extended_forecast",
            "tag": "Prévision Étendue Mondiale (Moyen + Long Terme)",
            "bin": self.ram_bin_extended,
            "json": self.ram_meta_extended,
            "bin_key": "global_extended_forecast.bin",
            "json_key": "global_extended_forecast_metadata.json"
        }]

        upload_ok = run_r2_upload(custom_products=custom_product, dry_run=self.dry_run_upload)
        if not upload_ok and not self.dry_run_upload:
            raise RuntimeError("Échec du téléversement de la prévision étendue vers Cloudflare R2.")

        # ON NE MET À JOUR L'ÉTAT LOCAL QU'UNE FOIS L'UPLOAD 100% TERMINÉ ET VALIDÉ !
        latest_run = self.latest_extended_runtime
        if not latest_run and self.ram_ifs_med_dir.exists():
            runs = sorted([d.name for d in self.ram_ifs_med_dir.iterdir() if d.is_dir()])
            if runs:
                latest_run = runs[-1]

        updates: Dict[str, Any] = {
            "last_success_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "last_status": "SUCCESS",
        }
        if latest_run:
            updates["ifs_latest_run"] = latest_run
            updates["aifs_latest_run"] = latest_run

        self._update_local_state(updates)
        print(f"✅ [R2 & État Local] Upload validé à 100% ! Dernier run enregistré dans .pipeline_state.json : {latest_run}", flush=True)

        # Libération immédiate de la mémoire RAM
        self._cleanup_extended_ram()

    def _action_cleanup(self):
        from src.utils.cleanup_runs import purge_all_model_runs
        self._cleanup_extended_ram()
        self._cleanup_ifs_0p1_ram()
        self._cleanup_ifs_med_0p1_ram()
        self._cleanup_arome_ram()
        purge_all_model_runs(data_dir=self.output_dir)

    def _resolve_ifs_run(self, logger=None) -> Tuple[Optional[int], Optional[str]]:
        """
        Résout l'échéance cible ECMWF IFS/AIFS sous forme (eff_time, eff_date).
        Priorité :
          1. Cache déjà résolu à l'étape IFS (_resolved_ifs_run)
          2. self.ifs_run_time (ou self.run_time) : chaîne ISO 8601 ou heure (0, 6, 12, 18)
          3. Sonde amont detect_latest_complete_ifs_run(..., fallback_to_schedule=True)
        """
        if self._resolved_ifs_run is not None:
            return self._resolved_ifs_run

        raw_val = self.ifs_run_time if self.ifs_run_time is not None else self.run_time
        eff_time: Optional[int] = None
        eff_date: Optional[str] = None

        if raw_val is not None:
            raw_str = str(raw_val).strip()
            from src.watcher.upstream_checker import parse_run_datetime
            if "T" in raw_str or "-" in raw_str:
                dt = parse_run_datetime(raw_str)
                if dt is not None:
                    dt_utc = dt.astimezone(timezone.utc)
                    eff_time = dt_utc.hour
                    eff_date = dt_utc.strftime("%Y-%m-%d")

            if eff_time is None:
                cleaned = raw_str.lower().rstrip("z")
                if cleaned.isdigit():
                    eff_time = int(cleaned) % 24
                    now_utc = datetime.now(timezone.utc)
                    cand_dt = now_utc.replace(hour=eff_time, minute=0, second=0, microsecond=0)
                    if cand_dt > now_utc:
                        cand_dt -= timedelta(days=1)
                    eff_date = cand_dt.strftime("%Y-%m-%d")

        if eff_time is None:
            from src.download_scripts.download_ifs import detect_latest_complete_ifs_run
            eff_time, eff_date = detect_latest_complete_ifs_run(
                source=self.source,
                logger=logger,
                fallback_to_schedule=True
            )

        if eff_time is not None:
            if not eff_date:
                now_utc = datetime.now(timezone.utc)
                cand_dt = now_utc.replace(hour=eff_time, minute=0, second=0, microsecond=0)
                if cand_dt > now_utc:
                    cand_dt -= timedelta(days=1)
                eff_date = cand_dt.strftime("%Y-%m-%d")
            self._resolved_ifs_run = (eff_time, eff_date)

        return eff_time, eff_date

    # --- THREAD 1 : PRODUCTEUR (TÉLÉCHARGEMENT SÉQUENTIEL PRIORITAIRE) ---
    def _download_producer_worker(self):
        logger = logging.getLogger("orchestrator.downloader")
        print(f"\n📥 [THREAD 1 : TÉLÉCHARGEMENTS] Flux démarré (logs détaillés -> {self.log_file})...", file=sys.__stdout__, flush=True)

        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)

            # 1. Téléchargement AROME en premier (Déterministe S3 puis PE-AROME WCS en tâche de fond)
            pearo_thread = None
            if not self.no_arome and not self.stop_event.is_set():
                t0_arome = time.time()
                print("\n" + "=" * 70, file=sys.__stdout__, flush=True)
                print("⚡ [1/3] Téléchargement AROME S3 OVH vers RAM (Priorité #1, Zéro écriture SSD)...", file=sys.__stdout__, flush=True)
                print("=" * 70, file=sys.__stdout__, flush=True)
                from src.download_scripts.download_arome import (
                    detect_latest_deterministic_s3_run,
                    download_deterministic_sp1,
                    download_pearo_ensemble_precip,
                    resolve_api_key,
                    PEARO_MAX_HOURS
                )

                det_run, det_runs_list = detect_latest_deterministic_s3_run(logger=logger)
                target_run = det_run
                if self.run_time is not None:
                    t_str = str(self.run_time).lower().strip().rstrip('z')
                    if 't' in t_str:
                        target_run = str(self.run_time).replace('.', ':')
                    elif t_str.isdigit():
                        run_h = int(t_str)
                        matching = [r for r in det_runs_list if f"T{run_h:02d}:" in r]
                        target_run = matching[-1] if matching else f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}T{run_h:02d}:00:00Z"
                    else:
                        matching = [r for r in det_runs_list if t_str in r.lower()]
                        target_run = matching[-1] if matching else str(self.run_time)

                from src.watcher.upstream_checker import get_latest_local_state, is_strictly_newer_run
                state_file = self.output_dir / ".pipeline_state.json"
                local_st = get_latest_local_state(state_file)
                latest_arome_local = local_st.get("arome_latest_run")

                if not self.force and latest_arome_local and not is_strictly_newer_run(target_run, latest_arome_local):
                    self._skip_arome_pipeline(f"Le run détecté ({target_run}) a DÉJÀ été traité et validé localement ({latest_arome_local}). Skip.")
                else:
                    run_dt = datetime.strptime(target_run.replace('.', ':'), "%Y-%m-%dT%H:%M:%SZ")
                    run_hour = run_dt.hour
                    if run_hour in (6, 18):
                        arome_phys_max = 42
                    elif run_hour == 12:
                        arome_phys_max = 48
                    else:
                        arome_phys_max = 51

                    eff_max_hours = min(arome_phys_max, max(1, 51 - run_hour))

                    # 1a. Déterministe SP1/SP2 (S3 OVH Cloud - ultra-rapide ~15s)
                    download_deterministic_sp1(
                        output_dir=str(self.ram_arome_dir / "raw"),
                        target_run=target_run,
                        max_hours=eff_max_hours,
                        concurrency=self.threads,
                        logger=logger
                    )
                    if self.stop_event.is_set():
                        return

                    resolved_key = resolve_api_key()

                    # 1b. PE-AROME WCS en tâche de fond : émet AROME_DOWNLOADED dès qu'elle est prête,
                    # permettant à Thread 1 d'enchaîner immédiatement sur le téléchargement IFS !
                    def _bg_pearo_worker():
                        try:
                            if resolved_key and not self.stop_event.is_set():
                                wcs_delay = float(os.getenv("WCS_REQUEST_DELAY", "0.15"))
                                download_pearo_ensemble_precip(
                                    output_dir=str(self.ram_arome_dir / "raw"),
                                    target_run=target_run,
                                    api_key=resolved_key,
                                    max_hours=min(eff_max_hours, PEARO_MAX_HOURS),
                                    concurrency=min(self.threads, 8),
                                    request_delay=wcs_delay,
                                    logger=logger
                                )
                        except Exception as err:
                            if logger:
                                logger.warning(f"Avertissement téléchargement PE-AROME : {err}")
                        finally:
                            if not self.stop_event.is_set():
                                print(f"✓ [AROME] Téléchargement terminé en {time.time() - t0_arome:.1f}s -> Signal AROME_DOWNLOADED émis !", file=sys.__stdout__, flush=True)
                                self._set_event("AROME_DOWNLOADED")

                    if resolved_key:
                        pearo_thread = threading.Thread(target=_bg_pearo_worker, name="PearoDownloaderThread", daemon=True)
                        pearo_thread.start()
                    else:
                        print(f"✓ [AROME] Téléchargement déterministe terminé en {time.time() - t0_arome:.1f}s -> Signal AROME_DOWNLOADED émis !", file=sys.__stdout__, flush=True)
                        self._set_event("AROME_DOWNLOADED")

            # 2. AIFS Long Terme (Standalone aifs_long_term.bin -> Upload seul -> Splice C avec IFS 0.25°)
            if not self.no_aifs and not self.stop_event.is_set() and not self.events["AIFS_PARSED"].is_set():
                # Si IFS Moyen Terme 0.1° est actif, on attend la fin de son upload pour zéro contention réseau/RAM
                if not self.no_ifs_medium_0p1:
                    while not self.stop_event.is_set() and not self.events["IFS_MED_0P1_UPLOAD_DONE"].is_set():
                        self.events["IFS_MED_0P1_UPLOAD_DONE"].wait(timeout=1.0)
                if self.stop_event.is_set():
                    return

                t0_aifs = time.time()
                print("\n" + "=" * 70, file=sys.__stdout__, flush=True)
                print("⚡ [2/2] Téléchargement & Parsing Streaming AIFS Standalone (Zéro .npy, 2858 o/pt)...", file=sys.__stdout__, flush=True)
                print("=" * 70, file=sys.__stdout__, flush=True)

                from src.download_scripts.download_ifs import download_aifs_worker
                from src.IFS.parse_ifs_utils import IFSStreamCoordinator
                from src.AIFS.generate_aifs_global_forecast import parse_aifs_stream
                from src.utils.ram_storage import get_ram_base_dir
                from src.watcher.upstream_checker import get_latest_local_state, is_strictly_newer_run

                eff_time, eff_date = self._resolve_ifs_run(logger)
                # Aligner sur le run IFS Medium 0.1° si déjà résolu dans cette passe
                if self.latest_ifs_med_0p1_runtime and self.ifs_run_time is None and self.run_time is None:
                    try:
                        med_dt = datetime.fromisoformat(self.latest_ifs_med_0p1_runtime.replace("Z", "+00:00"))
                        eff_time, eff_date = med_dt.hour, med_dt.strftime("%Y-%m-%d")
                    except Exception:
                        pass

                state_file = self.output_dir / ".pipeline_state.json"
                local_st = get_latest_local_state(state_file)
                latest_aifs_local = local_st.get("aifs_latest_run")

                if eff_time is None:
                    self._skip_extended_pipeline("Aucun run AIFS complet confirmé disponible sur les serveurs ECMWF (en attente). Skip.")
                else:
                    detected_aifs_iso = f"{eff_date}T{eff_time:02d}:00:00Z"

                    if not self.force and latest_aifs_local and not is_strictly_newer_run(detected_aifs_iso, latest_aifs_local) and self.no_ifs_medium_0p1:
                        self._skip_extended_pipeline(f"Le run AIFS détecté ({detected_aifs_iso}) a DÉJÀ été traité localement ({latest_aifs_local}). Skip.")
                    else:
                        aifs_target_dir = str(get_ram_base_dir())
                        aifs_tmp_dir = self._get_fast_stream_tmp_dir("themeteo_aifs_stream")
                        aifs_coordinator = IFSStreamCoordinator(tmp_dir=aifs_tmp_dir)

                        try:
                            def _run_aifs_stream_parser():
                                try:
                                    parse_aifs_stream(
                                        coordinator=aifs_coordinator,
                                        output_bin_path=self.ram_bin_aifs,
                                        aifs_dir=self.ram_aifs_dir,
                                        stop_event=self.stop_event,
                                        on_aifs_done=self._on_aifs_done,
                                        logger=logger,
                                        point_byte_size=2858,
                                        aifs_rel_offset=16,
                                        output_meta_path=self.ram_meta_aifs,
                                        force_reinit=True,
                                    )
                                except Exception as ex:
                                    self.fatal_error = ex
                                    self._trigger_emergency_stop(f"Erreur durant le parsing streaming AIFS : {ex}")

                            aifs_parser_thread = threading.Thread(
                                target=_run_aifs_stream_parser,
                                name="AIFSStreamParserThread",
                                daemon=True
                            )
                            aifs_parser_thread.start()

                            download_aifs_worker(
                                output_dir=aifs_target_dir,
                                run_time=eff_time,
                                source=self.source,
                                threads=self.threads,
                                debug=self.debug,
                                coordinator=aifs_coordinator
                            )
                            if self.stop_event.is_set():
                                return

                            print(f"✓ [AIFS] Téléchargement de toutes les échéances terminé en {time.time() - t0_aifs:.1f}s !", file=sys.__stdout__, flush=True)
                            self._set_event("AIFS_DOWNLOADED")

                            aifs_parser_thread.join(timeout=300)
                            if self.stop_event.is_set():
                                return
                        finally:
                            aifs_coordinator.cleanup()

            if pearo_thread is not None and pearo_thread.is_alive():
                pearo_thread.join(timeout=300)

            if not self.stop_event.is_set():
                print("\n🎉 [THREAD 1 : TÉLÉCHARGEMENTS] Tous les téléchargements sont terminés à 100% !", file=sys.__stdout__, flush=True)
                self._set_event("ALL_DOWNLOADS_DONE")

        except Exception as ex:
            self.downloader_error = ex
            self.fatal_error = ex
            self._trigger_emergency_stop(f"Erreur dans le flux de téléchargement : {ex}")
        finally:
            self.downloader_active = False
            with self.condition:
                self.condition.notify_all()

    # --- THREAD 2 : CONSOMMATEUR (PARSING & SÉRIALISATION RÉACTIVE) ---
    def _processing_consumer_worker(self):
        print("\n⚙️ [THREAD 2 : TRAITEMENT & PARSING] Démarrage de l'ordonnanceur dynamique...")

        while not self.stop_event.is_set():
            task_to_run: Optional[PipelineTask] = None

            with self.condition:
                if self.stop_event.is_set():
                    break

                # 1. Vérifier si toutes les tâches de calcul sont finies
                pending_or_running = [t for t in self.tasks if not t.is_upload and t.state in [TaskState.PENDING, TaskState.RUNNING]]
                if not pending_or_running:
                    print("\n🎉 [THREAD 2 : TRAITEMENT] Toutes les tâches de calcul et d'export sont terminées !")
                    break

                # 2. Identifier les tâches de calcul prêtes (dont toutes les dépendances sont validées)
                ready_tasks = []
                for t in self.tasks:
                    if not t.is_upload and t.state == TaskState.PENDING:
                        deps_ok = all(self.events[req].is_set() for req in t.required_events)
                        if deps_ok:
                            ready_tasks.append(t)

                if ready_tasks:
                    # Trier par priorité (priorité 1 en premier)
                    ready_tasks.sort(key=lambda x: x.priority)
                    task_to_run = ready_tasks[0]
                    task_to_run.state = TaskState.RUNNING
                else:
                    # Si aucune tâche n'est prête et que le téléchargeur a crashé
                    if not self.downloader_active and self.downloader_error:
                        print("\n⛔ Interruption du traitement : échec survenu dans le flux de téléchargement.")
                        break

                    # Mise en pause réactive (0% CPU) en attendant un événement
                    self.condition.wait(timeout=1.0)
                    continue

            # 3. Exécution de la tâche hors du verrou
            if task_to_run and not self.stop_event.is_set():
                print(f"\n▶️ [THREAD 2 : EXÉCUTION DYNAMIQUE] Démarrage de '{task_to_run.name}'...", flush=True)
                task_to_run.start_time = time.time()
                try:
                    task_to_run.action()
                    task_to_run.end_time = time.time()
                    task_to_run.state = TaskState.COMPLETED
                    print(f"✓ [{task_to_run.name}] Terminé avec succès en {task_to_run.duration}s !", flush=True)
                    self._set_event(task_to_run.completion_event)
                except _SkipSubPipeline as skip_ex:
                    self._skip_tasks_and_events(
                        events_to_set=skip_ex.events_to_set,
                        log_prefix=skip_ex.prefix,
                        reason=skip_ex.reason,
                        current_task=task_to_run,
                    )
                except Exception as ex:
                    task_to_run.end_time = time.time()
                    task_to_run.state = TaskState.FAILED
                    task_to_run.error = ex
                    self.fatal_error = ex
                    self._trigger_emergency_stop(f"Erreur d'exécution sur '{task_to_run.name}' : {ex}")
                    break

    # --- THREAD 3 : GESTIONNAIRE D'UPLOAD (CLOUDFLARE R2 EN ARRIÈRE-PLAN DÉDIÉ) ---
    def _upload_consumer_worker(self):
        if self.no_upload:
            return

        print("\n📤 [THREAD 3 : TÉLÉVERSEMENT R2] Démarrage du gestionnaire de transfert Cloudflare R2...", flush=True)

        while not self.stop_event.is_set():
            task_to_run: Optional[PipelineTask] = None

            with self.condition:
                if self.stop_event.is_set():
                    break

                # 1. Vérifier si toutes les tâches d'upload sont finies
                pending_or_running = [t for t in self.tasks if t.is_upload and t.state in [TaskState.PENDING, TaskState.RUNNING]]
                if not pending_or_running:
                    print("\n🎉 [THREAD 3 : TÉLÉVERSEMENT R2] Tous les téléversements Cloudflare R2 sont terminés !", flush=True)
                    break

                # 2. Identifier les tâches d'upload prêtes
                ready_tasks = [
                    t for t in self.tasks
                    if t.is_upload and t.state == TaskState.PENDING and all(self.events[req].is_set() for req in t.required_events)
                ]

                if ready_tasks:
                    ready_tasks.sort(key=lambda x: x.priority)
                    task_to_run = ready_tasks[0]
                    task_to_run.state = TaskState.RUNNING
                else:
                    self.condition.wait(timeout=1.0)
                    continue

            # 3. Exécution hors du verrou
            if task_to_run and not self.stop_event.is_set():
                print(f"\n▶️ [THREAD 3 : TÉLÉVERSEMENT R2] Démarrage de '{task_to_run.name}'...", flush=True)
                task_to_run.start_time = time.time()
                try:
                    task_to_run.action()
                    task_to_run.end_time = time.time()
                    task_to_run.state = TaskState.COMPLETED
                    print(f"✓ [{task_to_run.name}] Terminé avec succès en {task_to_run.duration}s !", flush=True)
                    self._set_event(task_to_run.completion_event)
                except _SkipSubPipeline as skip_ex:
                    self._skip_tasks_and_events(
                        events_to_set=skip_ex.events_to_set,
                        log_prefix=skip_ex.prefix,
                        reason=skip_ex.reason,
                        current_task=task_to_run,
                    )
                except Exception as ex:
                    task_to_run.end_time = time.time()
                    task_to_run.state = TaskState.FAILED
                    task_to_run.error = ex
                    self.fatal_error = ex
                    self._trigger_emergency_stop(f"Erreur d'upload sur '{task_to_run.name}' : {ex}")
                    break

    def _acquire_busy_lock_if_needed(self):
        self._owns_busy_lock = False
        try:
            lock_alive = False
            if BUSY_LOCK_PATH.exists():
                lines = BUSY_LOCK_PATH.read_text(encoding="utf-8").splitlines()
                if lines:
                    try:
                        existing_pid = int(lines[0].strip())
                        lock_alive = _is_pid_alive(existing_pid)
                    except ValueError:
                        lock_alive = False
            if not lock_alive:
                pid = os.getpid()
                payload = json.dumps({"pid": pid, "stage": "orchestrator", "ts": time.time()})
                tmp_path = BUSY_LOCK_PATH.parent / f".themeteo_busy.lock.tmp.{pid}"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    f.write(f"{pid}\n{payload}\n")
                tmp_path.replace(BUSY_LOCK_PATH)
                try:
                    os.chmod(BUSY_LOCK_PATH, 0o664)
                except Exception:
                    pass
                self._owns_busy_lock = True
        except Exception:
            pass

    def _release_busy_lock_if_owned(self):
        if not getattr(self, "_owns_busy_lock", False):
            return
        try:
            if BUSY_LOCK_PATH.exists():
                lines = BUSY_LOCK_PATH.read_text(encoding="utf-8").splitlines()
                owner_pid = None
                if lines:
                    try:
                        owner_pid = int(lines[0].strip())
                    except ValueError:
                        owner_pid = None
                if owner_pid is None or owner_pid == os.getpid() or not _is_pid_alive(owner_pid):
                    BUSY_LOCK_PATH.unlink(missing_ok=True)
        except Exception:
            pass

    def run(self):
        t_global_start = time.time()
        self._acquire_busy_lock_if_needed()

        # Gestion de l'affinité CPU et de la politique d'ordonnancement Linux
        if not self.dedicated_server:
            # Mode standard : Priorités Ultra-Basses (SCHED_IDLE + CPU 0 exclu pour préserver l'usage bureautique)
            try:
                if hasattr(os, "SCHED_IDLE") and hasattr(os, "sched_setscheduler"):
                    os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
            except Exception:
                pass

            try:
                if hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity"):
                    current_affinity = os.sched_getaffinity(0)
                    allowed_cpus = {cpu for cpu in current_affinity if cpu != 0}
                    if allowed_cpus:
                        os.sched_setaffinity(0, allowed_cpus)
            except Exception:
                pass
            cpu_policy_msg = "Traitement CPU partagé (CPU 0 exclu, SCHED_IDLE)"
        else:
            try:
                if hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity"):
                    total_cpus = os.cpu_count() or 4
                    os.sched_setaffinity(0, set(range(total_cpus)))
            except Exception:
                pass
            os.environ["THEMETEO_MAX_WORKERS"] = str(os.cpu_count() or 4)
            cpu_policy_msg = "100% CPU autorisés (Serveur dédié / SSH : Cœur 0 inclus, priorité normale)"

        print("=" * 88)
        print("🚀 ORCHESTRATEUR INTELLIGENT THEMETEO — DÉCOUPLAGE DOWNLOAD & PROCESS")
        print(f"📁 Dossier cible       : {self.output_dir.resolve()}")
        print(f"📄 Logs Téléchargement : {self.log_file.resolve()}")
        print(f"🧵 Concurrence         : {self.threads} threads réseau | {cpu_policy_msg}")
        print("=" * 88)

        # Nettoyage préventif des anciens fichiers temporaires orphelins en RAM
        from src.utils.ram_storage import purge_all_orphaned_tmp_files
        purge_all_orphaned_tmp_files()

        # Redirection propre des flux stdout/stderr des téléchargements vers downloader.log
        stream_stdout = ThreadLocalStream(sys.__stdout__, self.log_file)
        stream_stderr = ThreadLocalStream(sys.__stderr__, self.log_file)
        sys.stdout = stream_stdout
        sys.stderr = stream_stderr

        # Configuration des loggers de téléchargement pour écrire dans downloader.log sans polluer le terminal
        log_handler = logging.FileHandler(str(self.log_file), mode='a', encoding='utf-8')
        log_formatter = logging.Formatter("[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s")
        log_handler.setFormatter(log_formatter)
        for logger_name in ["arome_downloader", "ifs_downloader", "aifs_downloader", "ecmwf_downloader", "ecmwf", "ecmwf.opendata", "urllib3", "requests"]:
            l = logging.getLogger(logger_name)
            l.handlers.clear()
            l.addHandler(log_handler)
            l.setLevel(logging.DEBUG if self.debug else logging.INFO)
            l.propagate = False

        try:
            # Lancement des trois flux concurrents en mode daemon (pour coupure immédiate en cas de crash)
            t_download = threading.Thread(target=self._download_producer_worker, name="DownloaderThread", daemon=True)
            t_process = threading.Thread(target=self._processing_consumer_worker, name="ProcessorThread", daemon=True)
            t_upload = threading.Thread(target=self._upload_consumer_worker, name="UploadWorkerThread", daemon=True)

            t_download.start()
            t_process.start()
            t_upload.start()

            # Attente réactive des trois flux avec coupure instantanée si stop_event est activé
            while t_download.is_alive() or t_process.is_alive() or t_upload.is_alive():
                if self.stop_event.is_set():
                    time.sleep(0.3)
                    break
                time.sleep(0.1)
        finally:
            sys.stdout = sys.__stdout__
            sys.stderr = sys.__stderr__
            stream_stdout.close()
            stream_stderr.close()
            from src.utils.ram_storage import purge_all_orphaned_tmp_files
            purge_all_orphaned_tmp_files()
            self._release_busy_lock_if_owned()

        total_elapsed = time.time() - t_global_start

        # Bilan d'exécution détaillé
        print("\n" + "=" * 88)
        print(f"📊 BILAN D'EXÉCUTION DU PIPELINE DÉCOUPLÉ (Temps Total : {total_elapsed:.1f}s)")
        print("=" * 88)
        for t in self.tasks:
            if t.state == TaskState.COMPLETED:
                st_icon = "✓"
            elif t.state == TaskState.SKIPPED:
                st_icon = "💤"
            else:
                st_icon = "❌"
            print(f"  {st_icon} {t.name:<60} : {t.state.value:<10} ({t.duration:.1f}s)")
        print("=" * 88)

        failed = [t for t in self.tasks if t.state == TaskState.FAILED]
        if failed or self.downloader_error or self.fatal_error:
            print(f"\n❌ Le pipeline s'est interrompu suite à une erreur : {self.fatal_error or self.downloader_error}")
            sys.stdout.flush()
            import multiprocessing
            for child in multiprocessing.active_children():
                try:
                    child.terminate()
                    child.join(timeout=0.5)
                except Exception:
                    pass
            os._exit(1)
        elif self.stop_event.is_set():
            print("\n🛑 [TheMeteo Orchestrator] Pipeline arrêté proprement sur signal système (zéro perte de données).")
            sys.stdout.flush()
            import multiprocessing
            for child in multiprocessing.active_children():
                try:
                    child.terminate()
                    child.join(timeout=0.5)
                except Exception:
                    pass
            os._exit(0)
        else:
            print("🎉 PIPELINE COMPLET THEMETEO TERMINÉ AVEC SUCCÈS !")
            sys.exit(0)


def main():
    parser = argparse.ArgumentParser(
        description="Orchestrateur unifié TheMeteo (AROME + IFS 0.1° C core / downscale 0.25° + AIFS standalone + splice Étendu)"
    )
    parser.add_argument("--output-dir", type=str, default="data", help="Répertoire de données (défaut: data)")
    parser.add_argument("--time", type=int, default=None, choices=[0, 6, 12, 18], help="Heure du run UTC (0, 6, 12, 18)")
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
    parser.add_argument("--source", type=str, default="ecmwf", choices=["azure", "aws", "google", "ecmwf"], help="Miroir ECMWF (défaut: ecmwf - Data Center Bologne)")
    parser.add_argument("--threads", type=int, default=10, help="Threads de téléchargement par modèle (défaut: 10)")
    parser.add_argument("--no-arome", action="store_true", help="Désactiver AROME (France 0.025°)")
    parser.add_argument("--no-ifs", action="store_true", help="Désactiver tout IFS 0.1° (Court Terme + Moyen Terme + downscales 0.25°)")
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
        help="Mode serveur dédié : utilise 100%% des cœurs CPU (y compris le cœur 0) et priorité normale"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Forcer le re-téléchargement et le re-parsing même si le run est déjà validé localement"
    )
    args = parser.parse_args()

    orchestrator = DynamicPipelineOrchestrator(
        output_dir=args.output_dir,
        run_time=args.time,
        source=args.source,
        threads=args.threads,
        no_arome=args.no_arome,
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
        ifs_run_time=args.aifs_time,
        ifs_0p1_run_time=args.ifs_0p1_time,
        ifs_medium_0p1_run_time=args.ifs_medium_0p1_time
    )
    orchestrator.run()


if __name__ == "__main__":
    main()
