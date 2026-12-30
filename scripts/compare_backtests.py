"""Compare two backtest result files deal by deal.

Both runs must cover the same deals, e.g. the same --start/--end window
with two --calibration files:

    python -m scripts.fit_model --cutoff 2023-01-01 -o /tmp/new.json
    python -m scripts.backtest --start 2023-01-01 --end 2025-07-01 \\
        --max-deals 1000 --no-persist --tag old
    python -m scripts.backtest --start 2023-01-01 --end 2025-07-01 \\
        --max-deals 1000 --no-persist --tag new --calibration /tmp/new.json
    python -m scripts.compare_backtests OLD.json NEW.json

Pinball loss scores the three percentiles together (lower is better); it
punishes a percentile that is too wide as well as one that is missed.  The
95% intervals come from resampling deals, so they say whether a difference
is larger than the luck of which deals were tested.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

_LEVELS = {"p50": 0.50, "p75": 0.75, "p90": 0.90}


def _pinball(error: np.ndarray, level: float) -> np.ndarray:
    """*error* is actual minus predicted, in days."""
    return np.where(error >= 0, level * error, (level - 1) * error)


def per_deal(rows: list[dict]) -> dict[int, dict[str, float]]:
    out = {}
    for r in rows:
        if "error" in r or any(
            r.get(f"{k}_error_days") is None for k in _LEVELS
        ):
            continue
        err = {k: float(r[f"{k}_error_days"]) for k in _LEVELS}
        out[int(r["deal_pk"])] = {
            "abs_error": abs(err["p50"]),
            "bias": err["p50"],
            **{f"within_{k}": float(err[k] <= 0) for k in _LEVELS},
            "pinball": float(np.mean([
                _pinball(np.array(err[k]), q) for k, q in _LEVELS.items()
            ])),
        }
    return out


def compare(
    old_rows: list[dict], new_rows: list[dict],
    draws: int = 5000, seed: int = 0,
) -> dict:
    """Averages of both runs on their common deals, and new minus old."""
    old, new = per_deal(old_rows), per_deal(new_rows)
    pks = sorted(old.keys() & new.keys())
    if not pks:
        raise ValueError("the two runs have no scored deal in common")
    pick = np.random.default_rng(seed).integers(
        0, len(pks), size=(draws, len(pks)),
    )
    metrics = {}
    for name in next(iter(old.values())):
        o = np.array([old[pk][name] for pk in pks])
        n = np.array([new[pk][name] for pk in pks])
        diff = (n - o)[pick].mean(axis=1)
        metrics[name] = {
            "old": float(o.mean()), "new": float(n.mean()),
            "difference": float((n - o).mean()),
            "ci95": [float(x) for x in np.percentile(diff, [2.5, 97.5])],
        }
    o = np.array([old[pk]["abs_error"] for pk in pks])
    n = np.array([new[pk]["abs_error"] for pk in pks])
    return {
        "deals": len(pks),
        "median_abs_error": {
            "old": float(np.median(o)), "new": float(np.median(n)),
        },
        "closer": {"old": int((o < n).sum()), "new": int((n < o).sum())},
        "metrics": metrics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare two backtest result files deal by deal",
    )
    parser.add_argument("old")
    parser.add_argument("new")
    args = parser.parse_args()
    res = compare(
        json.loads(Path(args.old).read_text()),
        json.loads(Path(args.new).read_text()),
    )
    print(f"{res['deals']} deals in both runs")
    print(f"{'':<12}{'old':>9}{'new':>9}{'new-old':>10}   95% interval")
    for name, m in res["metrics"].items():
        print(f"{name:<12}{m['old']:>9.3f}{m['new']:>9.3f}"
              f"{m['difference']:>+10.3f}   "
              f"[{m['ci95'][0]:+.3f}, {m['ci95'][1]:+.3f}]")
    med = res["median_abs_error"]
    print(f"median abs error: {med['old']:.0f} -> {med['new']:.0f} days; "
          f"closer on {res['closer']['new']} deals (new) "
          f"vs {res['closer']['old']} (old)")


if __name__ == "__main__":
    main()
