"""Orchestrateur principal TheMeteo : 1 thread Réseau (DL+Upload) + 1 thread Calcul (Cycle 1), puis Cycle 2 séquentiel."""

import gc
import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from src.orchestrator import compute, io_ecmwf, io_meteofrance, io_upload
from src.orchestrator.config import PipelineConfig
from src.orchestrator.memory_guard import can_overlap_arome_download
from src.orchestrator.state import BusyLock, StateStore, StepRecord, StepStatus


class _ThreadLogStream:
    """Redirige les flux stdout/stderr des téléchargements vers downloader.log sans polluer la console."""

    def __init__(self, console_stream, log_file_path: Path):
        self.console_stream = console_stream
        log_file_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_file = open(log_file_path, "a", encoding="utf-8", buffering=1)
        self._lock = threading.Lock()

    def write(self, data):
        t_name = threading.current_thread().name
        if "NetworkIO" in t_name or "Downloader" in t_name or "Pearo" in t_name or "downloader" in t_name:
            # Les prints d'étape importants restent sur console si besoin; ici on route le verbeux
            with self._lock:
                self._log_file.write(data)
                self._log_file.flush()
        else:
            self.console_stream.write(data)
            self.console_stream.flush()

    def flush(self):
        t_name = threading.current_thread().name
        if "NetworkIO" in t_name or "Downloader" in t_name or "Pearo" in t_name or "downloader" in t_name:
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


