"""Gestion thread-safe de l'état persistant (.pipeline_state.json), du verrou PID et des bilans d'étapes."""

import json
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Optional

BUSY_LOCK_PATH = Path("/tmp/themeteo_busy.lock")


class StepStatus(Enum):
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


@dataclass
class StepRecord:
    name: str
    status: StepStatus
    duration: float = 0.0
    detail: str = ""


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


class BusyLock:
    """Verrou atomique basé sur PID pour signaler l'activité de l'orchestrateur."""

    def __init__(self, path: Path = BUSY_LOCK_PATH):
        self.path = path
        self._owns = False

    def acquire(self, stage: str = "orchestrator") -> None:
        self._owns = False
        if os.environ.get("THEMETEO_NO_BUSY_LOCK") in ("1", "true", "True"):
            return
        try:
            lock_alive = False
            if self.path.exists():
                lines = self.path.read_text(encoding="utf-8").splitlines()
                if lines:
                    try:
                        lock_alive = _is_pid_alive(int(lines[0].strip()))
                    except ValueError:
                        lock_alive = False
            if not lock_alive:
                pid = os.getpid()
                payload = json.dumps({"pid": pid, "stage": stage, "ts": time.time()})
                tmp_path = self.path.parent / f".themeteo_busy.lock.tmp.{pid}"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    f.write(f"{pid}\n{payload}\n")
                tmp_path.replace(self.path)
                try:
                    os.chmod(self.path, 0o664)
                except Exception:
                    pass
                self._owns = True
        except Exception:
            pass

    def release(self) -> None:
        if not self._owns:
            return
        try:
            if self.path.exists():
                lines = self.path.read_text(encoding="utf-8").splitlines()
                owner_pid = None
                if lines:
                    try:
                        owner_pid = int(lines[0].strip())
                    except ValueError:
                        owner_pid = None
                if owner_pid is None or owner_pid == os.getpid() or not _is_pid_alive(owner_pid):
                    self.path.unlink(missing_ok=True)
        except Exception:
            pass
        finally:
            self._owns = False


class StateStore:
    """Accès thread-safe et atomique à .pipeline_state.json."""

    def __init__(self, output_dir: Path):
        self.state_file = Path(output_dir) / ".pipeline_state.json"
        self._lock = threading.Lock()

    def get(self) -> Dict[str, Any]:
        from src.watcher.upstream_checker import get_latest_local_state

        with self._lock:
            return get_latest_local_state(self.state_file)

    def update(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        from src.watcher.upstream_checker import get_latest_local_state, save_local_state

        with self._lock:
            st = get_latest_local_state(self.state_file)
            st.update(updates)
            save_local_state(st, self.state_file)
            return st

    def record_parsed_run(self, model_prefix: str, runtime_str: Optional[str]) -> None:
        try:
            updates: Dict[str, Any] = {
                f"{model_prefix}_parsed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if runtime_str:
                updates[f"{model_prefix}_parsed_run"] = runtime_str
            self.update(updates)
        except Exception as e:
            print(f"⚠️ [State] Impossible d'enregistrer le parsage {model_prefix} : {e}", flush=True)
