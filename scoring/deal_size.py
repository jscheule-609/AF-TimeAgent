"""Deal size as a predictor of a US second request.

Without this the HSR second-request base rate sees size only indirectly,
through the (up to 15) size-matched comparables.  The model is a one-variable
logistic regression on log10(deal value in USD millions), fitted by
``scripts/fit_model.py`` into ``calibration.json`` -> ``hsr.size_model``.

It is blended into the comparables' rate with weight ``HSR_SIZE_WEIGHT``
(0 = off, the default; 0.5 is the value that was tested, see
``docs/DEAL_SIZE_SECOND_REQUEST.md``).
"""
from __future__ import annotations

import math
from typing import Optional

import numpy as np

# Values below this are treated as this size (tiny or mis-scaled values).
MIN_VALUE_USD_M = 10.0
MIN_DEALS = 500
MIN_SECOND_REQUESTS = 50


def _log_size(value_usd: float) -> float:
    return math.log10(max(value_usd / 1e6, MIN_VALUE_USD_M))


def fit_size_model(deals: list[dict]) -> Optional[dict]:
    """Fit P(second request) on size.

    ``deals`` rows need ``deal_value_usd`` and ``has_second_request``.
    Returns None when the sample is too small to be a credible prior.
    """
    rows = [
        (_log_size(float(d["deal_value_usd"])), float(bool(d["has_second_request"])))
        for d in deals
        if d.get("deal_value_usd") and float(d["deal_value_usd"]) > 0
    ]
    y = np.array([r[1] for r in rows])
    if len(rows) < MIN_DEALS or y.sum() < MIN_SECOND_REQUESTS:
        return None
    X = np.array([[1.0, r[0]] for r in rows])
    beta = np.zeros(2)
    for _ in range(50):  # Newton-Raphson
        p = 1.0 / (1.0 + np.exp(-X @ beta))
        step = np.linalg.solve(X.T @ (X * (p * (1 - p))[:, None]), X.T @ (y - p))
        beta += step
        if np.abs(step).max() < 1e-9:
            break
    return {
        "intercept": round(float(beta[0]), 5),
        "log10_value_usd_m": round(float(beta[1]), 5),
        "n": len(rows),
        "second_requests": int(y.sum()),
    }


def size_second_request_rate(
    value_usd: Optional[float], model: Optional[dict],
) -> Optional[float]:
    """P(second request) from size alone; None if size or model is unknown."""
    if not model or not value_usd or value_usd <= 0:
        return None
    z = model["intercept"] + model["log10_value_usd_m"] * _log_size(float(value_usd))
    return 1.0 / (1.0 + math.exp(-z))


def blend_size_rate(
    base_rate: float,
    value_usd: Optional[float],
    model: Optional[dict],
    weight: float,
) -> float:
    """Weighted average of the comparables' rate and the size rate."""
    weight = min(max(weight, 0.0), 1.0)
    size_rate = size_second_request_rate(value_usd, model) if weight else None
    if size_rate is None:
        return base_rate
    return (1.0 - weight) * base_rate + weight * size_rate
