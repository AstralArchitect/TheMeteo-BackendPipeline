#!/usr/bin/env python3
"""
Point d'entrée direct pour le nettoyage des anciens runs et données brutes AROME.
Exécute src.utils.cleanup_runs.
"""
import sys
from pathlib import Path

project_root = Path(__file__).resolve().parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from src.utils.cleanup_runs import main

if __name__ == "__main__":
    main()

