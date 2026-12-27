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

try:
    from src.utils.rounding import round_half_up_int
except ImportError:
    from utils.rounding import round_half_up_int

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
import requests
from requests.adapters import HTTPAdapter


# Liste complète des miroirs ECMWF Open Data supportés par ecmwf-opendata
# Ordre optimisé : miroirs publics directs haute vitesse en tête, Azure en fallback SAS complet
ECMWF_MIRRORS: List[str] = ["google", "ecmwf", "aws", "azure"]
# Miroirs supportant le téléchargement HTTP Range direct via .index (sans jeton SAS)
DIRECT_MIRROR_BASES: Dict[str, str] = {
    "google": "https://storage.googleapis.com/ecmwf-open-data",
    "ecmwf": "https://data.ecmwf.int/forecasts",
    "aws": "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
}
FAST_STRIPED_MIRRORS: Tuple[str, ...] = ("google", "ecmwf", "aws")

# Par défaut : 2 cycles complets sur l'ensemble des 4 miroirs (8 tentatives) avant abandon
DEFAULT_MIRROR_ROUNDS: int = 2
DEFAULT_MAX_RETRIES: int = len(ECMWF_MIRRORS) * DEFAULT_MIRROR_ROUNDS

# Paramètres de fusion (coalescing) des plages HTTP Range :
# Regroupe les messages GRIB contigus ou séparés par <= 256 Ko en blocs de <= 16 Mo
# afin de réduire drastiquement le nombre de requêtes HTTP tout en ne gardant que les octets exacts.
RANGE_COALESCE_GAP_BYTES: int = 256 * 1024
RANGE_COALESCE_MAX_SPAN_BYTES: int = 16 * 1024 * 1024

# Sessions HTTP Keep-Alive persistantes par miroir (évite les handshakes TLS répétés)
_MIRROR_SESSIONS_LOCK = threading.Lock()
_MIRROR_SESSIONS: Dict[str, requests.Session] = {}

# Cache de résolution de la date YYYYMMDD du run par (model, run_time, eff_stream)
_RUN_YMD_CACHE_LOCK = threading.Lock()
_RUN_YMD_CACHE: Dict[Tuple[str, int, str], Tuple[str, float]] = {}


def _get_mirror_session(mirror: str) -> requests.Session:
    """Retourne une session requests.Session Keep-Alive thread-safe avec grand pool de connexions."""
    with _MIRROR_SESSIONS_LOCK:
        sess = _MIRROR_SESSIONS.get(mirror)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=128, pool_maxsize=128, max_retries=0)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update({
                "User-Agent": "TheMeteoBackend/2.0 (ECMWF-OpenData-DirectRange)",
                "Accept-Encoding": "identity",
            })
            _MIRROR_SESSIONS[mirror] = sess
        return sess


def _build_direct_grib_base_url(
    mirror: str,
    model: str,
    ymd: str,
    run_time: int,
    stream: str,
    step: int
) -> Optional[str]:
    """Construit l'URL de base (sans extension .index / .grib2) sur un miroir public direct."""
    base = DIRECT_MIRROR_BASES.get(mirror)
    if not base:
        return None
    if model == "aifs-ens":
        eff_stream = "enfo"
        file_type = "pf"
        model_path = "aifs-ens"
    else:
        model_path = "ifs"
        if stream == "oper":
            # Sur ECMWF Open Data, les runs 06z et 18z déterministes utilisent le stream 'scda'
            eff_stream = "scda" if run_time in (6, 18) else "oper"
            file_type = "fc"
        else:
            eff_stream = "enfo"
            file_type = "ef"
    return f"{base}/{ymd}/{run_time:02d}z/{model_path}/0p25/{eff_stream}/{ymd}{run_time:02d}0000-{step}h-{eff_stream}-{file_type}"


def _resolve_run_ymd(
    model: str,
    run_time: int,
    stream: str,
    probe_step: int,
    preferred_mirrors: Optional[List[str]] = None
) -> Optional[str]:
    """
    Résout et met en cache (15 min) la date YYYYMMDD exacte correspondant à `run_time`
    (aujourd'hui UTC ou hier UTC si le run du jour n'est pas encore publié).
    """
    eff_stream = "enfo" if (model == "aifs-ens" or stream != "oper") else ("scda" if run_time in (6, 18) else "oper")
    cache_key = (model, run_time, eff_stream)
    now = time.time()
    with _RUN_YMD_CACHE_LOCK:
        cached = _RUN_YMD_CACHE.get(cache_key)
        if cached and (now - cached[1]) < 900.0:
            return cached[0]

    now_utc = datetime.now(timezone.utc)
    candidate_ymds = [
        now_utc.strftime("%Y%m%d"),
        (now_utc - timedelta(days=1)).strftime("%Y%m%d"),
    ]
    mirrors_to_probe = [m for m in (preferred_mirrors or list(FAST_STRIPED_MIRRORS)) if m in DIRECT_MIRROR_BASES]
    if not mirrors_to_probe:
        mirrors_to_probe = list(FAST_STRIPED_MIRRORS)

    for ymd in candidate_ymds:
        for m in mirrors_to_probe:
            url_base = _build_direct_grib_base_url(m, model, ymd, run_time, stream, probe_step)
            if not url_base:
                continue
            try:
                sess = _get_mirror_session(m)
                resp = sess.head(url_base + ".index", timeout=(4.0, 6.0), allow_redirects=True)
                if resp.status_code == 200:
                    with _RUN_YMD_CACHE_LOCK:
                        _RUN_YMD_CACHE[cache_key] = (ymd, time.time())
                    return ymd
                if resp.status_code == 404:
                    # 404 confirmé pour cette date -> tester la date précédente
                    break
            except Exception:
                continue
    return None


