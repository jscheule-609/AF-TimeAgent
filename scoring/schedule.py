"""Per-approval schedule sampling.

For each approval the deal needs, draw when it is filed and when it
clears, in days from the announcement, using the best date the deal has:

    filing     actual filing date
               else the expected filing date (MARS, or the DMA file-by
               date), pushed past today if it has already gone by
               else a filing lag drawn from the review's own machine
    clearance  actual clearance date
               else filing + a review length drawn from the machine's
               paths (clean, or extended with its probability)

A review that is still open today cannot have cleared in the past: its
draws are conditioned on clearing after today, which shifts weight to
the extended paths the longer a review has run.

The same module turns the deal's vote rows and proxy milestones into a
vote date.
"""
from __future__ import annotations

from datetime import date
from typing import Optional

import numpy as np

from scoring.sampling import fit_lognormal, sample_interval

# How late a filing runs once its expected date has passed unfiled
_FILING_SLIP = {"p50": 10.0, "p75": 21.0, "p90": 45.0}
# How much longer a review runs once it has outlived its own model
_REVIEW_OVERRUN = {"p50": 21.0, "p75": 45.0, "p90": 90.0}
# Definitive proxy to meeting, when the meeting date is not yet set
DEF_PROXY_TO_VOTE_DAYS = 35
PRELIM_PROXY_TO_VOTE_DAYS = 75


def _offset(d: Optional[date], announcement: Optional[date]) -> Optional[float]:
    if d is None or announcement is None:
        return None
    return float((d - announcement).days)


def _lognormal(p50, p75, p90, n, rng) -> np.ndarray:
    if not p50 and not p75 and not p90:
        return np.zeros(n)
    mu, sigma = fit_lognormal(max(p50, 1), p90 or None, p75 or None)
    return rng.lognormal(mu, sigma, n)


