#!/usr/bin/env python3
"""Installeur principal TheMeteo pour machine physique persistante (2 conteneurs : short -> long)."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from buildconfig.installer import main

if __name__ == "__main__":
    sys.exit(main())