def _coalesce_grib_ranges(
    ranges: List[Tuple[int, int]],
    gap_bytes: int = RANGE_COALESCE_GAP_BYTES,
    max_span_bytes: int = RANGE_COALESCE_MAX_SPAN_BYTES
) -> List[Tuple[int, int, List[Tuple[int, int]]]]:
    """
    Trie les couples (offset, length) et fusionne les messages contigus ou proches (<= gap_bytes)
    en blocs continus de taille bornée (<= max_span_bytes).
    Retourne une liste de (span_start, span_end, [(rel_offset, msg_len), ...]).
    """
    if not ranges:
        return []
    sorted_r = sorted(set(ranges), key=lambda x: x[0])
    spans: List[Tuple[int, int, List[Tuple[int, int]]]] = []

    cur_start, cur_len = sorted_r[0]
    cur_end = cur_start + cur_len
    cur_msgs: List[Tuple[int, int]] = [(0, cur_len)]

    for off, length in sorted_r[1:]:
        end = off + length
        if off <= cur_end:
            if end > cur_end:
                cur_end = end
            cur_msgs.append((off - cur_start, length))
        elif (off - cur_end) <= gap_bytes and (end - cur_start) <= max_span_bytes:
            cur_msgs.append((off - cur_start, length))
            cur_end = end
        else:
            spans.append((cur_start, cur_end, cur_msgs))
            cur_start = off
            cur_end = end
            cur_msgs = [(0, length)]

    spans.append((cur_start, cur_end, cur_msgs))
    return spans


def _fast_download_grib_subset(
    mirror: str,
    model: str,
    ymd: str,
    run_time: int,
    step: int,
    stream: str,
    req_type: str,
    params: List[str],
    target_path: str,
    levtype: Optional[str] = None,
    levelist: Optional[List[int]] = None,
    abort_event: Optional[threading.Event] = None
) -> int:
    """
    Télécharge directement un sous-ensemble GRIB2 depuis un miroir public (Google / ECMWF / AWS) :
      1. Lit le fichier .index (JSON Lines) via session Keep-Alive.
      2. Filtre exactement les messages GRIB demandés (param, type, levtype, levelist).
      3. Fusionne les plages proches (coalescing <= 128 Ko, blocs <= 12 Mo).
      4. Télécharge les blocs en parallèle avec requêtes HTTP Range unitaires (zéro 429 Max ranges !).
      5. Extrait et écrit STRICTEMENT les octets des messages GRIB demandés (0 octet superflu).
    """
    url_base = _build_direct_grib_base_url(mirror, model, ymd, run_time, stream, step)
    if not url_base:
        raise ValueError(f"Miroir '{mirror}' non supporté en mode Range direct")

    if abort_event is not None and abort_event.is_set():
        raise RuntimeError("Téléchargement annulé (abort_event)")

    sess = _get_mirror_session(mirror)
    idx_url = url_base + ".index"
    grib_url = url_base + ".grib2"

    idx_resp = sess.get(idx_url, timeout=(6.0, 15.0))
    idx_resp.raise_for_status()

    param_set = set(params)
    level_set = {str(lv) for lv in levelist} if levelist else None
    matched_ranges: List[Tuple[int, int]] = []

    for raw_line in idx_resp.text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("param") not in param_set:
            continue
        if rec.get("type") != req_type:
            continue
        if levtype == "pl":
            if rec.get("levtype") != "pl":
                continue
            if level_set is not None and str(rec.get("levelist")) not in level_set:
                continue
        else:
            if rec.get("levtype") == "pl":
                continue
        off = rec.get("_offset")
        length = rec.get("_length")
        if off is not None and length is not None and int(length) > 0:
            matched_ranges.append((int(off), int(length)))

    if not matched_ranges:
        raise RuntimeError(f"Aucun message GRIB trouvé dans {idx_url} pour params={params}, type={req_type}")
    if req_type == "pf" and len(matched_ranges) < 50:
        raise RuntimeError(
            f"Index incomplet dans {idx_url} : seulement {len(matched_ranges)} messages pf trouvés (attendu >= 50)"
        )

    spans = _coalesce_grib_ranges(matched_ranges)

    def _fetch_one_span(span_idx: int, span_start: int, span_end: int, msgs: List[Tuple[int, int]]) -> Tuple[int, bytes]:
        if abort_event is not None and abort_event.is_set():
            raise RuntimeError("Téléchargement annulé (abort_event)")
        expected_len = span_end - span_start
        headers = {"Range": f"bytes={span_start}-{span_end - 1}"}
        resp = sess.get(grib_url, headers=headers, timeout=(8.0, 30.0))
        if resp.status_code not in (200, 206):
            resp.raise_for_status()
        data = resp.content
        if resp.status_code == 206:
            if len(data) != expected_len:
                raise IOError(
                    f"Longueur Range inattendue sur {mirror} ({len(data)} != {expected_len}) pour {grib_url}"
                )
            base_buf = data
        else:
            if len(data) < span_end:
                raise IOError(f"Réponse 200 tronquée sur {mirror} ({len(data)} < {span_end})")
            base_buf = data[span_start:span_end]

        if len(msgs) == 1 and msgs[0][0] == 0 and msgs[0][1] == expected_len:
            return span_idx, base_buf

        mv = memoryview(base_buf)
        parts = [mv[rel_off:rel_off + msg_len] for rel_off, msg_len in msgs]
        return span_idx, b"".join(parts)

    intra_workers = min(2 if mirror == "aws" else 4, len(spans))
    ordered_chunks: List[Optional[bytes]] = [None] * len(spans)

    if intra_workers <= 1:
        for idx_i, (s_start, s_end, s_msgs) in enumerate(spans):
            _, chunk_bytes = _fetch_one_span(idx_i, s_start, s_end, s_msgs)
            ordered_chunks[idx_i] = chunk_bytes
    else:
        with ThreadPoolExecutor(max_workers=intra_workers, thread_name_prefix="RangeFetch") as span_pool:
            futs = [
                span_pool.submit(_fetch_one_span, idx_i, s_start, s_end, s_msgs)
                for idx_i, (s_start, s_end, s_msgs) in enumerate(spans)
            ]
            try:
                for fut in as_completed(futs):
                    idx_i, chunk_bytes = fut.result()
                    ordered_chunks[idx_i] = chunk_bytes
            except Exception:
                for f_cancel in futs:
                    f_cancel.cancel()
                raise

    total_written = 0
    with open(target_path, "wb") as out_f:
        for chunk_bytes in ordered_chunks:
            if chunk_bytes:
                out_f.write(chunk_bytes)
                total_written += len(chunk_bytes)

    return total_written


