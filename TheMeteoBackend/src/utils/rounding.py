#!/usr/bin/env python3
"""
Helpers d'arrondi à l'unité avec règle « supérieur si 0.5 de |x| »
(round half away from zero : sign(x) * floor(|x| + 0.5), équivalent C roundf/round).
"""

import math
import numpy as np

try:
    import numba as nb
    HAS_NUMBA = True
except ImportError:
    HAS_NUMBA = False


def round_half_up_scalar(val: float) -> float:
    """Arrondit un scalaire flottant à l'unité, supérieur si 0.5 de |x|."""
    v = float(val)
    if math.isnan(v) or math.isinf(v):
        return v
    if v >= 0.0:
        f = math.floor(v)
        return f + 1.0 if (v - f) >= 0.5 else f
    ax = -v
    f = math.floor(ax)
    r = f + 1.0 if (ax - f) >= 0.5 else f
    return -r if r != 0.0 else 0.0


def round_half_up_int(val: float) -> int:
    """Arrondit un scalaire flottant à l'entier le plus proche, supérieur si 0.5 de |x|."""
    return int(round_half_up_scalar(float(val)))


def round_half_up(arr):
    """
    Arrondit un tableau NumPy ou un scalaire à l'unité, supérieur si 0.5 de |x|.
    Préserve le dtype flottant d'origine, les NaN/Inf et évite -0.0.
    """
    if np.ndim(arr) == 0:
        is_py_scalar = isinstance(arr, (int, float, np.floating, np.integer)) and not isinstance(arr, np.ndarray)
        if isinstance(arr, (int, float)) and not isinstance(arr, np.generic):
            return round_half_up_scalar(arr)
        a_arr = np.asarray(arr)
        if not np.issubdtype(a_arr.dtype, np.floating):
            a_arr = a_arr.astype(np.float64)
        orig_dtype = a_arr.dtype
        one = orig_dtype.type(1.0)
        half = orig_dtype.type(0.5)
        a = np.abs(a_arr)
        f = np.floor(a)
        r = np.where((a - f) >= half, f + one, f)
        res = np.copysign(r, a_arr)
        res = np.where(res == 0, orig_dtype.type(0.0), res)
        if is_py_scalar and isinstance(arr, (int, float)):
            return float(res)
        return orig_dtype.type(res)

    a_arr = np.asarray(arr)
    if not np.issubdtype(a_arr.dtype, np.floating):
        a_arr = a_arr.astype(np.float64)
    orig_dtype = a_arr.dtype
    one = orig_dtype.type(1.0)
    half = orig_dtype.type(0.5)
    a = np.abs(a_arr)
    f = np.floor(a)
    r = np.where((a - f) >= half, f + one, f)
    res = np.copysign(r, a_arr)
    res = np.where(res == 0, orig_dtype.type(0.0), res)
    return res


if HAS_NUMBA:
    @nb.njit(inline='always')
    def round_half_up_numba(val):
        """Arrondi Numba à l'unité, supérieur si 0.5 de |x| (sûr avec fastmath=True et NaN)."""
        v = float(val)
        if v >= 0.0:
            f = np.floor(v)
            return f + 1.0 if (v - f) >= 0.5 else f
        ax = -v
        f = np.floor(ax)
        r = f + 1.0 if (ax - f) >= 0.5 else f
        return -r if r != 0.0 else 0.0
else:
    round_half_up_numba = round_half_up_scalar
