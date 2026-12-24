"""
Step 6: Timeline Assembly & Output

Builds the milestone table, scenario paths, risk flags, and summary
statistics.  Close-date predictions come from the **Monte Carlo
mixture model** (scoring.distribution): structural constraints
(regulatory clearance, shareholder vote) combine by per-sample max,
alternative estimators (mechanism chain, AFT/empirical corpus model,
guidance + residuals) combine as a weighted mixture, and P50/P75/P90
are read off the empirical quantiles of the final sample array.

Supports mid-deal re-prediction: pass ``as_of`` and
``observed_milestones`` to condition on elapsed time and realized
milestone dates.  ``as_of=None`` means a day-0 prediction
(backtest semantics — no conditioning, no today-floor).
"""
import logging
from datetime import date, timedelta
from config.calibration import load_calibration
from models.deal import DealParameters, DealStructure
from models.documents import ParsedMergerAgreement, PressReleaseData
from models.state_machine import FullSimulationResult
from models.timeline import (
    MilestoneRow, ScenarioPath, RiskFlag, DealTimingReport,
)
from pipeline.step2b_guidance_anchor import residuals_for_window
from scoring.aft import predict_quantiles
from scoring.distribution import build_close_distribution

logger = logging.getLogger(__name__)


def modeled_jurisdictions(
    simulation: FullSimulationResult,
) -> list[str]:
    """Jurisdictions the state-machine step actually simulated.

    Uses the mapped label (e.g. "STATE_PUC_CA") when present, else the
    machine's enum value; order preserved, duplicates dropped.  This is
    what timing_predictions.jurisdictions_modeled records (it was
    hard-coded to [] before 2026-09-13).
    """
    out: list[str] = []
    for jur in simulation.jurisdictions:
        label = jur.jurisdiction_label or jur.jurisdiction.value
        if label and label not in out:
            out.append(label)
    return out


def _ts_val(
    timeline_stats: dict, interval: str, pct: str,
) -> float:
    """Safely extract a percentile value from timeline_stats."""
    entry = timeline_stats.get(interval, {})
    val = entry.get(pct)
    return float(val) if val is not None else 0.0


