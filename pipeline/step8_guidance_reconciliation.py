"""
Step 8: guidance checked against the approvals schedule.

The close distribution starts from guidance, so comparing its P50 to
guidance says little (that was defect TA-07).  This step compares
guidance with something that does not contain it: the deal's approvals
schedule on its own - every approval filed and cleared as modelled, the
vote, the DMA closing gap.

  aligned                 the schedule finishes inside the guided window
  schedule_ahead          it finishes well before the window opens
                          (guidance is conservative, or a condition is
                          missing from the map)
  schedule_past_guidance  the approvals cannot finish by the end of the
                          window: guidance is at risk
  guidance_passed         the window has gone by and the deal is open
  no_guidance             nothing usable was guided

It also checks the outside date: the share of the distribution that
closes by it, and whether P50 / P75 or the guidance itself run past it.
The outside date is a flag, not a cap on the estimate.

This step never changes P50/P75/P90.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Optional

from models.deal import DealParameters
from models.documents import ParsedMergerAgreement
from models.comparables import ComparableGroup
from models.state_machine import FullSimulationResult
from models.timeline import (
    DealTimingReport,
    GuidanceReconciliation,
    RiskFlag,
)

logger = logging.getLogger(__name__)

# The schedule is "ahead" when it finishes this long before the window
_AHEAD_DAYS = 45
# Tolerance past the end of the window before guidance is "at risk"
_PAST_TOLERANCE_DAYS = 0


def _binding_approval(timing_basis: dict) -> tuple[str, Optional[float]]:
    """The approval that clears last at P50, and that day."""
    best, best_day = "", None
    for key, a in (timing_basis.get("approvals") or {}).items():
        if a.get("applicability", 0) < 0.5:
            continue
        day = a.get("clear_p50")
        if day is not None and (best_day is None or day > best_day):
            best, best_day = key, day
    vote_day = (timing_basis.get("vote") or {}).get("day")
    if vote_day is not None and (best_day is None or vote_day > best_day):
        best, best_day = "shareholder vote", vote_day
    return best, best_day


async def reconcile_with_guidance(
    report: DealTimingReport,
    guidance_anchor: Optional[date],
    deal_params: DealParameters,
    merger_agreement: Optional[ParsedMergerAgreement],
    simulation: FullSimulationResult,
    comparable_groups: list[ComparableGroup],
    timeline_stats: Optional[dict],
    guidance_window=None,
    as_of: Optional[date] = None,
) -> DealTimingReport:
    """Compare guidance with the approvals schedule and the outside date."""
    ann = report.announcement_date
    basis = report.timing_basis or {}
    recon = GuidanceReconciliation(model_p50_date=report.p50_close_date)

    schedule_days = (basis.get("track_p50s") or {}).get("mechanism")
    if schedule_days is not None:
        recon.schedule_p50_date = ann + timedelta(days=int(schedule_days))
    binding, _ = _binding_approval(basis)
    recon.binding_approval = binding

    earliest = latest = midpoint = None
    if guidance_window is not None:
        earliest, latest = guidance_window.earliest, guidance_window.latest
        midpoint = guidance_window.midpoint
        recon.guidance_source = guidance_window.source
        recon.guidance_text = guidance_window.text
    elif guidance_anchor:
        earliest = latest = midpoint = guidance_anchor
        recon.guidance_source = "guidance"

    if midpoint is not None:
        recon.guidance_date = midpoint
        recon.guidance_earliest = earliest
        recon.guidance_latest = latest
        schedule = recon.schedule_p50_date
        if schedule:
            recon.gap_days = (midpoint - schedule).days
        if as_of and latest < as_of:
            recon.flag = "guidance_passed"
            recon.notes.append(
                f"Guidance ({recon.guidance_text or latest.isoformat()}) "
                f"ended {(as_of - latest).days} days ago and the deal is "
                f"open; the estimate rests on the schedule and the "
                f"historical lateness of guidance."
            )
        elif schedule and schedule > latest + timedelta(
            days=_PAST_TOLERANCE_DAYS
        ):
            recon.flag = "schedule_past_guidance"
            recon.unexplained_days = (schedule - latest).days
            recon.notes.append(
                f"The approvals schedule finishes around "
                f"{schedule.isoformat()}, {recon.unexplained_days} days "
                f"after the guided window ends"
                + (f"; last to clear: {binding}" if binding else "") + "."
            )
        elif schedule and schedule < earliest - timedelta(days=_AHEAD_DAYS):
            recon.flag = "schedule_ahead"
            recon.notes.append(
                f"The approvals schedule finishes around "
                f"{schedule.isoformat()}, "
                f"{(earliest - schedule).days} days before the guided "
                f"window opens. Guidance may be conservative, or a "
                f"condition is missing from the approvals map."
            )
        else:
            recon.flag = "aligned"
    else:
        recon.flag = "no_guidance"
        recon.notes.append(
            "No usable guidance: the estimate rests on the approvals "
            "schedule and the corpus duration model."
        )

    # ── Outside date ─────────────────────────────────────
    outside = report.outside_date
    if outside:
        recon.outside_date = outside
        recon.probability_by_outside_date = (
            report.probability_close_by_outside_date
        )
        if report.p50_close_date and report.p50_close_date > outside:
            recon.outside_date_flag = "p50_past_outside"
        elif report.p75_close_date and report.p75_close_date > outside:
            recon.outside_date_flag = "p75_past_outside"
        if latest and latest > outside:
            recon.notes.append(
                f"Guidance runs to {latest.isoformat()}, past the outside "
                f"date {outside.isoformat()}."
            )
            recon.outside_date_flag = (
                recon.outside_date_flag or "guidance_past_outside"
            )

    if recon.flag == "schedule_past_guidance":
        report.risk_flags.append(RiskFlag(
            flag="Guidance at risk",
            severity="high" if recon.unexplained_days > 45 else "medium",
            jurisdiction=binding or None,
            detail=recon.notes[0],
        ))
    elif recon.flag == "guidance_passed":
        report.risk_flags.append(RiskFlag(
            flag="Guidance has passed",
            severity="medium",
            detail=recon.notes[0],
        ))

    report.guidance_reconciliation = recon
    logger.info(
        f"Guidance reconciliation: {recon.flag} "
        f"(guidance {recon.guidance_date}, schedule "
        f"{recon.schedule_p50_date}, gap {recon.gap_days}d, "
        f"outside {recon.outside_date_flag or 'ok'})"
    )
    return report