def _client_retrieve_chunked(
    client: Client,
    curr_source: str,
    target_path: str,
    params: List[str],
    req_type: str,
    **retrieve_kwargs
):
    """
    Wrapper autour de client.retrieve() qui évite l'erreur ECMWF
    'HTTP 429 Max ranges allowed exceeded (129)' en découpant les requêtes d'ensemble 'pf'
    sur le miroir 'ecmwf' en lots de 2 paramètres max (2 x 50 = 100 messages <= 129).
    """
    if curr_source == "ecmwf" and req_type == "pf" and len(params) > 2:
        chunk_size = 2
        part_files: List[str] = []
        try:
            for c_idx in range(0, len(params), chunk_size):
                sub_params = params[c_idx:c_idx + chunk_size]
                part_path = f"{target_path}.p{c_idx}"
                part_files.append(part_path)
                client.retrieve(
                    type=req_type,
                    param=sub_params,
                    target=part_path,
                    **retrieve_kwargs
                )
            with open(target_path, "wb") as out_f:
                for p_path in part_files:
                    if os.path.exists(p_path):
                        with open(p_path, "rb") as in_f:
                            shutil.copyfileobj(in_f, out_f, length=4 * 1024 * 1024)
        finally:
            for p_path in part_files:
                if os.path.exists(p_path):
                    try:
                        os.remove(p_path)
                    except Exception:
                        pass
    else:
        client.retrieve(
            type=req_type,
            param=params,
            target=target_path,
            **retrieve_kwargs
        )


# État global de calibration partagé entre IFS et AIFS au sein d'un même cycle d'exécution
_GLOBAL_CALIBRATED_STATE: Dict[str, Any] = {
    "calibrated": False,
    "optimal_threads": 12,
    "peak_bw_mbps": 0.0,
    "preferred_source": None,
    "timestamp": 0.0,
}