async def assemble_timeline(
    simulation: FullSimulationResult,
    press_release: PressReleaseData | None,
    merger_agreement: ParsedMergerAgreement | None,
    deal_params: DealParameters,
    timeline_stats: dict | None = None,
    guidance_anchor: date | None = None,
    dma_close_gap: int = 3,
    as_of: date | None = None,
    observed_milestones: dict | None = None,
    guidance_window=None,
    vote: dict | None = None,
    approval_lags: dict | None = None,
    outside_date: date | None = None,
) -> DealTimingReport:
    """Assemble the final timeline report.

    The close distribution is guidance (midpoint + historical error)
    held to the approvals schedule: see ``scoring.distribution``.

    *guidance_window* is a ``GuidanceWindow`` (step 2b); *guidance_anchor*
    alone still works and is read as its midpoint.
    *as_of* is the prediction date: draws are conditioned on the deal
    still being open, and no percentile may fall before it.  ``None`` =
    day-0 prediction (backtests).
    *vote* is ``scoring.schedule.vote_schedule`` output.
    *observed_milestones* (legacy) maps milestone_type → realized date;
    only its shareholder_vote entry is still read, when *vote* is empty.
    """
    announcement = deal_params.announcement_date
    ts = timeline_stats or {}
    is_tender = (
        deal_params.deal_structure == DealStructure.TENDER
    )

    cal = load_calibration()

    if guidance_window is not None and guidance_anchor is None:
        guidance_anchor = guidance_window.midpoint
    guidance_days = None
    if guidance_anchor and guidance_anchor > announcement:
        guidance_days = float(
            (guidance_anchor - announcement).days
        )

    observed_offsets = None
    if observed_milestones:
        observed_offsets = {
            k: float((v - announcement).days)
            for k, v in observed_milestones.items()
            if v is not None and v > announcement
        }

    elapsed_days = None
    if as_of is not None and as_of > announcement:
        elapsed_days = float((as_of - announcement).days)

    aft_quantiles = None
    try:
        aft_quantiles = predict_quantiles(deal_params)
    except Exception as e:
        logger.warning(f"AFT quantiles failed: {e}")

    if outside_date is None and merger_agreement:
        outside_date = merger_agreement.outside_date
    outside_days = (
        float((outside_date - announcement).days) if outside_date else None
    )

    dist = build_close_distribution(
        simulation=simulation,
        timeline_stats=ts or None,
        aft_quantiles=aft_quantiles,
        guidance_days=guidance_days,
        guidance_residuals=residuals_for_window(
            guidance_window, cal.get("guidance"),
        ),
        is_tender=is_tender,
        dma_close_gap=dma_close_gap,
        weights=cal.get("track_weights"),
        elapsed_days=elapsed_days,
        observed=observed_offsets,
        announcement_date=announcement,
        vote=vote,
        approval_lags=approval_lags,
        outside_days=outside_days,
        guidance_earliest_days=(
            float((guidance_window.earliest - announcement).days)
            if guidance_window is not None else None
        ),
        seed=(deal_params.mars_deal_pk or 42),
    )

    if dist:
        p50_days = dist["p50"]
        p75_days = dist["p75"]
        p90_days = dist["p90"]
        logger.info(
            f"Close distribution: p50={p50_days:.0f}d "
            f"p75={p75_days:.0f}d p90={p90_days:.0f}d "
            f"base={dist['base']} floor_binds="
            f"{dist['floor_binding_share']:.0%} "
            f"p_extended={dist['p_extended_any']:.0%} "
            f"track_p50s={dist['track_p50s']}"
        )
    else:
        # Fallback: state-machine only
        p50_days = simulation.critical_path_duration_p50 or 0
        p75_days = simulation.critical_path_duration_p75 or 0
        p90_days = simulation.critical_path_duration_p90 or 0
        logger.warning(
            "No distribution tracks available — falling back "
            "to state-machine percentiles"
        )

    p50_date = (
        announcement + timedelta(days=int(p50_days))
        if p50_days else None
    )
    p75_date = (
        announcement + timedelta(days=int(p75_days))
        if p75_days else None
    )
    p90_date = (
        announcement + timedelta(days=int(p90_days))
        if p90_days else None
    )

    # A prediction made today can never have a close date in
    # the past (April-batch bug: P50s up to 407 days stale).
    if as_of is not None:
        floor = as_of + timedelta(days=1)
        if p50_date and p50_date < floor:
            p50_date = floor
        if p75_date and p75_date < floor:
            p75_date = floor
        if p90_date and p90_date < floor:
            p90_date = floor

    # ── Milestones ───────────────────────────────────────

    milestones = _build_milestones(
        simulation, merger_agreement, announcement, ts,
        dma_close_gap=dma_close_gap, dist=dist, vote=vote,
        is_tender=is_tender, as_of=as_of,
    )
    for ms in milestones:
        if ms.milestone == "Expected Close":
            ms.base_case_date = p50_date
            ms.extended_case_date = p75_date
            ms.stress_case_date = p90_date
            if dist:
                ms.date_basis = dist["base"]
            break

    # ── Scenarios ────────────────────────────────────────

    from output.scenario_builder import build_joint_scenarios
    scenarios = _build_scenarios(simulation, announcement)
    joint = build_joint_scenarios(simulation, announcement)
    if joint:
        scenarios = joint

    # ── Risk flags ───────────────────────────────────────

    risk_flags = _build_risk_flags(
        simulation, merger_agreement, as_of=as_of,
    )

    # Share of draws that close by the outside date, in percent
    prob_by_outside = None
    if dist and dist.get("probability_by_outside_date") is not None:
        prob_by_outside = round(
            dist["probability_by_outside_date"] * 100, 1
        )
        if p75_date and outside_date and p75_date > outside_date:
            risk_flags.append(RiskFlag(
                flag="Close may run past the outside date",
                severity=(
                    "high" if p50_date and p50_date > outside_date
                    else "medium"
                ),
                detail=(
                    f"{prob_by_outside:.0f}% of the distribution closes "
                    f"by the outside date {outside_date.isoformat()}"
                ),
            ))

    comp_count = ts.get("comp_count", 0) if ts else 0

    timing_basis = {}
    if dist:
        timing_basis = {
            k: dist[k] for k in (
                "base", "base_p50", "floor_p50", "floor_p90",
                "floor_binding_share", "p_extended_any", "track_p50s",
                "tracks_used", "approvals", "vote", "conditioned",
            )
        }
        if isinstance(timing_basis["vote"].get("day"), float):
            timing_basis["vote"] = dict(timing_basis["vote"])
    if guidance_window is not None:
        timing_basis["guidance"] = {
            "source": guidance_window.source,
            "text": guidance_window.text,
            "earliest": guidance_window.earliest.isoformat(),
            "latest": guidance_window.latest.isoformat(),
            "midpoint": guidance_window.midpoint.isoformat(),
        }

    return DealTimingReport(
        acquirer=deal_params.acquirer_name,
        target=deal_params.target_name,
        deal_value_usd=deal_params.deal_value_usd,
        announcement_date=announcement,
        milestones=milestones,
        scenarios=scenarios,
        risk_flags=risk_flags,
        p50_close_date=p50_date,
        p75_close_date=p75_date,
        p90_close_date=p90_date,
        probability_close_by_outside_date=prob_by_outside,
        outside_date=outside_date,
        critical_path_jurisdiction=(
            simulation.critical_path_jurisdiction
        ),
        enforcement_regime="normal",
        comparable_deals_used=comp_count,
        jurisdictions_modeled=modeled_jurisdictions(simulation),
        timing_basis=timing_basis,
        generated_at=date.today().isoformat(),
    )