class DynamicPipelineOrchestrator:
    """Orchestrateur modulaire à 2 cycles (Court Terme recouvert I/O↔CPU, puis Moyen/Long Terme séquentiel)."""

    def __init__(
        self,
        output_dir: str = "data",
        run_time: Optional[int] = None,
        source: str = "ecmwf",
        threads: int = 10,
        no_arome: bool = False,
        no_arome_alt: bool = False,
        no_arpege: bool = False,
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
        arome_alt_run_time: Optional[Union[int, str]] = None,
        arpege_run_time: Optional[Union[int, str]] = None,
        ifs_run_time: Optional[Union[int, str]] = None,
        ifs_0p1_run_time: Optional[Union[int, str]] = None,
        ifs_medium_0p1_run_time: Optional[Union[int, str]] = None,
    ):
        self.cfg = PipelineConfig(
            output_dir=Path(output_dir),
            run_time=run_time,
            source=source,
            threads=threads,
            no_arome=no_arome,
            no_arome_alt=no_arome_alt,
            no_arpege=no_arpege,
            no_ifs=no_ifs,
            no_ifs_0p1=no_ifs_0p1,
            no_ifs_medium_0p1=no_ifs_medium_0p1,
            no_aifs=no_aifs,
            no_upload=no_upload,
            dry_run_upload=dry_run_upload,
            max_age_hours=max_age_hours,
            debug=debug,
            dedicated_server=dedicated_server,
            keep_bin=keep_bin,
            force=force,
            arome_alt_run_time=arome_alt_run_time,
            arpege_run_time=arpege_run_time,
            ifs_run_time=ifs_run_time,
            ifs_0p1_run_time=ifs_0p1_run_time,
            ifs_medium_0p1_run_time=ifs_medium_0p1_run_time,
        )
        self.state = StateStore(self.cfg.output_dir)
        self.busy_lock = BusyLock()
        self.stop_event = threading.Event()
        self.fatal_error: Optional[Exception] = None
        self.records: List[StepRecord] = []
        self._records_lock = threading.Lock()
        self._cycle1_events: List[threading.Event] = []
        self._setup_signals()

    def _record(self, name: str, status: StepStatus, duration: float = 0.0, detail: str = "") -> None:
        with self._records_lock:
            self.records.append(StepRecord(name=name, status=status, duration=round(duration, 2), detail=detail))

    def _setup_signals(self) -> None:
        def _handle_exit(sig, _frame):
            sig_name = "SIGTERM" if sig == signal.SIGTERM else "SIGINT"
            print(f"\n🛑 [TheMeteo Orchestrator] Signal {sig_name} reçu, arrêt d'urgence...", file=sys.__stdout__, flush=True)
            self._trigger_emergency_stop(f"Signal système {sig_name} reçu")

        try:
            signal.signal(signal.SIGINT, _handle_exit)
            signal.signal(signal.SIGTERM, _handle_exit)
        except Exception:
            pass

    def _trigger_emergency_stop(self, reason: str, error: Optional[Exception] = None) -> None:
        if error is not None and self.fatal_error is None:
            self.fatal_error = error
        self.stop_event.set()
        for ev in self._cycle1_events:
            ev.set()
        print(f"\n🚨 [ARRÊT D'URGENCE] {reason}", file=sys.__stdout__, flush=True)

    def _wait_event(self, ev: threading.Event) -> bool:
        """Attend un événement en restant interruptible par stop_event."""
        while not self.stop_event.is_set():
            if ev.wait(timeout=0.5):
                return not self.stop_event.is_set()
        return False

    def _configure_download_loggers(self) -> None:
        log_handler = logging.FileHandler(str(self.cfg.log_file), mode="a", encoding="utf-8")
        log_formatter = logging.Formatter("[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s")
        log_handler.setFormatter(log_formatter)
        for name in (
            "arome_downloader",
            "arpege_downloader",
            "ifs_downloader",
            "aifs_downloader",
            "ecmwf_downloader",
            "ecmwf",
            "ecmwf.opendata",
            "urllib3",
            "requests",
            "orchestrator.downloader",
        ):
            lg = logging.getLogger(name)
            lg.handlers.clear()
            lg.addHandler(log_handler)
            lg.setLevel(logging.DEBUG if self.cfg.debug else logging.INFO)
            lg.propagate = False

    # =========================================================================
    # CYCLE 1 : COURT TERME (IFS SHORT 0.1° + ARPEGE 0.1° + AROME)
    # =========================================================================
    def _run_cycle_1_short_term(self) -> None:
        if self.cfg.no_ifs_0p1 and self.cfg.no_arpege and self.cfg.no_arome and self.cfg.no_arome_alt:
            return

        print("\n" + "=" * 88, flush=True)
        print("⚡ CYCLE 1 — COURT TERME (IFS Short 0.1° + ARPEGE 0.1° + AROME)", flush=True)
        print("=" * 88, flush=True)

        ifs_short_dl_done = threading.Event()
        ifs_short_bin_ready = threading.Event()
        arpege_dl_done = threading.Event()
        arpege_bin_ready = threading.Event()
        arome_dl_done = threading.Event()
        arome_bin_ready = threading.Event()
        self._cycle1_events = [
            ifs_short_dl_done,
            ifs_short_bin_ready,
            arpege_dl_done,
            arpege_bin_ready,
            arome_dl_done,
            arome_bin_ready,
        ]

        ifs_dl_box: List[Optional[io_ecmwf.IfsShortDownloadResult]] = [None]
        arpege_dl_box: List[Optional[io_meteofrance.ArpegeDownloadResult]] = [None]
        arome_dl_box: List[Optional[io_meteofrance.AromeDownloadResult]] = [None]
        ifs_runtime_box: List[Optional[str]] = [None]
        arpege_runtime_box: List[Optional[str]] = [None]
        arome_runtime_box: List[Optional[str]] = [None]

        dl_logger = logging.getLogger("orchestrator.downloader")

        def _network_io_worker():
            ifs_uploaded = False
            arpege_uploaded = False
            try:
                # 1. Téléchargement IFS Short 0.1°
                if not self.cfg.no_ifs_0p1 and not self.stop_event.is_set():
                    t0 = time.time()
                    res = io_ecmwf.download_ifs_short_0p1(self.cfg, self.state, logger=dl_logger)
                    ifs_dl_box[0] = res
                    if res.skipped:
                        print(f"\n💤 [IFS 0.1°] {res.skip_reason}", file=sys.__stdout__, flush=True)
                        self._record("Téléchargement IFS Short 0.1°", StepStatus.SKIPPED, time.time() - t0, res.skip_reason)
                    else:
                        self._record("Téléchargement IFS Short 0.1°", StepStatus.COMPLETED, time.time() - t0)
                ifs_short_dl_done.set()

                if self.stop_event.is_set():
                    return

                # 2. Garde-fou RAM avant téléchargement ARPEGE 0.1°
                ifs_active = (not self.cfg.no_ifs_0p1) and (ifs_dl_box[0] is not None) and (not ifs_dl_box[0].skipped)
                if not self.cfg.no_arpege:
                    if ifs_active and not ifs_short_bin_ready.is_set():
                        overlap_ok, free_gb = can_overlap_arome_download(self.cfg.ram_dir, required_gb=6.0)
                        if not overlap_ok:
                            print(
                                f"🧠 [RAM Guard] {free_gb:.1f} Go libres (< 6.0 Go) : "
                                f"attente fin IFS Short + upload/purge avant DL ARPEGE 0.1°.",
                                file=sys.__stdout__,
                                flush=True,
                            )
                            if not self._wait_event(ifs_short_bin_ready):
                                return
                            t0 = time.time()
                            io_upload.upload_ifs_short(self.cfg, self.state, ifs_runtime_box[0])
                            self._record("Upload R2 IFS Short (0.1° + 0.25°)", StepStatus.COMPLETED, time.time() - t0)
                            ifs_uploaded = True

                    if not self.stop_event.is_set():
                        t0 = time.time()
                        ap_res = io_meteofrance.download_arpege(self.cfg, self.state, self.stop_event, logger=dl_logger)
                        arpege_dl_box[0] = ap_res
                        if ap_res.skipped:
                            print(f"\n💤 [ARPEGE 0.1°] {ap_res.skip_reason}", file=sys.__stdout__, flush=True)
                            self._record("Téléchargement ARPEGE 0.1° (SP1 + SP2)", StepStatus.SKIPPED, time.time() - t0, ap_res.skip_reason)
                        else:
                            self._record("Téléchargement ARPEGE 0.1° (SP1 + SP2)", StepStatus.COMPLETED, time.time() - t0)
                arpege_dl_done.set()

                if self.stop_event.is_set():
                    return

                # 3. Garde-fou RAM avant téléchargement AROME
                arpege_active = (not self.cfg.no_arpege) and (arpege_dl_box[0] is not None) and (not arpege_dl_box[0].skipped)
                if not self.cfg.no_arome:
                    if ifs_active and not ifs_uploaded and not ifs_short_bin_ready.is_set():
                        overlap_ok, free_gb = can_overlap_arome_download(self.cfg.ram_dir, required_gb=12.0)
                        if not overlap_ok:
                            print(
                                f"🧠 [RAM Guard] {free_gb:.1f} Go libres (< 12.0 Go) : "
                                f"attente fin IFS Short + upload/purge avant DL AROME.",
                                file=sys.__stdout__,
                                flush=True,
                            )
                            if not self._wait_event(ifs_short_bin_ready):
                                return
                            t0 = time.time()
                            io_upload.upload_ifs_short(self.cfg, self.state, ifs_runtime_box[0])
                            self._record("Upload R2 IFS Short (0.1° + 0.25°)", StepStatus.COMPLETED, time.time() - t0)
                            ifs_uploaded = True

                    if arpege_active and not arpege_uploaded and not arpege_bin_ready.is_set():
                        overlap_ok, free_gb = can_overlap_arome_download(self.cfg.ram_dir, required_gb=12.0)
                        if not overlap_ok:
                            print(
                                f"🧠 [RAM Guard] {free_gb:.1f} Go libres (< 12.0 Go) : "
                                f"attente fin ARPEGE 0.1° + upload/purge avant DL AROME.",
                                file=sys.__stdout__,
                                flush=True,
                            )
                            if not self._wait_event(arpege_bin_ready):
                                return
                            t0 = time.time()
                            io_upload.upload_arpege(self.cfg, self.state, arpege_runtime_box[0])
                            self._record("Upload R2 ARPEGE 0.1° Court Terme", StepStatus.COMPLETED, time.time() - t0)
                            arpege_uploaded = True

                    if not self.stop_event.is_set():
                        t0 = time.time()
                        a_res = io_meteofrance.download_arome(self.cfg, self.state, self.stop_event, logger=dl_logger)
                        arome_dl_box[0] = a_res
                        if a_res.skipped:
                            print(f"\n💤 [AROME] {a_res.skip_reason}", file=sys.__stdout__, flush=True)
                            self._record("Téléchargement AROME (S3 + PE-AROME)", StepStatus.SKIPPED, time.time() - t0, a_res.skip_reason)
                        else:
                            self._record("Téléchargement AROME (S3 + PE-AROME)", StepStatus.COMPLETED, time.time() - t0)
                arome_dl_done.set()

                # 4. Upload IFS Short (si non encore effectué)
                if ifs_active and not ifs_uploaded and not self.stop_event.is_set():
                    if not self._wait_event(ifs_short_bin_ready):
                        return
                    t0 = time.time()
                    io_upload.upload_ifs_short(self.cfg, self.state, ifs_runtime_box[0])
                    self._record("Upload R2 IFS Short (0.1° + 0.25°)", StepStatus.COMPLETED, time.time() - t0)

                # 5. Upload ARPEGE 0.1° (si non encore effectué)
                if arpege_active and not arpege_uploaded and not self.stop_event.is_set():
                    if not self._wait_event(arpege_bin_ready):
                        return
                    t0 = time.time()
                    io_upload.upload_arpege(self.cfg, self.state, arpege_runtime_box[0])
                    self._record("Upload R2 ARPEGE 0.1° Court Terme", StepStatus.COMPLETED, time.time() - t0)

                # 6. Upload AROME
                arome_active = (not self.cfg.no_arome) and (arome_dl_box[0] is not None) and (not arome_dl_box[0].skipped)
                if arome_active and not self.stop_event.is_set():
                    if not self._wait_event(arome_bin_ready):
                        return
                    t0 = time.time()
                    io_upload.upload_arome(self.cfg, self.state, arome_runtime_box[0])
                    self._record("Upload R2 AROME Court Terme", StepStatus.COMPLETED, time.time() - t0)

            except Exception as ex:
                self._record("Flux Réseau Cycle 1", StepStatus.FAILED, 0.0, str(ex))
                self._trigger_emergency_stop(f"Erreur réseau Cycle 1 : {ex}", error=ex)

        def _compute_worker():
            try:
                # 1. Parse + Bin IFS Short 0.1°
                if not self.cfg.no_ifs_0p1:
                    if not self._wait_event(ifs_short_dl_done):
                        return
                    res = ifs_dl_box[0]
                    if res is not None and not res.skipped:
                        t0 = time.time()
                        ifs_runtime_box[0] = compute.compute_ifs_short_0p1(res, self.cfg, self.state)
                        self._record("Parse & Bin IFS Short (0.1° + 0.25°)", StepStatus.COMPLETED, time.time() - t0)
                    else:
                        self._record("Parse & Bin IFS Short (0.1° + 0.25°)", StepStatus.SKIPPED)
                ifs_short_bin_ready.set()

                if self.stop_event.is_set():
                    return

                # 2. Parse + Bin ARPEGE 0.1° (100% C)
                if not self.cfg.no_arpege:
                    if not self._wait_event(arpege_dl_done):
                        return
                    ap_res = arpege_dl_box[0]
                    if ap_res is not None and not ap_res.skipped:
                        t0 = time.time()
                        arpege_runtime_box[0] = compute.compute_arpege(self.cfg, self.state, target_run=ap_res.target_run)
                        self._record("Parse & Bin ARPEGE 0.1° (100% C)", StepStatus.COMPLETED, time.time() - t0)
                    else:
                        self._record("Parse & Bin ARPEGE 0.1° (100% C)", StepStatus.SKIPPED)
                arpege_bin_ready.set()

                if self.stop_event.is_set():
                    return

                # 3. Parse + Bin AROME
                if not self.cfg.no_arome:
                    if not self._wait_event(arome_dl_done):
                        return
                    a_res = arome_dl_box[0]
                    if a_res is not None and not a_res.skipped:
                        t0 = time.time()
                        arome_runtime_box[0] = compute.compute_arome(self.cfg, self.state)
                        self._record("Parse & Bin AROME Court Terme", StepStatus.COMPLETED, time.time() - t0)
                    else:
                        self._record("Parse & Bin AROME Court Terme", StepStatus.SKIPPED)
                arome_bin_ready.set()

            except Exception as ex:
                self._record("Flux Calcul Cycle 1", StepStatus.FAILED, 0.0, str(ex))
                self._trigger_emergency_stop(f"Erreur calcul Cycle 1 : {ex}", error=ex)

        t_net = threading.Thread(target=_network_io_worker, name="NetworkIOThread", daemon=True)
        t_cpu = threading.Thread(target=_compute_worker, name="ComputeThread", daemon=True)
        t_net.start()
        t_cpu.start()

        while t_net.is_alive() or t_cpu.is_alive():
            if self.stop_event.is_set():
                t_net.join(timeout=2.0)
                t_cpu.join(timeout=2.0)
                break
            time.sleep(0.1)

        gc.collect()

        # 7. AROME_ALT (séquentiel après Cycle 1 : RAM libérée, zéro impact sur arome_short_term.bin)
        if not self.cfg.no_arome_alt and not self.stop_event.is_set():
            t0 = time.time()
            try:
                alt_res = io_meteofrance.stream_download_and_build_arome_alt(
                    self.cfg, self.state, self.stop_event, logger=dl_logger
                )
                if alt_res.skipped:
                    print(f"\n💤 [AROME_ALT] {alt_res.skip_reason}", file=sys.__stdout__, flush=True)
                    self._record("AROME Altitude (LOW 0.025° + HIGH 0.1°)", StepStatus.SKIPPED, time.time() - t0, alt_res.skip_reason)
                else:
                    self._record("Stream & Build C AROME Altitude", StepStatus.COMPLETED, time.time() - t0)
                    t_up = time.time()
                    io_upload.upload_arome_alt(
                        self.cfg,
                        self.state,
                        alt_res.target_run,
                        bin_path=alt_res.target_bin,
                        meta_path=alt_res.target_meta,
                    )
                    self._record("Upload R2 AROME Altitude", StepStatus.COMPLETED, time.time() - t_up)
            except Exception as ex:
                self._record("AROME Altitude (LOW 0.025° + HIGH 0.1°)", StepStatus.FAILED, time.time() - t0, str(ex))
                self._trigger_emergency_stop(f"Erreur AROME Altitude : {ex}", error=ex)
            finally:
                gc.collect()

    # =========================================================================
    # CYCLE 2 : MOYEN & LONG TERME (STRICTEMENT SÉQUENTIEL EN RAM)
    # =========================================================================
    def _run_cycle_2_medium_long_term(self) -> None:
        if self.stop_event.is_set():
            return
        if self.cfg.no_ifs_medium_0p1 and self.cfg.no_aifs:
            return

        print("\n" + "=" * 88, flush=True)
        print("🌐 CYCLE 2 — MOYEN & LONG TERME (Séquentiel strict, 1 modèle à la fois)", flush=True)
        print("=" * 88, flush=True)

        ifs_med_runtime: Optional[str] = None
        ifs_med_cache_ready = False
        aifs_runtime: Optional[str] = None
        aifs_ready = False

        # 1. IFS Moyen Terme 0.1° (DL + Parse streaming -> Finalize + Cache 0.25° -> Upload -> Purge 3.73 Go)
        if not self.cfg.no_ifs_medium_0p1 and not self.stop_event.is_set():
            t0 = time.time()
            try:
                med_res = io_ecmwf.stream_download_and_parse_ifs_medium_0p1(self.cfg, self.state)
                if med_res.skipped:
                    print(f"\n💤 [IFS Moyen Terme 0.1°] {med_res.skip_reason}", flush=True)
                    self._record("IFS Moyen Terme 0.1°", StepStatus.SKIPPED, time.time() - t0, med_res.skip_reason)
                else:
                    ifs_med_runtime = med_res.runtime
                    if med_res.use_disk_bin and med_res.target_bin is not None:
                        # Conserver le binaire sur disque s'il a été streamé sur disque
                        self.cfg.ram_bin_ifs_med_0p1 = med_res.target_bin
                    compute.finalize_ifs_medium_0p1(
                        self.cfg,
                        work_dir=med_res.work_dir or self.cfg.ram_ifs_med_0p1_dir,
                        build_0p25_cache=not self.cfg.no_aifs,
                    )
                    self._record("DL/Parse/Bin IFS Moyen Terme 0.1°", StepStatus.COMPLETED, time.time() - t0)

                    t_up = time.time()
                    io_upload.upload_ifs_medium_0p1(self.cfg, self.state, ifs_med_runtime)
                    self._record("Upload R2 IFS Moyen Terme 0.1°", StepStatus.COMPLETED, time.time() - t_up)
                    ifs_med_cache_ready = (not self.cfg.no_aifs) and self.cfg.ram_bin_ifs_med_0p25.exists()
            except Exception as ex:
                self._record("IFS Moyen Terme 0.1°", StepStatus.FAILED, time.time() - t0, str(ex))
                self._trigger_emergency_stop(f"Erreur IFS Moyen Terme 0.1° : {ex}", error=ex)
                return
            finally:
                gc.collect()

        # 2. AIFS Long Terme (Standalone : DL + Parse streaming -> Upload standalone)
        if not self.cfg.no_aifs and not self.stop_event.is_set():
            t0 = time.time()
            try:
                aifs_res = io_ecmwf.stream_download_and_parse_aifs(
                    self.cfg,
                    self.state,
                    latest_ifs_med_runtime=ifs_med_runtime,
                    stop_event=self.stop_event,
                    logger=logging.getLogger("orchestrator.downloader"),
                )
                if aifs_res.skipped:
                    print(f"\n💤 [AIFS] {aifs_res.skip_reason}", flush=True)
                    self._record("AIFS Long Terme Standalone", StepStatus.SKIPPED, time.time() - t0, aifs_res.skip_reason)
                else:
                    aifs_runtime = aifs_res.runtime
                    self._record("DL/Parse AIFS Long Terme", StepStatus.COMPLETED, time.time() - t0)

                    t_up = time.time()
                    io_upload.upload_aifs_standalone(
                        self.cfg,
                        self.state,
                        aifs_runtime,
                        keep_bin_for_splice=ifs_med_cache_ready,
                    )
                    self._record("Upload R2 AIFS Standalone", StepStatus.COMPLETED, time.time() - t_up)
                    aifs_ready = True
            except Exception as ex:
                self._record("AIFS Long Terme Standalone", StepStatus.FAILED, time.time() - t0, str(ex))
                self._trigger_emergency_stop(f"Erreur AIFS Standalone : {ex}", error=ex)
                return
            finally:
                gc.collect()

        # 3. Splice Extended (Standalone : Splice C -> Upload Extended -> Purge totale)
        if ifs_med_cache_ready and aifs_ready and not self.stop_event.is_set():
            t0 = time.time()
            try:
                compute.compute_extended_splice(self.cfg)
                self._record("Splice C Binaire Étendu", StepStatus.COMPLETED, time.time() - t0)

                t_up = time.time()
                io_upload.upload_extended(self.cfg, self.state, ifs_med_runtime, aifs_runtime)
                self._record("Upload R2 Prévision Étendue", StepStatus.COMPLETED, time.time() - t_up)
            except Exception as ex:
                self._record("Prévision Étendue (Splice + Upload)", StepStatus.FAILED, time.time() - t0, str(ex))
                self._trigger_emergency_stop(f"Erreur Prévision Étendue : {ex}", error=ex)
            finally:
                gc.collect()

    # =========================================================================
    # EXÉCUTION GLOBALE
    # =========================================================================
    def _cleanup_all(self) -> None:
        from src.utils.cleanup_runs import purge_all_model_runs
        from src.utils.ram_storage import cleanup_ram_path, purge_all_orphaned_tmp_files

        if not self.cfg.keep_bin:
            for p in (
                self.cfg.ram_bin_arome,
                self.cfg.ram_meta_arome,
                self.cfg.ram_bin_arome_alt,
                self.cfg.ram_meta_arome_alt,
                self.cfg.ram_bin_arpege,
                self.cfg.ram_meta_arpege,
                self.cfg.ram_bin_ifs_0p1,
                self.cfg.ram_meta_ifs_0p1,
                self.cfg.ram_bin_ifs_short,
                self.cfg.ram_meta_ifs_short,
                self.cfg.ram_bin_ifs_med_0p1,
                self.cfg.ram_meta_ifs_med_0p1,
                self.cfg.ram_bin_ifs_med_0p25,
                self.cfg.ram_meta_ifs_med_0p25,
                self.cfg.ram_bin_aifs,
                self.cfg.ram_meta_aifs,
                self.cfg.ram_bin_extended,
                self.cfg.ram_meta_extended,
            ):
                cleanup_ram_path(p)

        for d in (
            self.cfg.ram_arome_dir,
            self.cfg.ram_arpege_dir,
            self.cfg.ram_ifs_0p1_dir,
            self.cfg.ram_ifs_short_dir,
            self.cfg.ram_ifs_med_0p1_dir,
            self.cfg.ram_aifs_dir,
            self.cfg.output_dir / ".tmp_arome_alt",
            self.cfg.output_dir / ".tmp_ifs_medium_0p1",
        ):
            cleanup_ram_path(d)

        purge_all_model_runs(data_dir=self.cfg.output_dir)
        purge_all_orphaned_tmp_files()

    def run(self) -> None:
        t_global_start = time.time()
        run_started_ts = int(t_global_start)
        run_started_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{os.getpid()}"
        self.cfg.output_dir.mkdir(parents=True, exist_ok=True)
        self.busy_lock.acquire("orchestrator")
        cpu_policy_msg = self.cfg.apply_cpu_policy()

        print("=" * 88)
        print("🚀 ORCHESTRATEUR THEMETEO — CYCLE 1 RECOUVERT & CYCLE 2 SÉQUENTIEL")
        print(f"📁 Dossier cible       : {self.cfg.output_dir.resolve()}")
        print(f"📄 Logs Téléchargement : {self.cfg.log_file.resolve()}")
        print(f"🧵 Concurrence         : {self.cfg.threads} threads réseau | {cpu_policy_msg}")
        print("=" * 88)

        from src.utils.ram_storage import purge_all_orphaned_tmp_files

        purge_all_orphaned_tmp_files()

        stream_stdout = _ThreadLogStream(sys.__stdout__, self.cfg.log_file)
        stream_stderr = _ThreadLogStream(sys.__stderr__, self.cfg.log_file)
        sys.stdout = stream_stdout
        sys.stderr = stream_stderr
        self._configure_download_loggers()

        try:
            self._run_cycle_1_short_term()
            self._run_cycle_2_medium_long_term()
            if not self.stop_event.is_set() and self.fatal_error is None:
                t_clean = time.time()
                self._cleanup_all()
                self._record("Nettoyage final RAM & runs", StepStatus.COMPLETED, time.time() - t_clean)
        finally:
            sys.stdout = sys.__stdout__
            sys.stderr = sys.__stderr__
            stream_stdout.close()
            stream_stderr.close()
            purge_all_orphaned_tmp_files()
            self.busy_lock.release()

        total_elapsed = time.time() - t_global_start
        print("\n" + "=" * 88)
        print(f"📊 BILAN D'EXÉCUTION DU PIPELINE (Temps Total : {total_elapsed:.1f}s)")
        print("=" * 88)
        for r in self.records:
            icon = "✓" if r.status == StepStatus.COMPLETED else ("💤" if r.status == StepStatus.SKIPPED else "❌")
            print(f"  {icon} {r.name:<56} : {r.status.value:<10} ({r.duration:.1f}s)")
        print("=" * 88)

        failed = [r for r in self.records if r.status == StepStatus.FAILED]

        try:
            finished_ts = int(time.time())
            finished_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if failed or self.fatal_error:
                run_status = "FAILED"
            elif self.stop_event.is_set():
                run_status = "STOPPED"
            else:
                run_status = "SUCCESS"

            if self.fatal_error is not None:
                error_msg: Optional[str] = str(self.fatal_error)
            elif failed:
                details = [f"{r.name}: {r.detail}" if r.detail else r.name for r in failed]
                error_msg = "; ".join(details)
            else:
                error_msg = None

            cur_st = self.state.get()
            run_report: Dict[str, Any] = {
                "run_id": run_id,
                "started_ts": run_started_ts,
                "started_utc": run_started_utc,
                "finished_ts": finished_ts,
                "finished_utc": finished_utc,
                "duration_sec": round(total_elapsed, 2),
                "status": run_status,
                "error_message": error_msg,
                "models": {
                    "arome_latest_run": cur_st.get("arome_latest_run"),
                    "arpege_latest_run": cur_st.get("arpege_latest_run"),
                    "ifs_0p1_latest_run": cur_st.get("ifs_0p1_latest_run"),
                    "ifs_medium_0p1_latest_run": cur_st.get("ifs_medium_0p1_latest_run"),
                    "aifs_latest_run": cur_st.get("aifs_latest_run"),
                    "ifs_latest_run": cur_st.get("ifs_latest_run"),
                },
                "steps": [
                    {
                        "name": r.name,
                        "status": r.status.value,
                        "duration_sec": round(r.duration, 2),
                        "detail": r.detail,
                    }
                    for r in self.records
                ],
            }
            self.state.update({"last_run_report": run_report})

            history_path = self.cfg.output_dir / ".pipeline_runs_history.jsonl"
            existing_lines: List[str] = []
            if history_path.exists():
                existing_lines = [
                    ln for ln in history_path.read_text(encoding="utf-8").splitlines() if ln.strip()
                ]
            existing_lines.append(json.dumps(run_report, ensure_ascii=False))
            kept_lines = existing_lines[-50:]
            tmp_hist = history_path.with_name(f".{history_path.name}.tmp.{os.getpid()}")
            tmp_hist.write_text("\n".join(kept_lines) + "\n", encoding="utf-8")
            tmp_hist.replace(history_path)
        except Exception as hist_ex:
            print(f"⚠️ [Telemetry] Impossible d'enregistrer l'historique du run : {hist_ex}", flush=True)

        if failed or self.fatal_error:
            print(f"\n❌ Le pipeline s'est interrompu suite à une erreur : {self.fatal_error}")
            sys.stdout.flush()
            sys.exit(1)
        elif self.stop_event.is_set():
            print("\n🛑 [TheMeteo Orchestrator] Pipeline arrêté proprement sur signal système.")
            sys.stdout.flush()
            sys.exit(0)
        else:
            print("🎉 PIPELINE COMPLET THEMETEO TERMINÉ AVEC SUCCÈS !")
            sys.exit(0)