class AdaptiveBandwidthController:
    """
    Contrôleur dynamique de bande passante et de concurrence multi-miroirs pour ECMWF (IFS / AIFS).
    Découvre automatiquement la capacité réelle de la ligne (jusqu'à 800 Mbps+ / 100 Mo/s) et répartit
    activement la charge en parallèle sur tous les miroirs rapides sains (Google, ECMWF, AWS) :
      1. Phase A (1 flux dédié sur la 1re échéance) : mesure le débit unitaire de référence R_1 (Mo/s)
         tout en livrant le 1er pas au parser en un temps minimal.
      2. Phase B (Salve de 4 flux parallèles multi-miroirs) : mesure le débit agrégé R_4 (Mo/s) et le gain
         G = R_4 / R_1 pour calibrer rapidement la concurrence initiale.
      3. Phase C (Régulation continue type TCP BBR / AIMD multi-miroirs) :
         - Sonde la pente de débit (RAMP_UP : +2/+3 threads) tant que le débit agrégé progresse (> +4%)
         - Verrouille le palier optimal (CRUISE) uniquement lorsque la ligne sature réellement
         - Ré-étalonne proprement lors du passage des petits fichiers déterministes (< 20 Mo)
           aux gros fichiers d'ensemble 50 membres (~213 Mo dès H+036) en ignorant les échantillons périmés
         - Isole un miroir en erreur (cooldown individuel) sans effondrer la concurrence globale grâce au
           striping multi-miroirs et à un debounce strict sur les réductions de threads.
    """

    def __init__(
        self,
        model_label: str = "IFS",
        initial_source: str = "ecmwf",
        min_threads: int = 2,
        max_threads: int = 24,
        reuse_calibration: bool = False,
        logger: Optional[logging.Logger] = None
    ):
        self.model_label = model_label
        self.preferred_source = initial_source
        self.min_threads = max(2, min_threads)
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
            self._precalibrated_threads = max(8, int(_GLOBAL_CALIBRATED_STATE.get("optimal_threads", 12)))
            self.ema_bw_mbps = float(_GLOBAL_CALIBRATED_STATE.get("peak_bw_mbps", 0.0))
            if _GLOBAL_CALIBRATED_STATE.get("preferred_source"):
                self.preferred_source = _GLOBAL_CALIBRATED_STATE["preferred_source"]
        else:
            self.phase = "PHASE_A_SINGLE"
            self.current_threads = 1
            self._precalibrated_threads = 12
            self.ema_bw_mbps = 0.0

        self.mode = "RAMP_UP"
        self.r1_mbps: Optional[float] = None
        self.r4_mbps: Optional[float] = None
        self.phase_b_start_ts: float = 0.0
        self.phase_b_samples: List[Tuple[float, float]] = []

        self.current_regime: Optional[str] = None
        self.regime_start_ts: float = now
        self.epoch_start_ts: float = now
        self.epoch_samples: List[Tuple[float, float, int]] = []
        self.epoch_errors: int = 0
        self.prev_epoch_bw: Optional[float] = None
        self.prev_epoch_threads: int = self.current_threads
        self.best_regime_bw: float = 0.0
        self.best_regime_threads: int = 8
        self.peak_bw_mbps: float = self.ema_bw_mbps
        self.cruise_epochs: int = 0
        self.ceiling_announced: bool = False
        self.mirror_failures: Dict[str, int] = {}
        self.mirror_cooldown_until: Dict[str, float] = {}
        self.mirror_ewma_mbps: Dict[str, float] = {}
        self.last_mirror_by_step: Dict[int, str] = {}
        self._mirror_rr_counter: int = 0
        self._last_throttle_ts: float = 0.0

    def on_backpressure_pause(self):
        """Réinitialise le chronomètre d'époque pendant une pause RAM backpressure afin de ne pas fausser wall_agg_bw."""
        with self._lock:
            self.epoch_start_ts = time.time()
            self.epoch_samples.clear()

    def _emit_terminal(self, msg: str):
        self.logger.info(msg)
        try:
            print(f"  {msg}", file=sys.__stdout__, flush=True)
        except Exception:
            pass

    def get_max_ram_buffer(self, tmp_dir: str) -> int:
        """Calcule dynamiquement la taille du tampon RAM (tmpfs) autorisé selon la taille réelle des étapes."""
        try:
            usage = shutil.disk_usage(tmp_dir)
            free_gb = usage.free / (1024 ** 3)
            # Garde 4.5 Go de marge de sécurité dans tmpfs pour les memmaps et tableaux de parsing
            usable_gb = max(0.0, free_gb - 4.5)
            # Taille réelle : ~220 Mo par étape ENS (enfo/pf 50 membres), ~20 Mo en déterministe
            step_mb = 220.0 if self.current_regime == "ENS_LARGE" else 20.0
            max_steps = int((usable_gb * 0.45 * 1024.0) / step_mb)
            if free_gb < 5.5:
                return max(4, min(8, max_steps))
            return max(6, min(24, max(self.current_threads, max_steps)))
        except Exception:
            return max(8, min(18, self.current_threads + 2))

    def get_ordered_mirrors(self, fallback_source: str = "ecmwf", step_seed: int = 0) -> List[str]:
        """
        Retourne TOUJOURS l'ensemble complet des 4 miroirs ECMWF (google, ecmwf, aws, azure)
        avec routage multi-miroirs pondéré par le débit réel mesuré :
          1. Parmi les miroirs rapides sains, identifie ceux dont le débit >= 40% du meilleur miroir
             et pondère la rotation round-robin proportionnellement à leur débit EWMA.
          2. Relègue les miroirs nettement plus lents (< 40% du meilleur) en fallback secondaire
             (avec 1 sonde ponctuelle toutes les 20 requêtes pour détecter un rétablissement).
          3. Place les miroirs en cooldown en fin de liste (triés par fin de cooldown la plus proche).
        """
        with self._lock:
            now = time.time()
            healthy_fast_clean: List[str] = []
            healthy_other: List[Tuple[int, float, str]] = []
            cooling: List[Tuple[float, int, str]] = []

            for m in ECMWF_MIRRORS:
                cd_until = self.mirror_cooldown_until.get(m, 0.0)
                fails = self.mirror_failures.get(m, 0)
                if cd_until > now:
                    cooling.append((cd_until, fails, m))
                elif m in FAST_STRIPED_MIRRORS and fails == 0:
                    healthy_fast_clean.append(m)
                else:
                    tier_penalty = fails + (1 if m == "azure" else 0)
                    rate = self.mirror_ewma_mbps.get(m, 0.0)
                    healthy_other.append((tier_penalty, -rate, m))

            ordered: List[str] = []
            if healthy_fast_clean:
                measured = {m: self.mirror_ewma_mbps[m] for m in healthy_fast_clean if m in self.mirror_ewma_mbps}
                fast_active = list(healthy_fast_clean)
                slow_mirrors: List[str] = []
                probe_slow_now = (self._mirror_rr_counter % 20 == 19)

                if len(measured) >= 2:
                    best_rate = max(measured.values())
                    threshold = best_rate * 0.40
                    fast_active = [m for m in healthy_fast_clean if m not in measured or measured[m] >= threshold]
                    slow_mirrors = [m for m in healthy_fast_clean if m in measured and measured[m] < threshold]

                if not fast_active:
                    fast_active = list(healthy_fast_clean)
                    slow_mirrors = []

                active_measured = [measured[m] for m in fast_active if m in measured]
                min_rate = max(0.5, min(active_measured)) if active_measured else 1.0

                ring: List[str] = []
                for m in fast_active:
                    if m not in measured:
                        weight = 1
                    else:
                        weight = max(1, min(4, round_half_up_int(measured[m] / min_rate)))
                    ring.extend([m] * weight)

                rot = self._mirror_rr_counter % len(ring)
                self._mirror_rr_counter += 1
                rotated_ring = ring[rot:] + ring[:rot]

                if probe_slow_now and slow_mirrors:
                    for sm in slow_mirrors:
                        if sm not in ordered:
                            ordered.append(sm)

                for m in rotated_ring:
                    if m not in ordered:
                        ordered.append(m)

                for sm in sorted(slow_mirrors, key=lambda x: -measured.get(x, 0.0)):
                    if sm not in ordered:
                        ordered.append(sm)

            if healthy_other:
                healthy_other.sort(key=lambda x: (x[0], x[1]))
                for _, _, m in healthy_other:
                    if m not in ordered:
                        ordered.append(m)

            cooling.sort(key=lambda x: (x[0], x[1]))
            for _, _, m in cooling:
                if m not in ordered:
                    ordered.append(m)

            for m in ECMWF_MIRRORS:
                if m not in ordered:
                    ordered.append(m)
            return ordered

    def record_error(self, failed_source: Optional[str] = None, error: Optional[Exception] = None):
        """
        Enregistre une erreur réseau sur un miroir et le place en cooldown individuel.
        Protégé contre l'effondrement en cascade :
          - Les erreurs de protocole/404 ('max ranges', '404') ne réduisent JAMAIS les threads globaux.
          - Si au moins 2 miroirs rapides restent sains, le striping absorbe l'erreur sans brider les threads.
          - Debounce strict de 3.0s entre deux réductions de threads pour absorber les rafales simultanées.
        """
        with self._lock:
            now = time.time()
            err_str = str(error or "").lower()
            is_not_found = ("404" in err_str) or ("not found" in err_str)
            is_protocol_limit = ("max ranges" in err_str)

            if failed_source and not is_not_found:
                fails = self.mirror_failures.get(failed_source, 0) + 1
                self.mirror_failures[failed_source] = fails
                is_rate_limit = (
                    "503" in err_str
                    or "429" in err_str
                    or "service unavailable" in err_str
                    or "slowdown" in err_str
                    or "slow down" in err_str
                )
                base_cd = 25.0 if is_rate_limit else 12.0
                cooldown_sec = min(90.0, base_cd * min(fails, 4))
                self.mirror_cooldown_until[failed_source] = max(
                    self.mirror_cooldown_until.get(failed_source, 0.0),
                    now + cooldown_sec
                )

            if is_not_found or is_protocol_limit:
                return

            healthy_fast = sum(
                1 for m in FAST_STRIPED_MIRRORS
                if self.mirror_cooldown_until.get(m, 0.0) <= now
            )
            if healthy_fast >= 2:
                return

            self.epoch_errors += 1
            if (
                self.phase == "PHASE_C_CONTINUOUS"
                and self.current_threads > self.min_threads
                and (now - self._last_throttle_ts) >= 3.0
            ):
                old_t = self.current_threads
                self.current_threads = max(self.min_threads, min(old_t - 1, int(old_t * 0.80)))
                self._last_throttle_ts = now
                self.mode = "CRUISE"
                self.cruise_epochs = 0
                if self.current_threads != old_t:
                    self.logger.warning(
                        f"⚠️ [Auto-Scale {self.model_label}] Saturation multi-miroirs (dernier: '{failed_source}') -> "
                        f"Réduction maîtrisée des threads : {old_t} -> {self.current_threads}"
                    )

    def record_mirror_success(
        self,
        used_source: str,
        mb: float = 0.0,
        duration: float = 0.0,
        step: Optional[int] = None
    ):
        """Réinitialise les erreurs du miroir sain et suit son débit unitaire EWMA."""
        with self._lock:
            self.mirror_failures[used_source] = 0
            self.mirror_cooldown_until.pop(used_source, None)
            if step is not None:
                self.last_mirror_by_step[step] = used_source
            if mb > 0.5 and duration > 0.05:
                rate = mb / duration
                prev = self.mirror_ewma_mbps.get(used_source)
                self.mirror_ewma_mbps[used_source] = rate if prev is None else (0.5 * rate + 0.5 * prev)
            if used_source != self.preferred_source and used_source in FAST_STRIPED_MIRRORS:
                primary_fails = self.mirror_failures.get(self.preferred_source, 0)
                primary_cooling = self.mirror_cooldown_until.get(self.preferred_source, 0.0) > time.time()
                if primary_fails >= 2 or primary_cooling:
                    old_src = self.preferred_source
                    self.preferred_source = used_source
                    _GLOBAL_CALIBRATED_STATE["preferred_source"] = used_source
                    self._emit_terminal(
                        f"🔄 [Auto-Scale {self.model_label}] Miroir primaire actualisé : "
                        f"'{old_src}' -> '{used_source}' (striping actif sur {len(FAST_STRIPED_MIRRORS)} miroirs)"
                    )

    def on_step_completed(
        self,
        step: int,
        size_bytes: int,
        duration: float,
        active_concurrency: int,
        submit_ts: float = 0.0
    ):
        """Enregistre la fin du téléchargement d'une échéance et réévalue la concurrence optimale."""
        with self._lock:
            now = time.time()
            mb = size_bytes / (1024.0 * 1024.0)

            # Cas d'un fichier déjà présent en cache local : pas un échantillon réseau
            if duration < 0.05 or size_bytes < 50_000:
                if self.current_threads < 10:
                    self.current_threads = min(self.max_threads, 10)
                return

            stream_mbps = mb / max(0.05, duration)

            # 0. Démarrage rapide pré-calibré (ex: AIFS succédant immédiatement à IFS)
            if self.phase == "PHASE_A_HEADSTART":
                self.r1_mbps = stream_mbps
                self.current_threads = max(8, min(self.max_threads, self._precalibrated_threads))
                self.phase = "PHASE_C_CONTINUOUS"
                self.mode = "RAMP_UP"
                self.epoch_start_ts = now
                self.regime_start_ts = now
                self.epoch_samples.clear()
                self._emit_terminal(
                    f"🌐 [Calibration Réseau {self.model_label}] 1er pas H+{step:03d}h livré ({stream_mbps:.1f} Mo/s) -> "
                    f"Activation directe à {self.current_threads} threads (striping multi-miroirs, profil ~{self.ema_bw_mbps:.1f} Mo/s)"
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
                    f"{stream_mbps:.1f} Mo/s ({mb:.1f} Mo en {duration:.2f}s) -> Test salve 4 flux multi-miroirs..."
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

                    if gain >= 2.5:
                        calibrated = round_half_up_int(4.0 * gain * 0.95)
                        calibrated = max(10, min(self.max_threads, calibrated))
                        self.mode = "RAMP_UP"
                    elif gain >= 1.7:
                        calibrated = round_half_up_int(4.0 * gain * 0.85)
                        calibrated = max(8, min(16, calibrated))
                        self.mode = "RAMP_UP"
                    elif gain >= 1.25:
                        calibrated = 6
                        self.mode = "RAMP_UP"
                    else:
                        calibrated = 4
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
                    self.regime_start_ts = now
                    self.epoch_samples.clear()

                    _GLOBAL_CALIBRATED_STATE["calibrated"] = True
                    _GLOBAL_CALIBRATED_STATE["optimal_threads"] = self.current_threads
                    _GLOBAL_CALIBRATED_STATE["peak_bw_mbps"] = self.peak_bw_mbps
                    _GLOBAL_CALIBRATED_STATE["timestamp"] = now

                    self._emit_terminal(
                        f"🚀 [Calibration Réseau {self.model_label} - Phase 2/2] Débit 4 flux : {self.r4_mbps:.1f} Mo/s "
                        f"(Gain x{gain:.2f} vs 1 flux) -> Concurrence calibrée à {self.current_threads} threads ({self.mode}, multi-miroirs)"
                    )
                return

            # 3. PHASE C : Régulation dynamique continue tout au long du téléchargement
            step_regime = "ENS_LARGE" if mb >= 20.0 else "DET_SMALL"
            if self.current_regime is not None and step_regime != self.current_regime:
                self.current_regime = step_regime
                self.regime_start_ts = now
                self.epoch_samples.clear()
                self.epoch_start_ts = now
                self.prev_epoch_bw = None
                self.best_regime_bw = 0.0
                self.mode = "RAMP_UP"
                self.cruise_epochs = 0
                self.ceiling_announced = False
                if step_regime == "ENS_LARGE" and self.current_threads < 10:
                    self.current_threads = min(self.max_threads, 10)
            else:
                self.current_regime = step_regime

            # Ignore les vieux échantillons lancés avant le changement de régime (évite les faux plafonds)
            if submit_ts > 0.0 and submit_ts < (self.regime_start_ts - 5.0):
                return

            eff_conc = max(1, min(active_concurrency, self.max_threads))
            self.epoch_samples.append((mb, duration, eff_conc))

            target_samples = max(3, min(6, self.current_threads // 2))
            elapsed_epoch = now - self.epoch_start_ts
            if len(self.epoch_samples) < target_samples and not (len(self.epoch_samples) >= 2 and elapsed_epoch >= 5.0):
                return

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

                if (bw_ratio < 0.78 or ceiling_ratio < 0.72) and old_threads > max(self.min_threads, 6):
                    ref_bw = max(self.prev_epoch_bw, self.best_regime_bw)
                    ref_threads = self.best_regime_threads if self.best_regime_bw >= self.prev_epoch_bw else old_threads
                    prop_threads = round_half_up_int(ref_threads * (curr_bw / max(0.1, ref_bw))) + 2
                    new_threads = max(6, min(old_threads - 2, prop_threads))
                    self.mode = "CRUISE"
                    self.cruise_epochs = 0
                    self.ceiling_announced = False
                    self.best_regime_bw = curr_bw
                    self.best_regime_threads = new_threads
                    if new_threads != old_threads:
                        self._emit_terminal(
                            f"📉 [Auto-Scale {self.model_label}] Chute de bande passante détectée "
                            f"({ref_bw:.1f} -> {curr_bw:.1f} Mo/s) : Réduction {old_threads} -> {new_threads} threads"
                        )
                elif self.mode == "RAMP_UP":
                    if bw_ratio >= 1.04:
                        step_inc = 3 if bw_ratio >= 1.15 else 2
                        new_threads = min(self.max_threads, old_threads + step_inc)
                        self.ceiling_announced = False
                        if new_threads != old_threads:
                            self._emit_terminal(
                                f"⚡ [Auto-Scale {self.model_label}] Débit en hausse ({self.prev_epoch_bw:.1f} -> "
                                f"{curr_bw:.1f} Mo/s, +{(bw_ratio - 1.0) * 100:.0f}%) : Threads {old_threads} -> {new_threads}"
                            )
                    elif old_threads < 8 and curr_bw < 40.0:
                        new_threads = min(self.max_threads, old_threads + 2)
                    else:
                        if old_threads > self.prev_epoch_threads and bw_ratio < 1.01 and self.prev_epoch_threads >= 6:
                            new_threads = max(6, self.prev_epoch_threads)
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
                    self.cruise_epochs += 1
                    probe_interval = 1 if old_threads < 8 else 2
                    if bw_ratio >= 1.12 and old_threads < self.max_threads:
                        new_threads = min(self.max_threads, old_threads + 3)
                        self.mode = "RAMP_UP"
                        self.cruise_epochs = 0
                        self.ceiling_announced = False
                        self._emit_terminal(
                            f"⚡ [Auto-Scale {self.model_label}] Reprise réseau détectée ({self.prev_epoch_bw:.1f} -> "
                            f"{curr_bw:.1f} Mo/s) : Relance {old_threads} -> {new_threads} threads"
                        )
                    elif self.cruise_epochs >= probe_interval and old_threads < self.max_threads:
                        new_threads = min(self.max_threads, old_threads + 2)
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
    """Télécharge une échéance unique avec Range direct coalescé, bascule multi-miroirs complète et fallback 00z/12z."""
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

    def _fetch_step_from_mirror(
        curr_source: str,
        eff_run: int,
        eff_step: int,
        local_retries: int,
        local_retry_after: int
    ):
        if curr_source in DIRECT_MIRROR_BASES:
            ymd = _resolve_run_ymd(model, eff_run, sfc_stream, eff_step, preferred_mirrors=[curr_source])
            if ymd is not None:
                _fast_download_grib_subset(
                    mirror=curr_source,
                    model=model,
                    ymd=ymd,
                    run_time=eff_run,
                    step=eff_step,
                    stream=sfc_stream,
                    req_type=sfc_type,
                    params=params,
                    target_path=tmp_target,
                    abort_event=abort_event
                )
                if sfc_det_params:
                    ymd_det = _resolve_run_ymd(model, eff_run, "oper", eff_step, preferred_mirrors=[curr_source]) or ymd
                    _fast_download_grib_subset(
                        mirror=curr_source,
                        model=model,
                        ymd=ymd_det,
                        run_time=eff_run,
                        step=eff_step,
                        stream="oper",
                        req_type="fc",
                        params=sfc_det_params,
                        target_path=tmp_path_det,
                        abort_event=abort_event
                    )
                if pl_levels and pl_params:
                    ymd_pl = _resolve_run_ymd(model, eff_run, pl_stream, eff_step, preferred_mirrors=[curr_source]) or ymd
                    _fast_download_grib_subset(
                        mirror=curr_source,
                        model=model,
                        ymd=ymd_pl,
                        run_time=eff_run,
                        step=eff_step,
                        stream=pl_stream,
                        req_type=pl_type,
                        params=pl_params,
                        target_path=tmp_path_pl,
                        levtype="pl",
                        levelist=pl_levels,
                        abort_event=abort_event
                    )
                return

        client = Client(
            source=curr_source,
            model=model,
            resol="0p25",
            maximum_retries=local_retries,
            retry_after=local_retry_after,
            use_server_retry_after=False
        )
        _client_retrieve_chunked(
            client,
            curr_source,
            tmp_target,
            params,
            sfc_type,
            time=eff_run,
            step=eff_step,
            stream=sfc_stream
        )
        if sfc_det_params:
            client.retrieve(
                time=eff_run,
                step=eff_step,
                stream="oper",
                type="fc",
                param=sfc_det_params,
                target=tmp_path_det
            )
        if pl_levels and pl_params:
            client.retrieve(
                time=eff_run,
                step=eff_step,
                stream=pl_stream,
                type=pl_type,
                levtype="pl",
                levelist=pl_levels,
                param=pl_params,
                target=tmp_path_pl
            )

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
                local_retries = 2 if round_idx == 0 else 3
                local_retry_after = 2 if round_idx == 0 else 4
                try:
                    _fetch_step_from_mirror(curr_source, run_time, step, local_retries, local_retry_after)
                except Exception as e_primary:
                    # Si l'échéance dépasse l'horizon du run 06z/18z (H+150h..H+204h), récupération automatique sur le run 00z/12z (+6h)
                    # Pour step <= 144h, une erreur 503/réseau doit basculer vers un autre miroir et non régresser sur le run -6h.
                    if base_run is not None and step > 144:
                        step_offset = (run_time - base_run) % 24
                        _fetch_step_from_mirror(curr_source, base_run, step + step_offset, local_retries, local_retry_after)
                        _normalize_grib_step(tmp_target, step, run_time)
                        if sfc_det_params and os.path.exists(tmp_path_det):
                            _normalize_grib_step(tmp_path_det, step, run_time)
                        if pl_levels and pl_params and os.path.exists(tmp_path_pl):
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
                    controller.record_mirror_success(
                        curr_source,
                        mb=size_bytes / (1024.0 * 1024.0),
                        duration=duration,
                        step=step
                    )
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
                    if mirror_idx + 1 < len(round_mirrors):
                        sleep_s = random.uniform(0.2, 0.6)
                    else:
                        sleep_s = 2.0 * (round_idx + 1) + random.uniform(0.5, 1.5)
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
    
    mode_label = "STREAMING RAM (Auto-Scale Multi-Miroirs)" if coordinator is not None else "STANDALONE (Auto-Scale Multi-Miroirs)"
    controller = AdaptiveBandwidthController(
        model_label="IFS",
        initial_source=source,
        min_threads=2,
        max_threads=max(20, min(28, threads * 2 + 4)),
        reuse_calibration=False,
        logger=logger
    )
    logger.info(
        f"[IFS] Téléchargement ({mode_label}, auto-scale 2..{controller.max_threads} threads, "
        f"striping: {FAST_STRIPED_MIRRORS}, {n_steps} échéances, run: {run_time:02d}z)..."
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
                        pending_futures[fut] = (s, max(1, len(pending_futures) + 1), time.time())
                        target_threads = controller.current_threads

                    if not pending_futures:
                        controller.on_backpressure_pause()
                        coordinator.wait_for_buffer_space(max_ram_buffer, timeout=0.3)
                        continue

                    done, _ = wait(pending_futures.keys(), timeout=0.3, return_when=FIRST_COMPLETED)
                    for future in done:
                        _, sub_conc, sub_ts = pending_futures.pop(future)
                        active_conc = max(sub_conc, len(pending_futures) + 1)
                        s_hour, s_bytes, s_dur = future.result()
                        controller.on_step_completed(s_hour, s_bytes, s_dur, active_concurrency=active_conc, submit_ts=sub_ts)
                        sf_path = os.path.join(tmp_dir, f"step_{s_hour:03d}.grib")
                        completed += 1
                        total_bytes += s_bytes
                        mb = s_bytes / (1024 * 1024)
                        src_tag = controller.last_mirror_by_step.pop(s_hour, "?")
                        logger.info(
                            f"[IFS] [{completed:02d}/{n_steps}] H+{s_hour:03d}h "
                            f"({mb:.1f} MB en {s_dur:.1f}s | via {src_tag} | ~{controller.ema_bw_mbps:.1f} Mo/s | {controller.current_threads} thr) -> Prêt en RAM"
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
                        pending_futures[fut] = (s, max(1, len(pending_futures) + 1), time.time())
                        target_threads = controller.current_threads

                    if not pending_futures:
                        controller.on_backpressure_pause()
                        time.sleep(0.1)
                        continue

                    done, _ = wait(pending_futures.keys(), timeout=0.3, return_when=FIRST_COMPLETED)
                    for future in done:
                        _, sub_conc, sub_ts = pending_futures.pop(future)
                        active_conc = max(sub_conc, len(pending_futures) + 1)
                        s_hour, s_bytes, s_dur = future.result()
                        controller.on_step_completed(s_hour, s_bytes, s_dur, active_concurrency=active_conc, submit_ts=sub_ts)
                        step_files[s_hour] = os.path.join(tmp_dir, f"step_{s_hour:03d}.grib")
                        completed += 1
                        total_bytes += s_bytes
                        mb = s_bytes / (1024 * 1024)
                        src_tag = controller.last_mirror_by_step.pop(s_hour, "?")
                        logger.info(
                            f"[IFS] [{completed:02d}/{n_steps}] H+{s_hour:03d}h "
                            f"({mb:.1f} MB en {s_dur:.1f}s | via {src_tag} | ~{controller.ema_bw_mbps:.1f} Mo/s | {controller.current_threads} thr)"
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
    abort_event: Optional[threading.Event] = None,
    run_date: Optional[str] = None,
) -> Tuple[int, int, float]:
    """Télécharge une échéance unique AIFS-ENS avec Range direct coalescé et bascule multi-miroirs.
    Si run_date (YYYY-MM-DD ou YYYYMMDD) est fourni, seul ce run exact est accepté (aucun fallback vers la veille ou 00z/12z)."""
    # 1. Vérification du cache local existant (reprise sur incident)
    if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 50_000:
        return step, os.path.getsize(tmp_path), 0.01

    tmp_path_pl = tmp_path + ".pl"
    tmp_target = tmp_path + ".tmp"
    pinned_ymd: Optional[str] = run_date.replace("-", "").strip() if run_date else None
    if pinned_ymd and (len(pinned_ymd) != 8 or not pinned_ymd.isdigit()):
        raise ValueError(f"Format run_date AIFS invalide : {run_date!r} (attendu YYYY-MM-DD ou YYYYMMDD)")
    pinned_date_iso: Optional[str] = (
        f"{pinned_ymd[:4]}-{pinned_ymd[4:6]}-{pinned_ymd[6:8]}" if pinned_ymd else None
    )
    base_run = None if pinned_ymd else (0 if run_time == 6 else (12 if run_time == 18 else None))

    n_mirrors = len(ECMWF_MIRRORS)
    effective_retries = max(int(max_retries), n_mirrors)
    total_rounds = (effective_retries + n_mirrors - 1) // n_mirrors

    def _fetch_aifs_from_mirror(
        curr_source: str,
        eff_run: int,
        eff_step: int,
        local_retries: int,
        local_retry_after: int
    ):
        if curr_source in DIRECT_MIRROR_BASES:
            if pinned_ymd is not None:
                ymd = pinned_ymd
            else:
                ymd = _resolve_run_ymd("aifs-ens", eff_run, "enfo", eff_step, preferred_mirrors=[curr_source])
            if ymd is None:
                if base_run is not None and eff_run == run_time:
                    raise RuntimeError(f"404 Not Found: AIFS absent sur le cycle {eff_run:02d}z")
            else:
                _fast_download_grib_subset(
                    mirror=curr_source,
                    model="aifs-ens",
                    ymd=ymd,
                    run_time=eff_run,
                    step=eff_step,
                    stream="enfo",
                    req_type="pf",
                    params=sfc_params,
                    target_path=tmp_target,
                    abort_event=abort_event
                )
                return

        client = Client(
            source=curr_source,
            model="aifs-ens",
            resol="0p25",
            maximum_retries=local_retries,
            retry_after=local_retry_after,
            use_server_retry_after=False
        )
        retrieve_kwargs: Dict[str, Any] = {"time": eff_run, "step": eff_step}
        if pinned_date_iso is not None:
            retrieve_kwargs["date"] = pinned_date_iso
        _client_retrieve_chunked(
            client,
            curr_source,
            tmp_target,
            sfc_params,
            "pf",
            **retrieve_kwargs
        )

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
                try:
                    _fetch_aifs_from_mirror(curr_source, run_time, step, local_retries, local_retry_after)
                except Exception as e_primary:
                    # Fallback 00z/12z uniquement si aucune date ECMWF précise n'a été figée.
                    err_primary_str = str(e_primary).lower()
                    is_not_found = ("404" in err_primary_str) or ("not found" in err_primary_str)
                    if base_run is not None and is_not_found:
                        step_offset = (run_time - base_run) % 24
                        _fetch_aifs_from_mirror(curr_source, base_run, step + step_offset, local_retries, local_retry_after)
                        _normalize_grib_step(tmp_target, step, run_time)
                    else:
                        raise e_primary

                os.replace(tmp_target, tmp_path)
                duration = time.time() - t0
                size_bytes = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
                if controller is not None:
                    controller.record_mirror_success(
                        curr_source,
                        mb=size_bytes / (1024.0 * 1024.0),
                        duration=duration,
                        step=step
                    )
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
                        sleep_s = random.uniform(0.2, 0.6)
                    else:
                        sleep_s = 2.0 * (round_idx + 1) + random.uniform(0.5, 1.5)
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
    coordinator: Optional[Any] = None,
    run_date: Optional[str] = None,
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
        max_threads=max(20, min(28, threads * 2 + 4)),
        reuse_calibration=True,
        logger=logger
    )
    date_tag = f"{run_date} " if run_date else ""
    logger.info(
        f"[AIFS-ENS] Téléchargement (auto-scale 2..{controller.max_threads} threads, "
        f"striping: {FAST_STRIPED_MIRRORS}, {n_steps} échéances [H+{min_aifs_step:03d}h..H+360h], "
        f"run: {date_tag}{run_time:02d}z, cible: {dest_desc})..."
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
                            abort_event,
                            run_date,
                        )
                        pending_futures[fut] = (s, max(1, len(pending_futures) + 1), time.time())
                        target_threads = controller.current_threads

                    if not pending_futures:
                        controller.on_backpressure_pause()
                        coordinator.wait_for_buffer_space(max_ram_buffer, timeout=0.3)
                        continue

                    done, _ = wait(pending_futures.keys(), timeout=0.3, return_when=FIRST_COMPLETED)
                    for future in done:
                        _, sub_conc, sub_ts = pending_futures.pop(future)
                        active_conc = max(sub_conc, len(pending_futures) + 1)
                        s_hour, s_bytes, s_dur = future.result()
                        controller.on_step_completed(s_hour, s_bytes, s_dur, active_concurrency=active_conc, submit_ts=sub_ts)
                        sf_path = os.path.join(tmp_dir, f"step_{s_hour:03d}.grib")
                        completed += 1
                        total_bytes += s_bytes
                        mb = s_bytes / (1024 * 1024)
                        src_tag = controller.last_mirror_by_step.pop(s_hour, "?")
                        logger.info(
                            f"[AIFS-ENS] [{completed:02d}/{n_steps}] H+{s_hour:03d}h "
                            f"({mb:.1f} MB en {s_dur:.1f}s | via {src_tag} | ~{controller.ema_bw_mbps:.1f} Mo/s | {controller.current_threads} thr) -> Prêt en RAM"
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
                            abort_event,
                            run_date,
                        )
                        pending_futures[fut] = (s, max(1, len(pending_futures) + 1), time.time())
                        target_threads = controller.current_threads

                    if not pending_futures:
                        controller.on_backpressure_pause()
                        time.sleep(0.1)
                        continue

                    done, _ = wait(pending_futures.keys(), timeout=0.3, return_when=FIRST_COMPLETED)
                    for future in done:
                        _, sub_conc, sub_ts = pending_futures.pop(future)
                        active_conc = max(sub_conc, len(pending_futures) + 1)
                        s_hour, s_bytes, s_dur = future.result()
                        controller.on_step_completed(s_hour, s_bytes, s_dur, active_concurrency=active_conc, submit_ts=sub_ts)
                        step_files[s_hour] = os.path.join(tmp_dir, f"step_{s_hour:03d}.grib")
                        completed += 1
                        total_bytes += s_bytes
                        mb = s_bytes / (1024 * 1024)
                        src_tag = controller.last_mirror_by_step.pop(s_hour, "?")
                        logger.info(
                            f"[AIFS-ENS] [{completed:02d}/{n_steps}] H+{s_hour:03d}h "
                            f"({mb:.1f} MB en {s_dur:.1f}s | via {src_tag} | ~{controller.ema_bw_mbps:.1f} Mo/s | {controller.current_threads} thr)"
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

    # 1. 6 derniers runs synoptiques non futurs (la seule source de vérité est la réponse ECMWF)
    candidate_runs = []
    for d_offset in [0, 1, 2]:
        d = now_utc - timedelta(days=d_offset)
        for h in [18, 12, 6, 0]:
            candidate_dt = datetime(d.year, d.month, d.day, h, 0, 0, tzinfo=timezone.utc)
            if candidate_dt <= now_utc:
                candidate_runs.append((h, d.strftime("%Y-%m-%d")))

    candidate_runs = candidate_runs[:6]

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

    if logger:
        logger.debug(
            f"Aucun run ECMWF validé sur les miroirs dans la fenêtre de {max_total_sec}s "
            f"(fallback_to_schedule={fallback_to_schedule} ignoré : ECMWF fait seule foi)."
        )
    return None, None


def main():
    parser = argparse.ArgumentParser(description="Download ECMWF Open Data (IFS & AIFS-ENS) concurrently for TheMeteo.")
    parser.add_argument("--output-dir", type=str, default="data", help="Directory to save GRIB files (default: data).")
    parser.add_argument("--time", type=int, default=None, choices=[0, 6, 12, 18], help="Model run time in UTC (0, 6, 12, 18). Si omis, sélectionne automatiquement le dernier run complet confirmé par ECMWF.")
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
        run_date_str = None
        if eff_run_time is None:
            eff_run_time, run_date_str = detect_latest_complete_ifs_run(source=args.source, logger=logger)
            if eff_run_time is None:
                logger.error("Aucun run ECMWF complet confirmé sur les miroirs. Arrêt sans fallback horloge.")
                sys.exit(1)
        
        tasks = []
        if not args.no_ifs:
            tasks.append(("ifs", download_ifs_worker, (args.output_dir, eff_run_time, args.source, args.threads, args.debug), {}))
        if not args.no_aifs:
            tasks.append(("aifs", download_aifs_worker, (args.output_dir, eff_run_time, args.source, args.threads, args.debug), {"run_date": run_date_str}))

        if not tasks:
            logger.warning("Both IFS and AIFS downloads disabled by arguments. Nothing to do.")
            sys.exit(0)

        logger.info(f"Launching concurrent download ({args.threads} threads/modèle, source: '{args.source}') for {len(tasks)} model(s): {[t[0] for t in tasks]} (run: {eff_run_time:02d}z)...")

        results = {}
        errors = {}

        # Parallel execution of IFS and AIFS downloads
        with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
            future_to_model = {
                executor.submit(func, *f_args, **f_kwargs): model_name
                for model_name, func, f_args, f_kwargs in tasks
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
