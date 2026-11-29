#!/usr/bin/env python3
"""
ECMWF Open Data Concurrent Downloader for IFS and AIFS-ENS.
Downloads IFS (medium term) and AIFS-ENS (long term) in parallel threads.
"""
from typing import Tuple, Optional, Dict, Any, List
import os
import sys
import json
import time
import random
import shutil
import argparse
import traceback
import logging
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
import threading

# Suppression des barres de progression interactives (multiurl / tqdm)
# qui polluent stdout/journald avec des caractères de contrôle (\r) affichés comme [blob data]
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

from ecmwf.opendata import Client


# Liste complète des miroirs ECMWF Open Data supportés par ecmwf-opendata
ECMWF_MIRRORS: List[str] = ["ecmwf", "azure", "aws", "google"]
# Par défaut : 2 cycles complets sur l'ensemble des 4 miroirs (8 tentatives) avant abandon
DEFAULT_MIRROR_ROUNDS: int = 2
DEFAULT_MAX_RETRIES: int = len(ECMWF_MIRRORS) * DEFAULT_MIRROR_ROUNDS


# État global de calibration partagé entre IFS et AIFS au sein d'un même cycle d'exécution
_GLOBAL_CALIBRATED_STATE: Dict[str, Any] = {
    "calibrated": False,
    "optimal_threads": 8,
    "peak_bw_mbps": 0.0,
    "preferred_source": None,
    "timestamp": 0.0,
}