def sample_approval(
    sim,
    n: int,
    rng: np.random.Generator,
    announcement_date: Optional[date] = None,
    elapsed_days: Optional[float] = None,
    lag_stats: Optional[dict] = None,
) -> Optional[dict]:
    """Draw one approval's filing and clearance days.

    Returns arrays of length *n*:
      ``filing``, ``clear``   days from announcement (0 where the
                              approval does not apply in that draw)
      ``applies``             the approval is needed in that draw
      ``extended``            the draw runs through an extended review
    and scalars ``dated`` (a real date anchors the schedule: filed,
    expected filing date, or cleared) and ``basis`` (how the filing day
    was set).  None when the simulation has no usable path.

    *lag_stats* is the filing lag seen on the deal's comparables for
    this approval ({"p50","p75","p90"}); it replaces the machine's own
    lag when there is no dated filing.
    """
    status = getattr(sim, "status", "not_filed") or "not_filed"
    filed_at = _offset(getattr(sim, "filing_date", None), announcement_date)
    expected_at = _offset(
        getattr(sim, "expected_filing_date", None), announcement_date,
    )
    cleared_at = _offset(
        getattr(sim, "clearance_date", None), announcement_date,
    )
    live = elapsed_days is not None and elapsed_days > 0

    if status == "cleared":
        if cleared_at is None:
            cleared_at = float(elapsed_days) if live else 0.0
        cleared_at = max(cleared_at, 0.0)
        return {
            "filing": np.full(n, max(filed_at or 0.0, 0.0)),
            "clear": np.full(n, cleared_at),
            "applies": np.ones(n, dtype=bool),
            "extended": np.zeros(n, dtype=bool),
            "dated": True, "basis": "cleared",
        }

    paths = [p for p in sim.possible_paths
             if p.path_probability > 0 and (p.is_terminal_clear or not p.states)]
    if not paths:
        paths = [p for p in sim.possible_paths if p.path_probability > 0]
    if not paths:
        return None
    probs = np.array([max(p.path_probability, 1e-9) for p in paths])
    probs = probs / probs.sum()

    def draw(m: int) -> tuple:
        idx = rng.choice(len(paths), size=m, p=probs)
        lag = np.zeros(m)
        review = np.zeros(m)
        applies = np.ones(m, dtype=bool)
        extended = np.zeros(m, dtype=bool)
        for i, path in enumerate(paths):
            mask = idx == i
            cnt = int(mask.sum())
            if not cnt:
                continue
            if not path.states and path.total_duration_days_p50 == 0:
                applies[mask] = False      # "not applicable" branch
                continue
            pre = (path.pre_filing_days_p50, path.pre_filing_days_p75,
                   path.pre_filing_days_p90)
            lag[mask] = _lognormal(*pre, cnt, rng)
            review[mask] = _lognormal(
                path.total_duration_days_p50 - pre[0],
                path.total_duration_days_p75 - pre[1],
                path.total_duration_days_p90 - pre[2],
                cnt, rng,
            )
            extended[mask] = bool(path.is_extended)
        return lag, review, applies, extended

    def filing_day(lag: np.ndarray) -> tuple[np.ndarray, str]:
        m = len(lag)
        if filed_at is not None:
            return np.full(m, max(filed_at, 0.0)), "filed"
        if status in ("filed", "extended"):
            # filed, date not recorded: some day between announcement
            # and today
            upper = float(elapsed_days) if live else 30.0
            return np.minimum(lag, upper), "filed_undated"
        if expected_at is not None:
            day = np.full(m, max(expected_at, 0.0))
            basis = getattr(sim, "expected_filing_basis", None) or "expected"
            if live and expected_at <= elapsed_days:
                # the date went by without a filing
                day = float(elapsed_days) + sample_interval(
                    _FILING_SLIP, m, rng)
                basis += "_passed"
            return day, basis
        basis = "machine_lag"
        if lag_stats and lag_stats.get("p50"):
            lag = sample_interval(lag_stats, m, rng)
            basis = "comparable_lag"
        if live:
            late = lag <= elapsed_days
            if late.any():
                lag = lag.copy()
                lag[late] = float(elapsed_days) + sample_interval(
                    _FILING_SLIP, int(late.sum()), rng)
        return lag, basis

    # A filed review with a stated deadline (the HSR waiting period
    # "will expire on January 11") clears on that day unless extended.
    deadline_at = _offset(
        getattr(sim, "review_deadline", None), announcement_date,
    )
    use_deadline = (
        status == "filed" and deadline_at is not None
        and (not live or deadline_at > elapsed_days)
        and (filed_at is None or deadline_at > filed_at)
    )

    def clearance(filing, review, applies, extended):
        clear = filing + review
        if use_deadline:
            clear = np.where(applies & ~extended, deadline_at, clear)
        return clear

    lag, review, applies, extended = draw(n)
    filing, basis = filing_day(lag)
    clear = clearance(filing, review, applies, extended)

    if live:
        # Still open today: keep only draws that clear after today.
        for _ in range(6):
            bad = applies & (clear <= elapsed_days)
            k = int(bad.sum())
            if not k:
                break
            lag2, review2, applies2, extended2 = draw(k)
            filing2, _ = filing_day(lag2)
            # an open review applies; a redraw of the "not applicable"
            # branch is fine only for a review that has not started
            if status in ("filed", "extended"):
                review2 = np.where(applies2, review2, 0.0)
            clear2 = clearance(filing2, review2, applies2, extended2)
            filing[bad], clear[bad] = filing2, clear2
            applies[bad], extended[bad] = applies2, extended2
        bad = applies & (clear <= elapsed_days)
        if bad.any():
            # outlived every path: it is running long
            clear[bad] = float(elapsed_days) + sample_interval(
                _REVIEW_OVERRUN, int(bad.sum()), rng)
            extended[bad] = True

    filing = np.where(applies, filing, 0.0)
    clear = np.where(applies, clear, 0.0)
    dated = (
        filed_at is not None or expected_at is not None
        or status in ("filed", "extended")
    )
    return {
        "filing": filing, "clear": clear, "applies": applies,
        "extended": extended & applies, "dated": dated, "basis": basis,
    }


