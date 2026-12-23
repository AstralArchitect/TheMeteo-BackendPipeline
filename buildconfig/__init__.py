"""Générateur/constructeur de conteneurs OCI isolés et autonomes pour TheMeteo."""

from .catalog import (
    BASE_PYTHON_PACKAGES,
    COMMON_FILES,
    MODEL_CATALOG,
    PRESETS,
    compute_sizing,
    resolve_models,
)
from .generator import build_image, detect_engine, generate_bundle

__all__ = [
    "BASE_PYTHON_PACKAGES",
    "COMMON_FILES",
    "MODEL_CATALOG",
    "PRESETS",
    "compute_sizing",
    "resolve_models",
    "detect_engine",
    "generate_bundle",
    "build_image",
]
