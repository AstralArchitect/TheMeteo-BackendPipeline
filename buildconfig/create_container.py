#!/usr/bin/env python3
"""Point d'entrée du créateur de conteneurs/VMs TheMeteo à la volée (100% stdlib)."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from buildconfig.cli import main

if __name__ == "__main__":
    sys.exit(main())