class AdaptiveBandwidthController:
    """
    Contrôleur dynamique de bande passante et de concurrence pour les téléchargements ECMWF (IFS / AIFS).
    Découvre automatiquement la capacité réelle de la ligne et ajuste le nombre de threads en continu :
      1. Phase A (1 flux dédié sur la 1re échéance) : mesure le débit unitaire de référence R_1 (Mo/s)
         tout en livrant le 1er pas au parser en un temps minimal.
      2. Phase B (Salve de 4 flux parallèles) : mesure le débit agrégé R_4 (Mo/s) et le gain de
         parallélisme G = R_4 / R_1 pour déterminer si la ligne locale a de la réserve ou sature.
      3. Phase C (Régulation continue type TCP BBR / AIMD) :
         - Sonde la pente de débit (RAMP_UP : +1/+2 threads) tant que le débit agrégé progresse (> +5%)
         - Verrouille le palier optimal (CRUISE) dès que le plafond physique de la ligne est atteint
         - Ré-étalonne automatiquement lors du passage des petits fichiers déterministes (< 20 Mo)
           aux gros fichiers d'ensemble 50 membres (>= 20 Mo à H+036)
         - Réduit immédiatement la voilure en cas de congestion ou d'erreur HTTP/timeout.
    """

    def __init__(
        self,
        model_label: str = "IFS",
        initial_source: str = "ecmwf",
        min_threads: int = 2,
        max_threads: int = 20,
        reuse_calibration: bool = False,
        logger: Optional[logging.Logger] = None
    ):
        self.model_label = model_label
        self.preferred_source = initial_source
        self.min_threads = max(1, min_threads)
        self.max_threads = max(self.min_threads, max_threads)
        self.logger = logger or logging.getLogger("ifs_downloader")
        self._lock = threading.Lock()

        now = time.time()
        if (
            reuse_calibration
            and _GLOBAL_CALIBRATED_STATE.get("calibrated")
            and (now - _GLOBAL_CALIBRATED_STATE.get("timestamp", 0.0)) < 1800.0
        ):
            self.phase = "PHASE_A_HEADSTART"
            self.current_threads = 1
            self._precalibrated_threads = int(_GLOBAL_CALIBRATED_STATE.get("optimal_threads", 8))
            self.ema_bw_mbps = float(_GLOBAL_CALIBRATED_STATE.get("peak_bw_mbps", 0.0))
            if _GLOBAL_CALIBRATED_STATE.get("preferred_source"):
                self.preferred_source = _GLOBAL_CALIBRATED_STATE["preferred_source"]
        else:
            self.phase = "PHASE_A_SINGLE"
            self.current_threads = 1
            self._precalibrated_threads = 8
            self.ema_bw_mbps = 0.0

        self.mode = "RAMP_UP"
        self.r1_mbps: Optional[float] = None
        self.r4_mbps: Optional[float] = None
        self.phase_b_start_ts: float = 0.0
        self.phase_b_samples: List[Tuple[float, float]] = []

        self.current_regime: Optional[str] = None
        self.epoch_start_ts: float = now
        self.epoch_samples: List[Tuple[float, float, int]] = []
        self.epoch_errors: int = 0
        self.prev_epoch_bw: Optional[float] = None
        self.prev_epoch_threads: int = self.current_threads
        self.best_regime_bw: float = 0.0
        self.best_regime_threads: int = 4
        self.peak_bw_mbps: float = self.ema_bw_mbps
        self.cruise_epochs: int = 0
        self.ceiling_announced: bool = False
        self.mirror_failures: Dict[str, int] = {}
        self.mirror_cooldown_until: Dict[str, float] = {}
        self._mirror_rr_counter: int = 0

    def _emit_terminal(self, msg: str):
        self.logger.info(msg)
        try:
            print(f"  {msg}", file=sys.__stdout__, flush=True)
        except Exception:
            pass

    def get_max_ram_buffer(self, tmp_dir: str) -> int:
        """Calcule dynamiquement la taille du tampon RAM (/dev/shm) autorisé sans risque de saturation."""
        try:
            usage = shutil.disk_usage(tmp_dir)
            free_gb = usage.free / (1024 ** 3)
            # Garde 6 Go de marge de sécurité dans /dev/shm pour les memmaps et tableaux de parsing
            usable_gb = max(0.0, free_gb - 6.0)
            # ~65 Mo par étape ENS : on n'utilise au maximum que 25% de l'espace libre utile, borné entre 6 et 20
            max_steps = int((usable_gb * 0.25 * 1024) / 65.0)
            return max(6, min(20, max(self.current_threads + 2, max_steps)))
        except Exception:
            return max(6, min(14, self.current_threads + 2))

    def get_ordered_mirrors(self, fallback_source: str = "ecmwf", step_seed: int = 0) -> List[str]:
        """
        Retourne TOUJOURS l'ensemble complet des miroirs ECMWF (ecmwf, azure, aws, google)
        ordonnés dynamiquement selon leur état de santé en temps réel :
          1. Miroir préféré en tête s'il n'est pas en cooldown.
          2. Autres miroirs sains répartis (rotation par step_seed) pour éviter l'effet troupeau
             (thundering herd -> 503) lorsque plusieurs threads basculent simultanément.
          3. Miroirs actuellement en cooldown en fin de liste (triés par fin de cooldown la plus proche)
             afin qu'aucun miroir ne soit jamais exclu d'un fallback complet.
        """
        with self._lock:
            now = time.time()
            pref = self.preferred_source or fallback_source
            all_mirrors = [pref] + [m for m in ECMWF_MIRRORS if m != pref]

            healthy = []
            cooling = []
            for m in all_mirrors:
                cd_until = self.mirror_cooldown_until.get(m, 0.0)
                fails = self.mirror_failures.get(m, 0)
                if cd_until > now:
                    cooling.append((cd_until, fails, m))
                else:
                    healthy.append((fails, m))

            # Le miroir préféré reste prioritaire s'il est sain
            ordered_healthy: List[str] = []
            secondary_healthy: List[Tuple[int, str]] = []
            for fails, m in healthy:
                if m == pref and fails == 0:
                    ordered_healthy.append(m)
                else:
                    secondary_healthy.append((fails, m))

            # Trie les miroirs secondaires par nombre d'échecs puis répartit la charge en round-robin entre threads
            if secondary_healthy:
                min_fails = min(x[0] for x in secondary_healthy)
                best_tier = [m for f, m in secondary_healthy if f == min_fails]
                other_tier = [m for _, m in sorted(secondary_healthy, key=lambda x: x[0]) if m not in best_tier]
                if len(best_tier) > 1:
                    rot = self._mirror_rr_counter % len(best_tier)
                    self._mirror_rr_counter += 1
                    best_tier = best_tier[rot:] + best_tier[:rot]
                ordered_healthy.extend(best_tier)
                ordered_healthy.extend(other_tier)

            cooling.sort(key=lambda x: (x[0], x[1]))
            ordered = ordered_healthy + [m for _, _, m in cooling]
            # Garantie absolue que chaque miroir connu figure exactement une fois
            for m in ECMWF_MIRRORS:
                if m not in ordered:
                    ordered.append(m)
            return ordered

    def record_error(self, failed_source: Optional[str] = None, error: Optional[Exception] = None):
        """Notifie immédiatement une erreur réseau ou un timeout sur un flux et met le miroir en cooldown temporaire."""
        with self._lock:
            now = time.time()
            self.epoch_errors += 1
            if failed_source:
                fails = self.mirror_failures.get(failed_source, 0) + 1
                self.mirror_failures[failed_source] = fails
                err_str = str(error or "").lower()
                # Cooldown plus marqué sur 503/429 (rate-limit / surcharge serveur) pour désaturer le miroir
                base_cd = 25.0 if ("503" in err_str or "429" in err_str or "service unavailable" in err_str or "slow down" in err_str) else 15.0
                cooldown_sec = min(90.0, base_cd * min(fails, 4))
                self.mirror_cooldown_until[failed_source] = max(
                    self.mirror_cooldown_until.get(failed_source, 0.0),
                    now + cooldown_sec
                )
            if self.phase == "PHASE_C_CONTINUOUS" and self.current_threads > self.min_threads:
                old_t = self.current_threads
                self.current_threads = max(self.min_threads, min(old_t - 1, int(old_t * 0.75)))
                self.mode = "CRUISE"
                self.cruise_epochs = 0
                if self.current_threads != old_t:
                    self.logger.warning(
                        f"⚠️ [Auto-Scale {self.model_label}] Erreur/timeout sur '{failed_source}' -> "
                        f"Réduction préventive des threads : {old_t} -> {self.current_threads}"
                    )

    def record_mirror_success(self, used_source: str):
        """Réinitialise le compteur d'erreurs du miroir sain et bascule la source primaire si la précédente échoue."""
        with self._lock:
            self.mirror_failures[used_source] = 0
            self.mirror_cooldown_until.pop(used_source, None)
            if used_source != self.preferred_source:
                primary_fails = self.mirror_failures.get(self.preferred_source, 0)
                primary_cooling = self.mirror_cooldown_until.get(self.preferred_source, 0.0) > time.time()
                if primary_fails >= 2 or primary_cooling:
                    old_src = self.preferred_source
                    self.preferred_source = used_source
                    _GLOBAL_CALIBRATED_STATE["preferred_source"] = used_source
                    self._emit_terminal(
                        f"🔄 [Auto-Scale {self.model_label}] Bascule intelligente du miroir primaire : "
                        f"'{old_src}' -> '{used_source}' (plus réactif)"
                    )

    def on_step_completed(self, step: int, size_bytes: int, duration: float, active_concurrency: int):
        """Enregistre la fin du téléchargement d'une échéance et réévalue la concurrence optimale."""
        with self._lock:
            now = time.time()
            mb = size_bytes / (1024.0 * 1024.0)

            # Cas d'un fichier déjà présent en cache local : pas un échantillon réseau
            if duration < 0.05 or size_bytes < 50_000:
                if self.current_threads < 8:
                    self.current_threads = 8
                return

            stream_mbps = mb / max(0.05, duration)

            # 0. Démarrage rapide pré-calibré (ex: AIFS succédant immédiatement à IFS)
            if self.phase == "PHASE_A_HEADSTART":
                self.r1_mbps = stream_mbps
                self.current_threads = max(self.min_threads, min(self.max_threads, self._precalibrated_threads))
                self.phase = "PHASE_C_CONTINUOUS"
                self.mode = "RAMP_UP"
                self.epoch_start_ts = now
                self.epoch_samples.clear()
                self._emit_terminal(
                    f"🌐 [Calibration Réseau {self.model_label}] 1er pas H+{step:03d}h livré ({stream_mbps:.1f} Mo/s) -> "
                    f"Activation directe à {self.current_threads} threads (profil hérité ~{self.ema_bw_mbps:.1f} Mo/s)"
                )
                return

            # 1. PHASE A : 1 flux unique de référence sur H+000
            if self.phase == "PHASE_A_SINGLE":
                self.r1_mbps = stream_mbps
                self.ema_bw_mbps = stream_mbps
                self.peak_bw_mbps = max(self.peak_bw_mbps, stream_mbps)
                self.phase = "PHASE_B_BURST"
                self.current_threads = min(self.max_threads, 4)
                self.phase_b_start_ts = now
                self.phase_b_samples.clear()
                self._emit_terminal(
                    f"📶 [Calibration Réseau {self.model_label} - Phase 1/2] Débit 1 flux (H+{step:03d}h) : "
                    f"{stream_mbps:.1f} Mo/s ({mb:.1f} Mo en {duration:.2f}s) -> Test salve 4 flux..."
                )
                return

            # 2. PHASE B : Salve de 4 flux parallèles pour mesurer le facteur d'échelle G = R_4 / R_1
            if self.phase == "PHASE_B_BURST":
                self.phase_b_samples.append((mb, duration))
                if len(self.phase_b_samples) >= 4:
                    total_b_mb = sum(x[0] for x in self.phase_b_samples)
                    total_b_dur = sum(x[1] for x in self.phase_b_samples)
                    wall_dt = max(0.05, now - self.phase_b_start_ts)

                    r4_wall = total_b_mb / wall_dt
                    r4_harm = 4.0 * (total_b_mb / max(0.05, total_b_dur))
                    self.r4_mbps = 0.5 * r4_wall + 0.5 * r4_harm
                    r1_ref = max(0.5, self.r1_mbps or (self.r4_mbps / 2.0))
                    gain = self.r4_mbps / r1_ref

                    if gain >= 2.6:
                        # Excellente mise à l'échelle : la ligne a une forte réserve de bande passante
                        calibrated = int(round(4.0 * gain * 0.85))
                        calibrated = max(8, min(self.max_threads, calibrated))
                        self.mode = "RAMP_UP"
                    elif gain >= 1.8:
                        calibrated = int(round(4.0 * gain * 0.75))
                        calibrated = max(6, min(12, calibrated))
                        self.mode = "RAMP_UP"
                    elif gain >= 1.25:
                        calibrated = 4
                        self.mode = "CRUISE"
                    else:
                        # La ligne sature dès 1 à 3 flux
                        calibrated = 3
                        self.mode = "CRUISE"

                    self.current_threads = max(self.min_threads, min(self.max_threads, calibrated))
                    self.ema_bw_mbps = self.r4_mbps
                    self.peak_bw_mbps = max(self.peak_bw_mbps, self.r4_mbps)
                    self.best_regime_bw = self.r4_mbps
                    self.best_regime_threads = self.current_threads
                    self.prev_epoch_bw = self.r4_mbps
                    self.prev_epoch_threads = 4

                    self.phase = "PHASE_C_CONTINUOUS"
                    self.epoch_start_ts = now
                    self.epoch_samples.clear()

                    _GLOBAL_CALIBRATED_STATE["calibrated"] = True
                    _GLOBAL_CALIBRATED_STATE["optimal_threads"] = self.current_threads
                    _GLOBAL_CALIBRATED_STATE["peak_bw_mbps"] = self.peak_bw_mbps
                    _GLOBAL_CALIBRATED_STATE["timestamp"] = now

                    self._emit_terminal(
                        f"🚀 [Calibration Réseau {self.model_label} - Phase 2/2] Débit 4 flux : {self.r4_mbps:.1f} Mo/s "
                        f"(Gain x{gain:.2f} vs 1 flux) -> Concurrence calibrée à {self.current_threads} threads ({self.mode})"
                    )
                return

            # 3. PHASE C : Régulation dynamique continue tout au long du téléchargement
            step_regime = "ENS_LARGE" if mb >= 20.0 else "DET_SMALL"
            if self.current_regime is not None and step_regime != self.current_regime:
                # Changement de régime (ex: transition H+033 déterministe -> H+036 ensemble 50 membres ~60 Mo)
                self.current_regime = step_regime
                self.epoch_samples.clear()
                self.epoch_start_ts = now
                self.prev_epoch_bw = None
                self.best_regime_bw = 0.0
                self.mode = "RAMP_UP"
                self.cruise_epochs = 0
                self.ceiling_announced = False
            else:
                self.current_regime = step_regime

            eff_conc = max(1, active_concurrency)
            self.epoch_samples.append((mb, duration, eff_conc))

            target_samples = max(3, min(8, self.current_threads // 2))
            elapsed_epoch = now - self.epoch_start_ts
            # Évaluation rapide dès 2 fichiers si l'époque dure > 4s (réactivité immédiate en cas de chute brutale de débit)
            if len(self.epoch_samples) < target_samples and not (len(self.epoch_samples) >= 2 and elapsed_epoch >= 4.0):
                return

            # Calcul du débit agrégé réel sur l'époque écoulée (immunisé contre les effets de bord de salve)
            sum_mb = sum(s[0] for s in self.epoch_samples)
            sum_dur = sum(s[1] for s in self.epoch_samples)
            avg_conc = sum(s[2] for s in self.epoch_samples) / len(self.epoch_samples)
            per_stream_rate = sum_mb / max(0.05, sum_dur)
            harm_agg_bw = avg_conc * per_stream_rate

            wall_dt = max(0.1, elapsed_epoch)
            wall_agg_bw = sum_mb / wall_dt
            curr_bw = 0.65 * harm_agg_bw + 0.35 * min(harm_agg_bw * 1.25, wall_agg_bw)

            self.ema_bw_mbps = curr_bw if self.ema_bw_mbps <= 0.0 else (0.6 * curr_bw + 0.4 * self.ema_bw_mbps)
            self.peak_bw_mbps = max(self.peak_bw_mbps, curr_bw)

            old_threads = self.current_threads
            new_threads = old_threads

            if self.epoch_errors > 0:
                self.epoch_errors = 0
                self.mode = "CRUISE"
                self.cruise_epochs = 0
            elif self.prev_epoch_bw is None:
                # 1re époque du nouveau régime (ex: premiers fichiers de 60 Mo à H+036+)
                self.prev_epoch_bw = curr_bw
                self.prev_epoch_threads = old_threads
                self.best_regime_bw = curr_bw
                self.best_regime_threads = old_threads
                if self.mode == "RAMP_UP" and old_threads < self.max_threads:
                    new_threads = min(self.max_threads, old_threads + 2)
                    self.logger.info(
                        f"⚡ [Auto-Scale {self.model_label}] Régime {self.current_regime} ({curr_bw:.1f} Mo/s) : "
                        f"Sonde d'accélération {old_threads} -> {new_threads} threads"
                    )
            else:
                bw_ratio = curr_bw / max(0.1, self.prev_epoch_bw)
                ceiling_ratio = curr_bw / max(0.1, self.best_regime_bw) if self.best_regime_bw > 0 else 1.0

                if curr_bw > self.best_regime_bw * 1.03:
                    self.best_regime_bw = curr_bw
                    self.best_regime_threads = old_threads

                # Détection prioritaire d'une chute de bande passante (brutale vs époque précédente OU glissante vs plafond)
                if (bw_ratio < 0.82 or ceiling_ratio < 0.78) and old_threads > self.min_threads:
                    ref_bw = max(self.prev_epoch_bw, self.best_regime_bw)
                    ref_threads = self.best_regime_threads if self.best_regime_bw >= self.prev_epoch_bw else old_threads
                    # Réduction proportionnelle à la chute de débit (évite de rester bloqué avec trop de threads)
                    prop_threads = int(round(ref_threads * (curr_bw / max(0.1, ref_bw)))) + 1
                    new_threads = max(self.min_threads, min(old_threads - 1, prop_threads))
                    self.mode = "CRUISE"
                    self.cruise_epochs = 0
                    self.ceiling_announced = False
                    # Réaligne la référence du régime sur le nouveau débit pour détecter d'éventuelles chutes supplémentaires
                    self.best_regime_bw = curr_bw
                    self.best_regime_threads = new_threads
                    if new_threads != old_threads:
                        self._emit_terminal(
                            f"📉 [Auto-Scale {self.model_label}] Chute de bande passante détectée "
                            f"({ref_bw:.1f} -> {curr_bw:.1f} Mo/s) : Réduction {old_threads} -> {new_threads} threads"
                        )
                elif self.mode == "RAMP_UP":
                    if bw_ratio >= 1.05:
                        # Le débit global continue de grimper significativement (> +5%)
                        step_inc = 2 if bw_ratio >= 1.15 else 1
                        new_threads = min(self.max_threads, old_threads + step_inc)
                        self.ceiling_announced = False
                        if new_threads != old_threads:
                            self._emit_terminal(
                                f"⚡ [Auto-Scale {self.model_label}] Débit en hausse ({self.prev_epoch_bw:.1f} -> "
                                f"{curr_bw:.1f} Mo/s, +{(bw_ratio - 1.0) * 100:.0f}%) : Threads {old_threads} -> {new_threads}"
                            )
                    else:
                        # Plafond de la bande passante atteint : ajouter des threads n'augmente plus le débit
                        if old_threads > self.prev_epoch_threads and bw_ratio < 1.02:
                            new_threads = max(self.min_threads, self.prev_epoch_threads)
                        self.mode = "CRUISE"
                        self.cruise_epochs = 0
                        if not self.ceiling_announced:
                            self.ceiling_announced = True
                            self._emit_terminal(
                                f"🎯 [Auto-Scale {self.model_label}] Plafond bande passante atteint (~{curr_bw:.1f} Mo/s) : "
                                f"Stabilisation optimale à {new_threads} threads"
                            )
                        else:
                            self.logger.debug(
                                f"🎯 [Auto-Scale {self.model_label}] Maintien du plafond (~{curr_bw:.1f} Mo/s) à {new_threads} threads"
                            )
                else:
                    # Mode CRUISE : surveillance continue et sonde périodique douce (+1 thread) pour capter une reprise de débit
                    self.cruise_epochs += 1
                    if bw_ratio >= 1.15 and old_threads < self.max_threads:
                        # Reprise franche de la bande passante détectée (> +15%) : ré-accélération immédiate !
                        new_threads = min(self.max_threads, old_threads + 2)
                        self.mode = "RAMP_UP"
                        self.cruise_epochs = 0
                        self.ceiling_announced = False
                        self._emit_terminal(
                            f"⚡ [Auto-Scale {self.model_label}] Reprise réseau détectée ({self.prev_epoch_bw:.1f} -> "
                            f"{curr_bw:.1f} Mo/s) : Relance {old_threads} -> {new_threads} threads"
                        )
                    elif self.cruise_epochs >= 2 and old_threads < self.max_threads:
                        new_threads = min(self.max_threads, old_threads + 1)
                        self.mode = "RAMP_UP"
                        self.cruise_epochs = 0

                self.prev_epoch_bw = curr_bw
                self.prev_epoch_threads = old_threads

            self.current_threads = max(self.min_threads, min(self.max_threads, new_threads))
            self.epoch_samples.clear()
            self.epoch_start_ts = now

            _GLOBAL_CALIBRATED_STATE["calibrated"] = True
            _GLOBAL_CALIBRATED_STATE["optimal_threads"] = self.current_threads
            _GLOBAL_CALIBRATED_STATE["peak_bw_mbps"] = max(
                _GLOBAL_CALIBRATED_STATE.get("peak_bw_mbps", 0.0),
                self.peak_bw_mbps
            )
            _GLOBAL_CALIBRATED_STATE["timestamp"] = now

def setup_logger(debug=False):
    """Configuration du logger qui écrit sur la sortie d'erreur (stderr)."""
    level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        stream=sys.stderr
    )

def _normalize_grib_step(filepath: str, target_step: int, target_time: int):
    """Réécrit les en-têtes 'step' et 'dataTime' du fichier GRIB téléchargé via fallback pour garantir l'alignement strict du run."""
    import eccodes
    tmp_out = filepath + ".norm"
    try:
        with open(filepath, 'rb') as f_in, open(tmp_out, 'wb') as f_out:
            while True:
                gid = eccodes.codes_grib_new_from_file(f_in)
                if gid is None:
                    break
                eccodes.codes_set(gid, 'step', target_step)
                eccodes.codes_set(gid, 'dataTime', target_time * 100)
                eccodes.codes_write(gid, f_out)
                eccodes.codes_release(gid)
        os.replace(tmp_out, filepath)
    except Exception:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except Exception:
                pass


def _build_mirror_plan(
    controller: Optional[AdaptiveBandwidthController],
    source: str,
    step: int
) -> List[str]:
    """Construit l'ordre complet des 4 miroirs ECMWF (ecmwf, azure, aws, google) selon la santé temps réel."""
    if controller is not None:
        return controller.get_ordered_mirrors(fallback_source=source, step_seed=step)
    base = source if source in ECMWF_MIRRORS else ECMWF_MIRRORS[0]
    return [base] + [m for m in ECMWF_MIRRORS if m != base]


def _download_single_step(
    model: str,
    step: int,
    run_time: int,
    params: List[str],
    source: str,
    tmp_path: str,
    max_retries: int = DEFAULT_MAX_RETRIES,
    pl_levels: Optional[List[int]] = None,
    pl_params: Optional[List[str]] = None,
    sfc_stream: str = "enfo",
    sfc_type: str = "pf",
    pl_stream: str = "oper",
    pl_type: str = "fc",
    sfc_det_params: Optional[List[str]] = None,
    controller: Optional[AdaptiveBandwidthController] = None,
    abort_event: Optional[threading.Event] = None
) -> Tuple[int, int, float]:
    """Télécharge une échéance unique avec cache local, bascule multi-miroirs complète (ECMWF/Azure/AWS/Google) et fallback 00z/12z."""
    # 1. Vérification du cache local existant (reprise sur incident)
    if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 50_000:
        return step, os.path.getsize(tmp_path), 0.01

    tmp_path_pl = tmp_path + ".pl"
    tmp_path_det = tmp_path + ".det"
    tmp_target = tmp_path + ".tmp"
    base_run = 0 if run_time == 6 else (12 if run_time == 18 else None)

    n_mirrors = len(ECMWF_MIRRORS)
    # Garantit qu'au minimum l'ensemble des 4 miroirs est systématiquement essayé avant tout abandon
    effective_retries = max(int(max_retries), n_mirrors)
    total_rounds = (effective_retries + n_mirrors - 1) // n_mirrors

    attempt = 0
    tried_sources: List[str] = []
    errors_by_mirror: Dict[str, str] = {}

    for round_idx in range(total_rounds):
        round_mirrors = _build_mirror_plan(controller, source, step + round_idx)
        for mirror_idx, curr_source in enumerate(round_mirrors):
            if attempt >= effective_retries:
                break
            if abort_event is not None and abort_event.is_set():
                raise RuntimeError(f"Téléchargement annulé pour l'échéance IFS H+{step:03d}h (arrêt d'urgence)")

            attempt += 1
            tried_sources.append(curr_source)
            try:
                t0 = time.time()
                # Passe 1 : bascule rapide sur un autre miroir sain si 503/timeout ; passes suivantes : retries plus patients
                local_retries = 2 if round_idx == 0 else 3
                local_retry_after = 2 if round_idx == 0 else 4
                client = Client(
                    source=curr_source,
                    model=model,
                    resol="0p25",
                    maximum_retries=local_retries,
                    retry_after=local_retry_after,
                    use_server_retry_after=False
                )
                try:
                    # 1. Paramètres de surface principaux
                    client.retrieve(
                        time=run_time,
                        step=step,
                        stream=sfc_stream,
                        type=sfc_type,
                        param=params,
                        target=tmp_target
                    )
                    # 2. Paramètres de surface déterministes complémentaires (ex: mucape en zone de chevauchement)
                    if sfc_det_params:
                        client.retrieve(
                            time=run_time,
                            step=step,
                            stream="oper",
                            type="fc",
                            param=sfc_det_params,
                            target=tmp_path_det
                        )
                    # 3. Paramètres d'altitude sur niveaux de pression (1 membre déterministe pour court terme)
                    if pl_levels and pl_params:
                        client.retrieve(
                            time=run_time,
                            step=step,
                            stream=pl_stream,
                            type=pl_type,
                            levtype="pl",
                            levelist=pl_levels,
                            param=pl_params,
                            target=tmp_path_pl
                        )
                except Exception as e_primary:
                    # Si l'échéance dépasse l'horizon du run 06z/18z (H+150h..H+204h), récupération automatique sur le run 00z/12z (+6h)
                    # Pour step <= 144h, une erreur 503/réseau doit basculer vers un autre miroir et non régresser sur le run -6h.
                    if base_run is not None and step > 144:
                        step_offset = (run_time - base_run) % 24
                        client.retrieve(
                            time=base_run,
                            step=step + step_offset,
                            stream=sfc_stream,
                            type=sfc_type,
                            param=params,
                            target=tmp_target
                        )
                        _normalize_grib_step(tmp_target, step, run_time)
                        if sfc_det_params:
                            client.retrieve(
                                time=base_run,
                                step=step + step_offset,
                                stream="oper",
                                type="fc",
                                param=sfc_det_params,
                                target=tmp_path_det
                            )
                            _normalize_grib_step(tmp_path_det, step, run_time)
                        if pl_levels and pl_params:
                            client.retrieve(
                                time=base_run,
                                step=step + step_offset,
                                stream=pl_stream,
                                type=pl_type,
                                levtype="pl",
                                levelist=pl_levels,
                                param=pl_params,
                                target=tmp_path_pl
                            )
                            _normalize_grib_step(tmp_path_pl, step, run_time)
                    else:
                        raise e_primary

                # Concaténation binaire des messages GRIB déterministes complémentaires et d'altitude
                for extra_p in (tmp_path_det, tmp_path_pl):
                    if os.path.exists(extra_p):
                        with open(tmp_target, 'ab') as out_f, open(extra_p, 'rb') as in_f:
                            out_f.write(in_f.read())
                        try:
                            os.remove(extra_p)
                        except Exception:
                            pass

                os.replace(tmp_target, tmp_path)
                duration = time.time() - t0
                size_bytes = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
                if controller is not None:
                    controller.record_mirror_success(curr_source)
                return step, size_bytes, duration
            except Exception as e:
                if controller is not None:
                    controller.record_error(curr_source, error=e)
                for cleanup_p in (tmp_target, tmp_path_det, tmp_path_pl):
                    if os.path.exists(cleanup_p):
                        try:
                            os.remove(cleanup_p)
                        except Exception:
                            pass
                errors_by_mirror[curr_source] = str(e)
                logging.getLogger("ifs_downloader").warning(
                    f"[IFS H+{step:03d}h] Tentative {attempt}/{effective_retries} (passe {round_idx + 1}/{total_rounds}) "
                    f"échouée sur '{curr_source}': {e}. Bascule..."
                )
                if attempt < effective_retries:
                    if abort_event is not None and abort_event.is_set():
                        raise RuntimeError(f"Téléchargement annulé pour l'échéance IFS H+{step:03d}h (arrêt d'urgence)")
                    # Pause courte avec jitter lors du changement de miroir, backoff progressif entre deux passes complètes
                    if mirror_idx + 1 < len(round_mirrors):
                        sleep_s = random.uniform(0.3, 1.0)
                    else:
                        sleep_s = 2.5 * (round_idx + 1) + random.uniform(1.0, 3.0)
                    if abort_event is not None:
                        abort_event.wait(timeout=sleep_s)
                    else:
                        time.sleep(sleep_s)

    tried_unique = list(dict.fromkeys(tried_sources))
    errors_summary = " | ".join(f"{m}: {errors_by_mirror[m]}" for m in tried_unique if m in errors_by_mirror)
    raise RuntimeError(
        f"Échec après {attempt} tentatives sur tous les miroirs ({', '.join(tried_unique)}) "
        f"pour l'échéance IFS H+{step:03d}h : {errors_summary}"
    )



def download_ifs_worker(
    output_dir: str,
    run_time: int,
    source: str = "ecmwf",
    threads: int = 10,
    debug: bool = False,
    coordinator: Optional[Any] = None
) -> Dict[str, Any]:
    """Worker function for downloading ECMWF IFS data with multi-threaded step concurrency."""
    logger = logging.getLogger("ifs_downloader")
    start_t = time.time()
    
    base_parameters_ifs = [
        "2t",      # temperature_2m
        "2d",      # dewpoint_2m
        "10u",     # windspeed_10m (U)
        "10v",     # windspeed_10m (V)
        "msl",     # pressure_msl
        "tp",      # total_precipitation
        "sf",      # snowfall
        "tcc",     # total_cloud_cover
    ]

    # Niveaux de pression et paramètres d'altitude pour le diagnostic d'instabilité court terme (t925/t850/t700/t500, w700/w500)
    pl_levels_ifs = [925, 850, 700, 500]
    pl_params_ifs = ["t", "w"]

    output_file_ifs = os.path.join(output_dir, "ifs_medium_term.grib") if coordinator is None else None
    # Buffer temporaire en RAM (/dev/shm prioritaire pour les petits fragments GRIB éphémères)
    if coordinator is not None:
        tmp_dir = str(coordinator.tmp_dir)
    else:
        from src.utils.ram_storage import get_ram_path
        tmp_dir = str(get_ram_path(f"_tmp_ifs_steps_{int(time.time())}"))
    os.makedirs(tmp_dir, exist_ok=True)

    # 0h à 144h par pas de 3h, puis 150h à 204h par pas de 6h (Couverture étendue jusqu'à J+8)
    steps_ifs = list(range(0, 144 + 1, 3)) + list(range(150, 204 + 1, 6))
    n_steps = len(steps_ifs)
    
    mode_label = "STREAMING RAM (Auto-Scale)" if coordinator is not None else "STANDALONE (Auto-Scale)"
    controller = AdaptiveBandwidthController(
        model_label="IFS",
        initial_source=source,
        min_threads=2,
        max_threads=max(16, threads * 2),
        reuse_calibration=False,
        logger=logger
    )
    logger.info(
        f"[IFS] Téléchargement ({mode_label}, auto-scale 2..{controller.max_threads} threads, "
        f"source initiale: '{source}', {n_steps} échéances, run: {run_time:02d}z)..."
    )

    step_files = {}
    completed = 0
    total_bytes = 0
    curr_offset = 0
    step_offsets = []
    next_step_idx = 0

    eff_max_short_hours = max(0, 60 - run_time)
    min_med_step = max(0, 36 - run_time)

    def _get_step_cfg(s: int):
        gust_param = "10fg3" if (93 <= s <= 144) else "10fg"
        p = base_parameters_ifs + [gust_param]
        if s < min_med_step:
            # 1. Court Terme exclusif : Déterministe oper/fc (avec mucape + altitude, 0 membre d'ensemble)
            return p + ["mucape"], pl_levels_ifs, pl_params_ifs, "oper", "fc", "oper", "fc", None
        elif s <= eff_max_short_hours:
            # 2. Chevauchement Court + Moyen : Surface enfo/pf (sans mucape !) + mucape/altitude sur oper/fc déterministe
            return p, pl_levels_ifs, pl_params_ifs, "enfo", "pf", "oper", "fc", ["mucape"]
        else:
            # 3. Moyen Terme exclusif : Surface enfo/pf (sans mucape, ZÉRO altitude)
            return p, None, None, "enfo", "pf", None, None, None

    abort_event = threading.Event()
    with ThreadPoolExecutor(max_workers=controller.max_threads, thread_name_prefix="DownloaderWorker") as executor:
        # 1. Mode STREAMING DIRECT AVEC AUTO-SCALING RÉSEAU ET BACKPRESSURE RAM DYNAMIQUE
        if coordinator is not None:
            pending_futures = {}
            step_idx_cursor = 0
            try:
                while step_idx_cursor < n_steps or pending_futures:
                    target_threads = controller.current_threads
                    max_ram_buffer = controller.get_max_ram_buffer(tmp_dir)
                    while (
                        step_idx_cursor < n_steps
                        and len(pending_futures) < target_threads
                        and coordinator.buffered_count() < max_ram_buffer
                    ):
                        s = steps_ifs[step_idx_cursor]
                        step_idx_cursor += 1
                        s_params, s_pl_lvls, s_pl_pars, sfc_st, sfc_tp, pl_st, pl_tp, det_pars = _get_step_cfg(s)
                        fut = executor.submit(
                            _download_single_step,
                            "ifs",
                            s,
                            run_time,
                            s_params,
                            controller.preferred_source,
                            os.path.join(tmp_dir, f"step_{s:03d}.grib"),
                            DEFAULT_MAX_RETRIES,
                            s_pl_lvls,
                            s_pl_pars,
                            sfc_st,
                            sfc_tp,
                            pl_st or "oper",
                            pl_tp or "fc",
                            det_pars,
                            controller,
                            abort_event
                        )
                        pending_futures[fut] = (s, max(1, len(pending_futures) + 1))
                        target_threads = controller.current_threads

                    if not pending_futures:
                        coordinator.wait_for_buffer_space(max_ram_buffer, timeout=0.3)
                        continue

                    done, _ = wait(pending_futures.keys(), timeout=0.3, return_when=FIRST_COMPLETED)
                    for future in done:
                        _, sub_conc = pending_futures.pop(future)
                        active_conc = max(sub_conc, len(pending_futures) + 1)
                        s_hour, s_bytes, s_dur = future.result()
                        controller.on_step_completed(s_hour, s_bytes, s_dur, active_concurrency=active_conc)
                        sf_path = os.path.join(tmp_dir, f"step_{s_hour:03d}.grib")
                        completed += 1
                        total_bytes += s_bytes
                        mb = s_bytes / (1024 * 1024)
                        logger.info(
                            f"[IFS] [{completed:02d}/{n_steps}] H+{s_hour:03d}h "
                            f"({mb:.1f} MB en {s_dur:.1f}s | ~{controller.ema_bw_mbps:.1f} Mo/s | {controller.current_threads} thr) -> Prêt en RAM"
                        )
                        coordinator.on_step_downloaded(s_hour, sf_path)

                coordinator.on_download_finished()
            except Exception as e:
                abort_event.set()
                for pending_f in pending_futures:
                    pending_f.cancel()
                coordinator.on_download_finished(error=e)
                raise
            elapsed = time.time() - start_t
            file_mb = total_bytes / (1024 * 1024)
            avg_speed = file_mb / max(0.1, elapsed)
            logger.info(
                f"[IFS] Téléchargement streaming terminé en {elapsed:.1f}s "
                f"({file_mb:.1f} MB en RAM, moyenne: {avg_speed:.1f} Mo/s, pic: {controller.peak_bw_mbps:.1f} Mo/s). Zéro fichier SSD."
            )
            return {
                "model": "ifs",
                "source": controller.preferred_source,
                "file": None,
                "steps_count": len(steps_ifs),
                "file_bytes": total_bytes,
                "file_mb": round(file_mb, 2),
                "elapsed_seconds": round(elapsed, 2),
                "avg_mb_per_sec": round(avg_speed, 2),
                "peak_mb_per_sec": round(controller.peak_bw_mbps, 2),
                "final_threads": controller.current_threads
            }

        # 2. Mode LEGACY / STANDALONE : concaténation dans le fichier monolithique avec auto-scaling dynamique
        pending_futures = {}
        step_idx_cursor = 0
        try:
            with open(output_file_ifs, 'wb') as outfile:
                while step_idx_cursor < n_steps or pending_futures:
                    target_threads = controller.current_threads
                    max_ram_buffer = controller.get_max_ram_buffer(tmp_dir)
                    while (
                        step_idx_cursor < n_steps
                        and len(pending_futures) < target_threads
                        and len(step_files) < max_ram_buffer
                    ):
                        s = steps_ifs[step_idx_cursor]
                        step_idx_cursor += 1
                        s_params, s_pl_lvls, s_pl_pars, sfc_st, sfc_tp, pl_st, pl_tp, det_pars = _get_step_cfg(s)
                        fut = executor.submit(
                            _download_single_step,
                            "ifs",
                            s,
                            run_time,
                            s_params,
                            controller.preferred_source,
                            os.path.join(tmp_dir, f"step_{s:03d}.grib"),
                            DEFAULT_MAX_RETRIES,
                            s_pl_lvls,
                            s_pl_pars,
                            sfc_st,
                            sfc_tp,
                            pl_st or "oper",
                            pl_tp or "fc",
                            det_pars,
                            controller,
                            abort_event
                        )
                        pending_futures[fut] = (s, max(1, len(pending_futures) + 1))
                        target_threads = controller.current_threads

                    if not pending_futures:
                        time.sleep(0.1)
                        continue

                    done, _ = wait(pending_futures.keys(), timeout=0.3, return_when=FIRST_COMPLETED)
                    for future in done:
                        _, sub_conc = pending_futures.pop(future)
                        active_conc = max(sub_conc, len(pending_futures) + 1)
                        s_hour, s_bytes, s_dur = future.result()
                        controller.on_step_completed(s_hour, s_bytes, s_dur, active_concurrency=active_conc)
                        step_files[s_hour] = os.path.join(tmp_dir, f"step_{s_hour:03d}.grib")
                        completed += 1
                        total_bytes += s_bytes
                        mb = s_bytes / (1024 * 1024)
                        logger.info(
                            f"[IFS] [{completed:02d}/{n_steps}] H+{s_hour:03d}h "
                            f"({mb:.1f} MB en {s_dur:.1f}s | ~{controller.ema_bw_mbps:.1f} Mo/s | {controller.current_threads} thr)"
                        )

                        # Injection ordonnée en streaming au fil de l'eau et purge immédiate de la RAM
                        while next_step_idx < n_steps and steps_ifs[next_step_idx] in step_files:
                            target_s = steps_ifs[next_step_idx]
                            sf_path = step_files.pop(target_s)
                            sf_size = os.path.getsize(sf_path) if os.path.exists(sf_path) else 0
                            step_offsets.append([target_s, curr_offset, curr_offset + sf_size])
                            curr_offset += sf_size
                            with open(sf_path, 'rb') as infile:
                                while True:
                                    chunk = infile.read(16 * 1024 * 1024)
                                    if not chunk:
                                        break
                                    outfile.write(chunk)
                            try:
                                os.remove(sf_path)
                            except Exception:
                                pass
                            next_step_idx += 1
        except Exception:
            abort_event.set()
            for pending_f in pending_futures:
                pending_f.cancel()
            raise

    try:
        if os.path.exists(tmp_dir):
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass

    # Génération instantanée de l'index sidecar (.idx.json) pour accélérer le parsing
    try:
        from src.IFS.parse_ifs_utils import get_grib_base_time
    except ImportError:
        try:
            from IFS.parse_ifs_utils import get_grib_base_time
        except ImportError:
            get_grib_base_time = None

    base_time_str = "N/A"
    if get_grib_base_time is not None:
        try:
            base_time_str, _ = get_grib_base_time(output_file_ifs)
        except Exception:
            pass

    idx_file = output_file_ifs + ".idx.json"
    try:
        idx_payload = {
            'file_size': curr_offset,
            'base_time': base_time_str,
            'step_offsets': step_offsets
        }
        with open(idx_file + ".tmp", 'w', encoding='utf-8') as f_idx:
            json.dump(idx_payload, f_idx, indent=2)
        os.replace(idx_file + ".tmp", idx_file)
        logger.info(f"[IFS] Index des offsets généré : {idx_file} ({len(step_offsets)} pas indexés)")
    except Exception as e:
        logger.warning(f"[IFS] Impossible d'écrire l'index d'offsets : {e}")

    elapsed = time.time() - start_t
    file_size = os.path.getsize(output_file_ifs) if os.path.exists(output_file_ifs) else 0
    file_mb = file_size / (1024 * 1024)
    avg_speed = file_mb / max(0.1, elapsed)
    logger.info(f"[IFS] Téléchargement terminé en {elapsed:.1f}s ({file_mb:.1f} MB).")
    
    return {
        "model": "ifs",
        "source": source,
        "file": output_file_ifs,
        "steps_count": len(steps_ifs),
        "file_bytes": file_size,
        "file_mb": round(file_mb, 2),
        "elapsed_seconds": round(elapsed, 2),
        "avg_mb_per_sec": round(avg_speed, 2)
    }

def _download_single_step_aifs(
    step: int,
    run_time: int,
    sfc_params: List[str],
    source: str,
    tmp_path: str,
    max_retries: int = DEFAULT_MAX_RETRIES,
    controller: Optional[AdaptiveBandwidthController] = None,
    abort_event: Optional[threading.Event] = None
) -> Tuple[int, int, float]:
    """Télécharge une échéance unique AIFS-ENS avec cache local, bascule multi-miroirs complète (ECMWF/Azure/AWS/Google) et fallback."""
    # 1. Vérification du cache local existant (reprise sur incident)
    if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 50_000:
        return step, os.path.getsize(tmp_path), 0.01

    tmp_path_pl = tmp_path + ".pl"
    tmp_target = tmp_path + ".tmp"
    base_run = 0 if run_time == 6 else (12 if run_time == 18 else None)

    n_mirrors = len(ECMWF_MIRRORS)
    effective_retries = max(int(max_retries), n_mirrors)
    total_rounds = (effective_retries + n_mirrors - 1) // n_mirrors

    attempt = 0
    tried_sources: List[str] = []
    errors_by_mirror: Dict[str, str] = {}

    for round_idx in range(total_rounds):
        round_mirrors = _build_mirror_plan(controller, source, step + round_idx)
        for mirror_idx, curr_source in enumerate(round_mirrors):
            if attempt >= effective_retries:
                break
            if abort_event is not None and abort_event.is_set():
                raise RuntimeError(f"Téléchargement annulé pour l'échéance AIFS H+{step:03d}h (arrêt d'urgence)")

            attempt += 1
            tried_sources.append(curr_source)
            try:
                t0 = time.time()
                local_retries = 2 if round_idx == 0 else 3
                local_retry_after = 2 if round_idx == 0 else 4
                client = Client(
                    source=curr_source,
                    model="aifs-ens",
                    resol="0p25",
                    maximum_retries=local_retries,
                    retry_after=local_retry_after,
                    use_server_retry_after=False
                )
                try:
                    # Paramètres de surface uniquement (100% sol : 2t, 2d, 10u, 10v, msl, tp, tcc)
                    client.retrieve(
                        time=run_time,
                        step=step,
                        type="pf",
                        param=sfc_params,
                        target=tmp_target
                    )
                except Exception as e_primary:
                    # Si AIFS n'est pas produit pour 06z/18z (HTTP 404), récupération automatique sur le run 00z/12z (+6h).
                    # Si l'erreur est une indisponibilité serveur (503/timeout), on bascule d'abord sur un autre miroir.
                    err_primary_str = str(e_primary).lower()
                    is_not_found = ("404" in err_primary_str) or ("not found" in err_primary_str)
                    if base_run is not None and is_not_found:
                        step_offset = (run_time - base_run) % 24
                        client.retrieve(
                            time=base_run,
                            step=step + step_offset,
                            type="pf",
                            param=sfc_params,
                            target=tmp_target
                        )
                        _normalize_grib_step(tmp_target, step, run_time)
                    else:
                        raise e_primary

                os.replace(tmp_target, tmp_path)
                duration = time.time() - t0
                size_bytes = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
                if controller is not None:
                    controller.record_mirror_success(curr_source)
                return step, size_bytes, duration
            except Exception as e:
                if controller is not None:
                    controller.record_error(curr_source, error=e)
                if os.path.exists(tmp_target):
                    try:
                        os.remove(tmp_target)
                    except Exception:
                        pass
                if os.path.exists(tmp_path_pl):
                    try:
                        os.remove(tmp_path_pl)
                    except Exception:
                        pass
                errors_by_mirror[curr_source] = str(e)
                logging.getLogger("aifs_downloader").warning(
                    f"[AIFS H+{step:03d}h] Tentative {attempt}/{effective_retries} (passe {round_idx + 1}/{total_rounds}) "
                    f"échouée sur '{curr_source}': {e}. Bascule..."
                )
                if attempt < effective_retries:
                    if abort_event is not None and abort_event.is_set():
                        raise RuntimeError(f"Téléchargement annulé pour l'échéance AIFS H+{step:03d}h (arrêt d'urgence)")
                    if mirror_idx + 1 < len(round_mirrors):
                        sleep_s = random.uniform(0.3, 1.0)
                    else:
                        sleep_s = 2.5 * (round_idx + 1) + random.uniform(1.0, 3.0)
                    if abort_event is not None:
                        abort_event.wait(timeout=sleep_s)
                    else:
                        time.sleep(sleep_s)

    tried_unique = list(dict.fromkeys(tried_sources))
    errors_summary = " | ".join(f"{m}: {errors_by_mirror[m]}" for m in tried_unique if m in errors_by_mirror)
    raise RuntimeError(
        f"Échec après {attempt} tentatives sur tous les miroirs ({', '.join(tried_unique)}) "
        f"pour l'échéance AIFS H+{step:03d}h : {errors_summary}"
    )


def download_aifs_worker(
    output_dir: str,
    run_time: int,
    source: str = "ecmwf",
    threads: int = 10,
    debug: bool = False,
    coordinator: Optional[Any] = None
) -> Dict[str, Any]:
    """Worker function for downloading AIFS-ENS data (long term) with step-level concurrency."""
    logger = logging.getLogger("aifs_downloader")
    start_t = time.time()
    
    parameters_aifs = [
        "2t",   # 2m temperature
        "2d",   # 2m dewpoint
        "10u",  # 10m u-wind
        "10v",  # 10m v-wind
        "msl",  # mean sea level pressure
        "tp",   # total precipitation
        "tcc",  # total cloud cover (%)
    ]

    output_file_aifs = os.path.join(output_dir, "aifs_ensemble.grib")
    from src.utils.ram_storage import get_ram_path, is_ram_path
    if coordinator is not None and hasattr(coordinator, "tmp_dir"):
        tmp_dir = str(coordinator.tmp_dir)
    else:
        tmp_dir = str(get_ram_path(f"_tmp_aifs_steps_{int(time.time())}"))
    os.makedirs(tmp_dir, exist_ok=True)

    # Calage dynamique exact pour couvrir J+8 à J+14 avec décalage solaire : démarre à -12h de J+8 00:00 UTC (180h relatif à 00z de J0)
    min_aifs_step = max(0, 180 - run_time)
    steps_aifs = list(range(min_aifs_step, 360 + 1, 6))
    n_steps = len(steps_aifs)
    is_ram = is_ram_path(output_dir) or (coordinator is not None)
    dest_desc = f"RAM tmpfs Streaming Direct ({tmp_dir})" if coordinator is not None else (
        f"RAM tmpfs (Zéro écriture SSD) -> {output_file_aifs}" if is_ram else output_file_aifs
    )
    controller = AdaptiveBandwidthController(
        model_label="AIFS",
        initial_source=source,
        min_threads=2,
        max_threads=max(16, threads * 2),
        reuse_calibration=True,
        logger=logger
    )
    logger.info(
        f"[AIFS-ENS] Téléchargement (auto-scale 2..{controller.max_threads} threads, "
        f"source: '{controller.preferred_source}', {n_steps} échéances [H+{min_aifs_step:03d}h..H+360h], "
        f"run: {run_time:02d}z, cible: {dest_desc})..."
    )
    
    step_files = {}
    completed = 0
    total_bytes = 0
    curr_offset = 0
    step_offsets = []
    next_step_idx = 0

    abort_event = threading.Event()
    with ThreadPoolExecutor(max_workers=controller.max_threads, thread_name_prefix="DownloaderWorker") as executor:
        # 1. Mode STREAMING DIRECT AVEC AUTO-SCALING RÉSEAU ET BACKPRESSURE RAM DYNAMIQUE
        if coordinator is not None:
            pending_futures = {}
            step_idx_cursor = 0
            try:
                while step_idx_cursor < n_steps or pending_futures:
                    target_threads = controller.current_threads
                    max_ram_buffer = controller.get_max_ram_buffer(tmp_dir)
                    while (
                        step_idx_cursor < n_steps
                        and len(pending_futures) < target_threads
                        and coordinator.buffered_count() < max_ram_buffer
                    ):
                        s = steps_aifs[step_idx_cursor]
                        step_idx_cursor += 1
                        fut = executor.submit(
                            _download_single_step_aifs,
                            s,
                            run_time,
                            parameters_aifs,
                            controller.preferred_source,
                            os.path.join(tmp_dir, f"step_{s:03d}.grib"),
                            DEFAULT_MAX_RETRIES,
                            controller,
                            abort_event
                        )
                        pending_futures[fut] = (s, max(1, len(pending_futures) + 1))
                        target_threads = controller.current_threads

                    if not pending_futures:
                        coordinator.wait_for_buffer_space(max_ram_buffer, timeout=0.3)
                        continue

                    done, _ = wait(pending_futures.keys(), timeout=0.3, return_when=FIRST_COMPLETED)
                    for future in done:
                        _, sub_conc = pending_futures.pop(future)
                        active_conc = max(sub_conc, len(pending_futures) + 1)
                        s_hour, s_bytes, s_dur = future.result()
                        controller.on_step_completed(s_hour, s_bytes, s_dur, active_concurrency=active_conc)
                        sf_path = os.path.join(tmp_dir, f"step_{s_hour:03d}.grib")
                        completed += 1
                        total_bytes += s_bytes
                        mb = s_bytes / (1024 * 1024)
                        logger.info(
                            f"[AIFS-ENS] [{completed:02d}/{n_steps}] H+{s_hour:03d}h "
                            f"({mb:.1f} MB en {s_dur:.1f}s | ~{controller.ema_bw_mbps:.1f} Mo/s | {controller.current_threads} thr) -> Prêt en RAM"
                        )
                        coordinator.on_step_downloaded(s_hour, sf_path)

                coordinator.on_download_finished()
            except Exception as e:
                abort_event.set()
                for pending_f in pending_futures:
                    pending_f.cancel()
                coordinator.on_download_finished(error=e)
                raise

            elapsed = time.time() - start_t
            file_mb = total_bytes / (1024 * 1024)
            avg_speed = file_mb / max(0.1, elapsed)
            logger.info(
                f"[AIFS-ENS] Téléchargement streaming terminé en {elapsed:.1f}s "
                f"({file_mb:.1f} MB en RAM, moyenne: {avg_speed:.1f} Mo/s, pic: {controller.peak_bw_mbps:.1f} Mo/s). Zéro fichier monolithique."
            )
            return {
                "model": "aifs",
                "source": controller.preferred_source,
                "file": None,
                "steps_count": len(steps_aifs),
                "file_bytes": total_bytes,
                "file_mb": round(file_mb, 2),
                "elapsed_seconds": round(elapsed, 2),
                "avg_mb_per_sec": round(avg_speed, 2),
                "peak_mb_per_sec": round(controller.peak_bw_mbps, 2),
                "final_threads": controller.current_threads
            }

        # 2. Mode LEGACY / STANDALONE : concaténation dans le fichier monolithique avec auto-scaling dynamique
        pending_futures = {}
        step_idx_cursor = 0
        try:
            with open(output_file_aifs, 'wb') as outfile:
                while step_idx_cursor < n_steps or pending_futures:
                    target_threads = controller.current_threads
                    max_ram_buffer = controller.get_max_ram_buffer(tmp_dir)
                    while (
                        step_idx_cursor < n_steps
                        and len(pending_futures) < target_threads
                        and len(step_files) < max_ram_buffer
                    ):
                        s = steps_aifs[step_idx_cursor]
                        step_idx_cursor += 1
                        fut = executor.submit(
                            _download_single_step_aifs,
                            s,
                            run_time,
                            parameters_aifs,
                            controller.preferred_source,
                            os.path.join(tmp_dir, f"step_{s:03d}.grib"),
                            DEFAULT_MAX_RETRIES,
                            controller,
                            abort_event
                        )
                        pending_futures[fut] = (s, max(1, len(pending_futures) + 1))
                        target_threads = controller.current_threads

                    if not pending_futures:
                        time.sleep(0.1)
                        continue

                    done, _ = wait(pending_futures.keys(), timeout=0.3, return_when=FIRST_COMPLETED)
                    for future in done:
                        _, sub_conc = pending_futures.pop(future)
                        active_conc = max(sub_conc, len(pending_futures) + 1)
                        s_hour, s_bytes, s_dur = future.result()
                        controller.on_step_completed(s_hour, s_bytes, s_dur, active_concurrency=active_conc)
                        step_files[s_hour] = os.path.join(tmp_dir, f"step_{s_hour:03d}.grib")
                        completed += 1
                        total_bytes += s_bytes
                        mb = s_bytes / (1024 * 1024)
                        logger.info(
                            f"[AIFS-ENS] [{completed:02d}/{n_steps}] H+{s_hour:03d}h "
                            f"({mb:.1f} MB en {s_dur:.1f}s | ~{controller.ema_bw_mbps:.1f} Mo/s | {controller.current_threads} thr)"
                        )

                        # Injection ordonnée en streaming au fil de l'eau et purge immédiate de la RAM
                        while next_step_idx < n_steps and steps_aifs[next_step_idx] in step_files:
                            target_s = steps_aifs[next_step_idx]
                            sf_path = step_files.pop(target_s)
                            sf_size = os.path.getsize(sf_path) if os.path.exists(sf_path) else 0
                            step_offsets.append([target_s, curr_offset, curr_offset + sf_size])
                            curr_offset += sf_size
                            with open(sf_path, 'rb') as infile:
                                while True:
                                    chunk = infile.read(16 * 1024 * 1024)
                                    if not chunk:
                                        break
                                    outfile.write(chunk)
                            try:
                                os.remove(sf_path)
                            except Exception:
                                pass
                            next_step_idx += 1
        except Exception:
            abort_event.set()
            for pending_f in pending_futures:
                pending_f.cancel()
            raise

    try:
        if os.path.exists(tmp_dir):
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)
    except Exception:
        pass

    # Génération instantanée de l'index sidecar (.idx.json) pour accélérer le parsing
    try:
        from src.IFS.parse_ifs_utils import get_grib_base_time
    except ImportError:
        try:
            from IFS.parse_ifs_utils import get_grib_base_time
        except ImportError:
            get_grib_base_time = None

    base_time_str = "N/A"
    if get_grib_base_time is not None:
        try:
            base_time_str, _ = get_grib_base_time(output_file_aifs)
        except Exception:
            pass

    idx_file = output_file_aifs + ".idx.json"
    try:
        idx_payload = {
            'file_size': curr_offset,
            'base_time': base_time_str,
            'step_offsets': step_offsets
        }
        with open(idx_file, 'w', encoding='utf-8') as f_idx:
            json.dump(idx_payload, f_idx)
    except Exception:
        pass

    elapsed = time.time() - start_t
    file_size = os.path.getsize(output_file_aifs) if os.path.exists(output_file_aifs) else 0
    file_mb = file_size / (1024 * 1024)
    avg_speed = file_mb / max(0.1, elapsed)
    logger.info(f"[AIFS-ENS] Téléchargement terminé en {elapsed:.1f}s ({file_mb:.1f} MB).")
    
    return {
        "model": "aifs",
        "source": source,
        "file": output_file_aifs,
        "steps_count": len(steps_aifs),
        "file_bytes": file_size,
        "file_mb": round(file_mb, 2),
        "elapsed_seconds": round(elapsed, 2),
        "avg_mb_per_sec": round(avg_speed, 2)
    }


