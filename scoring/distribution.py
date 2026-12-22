"""Close-date distribution (days from announcement).

The base timing is company guidance.  The deal's approvals then decide
whether guidance can hold:

  base      guidance midpoint + the historical error of guidance
            (actual close minus guided midpoint, from the closed-deal
            corpus).  With no usable guidance, a mixture of the corpus
            duration model and the deal's full modelled schedule.

  floor     the day the deal can close given what is known: the latest
            of (a) approvals whose dates are anchored - filed, expected
            filing date, DMA file-by date, cleared, (b) any approval in
            a draw where it runs to an extended review, and (c) a vote
            that has a date, plus the DMA closing gap.

  close     max(base, floor), draw by draw.

So a clean schedule leaves the guidance distribution untouched, a late
filing or a long review pushes it out, and the chance of an extended
review (second request, phase 2) shows up in P75/P90 in proportion to
its probability.  P50/P75/P90 are quantiles of the final sample.

Mid-deal: pass ``elapsed_days``.  The base is conditioned on closing
after today, and so is every open review.  A deal that has outlived
its guidance and its schedule gets a short "overdue" distribution.
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Optional

import numpy as np

from scoring.sampling import (  # noqa: F401  (re-exported)
    fit_lognormal, sample_interval, sample_piecewise,
)
from scoring.schedule import sample_approval

logger = logging.getLogger(__name__)

# Default number of Monte Carlo samples
N_SAMPLES = 4000

# Mixture weights for the base when there is no usable guidance.
# Overridable via calibration.json "track_weights" (the "guidance" entry
# there is no longer a mixture weight and is ignored).
DEFAULT_WEIGHTS = {
    "mechanism": 0.6,    # the deal's modelled schedule
    "corpus": 0.4,       # AFT covariate model / empirical total
}

# Fallback guidance residual quantiles (actual - guided midpoint, days).
# Overwritten by scripts/fit_model.py from the closed-deal corpus.
DEFAULT_GUIDANCE_RESIDUALS = {
    "p10": -95.0, "p25": -60.0, "p50": -30.0, "p75": 0.0, "p90": 45.0,
}

# "Overdue" distribution: used when conditioning eliminates nearly
# all samples (deal has outlived the model) - close is imminent but
# uncertain.
_OVERDUE_STATS = {"p50": 21.0, "p75": 45.0, "p90": 90.0}

# Vote to close when the comparables give no interval
_POST_VOTE_DEFAULT = {"p50": 5, "p75": 12, "p90": 30}


def sample_jurisdiction(
    sim, n: int, rng: np.random.Generator,
) -> Optional[np.ndarray]:
    """Sample clearance durations for one JurisdictionSimulation.

    Samples a path (by normalized path probability, conditional on
    eventual clearance — timing is meaningless for blocked paths),
    then a duration from that path's p50/p90 lognormal fit.
    """
    paths = [p for p in sim.possible_paths if p.is_terminal_clear and p.path_probability > 0]
    if not paths:
        paths = [p for p in sim.possible_paths if p.path_probability > 0]
    if not paths:
        return None

    probs = np.array(
        [max(p.path_probability, 1e-9) for p in paths]
    )
    probs = probs / probs.sum()
    idx = rng.choice(len(paths), size=n, p=probs)

    out = np.empty(n)
    for i, path in enumerate(paths):
        mask = idx == i
        cnt = int(mask.sum())
        if not cnt:
            continue
        if (path.total_duration_days_p50 == 0
                and path.total_duration_days_p75 == 0
                and path.total_duration_days_p90 == 0):
            out[mask] = 0.0
            continue
        mu, sigma = fit_lognormal(
            max(path.total_duration_days_p50, 1),
            path.total_duration_days_p90 or None,
            path.total_duration_days_p75 or None,
        )
        out[mask] = rng.lognormal(mu, sigma, cnt)
    return out


def _mixture(
    tracks: dict[str, np.ndarray],
    weights: dict[str, float],
    n: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """Weighted mixture over alternative estimators (model averaging)."""
    names = [t for t in tracks if tracks[t] is not None]
    w = np.array([max(weights.get(t, 0.0), 0.0) for t in names])
    if w.sum() <= 0:
        w = np.ones(len(names))
    w = w / w.sum()

    counts = (w * n).astype(int)
    counts[-1] = n - counts[:-1].sum()  # exact total

    parts = []
    for name, cnt in zip(names, counts):
        if cnt <= 0:
            continue
        samples = tracks[name]
        pick = rng.choice(len(samples), size=cnt, replace=True)
        parts.append(samples[pick])
    return np.concatenate(parts)


def _condition(
    samples: Optional[np.ndarray], elapsed: Optional[float], n: int,
    rng: np.random.Generator,
) -> Optional[np.ndarray]:
    """Condition on closing after today: draws at or before today are
    redrawn from the ones after it, the rest keep their position (so a
    schedule draw stays paired with its own floor).  None when too few
    survive to be a distribution."""
    if samples is None:
        return None
    if elapsed is None or elapsed <= 0:
        return samples
    ok = samples > elapsed
    if int(ok.sum()) < max(50, n // 50):
        return None
    out = samples.copy()
    bad = ~ok
    if bad.any():
        out[bad] = rng.choice(samples[ok], size=int(bad.sum()))
    return out


def build_close_distribution(
    *,
    simulation=None,
    timeline_stats: Optional[dict] = None,
    aft_quantiles: Optional[dict] = None,
    guidance_days: Optional[float] = None,
    guidance_residuals: Optional[dict] = None,
    is_tender: bool = False,
    dma_close_gap: int = 3,
    weights: Optional[dict] = None,
    elapsed_days: Optional[float] = None,
    observed: Optional[dict] = None,
    announcement_date: Optional[date] = None,
    vote: Optional[dict] = None,
    approval_lags: Optional[dict] = None,
    outside_days: Optional[float] = None,
    guidance_earliest_days: Optional[float] = None,
    n: int = N_SAMPLES,
    seed: int = 42,
) -> Optional[dict]:
    """Build the close-date distribution (days from announcement).

    Parameters
    ----------
    simulation : FullSimulationResult; each jurisdiction carries what
        MARS knows about the approval (status and dates)
    timeline_stats : step3b empirical intervals from the comparables
    aft_quantiles : per-deal duration quantiles from scoring.aft
    guidance_days : days from announcement to the guidance midpoint
    guidance_residuals : quantiles of (actual - guided) from calibration
    elapsed_days : days since announcement as of the prediction; None
        means a day-0 prediction (backtest semantics)
    announcement_date : needed to place the approvals' dates; without it
        they are ignored and every approval is drawn from its machine
    vote : ``scoring.schedule.vote_schedule`` output
    approval_lags : {approval key: {"p50","p75","p90"}} filing lag on
        the deal's comparables
    observed : legacy realized milestone offsets ({"antitrust_filing",
        "antitrust_clearance", "shareholder_vote"}); used for the vote
        when *vote* is not given, and for the regulatory leg only when
        there is no simulation
    outside_days : days from announcement to the outside date
    guidance_earliest_days : days from announcement to the start of the
        guided window (see "conditions met" below)

    Returns p50/p75/p90 (float days) and diagnostics, or None when
    nothing could be built.
    """
    rng = np.random.default_rng(seed)
    ts = timeline_stats or {}
    obs = observed or {}
    wts = dict(DEFAULT_WEIGHTS)
    if weights:
        wts.update({k: v for k, v in weights.items()
                    if v is not None and k in wts})
    lags = approval_lags or {}
    zeros = np.zeros(n)

    # ── Approvals ────────────────────────────────────────
    approvals: dict[str, dict] = {}
    reg_all = None          # every approval, as modelled
    reg_floor = zeros       # anchored or extended approvals only
    any_extended = np.zeros(n, dtype=bool)
    if simulation is not None and simulation.jurisdictions:
        clears = []
        for js in simulation.jurisdictions:
            key = js.jurisdiction_label or js.jurisdiction.value
            drawn = sample_approval(
                js, n, rng, announcement_date=announcement_date,
                elapsed_days=elapsed_days, lag_stats=lags.get(key),
            )
            if drawn is None:
                continue
            clears.append(drawn["clear"])
            binding = drawn["extended"] | (
                drawn["applies"] if drawn["dated"]
                else np.zeros(n, dtype=bool)
            )
            reg_floor = np.maximum(
                reg_floor, np.where(binding, drawn["clear"], 0.0),
            )
            any_extended |= drawn["extended"]
            on = drawn["applies"]
            approvals[key] = {
                "applicability": round(float(on.mean()), 3),
                "p_extended": round(float(drawn["extended"].mean()), 3),
                "basis": drawn["basis"],
                "dated": bool(drawn["dated"]),
                "filing": drawn["filing"], "clear": drawn["clear"],
                "applies": on, "extended": drawn["extended"],
            }
        if clears:
            reg_all = np.maximum.reduce(clears)
    else:
        # No simulation: the comparables' HSR intervals (legacy path)
        if obs.get("antitrust_clearance") is not None:
            reg_all = np.full(n, float(obs["antitrust_clearance"]))
            reg_floor = reg_all
        else:
            clear_s = sample_interval(ts.get("filing_to_clearance"), n, rng)
            if obs.get("antitrust_filing") is not None and clear_s is not None:
                reg_all = float(obs["antitrust_filing"]) + clear_s
                reg_floor = reg_all
            else:
                file_s = sample_interval(
                    ts.get("announcement_to_filing"), n, rng)
                if file_s is not None and clear_s is not None:
                    reg_all = file_s + clear_s

    # ── Vote (or tender expiry) ──────────────────────────
    vote = dict(vote or {})
    if vote.get("day") is None and obs.get("shareholder_vote") is not None:
        vote = {"day": float(obs["shareholder_vote"]), "status": "passed",
                "basis": "vote held"}
    vote_day = vote.get("day")
    vote_floor = zeros
    vote_track = None
    if vote_day is not None:
        vote_floor = np.full(n, max(float(vote_day), 0.0))
        post = zeros
        if not is_tender:
            post = sample_interval(ts.get("vote_to_close"), n, rng)
            if post is None:
                post = sample_interval(_POST_VOTE_DEFAULT, n, rng)
        vote_track = vote_floor + post
    elif not is_tender:
        vote_s = sample_interval(ts.get("announcement_to_vote"), n, rng)
        post = sample_interval(ts.get("vote_to_close"), n, rng)
        if vote_s is not None and post is not None:
            if elapsed_days:
                late = vote_s <= elapsed_days
                if late.any():
                    vote_s[late] = float(elapsed_days) + sample_interval(
                        {"p50": 30, "p75": 50, "p90": 80},
                        int(late.sum()), rng)
            vote_track = vote_s + post

    # ── Schedule: every constraint as modelled ───────────
    constraints = [t for t in (reg_all, vote_track) if t is not None]
    schedule = (
        np.maximum.reduce(constraints) + dma_close_gap
        if constraints else None
    )
    floor = np.maximum(reg_floor, vote_floor)
    floor = np.where(floor > 0, floor + dma_close_gap, 0.0)

    # ── Corpus: AFT covariate model, else empirical ──────
    if aft_quantiles:
        corpus = sample_piecewise(aft_quantiles, n, rng)
    else:
        corpus = sample_interval(ts.get("announcement_to_close"), n, rng)

    # ── Guidance ─────────────────────────────────────────
    guidance = None
    if guidance_days is not None:
        resid = sample_piecewise(
            guidance_residuals or DEFAULT_GUIDANCE_RESIDUALS, n, rng
        )
        if resid is not None:
            guidance = np.maximum(float(guidance_days) + resid, 5.0)

    tracks = {"guidance": guidance, "mechanism": schedule, "corpus": corpus}
    if all(t is None for t in tracks.values()):
        return None

    # ── Base ─────────────────────────────────────────────
    live = elapsed_days is not None and elapsed_days > 0
    base, base_kind = None, None
    # Conditions met: every approval is in and the vote has a date.
    # Nothing is left to estimate but the closing mechanics, so the
    # schedule is the estimate - unless guidance points well past it,
    # which means something the map does not hold (financing, a
    # marketing period, a spin-off) is setting the date.
    conditions_met = bool(
        simulation is not None and simulation.jurisdictions
        and all((getattr(js, "status", "") == "cleared")
                for js in simulation.jurisdictions)
        and vote_day is not None and schedule is not None
    )
    if conditions_met:
        sched = _condition(schedule, elapsed_days, n, rng)
        if sched is not None and (
            guidance_earliest_days is None
            or float(np.median(sched)) >= guidance_earliest_days - 30
        ):
            base, base_kind = sched, "conditions_met"

    cond = _condition(guidance, elapsed_days, n, rng) if base is None else None
    if base is not None:
        pass
    elif cond is not None:
        base, base_kind = cond, "guidance"
    else:
        alternatives = {}
        for k in ("mechanism", "corpus"):
            c = _condition(tracks[k], elapsed_days, n, rng)
            if c is not None:
                alternatives[k] = c
        if alternatives:
            names = list(alternatives)
            w = np.array([max(wts.get(k, 0.0), 0.0) for k in names])
            w = w / w.sum() if w.sum() > 0 else np.ones(len(names)) / len(names)
            pick = rng.choice(len(names), size=n, p=w)
            base = np.empty(n)
            for i, k in enumerate(names):
                base[pick == i] = alternatives[k][pick == i]
            base_kind = (
                "schedule_after_guidance_passed"
                if guidance is not None else "schedule"
            )
    if base is None:
        if not live:
            return None
        # Outlived guidance and the schedule: close is near but uncertain
        base = float(elapsed_days) + sample_interval(_OVERDUE_STATS, n, rng)
        base_kind = "overdue"

    final = np.maximum(base, floor)
    floor_binds = floor > base

    p50, p75, p90 = np.percentile(final, [50, 75, 90])

    def _q(arr, q):
        return round(float(np.percentile(arr, q)), 1)

    approval_out = {}
    for key, a in approvals.items():
        on = a["applies"]
        if not on.any():
            continue
        clean = on & ~a["extended"]
        ext = a["extended"]
        approval_out[key] = {
            "applicability": a["applicability"],
            "p_extended": a["p_extended"],
            "basis": a["basis"],
            "dated": a["dated"],
            "filing_p50": _q(a["filing"][on], 50),
            "filing_p75": _q(a["filing"][on], 75),
            "filing_p90": _q(a["filing"][on], 90),
            "clear_p50": _q(a["clear"][on], 50),
            "clear_p75": _q(a["clear"][on], 75),
            "clear_p90": _q(a["clear"][on], 90),
            "clean_p50": _q(a["clear"][clean], 50) if clean.any() else None,
            "clean_p90": _q(a["clear"][clean], 90) if clean.any() else None,
            "extended_p50": _q(a["clear"][ext], 50) if ext.any() else None,
            "extended_p90": _q(a["clear"][ext], 90) if ext.any() else None,
        }

    def _track_p50(t):
        return (
            round(float(np.median(tracks[t])), 1)
            if tracks[t] is not None else None
        )

    return {
        "p50": float(p50),
        "p75": float(p75),
        "p90": float(p90),
        "n_effective": int(len(final)),
        "conditioned": bool(live),
        "base": base_kind,
        "base_p50": round(float(np.median(base)), 1),
        "floor_p50": round(float(np.median(floor)), 1),
        "floor_p90": _q(floor, 90),
        "floor_binding_share": round(float(floor_binds.mean()), 3),
        "p_extended_any": round(float(any_extended.mean()), 3),
        "probability_by_outside_date": (
            round(float((final <= outside_days).mean()), 3)
            if outside_days is not None else None
        ),
        "vote": {k: vote.get(k) for k in ("day", "status", "basis")},
        "approvals": approval_out,
        "tracks_used": [t for t in tracks if tracks[t] is not None],
        "track_p50s": {t: _track_p50(t) for t in tracks},
        "weights": wts,
    }