_BASIS_NOTES = {
    "filed": "Filed (actual date)",
    "filed_undated": "Filed; filing date not recorded",
    "mars_expected": "Expected filing date from MARS",
    "mars_expected_passed": "Expected filing date passed without a filing",
    "dma_deadline": "DMA file-by date",
    "dma_deadline_passed": "DMA file-by date passed without a filing",
    "comparable_lag": "Filing lag on comparable deals",
    "machine_lag": "Typical filing lag for this review",
    "cleared": "Cleared",
}


def _build_milestones(
    simulation: FullSimulationResult,
    merger_agreement: ParsedMergerAgreement | None,
    announcement: date,
    timeline_stats: dict | None = None,
    dma_close_gap: int = 3,
    dist: dict | None = None,
    vote: dict | None = None,
    is_tender: bool = False,
    as_of: date | None = None,
) -> list[MilestoneRow]:
    """The schedule as a table: a filing row and a clearance row per
    approval, the vote (or tender expiry), and the close.

    Dates that have happened are shown as actual.  For a pending
    approval the base case is the clean review, the extended case the
    extended review (with its probability on the row), the stress case
    the long end of the extended review.
    """
    ts = timeline_stats or {}
    if dist is None:
        dist = build_close_distribution(
            simulation=simulation, timeline_stats=ts or None,
            announcement_date=announcement, vote=vote,
            is_tender=is_tender, dma_close_gap=dma_close_gap,
        ) or {}
    approvals = dist.get("approvals") or {}
    milestones: list[MilestoneRow] = []

    def day(offset) -> date | None:
        if offset is None:
            return None
        return announcement + timedelta(days=int(round(offset)))

    efforts = (
        (merger_agreement.efforts_standard or "") if merger_agreement else ""
    )

    filing_rows, clearance_rows = [], []
    for jur_sim in simulation.jurisdictions:
        label = jur_sim.jurisdiction_label or jur_sim.jurisdiction.value
        a = approvals.get(label)
        # Rare possibilities stay in the distribution but are not dated
        # filing obligations.
        if a is None or jur_sim.applicability < 0.5:
            continue
        basis = a["basis"]
        note = _BASIS_NOTES.get(basis, basis)
        deadline = jur_sim.contractual_filing_deadline
        if (deadline is None and jur_sim.expected_filing_date
                and jur_sim.expected_filing_basis == "dma_deadline"):
            deadline = jur_sim.expected_filing_date

        filed = jur_sim.filing_date
        if filed or jur_sim.status in ("filed", "extended", "cleared"):
            filing_rows.append(MilestoneRow(
                milestone=f"{label} Filing", jurisdiction=label,
                contractual_deadline=deadline,
                base_case_date=filed, actual_date=filed,
                extended_case_date=filed, stress_case_date=filed,
                status="passed",
                date_basis="filed" if filed else "filed_undated",
                notes=("Filed" if filed
                       else "Filed; filing date not recorded"),
            ))
        else:
            dated = basis in ("mars_expected", "dma_deadline")
            filing_rows.append(MilestoneRow(
                milestone=f"{label} Filing", jurisdiction=label,
                contractual_deadline=deadline,
                base_case_date=day(a["filing_p50"]),
                extended_case_date=day(a["filing_p75"]),
                stress_case_date=day(a["filing_p90"]),
                status="expected" if dated else "estimated",
                date_basis=basis,
                risk_flags=(
                    ["filing overdue"] if basis.endswith("_passed") else []
                ),
                notes=note + (f"; DMA: {efforts}" if efforts else ""),
            ))

        if jur_sim.status == "cleared":
            cleared = jur_sim.clearance_date
            clearance_rows.append(MilestoneRow(
                milestone=f"{label} Clearance", jurisdiction=label,
                base_case_date=cleared, actual_date=cleared,
                extended_case_date=cleared, stress_case_date=cleared,
                status="passed", date_basis="cleared",
                notes=("Cleared" if cleared
                       else "Cleared; date not recorded"),
            ))
            continue
        p_ext = a["p_extended"]
        base = a["clean_p50"] if a["clean_p50"] is not None else a["clear_p50"]
        if a["extended_p50"] is not None:
            extended, stress = a["extended_p50"], a["extended_p90"]
        else:
            extended = a["clean_p90"] or a["clear_p75"]
            stress = a["clear_p90"]
        flags = []
        if jur_sim.status == "extended":
            flags.append("extended review in progress")
        elif p_ext >= 0.15:
            flags.append(f"extended review {p_ext:.0%}")
        clearance_rows.append(MilestoneRow(
            milestone=f"{label} Clearance", jurisdiction=label,
            contractual_deadline=jur_sim.review_deadline,
            base_case_date=day(base),
            extended_case_date=day(max(extended, base)),
            stress_case_date=day(max(stress, extended, base)),
            status="expected" if a["dated"] else "estimated",
            date_basis=basis,
            extended_probability=round(p_ext, 3),
            risk_flags=flags,
            notes=(
                "In extended review" if jur_sim.status == "extended"
                else f"Base: clean review. Extended review {p_ext:.0%}"
            ),
        ))

    milestones.extend(filing_rows)
    milestones.extend(clearance_rows)

    # ── Vote / tender ────────────────────────────────────
    vote = vote or dist.get("vote") or {}
    name = "Tender Expiry" if is_tender else "Shareholder Vote"
    if vote.get("day") is not None:
        d = vote.get("date") or day(vote["day"])
        passed = vote.get("status") == "passed"
        milestones.append(MilestoneRow(
            milestone=name, jurisdiction="SEC",
            base_case_date=d, extended_case_date=d, stress_case_date=d,
            actual_date=d if passed else None,
            status=vote.get("status") or "estimated",
            date_basis=vote.get("basis") or "",
            notes=(vote.get("basis") or "").capitalize(),
        ))
    elif not is_tender and _ts_val(ts, "announcement_to_vote", "p50"):
        floor = (
            (as_of - announcement).days + 1 if as_of else 0
        )
        milestones.append(MilestoneRow(
            milestone=name, jurisdiction="SEC",
            base_case_date=day(max(
                _ts_val(ts, "announcement_to_vote", "p50"), floor)),
            extended_case_date=day(max(
                _ts_val(ts, "announcement_to_vote", "p75"), floor)),
            stress_case_date=day(max(
                _ts_val(ts, "announcement_to_vote", "p90"), floor)),
            status="estimated", date_basis="comparable_interval",
            notes="Announcement-to-vote interval on comparable deals",
        ))

    # ── Close ────────────────────────────────────────────
    milestones.append(MilestoneRow(
        milestone="Expected Close", jurisdiction="ALL",
        contractual_deadline=(
            merger_agreement.outside_date if merger_agreement else None
        ),
        base_case_date=day(dist.get("p50")),
        extended_case_date=day(dist.get("p75")),
        stress_case_date=day(dist.get("p90")),
        status="estimated", date_basis=dist.get("base") or "",
        notes=(
            f"P50 / P75 / P90. Closing {dma_close_gap} business days "
            f"after the last condition (DMA)"
        ),
    ))
    return milestones


