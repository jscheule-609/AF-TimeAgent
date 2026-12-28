"""Sampling primitives shared by the schedule and the distribution."""
from __future__ import annotations

import math
from typing import Optional

import numpy as np

# Standard normal quantiles for percentile → lognormal fitting
_Z75 = 0.6745
_Z90 = 1.2816


def fit_lognormal(
    p50: float,
    p90: Optional[float] = None,
    p75: Optional[float] = None,
) -> tuple[float, float]:
    """Fit (mu, sigma) of a lognormal from duration percentiles."""
    p50 = max(float(p50), 1.0)
    mu = math.log(p50)
    sigma = 0.0
    if p90 and float(p90) > p50:
        sigma = (math.log(float(p90)) - mu) / _Z90
    elif p75 and float(p75) > p50:
        sigma = (math.log(float(p75)) - mu) / _Z75
    if sigma <= 0:
        sigma = 0.35  # mild default spread when tails are missing
    return mu, min(sigma, 1.5)


def sample_interval(
    stats: Optional[dict], n: int, rng: np.random.Generator,
) -> Optional[np.ndarray]:
    """Sample day-counts from an interval's {"p50","p75","p90"} dict."""
    if not stats:
        return None
    p50 = stats.get("p50")
    if not p50:
        return None
    mu, sigma = fit_lognormal(p50, stats.get("p90"), stats.get("p75"))
    return rng.lognormal(mu, sigma, n)


def sample_piecewise(
    quantiles: dict, n: int, rng: np.random.Generator,
) -> Optional[np.ndarray]:
    """Sample from a piecewise-linear inverse CDF given quantiles.

    Accepts {"p10","p25","p50","p75","p90"} (missing knots skipped;
    values may be negative — used for guidance residuals).  Tails
    beyond the outer knots are linearly extrapolated using the
    adjacent segment slope, sampling u ∈ (0.02, 0.98).
    """
    probs, vals = [], []
    for key in ("p10", "p25", "p50", "p75", "p90"):
        v = quantiles.get(key)
        if v is not None:
            probs.append(int(key[1:]) / 100.0)
            vals.append(float(v))
    if len(vals) < 2:
        return np.full(n, vals[0]) if vals else None

    p = np.array(probs)
    v = np.array(vals)
    u = rng.uniform(0.02, 0.98, n)
    out = np.interp(u, p, v)

    lo = u < p[0]
    if lo.any() and p[1] > p[0]:
        slope = (v[1] - v[0]) / (p[1] - p[0])
        out[lo] = v[0] + (u[lo] - p[0]) * slope
    hi = u > p[-1]
    if hi.any() and p[-1] > p[-2]:
        slope = (v[-1] - v[-2]) / (p[-1] - p[-2])
        out[hi] = v[-1] + (u[hi] - p[-1]) * slope
    return out
