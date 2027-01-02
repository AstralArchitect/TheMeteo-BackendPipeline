"""Configuration et politique CPU du pipeline TheMeteo."""

import os
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Union

from src.utils.ram_storage import get_ram_base_dir


def is_server_or_ssh_environment() -> bool:
    """
    Détecte automatiquement si le processus s'exécute sur un serveur ou dans une session distante (SSH) :
      1. Session SSH active (SSH_CONNECTION, SSH_CLIENT, SSH_TTY)
      2. Variable d'environnement explicite (THEMETEO_DEDICATED=1 ou THEMETEO_SERVER=1)
      3. Nom de machine serveur (ex: 'serveur-...', '...-server', 'vps-...', etc.)
    """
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


@dataclass
class PipelineConfig:
    """Configuration centralisée du pipeline et des chemins RAM tmpfs."""

    output_dir: Path = field(default_factory=lambda: Path("data"))
    run_time: Optional[int] = None
    source: str = "ecmwf"
    threads: int = 10
    no_arome: bool = False
    no_arome_alt: bool = False
    no_arpege: bool = False
    no_ifs: bool = False
    no_ifs_0p1: bool = False
    no_ifs_medium_0p1: bool = False
    no_aifs: bool = False
    no_upload: bool = False
    dry_run_upload: bool = False
    max_age_hours: float = 60.0
    debug: bool = False
    dedicated_server: bool = False
    keep_bin: bool = False
    force: bool = False
    arome_alt_run_time: Optional[Union[int, str]] = None
    arpege_run_time: Optional[Union[int, str]] = None
    ifs_run_time: Optional[Union[int, str]] = None
    ifs_0p1_run_time: Optional[Union[int, str]] = None
    ifs_medium_0p1_run_time: Optional[Union[int, str]] = None

    # Chemins dérivés (initialisés dans __post_init__)
    log_file: Path = field(init=False)
    ram_dir: Path = field(init=False)

    # AROME
    ram_arome_dir: Path = field(init=False)
    ram_bin_arome: Path = field(init=False)
    ram_meta_arome: Path = field(init=False)

    # AROME_ALT (Profil vertical unifié LOW 0.025° + HIGH 0.1°)
    ram_bin_arome_alt: Path = field(init=False)
    ram_meta_arome_alt: Path = field(init=False)

    # ARPEGE Europe 0.1°
    ram_arpege_dir: Path = field(init=False)
    ram_bin_arpege: Path = field(init=False)
    ram_meta_arpege: Path = field(init=False)

    # IFS Court Terme 0.1° + downscale 0.25°
    ram_ifs_0p1_dir: Path = field(init=False)
    ram_bin_ifs_0p1: Path = field(init=False)
    ram_meta_ifs_0p1: Path = field(init=False)
    ram_ifs_short_dir: Path = field(init=False)
    ram_bin_ifs_short: Path = field(init=False)
    ram_meta_ifs_short: Path = field(init=False)

    # IFS Moyen Terme 0.1° + cache 0.25°
    ram_ifs_med_0p1_dir: Path = field(init=False)
    ram_bin_ifs_med_0p1: Path = field(init=False)
    ram_meta_ifs_med_0p1: Path = field(init=False)
    ram_bin_ifs_med_0p25: Path = field(init=False)
    ram_meta_ifs_med_0p25: Path = field(init=False)

    # AIFS standalone + Binaire Étendu
    ram_aifs_dir: Path = field(init=False)
    ram_bin_aifs: Path = field(init=False)
    ram_meta_aifs: Path = field(init=False)
    ram_bin_extended: Path = field(init=False)
    ram_meta_extended: Path = field(init=False)

    def __post_init__(self):
        self.output_dir = Path(self.output_dir)
        self.log_file = self.output_dir / "downloader.log"
        self.no_arome = bool(self.no_arome)
        self.no_arome_alt = bool(self.no_arome_alt)
        self.no_arpege = bool(self.no_arpege)
        self.no_ifs = bool(self.no_ifs)
        self.no_ifs_0p1 = bool(self.no_ifs_0p1 or self.no_ifs)
        self.no_ifs_medium_0p1 = bool(self.no_ifs_medium_0p1 or self.no_ifs)
        self.no_aifs = bool(self.no_aifs)
        self.dedicated_server = bool(self.dedicated_server or is_server_or_ssh_environment())
        os.environ["THEMETEO_NO_AIFS"] = "1" if self.no_aifs else "0"

        self.ram_dir = get_ram_base_dir()

        self.ram_arome_dir = self.ram_dir / "arome"
        self.ram_bin_arome = self.ram_dir / "arome_short_term.bin"
        self.ram_meta_arome = self.ram_dir / "arome_short_term_metadata.json"

        self.ram_bin_arome_alt = self.ram_dir / "arome_alt.bin"
        self.ram_meta_arome_alt = self.ram_dir / "arome_alt_metadata.json"

        self.ram_arpege_dir = self.ram_dir / "arpege"
        self.ram_bin_arpege = self.ram_dir / "arpege_short_term.bin"
        self.ram_meta_arpege = self.ram_dir / "arpege_short_term_metadata.json"

        self.ram_ifs_0p1_dir = self.ram_dir / "ifs_short_0p1"
        self.ram_bin_ifs_0p1 = self.ram_dir / "ifs_short_term_0p1.bin"
        self.ram_meta_ifs_0p1 = self.ram_dir / "ifs_short_term_0p1_metadata.json"
        self.ram_ifs_short_dir = self.ram_dir / "ifs_short"
        self.ram_bin_ifs_short = self.ram_dir / "ifs_short_term.bin"
        self.ram_meta_ifs_short = self.ram_dir / "ifs_short_term_metadata.json"

        self.ram_ifs_med_0p1_dir = self.ram_dir / "ifs_medium_0p1"
        self.ram_bin_ifs_med_0p1 = self.ram_dir / "ifs_medium_term_0p1.bin"
        self.ram_meta_ifs_med_0p1 = self.ram_dir / "ifs_medium_term_0p1_metadata.json"
        self.ram_bin_ifs_med_0p25 = self.ram_dir / "ifs_med_0p25_cache.bin"
        self.ram_meta_ifs_med_0p25 = self.ram_dir / "ifs_med_0p25_cache_metadata.json"

        self.ram_aifs_dir = self.ram_dir / "aifs"
        self.ram_bin_aifs = self.ram_dir / "aifs_long_term.bin"
        self.ram_meta_aifs = self.ram_dir / "aifs_long_term_metadata.json"
        self.ram_bin_extended = self.ram_dir / "global_extended_forecast.bin"
        self.ram_meta_extended = self.ram_dir / "global_extended_forecast_metadata.json"

    def apply_cpu_policy(self) -> str:
        """Configure l'affinité CPU et la politique d'ordonnancement Linux."""
        if not self.dedicated_server:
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
            return "Traitement CPU partagé (CPU 0 exclu, SCHED_IDLE)"

        try:
            if hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity"):
                total_cpus = os.cpu_count() or 4
                os.sched_setaffinity(0, set(range(total_cpus)))
        except Exception:
            pass
        os.environ.setdefault("THEMETEO_MAX_WORKERS", str(os.cpu_count() or 4))
        return "100% CPU autorisés (Serveur dédié / SSH : Cœur 0 inclus, priorité normale)"