def _build_scenarios(
    simulation: FullSimulationResult, announcement: date,
) -> list[ScenarioPath]:
    """Build joint scenario paths across all jurisdictions."""
    scenarios = []

    if not simulation.jurisdictions:
        return scenarios

    # Scenario 1: Clean — all Phase 1 / initial clears
    clean_prob = 1.0
    clean_duration = 0
    clean_paths = {}
    for jur_sim in simulation.jurisdictions:
        clean_path = None
        for p in jur_sim.possible_paths:
            if p.is_terminal_clear and not p.states:
                clean_path = p
                break
            if p.is_terminal_clear and "Clean" in p.path_label:
                clean_path = p
                break
        if not clean_path and jur_sim.possible_paths:
            clean_path = jur_sim.possible_paths[0]
        if clean_path:
            clean_prob *= clean_path.path_probability
            clean_duration = max(clean_duration, clean_path.total_duration_days_p50)
            clean_paths[jur_sim.jurisdiction.value] = clean_path.path_id

    scenarios.append(ScenarioPath(
        scenario_name="Clean — No Extended Reviews",
        probability_pct=round(clean_prob * 100, 1),
        expected_close_date=announcement + timedelta(days=clean_duration),
        duration_days=clean_duration,
        description="All jurisdictions clear at initial review / Phase 1",
        jurisdiction_paths=clean_paths,
    ))

    # Scenario 2+: Extended reviews per jurisdiction
    for jur_sim in simulation.jurisdictions:
        for path in jur_sim.possible_paths:
            if not path.is_terminal_clear or not path.states:
                continue
            if "Phase 2" in path.path_label or "Second Request" in path.path_label:
                scenarios.append(ScenarioPath(
                    scenario_name=f"{jur_sim.jurisdiction.value} Extended Review",
                    probability_pct=round(path.path_probability * 100, 1),
                    expected_close_date=announcement + timedelta(days=path.total_duration_days_p75),
                    duration_days=path.total_duration_days_p75,
                    description=path.path_label,
                    jurisdiction_paths={jur_sim.jurisdiction.value: path.path_id},
                ))

    # Scenario: Break
    break_prob = 0.0
    for jur_sim in simulation.jurisdictions:
        for path in jur_sim.possible_paths:
            if not path.is_terminal_clear:
                break_prob += path.path_probability
    if break_prob > 0.01:
        scenarios.append(ScenarioPath(
            scenario_name="Break — Deal Terminates",
            probability_pct=round(min(break_prob, 1.0) * 100, 1),
            duration_days=0,
            description="Deal fails to close due to regulatory block or walk-away",
        ))

    # Normalize probabilities
    total = sum(s.probability_pct for s in scenarios)
    if total > 0 and total != 100:
        for s in scenarios:
            s.probability_pct = round(s.probability_pct / total * 100, 1)

    scenarios.sort(key=lambda s: s.probability_pct, reverse=True)
    return scenarios


