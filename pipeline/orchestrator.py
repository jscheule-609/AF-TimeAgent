"""
Main pipeline orchestrator.

Runs the full pipeline with proper parallelism and error handling.
"""
import asyncio
import logging
from models.deal import DealInput
from models.timeline import DealTimingReport
from pipeline.step0_validation import validate_deal
from pipeline.step1_press_release import parse_deal_press_release
from pipeline.step2_document_ingestion import ingest_documents
from pipeline.step3_comparables import (
    approval_lags_from_summary, find_comparables, summarize_comparables,
)
from pipeline.step4_antitrust import assess_antitrust_overlap
from pipeline.step5_regulatory_map import map_jurisdictions
from pipeline.step5_5_state_machine import simulate_regulatory_paths
from pipeline.step6_timeline import assemble_timeline
from pipeline.step7_prediction_log import (
    build_input_snapshot_ref,
    log_prediction,
    PredictionNotStoredError,
)

logger = logging.getLogger(__name__)


def snapshot_extra(
    report, *, as_of, guidance_window, regulatory_map, geo_revenue,
    backtest: bool = False,
) -> dict:
    """What the prediction was computed from, for input_snapshot_ref:
    the guidance used, how the distribution was built, each approval
    with its source and dates, and the comparables' summary."""
    basis = dict(report.timing_basis or {})
    approvals_q = basis.pop("approvals", {}) or {}
    summary = dict(report.comparable_summary or {})
    summary.pop("top_deals", None)
    summary.pop("slowest_deals", None)
    extra = {
        "as_of": as_of,
        "guidance_anchor": (
            guidance_window.midpoint if guidance_window else None
        ),
        "timing_basis": basis,
        "approvals": [
            {
                "key": r.jurisdiction, "source": r.source,
                "status": r.status,
                "applicability": r.applicability,
                "filing_date": r.filing_date,
                "expected_filing_date": r.expected_filing_date,
                "expected_filing_basis": r.expected_filing_basis,
                "clearance_date": r.clearance_date,
                "p_extended": (approvals_q.get(r.jurisdiction) or {}).get(
                    "p_extended"),
            }
            for r in regulatory_map
        ],
        "geographic_revenue_source": (
            "mars" if geo_revenue else "not_in_mars"
        ),
        "comparable_summary": summary,
    }
    if backtest:
        extra["backtest"] = True
    return extra


class PipelineError(Exception):
    """Error raised during pipeline execution."""
    def __init__(self, step: str, message: str, partial_report: DealTimingReport | None = None):
        self.step = step
        self.partial_report = partial_report
        super().__init__(f"Pipeline failed at {step}: {message}")


