#!/usr/bin/env python3
"""Installeur principal TheMeteo pour machine physique persistante (2 conteneurs : short -> long)."""

import sys
from pathlib import Path

if sys.version_info < (3, 8):
    sys.stderr.write(
        "ERREUR : Python >= 3.8 est requis pour executer TheMeteo install.py "
        "(version detectee : {0}.{1}.{2}).\n".format(
            sys.version_info[0], sys.version_info[1], sys.version_info[2]
        )
    )
    sys.exit(2)

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from buildconfig.installer import main

if __name__ == "__main__":
    sys.exit(main())