def detect_latest_complete_ifs_run(
    source: str = "azure",
    logger=None,
    timeout_per_probe: float = 7.0,
    max_total_sec: float = 20.0,
    fallback_to_schedule: bool = False
) -> Tuple[Optional[int], Optional[str]]:
    """
    Sonde dynamiquement les miroirs ECMWF (priorité aux miroirs Cloud rapides Azure/AWS/Google)
    pour identifier avec certitude le run le plus récent 100% COMPLET et disponible sur les serveurs.
    Protégé par des timeouts réseau stricts (par tentative et global) pour garantir qu'aucun appel
    ne puisse jamais bloquer le démon ou entrer en conflit avec la mise en veille matérielle.
    """
    import socket
    import requests
    from datetime import datetime, timezone, timedelta
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError

    start_ts = time.time()
    now_utc = datetime.now(timezone.utc)

    # 1. 4 derniers runs synoptiques en ignorant ceux initialisés il y a moins de 5h00
    #    (ECMWF publie 06z/18z à H+6h27 et 00z/12z à H+7h34)
    candidate_runs = []
    for d_offset in [0, 1]:
        d = now_utc - timedelta(days=d_offset)
        for h in [18, 12, 6, 0]:
            candidate_dt = datetime(d.year, d.month, d.day, h, 0, 0, tzinfo=timezone.utc)
            if (now_utc - candidate_dt).total_seconds() >= 5 * 3600:
                candidate_runs.append((h, d.strftime("%Y-%m-%d")))

    candidate_runs = candidate_runs[:4]

    head_mirror_urls = {
        "aws": lambda ymd, h, fn: f"https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com/{ymd}/{h:02d}z/ifs/0p25/enfo/{fn}",
        "google": lambda ymd, h, fn: f"https://storage.googleapis.com/ecmwf-open-data/{ymd}/{h:02d}z/ifs/0p25/enfo/{fn}",
        "ecmwf": lambda ymd, h, fn: f"https://data.ecmwf.int/forecasts/{ymd}/{h:02d}z/ifs/0p25/enfo/{fn}",
    }
    head_order = ["aws", "google", "ecmwf"]
    if source in head_mirror_urls:
        head_order = [source] + [m for m in head_order if m != source]

    cloud_mirrors = ["azure", "aws", "google"]
    if source in cloud_mirrors:
        sources_to_try = [source] + [s for s in cloud_mirrors if s != source]
    else:
        sources_to_try = cloud_mirrors + [source]

    # Définition d'un timeout socket par défaut pour se prémunir des demi-connexions zombies
    old_socket_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(timeout_per_probe + 2.0)
    session = requests.Session()

    try:
        for run_h, run_d in candidate_runs:
            if time.time() - start_ts >= max_total_sec:
                break

            ymd = run_d.replace("-", "")
            test_step = 144 if run_h in (6, 18) else 204
            grib_name = f"{ymd}{run_h:02d}0000-{test_step}h-enfo-ef.grib2"
            idx_name = f"{ymd}{run_h:02d}0000-{test_step}h-enfo-ef.index"

            saw_404 = False
            head_timeout = min(3.0, float(timeout_per_probe))

            # Sonde HTTP HEAD directe (< 200ms, 0 téléchargement) sur les miroirs publics directs
            for m_name in head_order:
                if time.time() - start_ts >= max_total_sec:
                    break
                grib_url = head_mirror_urls[m_name](ymd, run_h, grib_name)
                idx_url = head_mirror_urls[m_name](ymd, run_h, idx_name)
                try:
                    resp = session.head(grib_url, timeout=head_timeout, allow_redirects=True)
                    if resp.status_code == 200:
                        cl_str = resp.headers.get("Content-Length")
                        try:
                            content_len = int(cl_str) if cl_str is not None else 0
                        except ValueError:
                            content_len = 0

                        if content_len > 10_000_000:
                            if logger:
                                logger.info(
                                    f"Dernier run ECMWF IFS 100% COMPLET validé (HEAD '{m_name}', "
                                    f"{content_len / (1024 * 1024):.1f} Mo) : {run_h:02d}z ({run_d})"
                                )
                            return run_h, run_d

                        idx_resp = session.head(idx_url, timeout=head_timeout, allow_redirects=True)
                        if idx_resp.status_code == 200:
                            if logger:
                                logger.info(
                                    f"Dernier run ECMWF IFS 100% COMPLET validé (HEAD '{m_name}' .index) : "
                                    f"{run_h:02d}z ({run_d})"
                                )
                            return run_h, run_d
                    elif resp.status_code == 404:
                        saw_404 = True
                        if logger:
                            logger.debug(f"Sonde HEAD IFS {run_h:02d}z ({run_d}) sur '{m_name}' : HTTP 404")
                    else:
                        if logger:
                            logger.debug(f"Sonde HEAD IFS {run_h:02d}z ({run_d}) sur '{m_name}' : HTTP {resp.status_code}")
                except Exception as ex_head:
                    if logger:
                        logger.debug(f"Sonde HEAD IFS {run_h:02d}z ({run_d}) sur '{m_name}' : erreur réseau ({ex_head})")

            # Si les miroirs ont répondu HTTP 404, ce run n'est pas encore publié -> candidat suivant
            if saw_404:
                continue

            # Fallback Client.retrieve (1 seul membre cf) uniquement si toutes les requêtes HEAD ont échoué sur erreur réseau
            from src.utils.ram_storage import get_ram_path

            for s_src in sources_to_try:
                if time.time() - start_ts >= max_total_sec:
                    break

                test_file = str(get_ram_path(f"_probe_ifs_{os.getpid()}_{s_src}_{run_d}_{run_h:02d}_{test_step}.grib"))

                def _fetch_sample(src=s_src, dt=run_d, hr=run_h, st=test_step, tf=test_file):
                    client = Client(
                        source=src,
                        model="ifs",
                        resol="0p25",
                        maximum_retries=1,
                        retry_after=1,
                        use_server_retry_after=False
                    )
                    client.retrieve(
                        date=dt,
                        time=hr,
                        step=st,
                        type="cf",
                        param=["2t"],
                        target=tf
                    )
                    return os.path.exists(tf) and os.path.getsize(tf) > 1000

                executor = ThreadPoolExecutor(max_workers=1)
                try:
                    future = executor.submit(_fetch_sample)
                    success = future.result(timeout=timeout_per_probe)

                    if success:
                        try:
                            if os.path.exists(test_file):
                                os.remove(test_file)
                        except Exception:
                            pass
                        if logger:
                            logger.info(f"Dernier run ECMWF IFS 100% COMPLET validé sur '{s_src}' : {run_h:02d}z ({run_d})")
                        return run_h, run_d
                except (FutureTimeoutError, TimeoutError):
                    if logger:
                        logger.debug(f"Sonde IFS {run_h:02d}z sur '{s_src}' : délai dépassé ({timeout_per_probe}s)")
                except Exception as ex_probe:
                    if logger:
                        logger.debug(f"Sonde IFS {run_h:02d}z sur '{s_src}' : indisponible ({ex_probe})")
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)
                    if os.path.exists(test_file):
                        try:
                            os.remove(test_file)
                        except Exception:
                            pass
    finally:
        session.close()
        socket.setdefaulttimeout(old_socket_timeout)

    if not fallback_to_schedule:
        if logger:
            logger.debug(f"Aucun run ECMWF validé sur les miroirs dans la fenêtre de {max_total_sec}s.")
        return None, None

    # Fallback horloge si explicitement autorisé (ex: mode CLI interactif forcé)
    utc_hm = (now_utc.hour, now_utc.minute)
    if utc_hm >= (19, 38):
        run_h = 12
        run_d = now_utc.strftime("%Y-%m-%d")
    elif utc_hm >= (12, 32):
        run_h = 6
        run_d = now_utc.strftime("%Y-%m-%d")
    elif utc_hm >= (7, 38):
        run_h = 0
        run_d = now_utc.strftime("%Y-%m-%d")
    elif utc_hm >= (0, 32):
        run_h = 18
        run_d = (now_utc - timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        run_h = 12
        run_d = (now_utc - timedelta(days=1)).strftime("%Y-%m-%d")

    if logger:
        logger.info(f"Horloge UTC : {now_utc.strftime('%Y-%m-%d %H:%M')}Z | Run ECMWF par défaut : {run_h:02d}z ({run_d})")

    return run_h, run_d


def main():
    parser = argparse.ArgumentParser(description="Download ECMWF Open Data (IFS & AIFS-ENS) concurrently for TheMeteo.")
    parser.add_argument("--output-dir", type=str, default="data", help="Directory to save GRIB files (default: data).")
    parser.add_argument("--time", type=int, default=None, choices=[0, 6, 12, 18], help="Model run time in UTC (0, 6, 12, 18). Si omis, sélectionne automatiquement le dernier run complet (00z ou 12z).")
    parser.add_argument("--source", type=str, default="ecmwf", choices=["azure", "aws", "google", "ecmwf"],
                        help="Source / Miroir cloud (défaut : 'ecmwf' - Data Center Bologne).")
    parser.add_argument("--threads", type=int, default=10, help="Nombre de threads parallèles par modèle (défaut : 10).")
    parser.add_argument("--no-ifs", action="store_true", help="Disable IFS download.")
    parser.add_argument("--no-aifs", action="store_true", help="Disable AIFS-ENS download.")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging.")
    args = parser.parse_args()

    setup_logger(args.debug)
    logger = logging.getLogger("ecmwf_downloader")
    
    total_start = time.time()

    try:
        os.makedirs(args.output_dir, exist_ok=True)

        eff_run_time = args.time
        if eff_run_time is None:
            eff_run_time, run_date_str = detect_latest_complete_ifs_run(source=args.source, logger=logger)
        
        tasks = []
        if not args.no_ifs:
            tasks.append(("ifs", download_ifs_worker))
        if not args.no_aifs:
            tasks.append(("aifs", download_aifs_worker))

        if not tasks:
            logger.warning("Both IFS and AIFS downloads disabled by arguments. Nothing to do.")
            sys.exit(0)

        logger.info(f"Launching concurrent download ({args.threads} threads/modèle, source: '{args.source}') for {len(tasks)} model(s): {[t[0] for t in tasks]} (run: {eff_run_time:02d}z)...")

        results = {}
        errors = {}

        # Parallel execution of IFS and AIFS downloads
        with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
            future_to_model = {
                executor.submit(func, args.output_dir, eff_run_time, args.source, args.threads, args.debug): model_name
                for model_name, func in tasks
            }

            for future in as_completed(future_to_model):
                model_name = future_to_model[future]
                try:
                    res = future.result()
                    results[model_name] = res
                except Exception as ex:
                    logger.error(f"Failed download for {model_name}: {ex}")
                    errors[model_name] = {
                        "error_type": type(ex).__name__,
                        "message": str(ex),
                        "traceback": traceback.format_exc()
                    }

        total_elapsed = time.time() - total_start
        total_bytes = sum(r.get("file_bytes", 0) for r in results.values())
        total_mb = total_bytes / (1024 * 1024)

        if errors and not results:
            logger.error("All requested ECMWF downloads failed.")
            sys.exit(1)

        logger.info(f"=== ECMWF DOWNLOAD FINISHED : {total_elapsed:.1f}s ({total_mb:.1f} MB) ===")
        sys.exit(0 if not errors else 1)

    except Exception as e:
        logger.error(f"Critical error during ECMWF download: {e}\n{traceback.format_exc()}")
        sys.exit(1)

if __name__ == "__main__":
    main()