def _build_risk_flags(
    simulation: FullSimulationResult,
    merger_agreement: ParsedMergerAgreement | None,
    as_of: date | None = None,
) -> list[RiskFlag]:
    """Build risk flag list from simulation results."""
    flags = []

    for jur_sim in simulation.jurisdictions:
        jur = jur_sim.jurisdiction_label or jur_sim.jurisdiction.value

        if jur_sim.status == "extended":
            flags.append(RiskFlag(
                flag="Extended review in progress",
                severity="high", jurisdiction=jur,
                detail=(
                    f"{jur} is in an extended review"
                    + (f" since {jur_sim.extended_start_date.isoformat()}"
                       if jur_sim.extended_start_date else "")
                ),
            ))
            continue
        if jur_sim.status == "cleared":
            continue
        if (as_of and jur_sim.status == "not_filed"
                and jur_sim.expected_filing_date
                and jur_sim.expected_filing_date < as_of):
            late = (as_of - jur_sim.expected_filing_date).days
            source = (
                "DMA file-by date"
                if jur_sim.expected_filing_basis == "dma_deadline"
                else "expected filing date"
            )
            flags.append(RiskFlag(
                flag=f"{jur} filing overdue by {late} days",
                severity="high" if late > 30 else "medium",
                jurisdiction=jur,
                detail=(
                    f"{source} {jur_sim.expected_filing_date.isoformat()} "
                    f"has passed and MARS shows no filing"
                ),
            ))

        # Second request / Phase 2 probability flags
        for path in jur_sim.possible_paths:
            if "Second Request" in path.path_label and path.path_probability > 0.15:
                flags.append(RiskFlag(
                    flag=f"Second request probability: {path.path_probability:.0%}",
                    severity="high" if path.path_probability > 0.25 else "medium",
                    jurisdiction=jur,
                    detail=f"{jur} second request probability elevated",
                ))
            if "Phase 2" in path.path_label and path.path_probability > 0.10:
                flags.append(RiskFlag(
                    flag=f"Phase 2 probability: {path.path_probability:.0%}",
                    severity="high" if path.path_probability > 0.20 else "medium",
                    jurisdiction=jur,
                    detail=f"{jur} Phase 2 referral probability elevated",
                ))

    # Ticking fee flag
    if merger_agreement and merger_agreement.has_ticking_fee:
        flags.append(RiskFlag(
            flag="Ticking fee active",
            severity="low",
            detail=merger_agreement.ticking_fee_details or "Ticking fee applies",
        ))

    return flags