# ── Vote track ──────────────────────────────────────────

_PASSED = {"passed", "approved", "completed", "obtained"}
_VOTE_TYPES = {"shareholder_vote", "sh_vote"}
_DEF_PROXY_TYPES = {
    "sec_filing_definitive", "s4_effective", "proxy_mailed",
}
_PRELIM_PROXY_TYPES = {
    "proxy_filed", "proxy_filing", "sec_filing_proxy", "s4_filing",
    "sec_filing_prelim_s4",
}
_TENDER_EXPIRY_TYPES = {"tender_expired", "tender_offer_expiration"}


def vote_schedule(
    facts: Optional[dict],
    announcement_date: date,
    as_of: Optional[date] = None,
    is_tender: bool = False,
) -> dict:
    """What the deal's own rows say about the vote (or tender expiry).

    Returns ``{"day", "date", "status", "basis"}`` where *status* is
    ``passed`` | ``scheduled`` | ``estimated`` | ``unknown`` and *day*
    is days from announcement (None when unknown).  A deal with two
    votes is timed by the later one.
    """
    facts = facts or {}
    milestones = facts.get("milestones") or []
    out = {"day": None, "date": None, "status": "unknown", "basis": None}

    def result(d: date, status: str, basis: str) -> dict:
        return {
            "day": float((d - announcement_date).days), "date": d,
            "status": status, "basis": basis,
        }

    def milestone_dates(types: set, actual: bool) -> list[date]:
        col = "actual_date" if actual else "expected_date"
        # the journal carries stray dates from before the deal existed
        return [m[col] for m in milestones
                if m.get("milestone_type") in types and m.get(col)
                and m[col] >= announcement_date]

    if is_tender:
        done = milestone_dates(_TENDER_EXPIRY_TYPES, actual=True)
        if done:
            return result(max(done), "passed", "tender expired")
        due = milestone_dates(_TENDER_EXPIRY_TYPES, actual=False)
        if due:
            d = max(due)
            if as_of is None or d >= as_of:
                return result(d, "scheduled", "tender expiry date")
        return out

    passed: list[date] = []
    scheduled: list[date] = []
    pending_undated = False
    for v in facts.get("votes") or []:
        res = (v.get("result") or v.get("vote_status") or "").lower()
        when = v.get("result_date") or v.get("meeting_date")
        if res in _PASSED:
            if when:
                passed.append(when)
        elif v.get("meeting_date") and (
            as_of is None or v["meeting_date"] >= as_of
        ):
            scheduled.append(v["meeting_date"])
        else:
            pending_undated = True
    passed += milestone_dates(_VOTE_TYPES, actual=True)
    if not (facts.get("votes") or []):
        scheduled += [
            d for d in milestone_dates(_VOTE_TYPES, actual=False)
            if as_of is None or d >= as_of
        ]

    if scheduled:
        return result(max(scheduled), "scheduled", "meeting date")
    if passed and not pending_undated:
        return result(max(passed), "passed", "vote held")

    from datetime import timedelta
    definitive = milestone_dates(_DEF_PROXY_TYPES, actual=True)
    if definitive:
        d = max(definitive) + timedelta(days=DEF_PROXY_TO_VOTE_DAYS)
        if as_of is None or d >= as_of:
            return result(d, "estimated", "definitive proxy + 35 days")
    prelim = milestone_dates(_PRELIM_PROXY_TYPES, actual=True)
    if prelim and not definitive:
        d = min(prelim) + timedelta(days=PRELIM_PROXY_TO_VOTE_DAYS)
        if as_of is None or d >= as_of:
            return result(d, "estimated", "preliminary proxy + 75 days")
    return out
