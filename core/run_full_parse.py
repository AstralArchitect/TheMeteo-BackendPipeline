#!/usr/bin/env python3
"""
Point d'entrée principal TheMeteo Full Pipeline.
Lance l'orchestrateur découplé (Thread Téléchargements + Thread Parsing/Binaires).
"""

import sys
from pathlib import Path

project_root = Path(__file__).resolve().parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from src.pipeline_orchestrator import main

if __name__ == "__main__":
    main()