async def run_timing_estimation(
    deal_input: DealInput,
    external_signals: list[str] | None = None,
    external_overlap: dict | None = None,
    persist: bool = True,
) -> DealTimingReport:
    """
    Main entry point. Runs the full pipeline.

    ``persist=False`` computes the report and writes nothing: no row in
    timing_predictions, ``report.prediction_id`` stays None
    (scripts.batch_run --dry-run).

    Stage 0: Validation
    Stage 1: Base timing - company guidance - and what MARS knows about
             the deal's approvals, vote and geography; documents
    Stage 2: Comparables (acquirer history, industry) with their
             approvals and drivers; antitrust overlap
    Stage 3: Approvals map (reviews, filings, conditions, revenue by
             geography, precedent) and review simulation
    Stage 4: Base timeline with filing dates, extended by review risk;
             guidance checked against it; prediction logged
    """
    logger.info(f"Starting timing estimation: {deal_input.acquirer_ticker} / {deal_input.target_ticker}")

    # ═══════════════════════════════════════════════════════
    # Stage 0: Validation
    # ═══════════════════════════════════════════════════════
    validation = await validate_deal(deal_input)
    if not validation.is_valid:
        raise PipelineError("step0_validation", f"Validation failed: {validation.errors}")

    deal_params = validation.deal_params
    logger.info(f"Deal validated: {deal_params.acquirer_name} / {deal_params.target_name}")

    if validation.warnings:
        for w in validation.warnings:
            logger.warning(f"Validation warning: {w}")

    # ═══════════════════════════════════════════════════════
    # Stage 1: Press release + Documents (parallel)
    # ═══════════════════════════════════════════════════════
    try:
        press_release_data, (tenk_acquirer, tenk_target, merger_agreement) = (
            await asyncio.gather(
                parse_deal_press_release(deal_params),
                ingest_documents(deal_params),
            )
        )
    except Exception as e:
        logger.error(f"Stage 1 failed: {e}")
        raise PipelineError("stage1_ingestion", str(e))

    logger.info(
        f"Stage 1 complete — Press release: {'found' if press_release_data.raw_timing_language else 'not found'}, "
        f"10-K acquirer: {'yes' if tenk_acquirer else 'no'}, "
        f"10-K target: {'yes' if tenk_target else 'no'}, "
        f"Merger agreement: {'yes' if merger_agreement else 'no'}"
    )

    # ═══════════════════════════════════════════════════════
    # Stage 1b: Guidance (the base timing) and the deal's own facts
    # ═══════════════════════════════════════════════════════
    from datetime import date as _date
    as_of = _date.today()
    guidance_window = None
    facts = None
    geo_revenue = None
    dma_close_gap = 3
    if deal_params.mars_deal_pk:
        try:
            from pipeline.step2b_guidance_anchor import (
                load_guidance_window, parse_dma_close_gap_days,
            )
            guidance_window = await load_guidance_window(
                deal_params.mars_deal_pk, deal_params.announcement_date,
            )
        except Exception as e:
            logger.warning(f"Guidance load failed: {e}")
        try:
            from db.queries_approvals import (
                load_approval_facts, load_geographic_revenue,
            )
            facts = await load_approval_facts(deal_params.mars_deal_pk)
            geo_revenue = await load_geographic_revenue(
                deal_params.mars_deal_pk,
            )
            dma_text = (facts.get("deal") or {}).get("closing_guidance_dma")
            if dma_text:
                dma_close_gap = parse_dma_close_gap_days(dma_text)
        except Exception as e:
            logger.warning(f"Approval facts load failed: {e}")
    guidance_anchor = guidance_window.midpoint if guidance_window else None
    logger.info(
        "Guidance: %s",
        f"{guidance_window.text!r} ({guidance_window.source}) -> "
        f"{guidance_window.earliest} to {guidance_window.latest}"
        if guidance_window else "none usable",
    )

    # ═══════════════════════════════════════════════════════
    # Stage 2: Comparables + Antitrust (parallel)
    # ═══════════════════════════════════════════════════════
    try:
        overlap_assessment, comparable_groups = await asyncio.gather(
            assess_antitrust_overlap(
                tenk_acquirer, tenk_target, deal_params.mars_deal_pk,
                external_signals=external_signals,
                external_overlap=external_overlap,
            ),
            find_comparables(deal_params, tenk_acquirer, tenk_target, merger_agreement),
        )
    except Exception as e:
        logger.error(f"Stage 2 failed: {e}")
        raise PipelineError("stage2_analysis", str(e))

    # The deal is never its own comparable.
    for group in comparable_groups:
        group.deals = [
            d for d in group.deals if d.deal_pk != deal_params.mars_deal_pk
        ]
        group.count = len(group.deals)
    comparable_summary = await summarize_comparables(comparable_groups)

    total_comps = sum(g.count for g in comparable_groups)
    logger.info(
        f"Stage 2 complete — Overlap: {overlap_assessment.overlap_type}/{overlap_assessment.overlap_severity}, "
        f"Comparables: {total_comps}, "
        f"drivers: {comparable_summary.get('drivers') or []}"
    )

    # ═══════════════════════════════════════════════════════
    # Stage 3: Approvals map + Simulation (sequential)
    # ═══════════════════════════════════════════════════════
    try:
        regulatory_map = await map_jurisdictions(
            tenk_acquirer, tenk_target, merger_agreement,
            comparable_groups,
            mars_deal_pk=deal_params.mars_deal_pk,
            deal_params=deal_params,
            facts=facts,
            geo_revenue=geo_revenue,
            comparable_summary=comparable_summary,
        )
        logger.info(
            "Approvals mapped: %s",
            [(r.jurisdiction, r.status, r.source) for r in regulatory_map],
        )

        simulation = await simulate_regulatory_paths(
            regulatory_map, overlap_assessment, comparable_groups,
            deal_params, merger_agreement,
        )
        logger.info(f"Simulation complete — Critical path: {simulation.critical_path_jurisdiction}")
    except Exception as e:
        logger.error(f"Stage 3 failed: {e}")
        raise PipelineError("stage3_simulation", str(e))

    # ═══════════════════════════════════════════════════════
    # Stage 3b: Vote track and intervals from the comparables
    # ═══════════════════════════════════════════════════════
    from models.deal import DealStructure as _DealStructure
    from scoring.schedule import vote_schedule
    vote = vote_schedule(
        facts, deal_params.announcement_date, as_of=as_of,
        is_tender=(
            getattr(deal_params, "deal_structure", None)
            == _DealStructure.TENDER
        ),
    )
    timeline_stats = None
    try:
        from db.queries_comparables import get_target_prior_deals
        from pipeline.step3b_timeline_calibration import (
            calibrate_deal_timeline,
        )
        target_prior = await get_target_prior_deals(
            deal_params.target_name,
        )
        target_prior = [
            r for r in target_prior
            if r.get("deal_pk") != deal_params.mars_deal_pk
        ]
        timeline_stats = await calibrate_deal_timeline(
            comparable_groups, target_prior,
        )
        logger.info(
            f"Timeline calibration: "
            f"{timeline_stats.get('comp_count', 0)} comps, "
            f"{timeline_stats.get('comp_with_milestones', 0)} "
            f"with milestones"
        )
    except Exception as e:
        logger.warning(
            f"Timeline calibration failed (using state machine "
            f"fallback): {e}"
        )

    # ═══════════════════════════════════════════════════════
    # Stage 4: Timeline assembly + Prediction logging
    # ═══════════════════════════════════════════════════════
    outside_date = (facts or {}).get("outside", {}).get("outside_date")
    try:
        report = await assemble_timeline(
            simulation, press_release_data,
            merger_agreement, deal_params,
            timeline_stats=timeline_stats,
            guidance_anchor=guidance_anchor,
            dma_close_gap=dma_close_gap,
            as_of=as_of,
            guidance_window=guidance_window,
            vote=vote,
            approval_lags=approval_lags_from_summary(comparable_summary),
            outside_date=outside_date,
        )
        report.overlap_type = overlap_assessment.overlap_type
        report.overlap_severity = overlap_assessment.overlap_severity
        report.comparable_deals_used = total_comps
        report.comparable_summary = comparable_summary
    except Exception as e:
        logger.error(f"Timeline assembly failed: {e}")
        raise PipelineError("stage4_assembly", str(e))

    # ═══════════════════════════════════════════════════════
    # Stage 4b: Guidance checked against the approvals schedule
    # ═══════════════════════════════════════════════════════
    try:
        from pipeline.step8_guidance_reconciliation import (
            reconcile_with_guidance,
        )
        report = await reconcile_with_guidance(
            report, guidance_anchor, deal_params,
            merger_agreement, simulation,
            comparable_groups, timeline_stats,
            guidance_window=guidance_window, as_of=as_of,
        )
    except Exception as e:
        logger.warning(
            f"Guidance reconciliation failed: {e}"
        )

    if not persist:
        logger.info(
            f"Dry run, nothing stored — P50: {report.p50_close_date}, "
            f"P75: {report.p75_close_date}, P90: {report.p90_close_date}"
        )
        return report

    # Log prediction.  Append-only: a new row per run, with a reference
    # to the inputs it was computed from.  A row that was not written is a
    # failed run (TA-02): PredictionNotStoredError reaches the entry point
    # (API -> HTTP 500, batch_run -> FAIL + exit 1, listener -> error log).
    try:
        snapshot_ref = build_input_snapshot_ref(
            report,
            deal_updated_at=getattr(
                deal_params, "mars_deal_updated_at", None,
            ),
            comparable_deal_pks=[
                d.deal_pk for g in comparable_groups for d in g.deals
            ],
            extra=snapshot_extra(
                report, as_of=as_of, guidance_window=guidance_window,
                regulatory_map=regulatory_map,
                geo_revenue=geo_revenue,
            ),
        )
        await log_prediction(
            report, deal_params.mars_deal_pk,
            input_snapshot_ref=snapshot_ref,
        )
    except PredictionNotStoredError:
        raise
    except Exception as e:
        logger.error(f"Prediction logging failed: {e}")
        raise PredictionNotStoredError(str(e), report=report) from e

    logger.info(
        f"Pipeline complete — P50: {report.p50_close_date}, "
        f"P75: {report.p75_close_date}, P90: {report.p90_close_date}"
    )

    return report
