"""
Step 2 of the engine: comparable deals and what they say.

Two groups: the acquirer's own prior deals (matched on party id / CIK)
and recent deals in the same industry.  Size-matched deals are a
fallback only, used when the two together are too few to say anything.

``summarize_comparables`` then reads every review those deals went
through and reports which approvals they needed, how long each took to
file and to clear, how often a review was extended, and what drove the
long ones.  The summary informs the approvals map (as a suggestion) and
the filing lags of the schedule; it does not set the close date.
"""
import logging
import numpy as np
from datetime import date
from models.deal import DealParameters, classify_buyer_type
from models.documents import ParsedTenK, ParsedMergerAgreement
from models.comparables import ComparableDeal, ComparableGroup, ComparableSource, RegulatoryMilestone
from models.antitrust import OverlapAssessment
from scoring.similarity import compute_similarity_score
from scoring.feature_weights import compute_time_weight
from db.queries_comparables import (
    get_acquirer_prior_deals, get_sector_comparable_deals,
    get_size_matched_deals, get_regulatory_milestones,
)
from config.settings import Settings

logger = logging.getLogger(__name__)


async def find_comparables(
    deal_params: DealParameters,
    tenk_acquirer: ParsedTenK | None,
    tenk_target: ParsedTenK | None,
    merger_agreement: ParsedMergerAgreement | None,
    overlap: OverlapAssessment | None = None,
) -> list[ComparableGroup]:
    """Find and score three groups of comparable deals."""
    import asyncio
    settings = Settings()

    # Query all three groups in parallel
    group_i_raw, group_ii_raw, group_iii_raw = await asyncio.gather(
        get_acquirer_prior_deals(
            deal_params.acquirer_name, settings.max_comparables_per_group,
            party_id=deal_params.acquirer_party_id,
            cik=deal_params.acquirer_cik or None,
        ),
        get_sector_comparable_deals(deal_params.industry, settings.comparable_lookback_years, settings.max_comparables_per_group),
        get_size_matched_deals(deal_params.deal_value_usd, settings.comparable_lookback_years, settings.max_comparables_per_group),
        return_exceptions=True,
    )

    # Handle errors gracefully
    if isinstance(group_i_raw, Exception):
        logger.warning(f"Acquirer history query failed: {group_i_raw}")
        group_i_raw = []
    if isinstance(group_ii_raw, Exception):
        logger.warning(f"Sector query failed: {group_ii_raw}")
        group_ii_raw = []
    if isinstance(group_iii_raw, Exception):
        logger.warning(f"Size query failed: {group_iii_raw}")
        group_iii_raw = []

    # Build deal jurisdictions set from merger agreement
    deal_jurisdictions = set()
    if merger_agreement:
        deal_jurisdictions = set(merger_agreement.required_regulatory_approvals)

    # Use a default overlap if none provided
    if overlap is None:
        overlap = OverlapAssessment()

    # Process each group
    groups = []
    for raw_deals, source in [
        (group_i_raw, ComparableSource.ACQUIRER_HISTORY),
        (group_ii_raw, ComparableSource.SECTOR_MATCH),
        (group_iii_raw, ComparableSource.SIZE_MATCH),
    ]:
        deals = []
        for row in raw_deals:
            comp = _row_to_comparable(row, source)
            score, features = compute_similarity_score(
                deal_params, overlap, comp, deal_jurisdictions,
                half_life_months=settings.time_weight_half_life_months,
            )
            # Time weight
            if comp.close_date:
                months = (date.today() - comp.close_date).days / 30.44
            else:
                months = (date.today() - comp.announcement_date).days / 30.44
            tw = compute_time_weight(months, settings.time_weight_half_life_months)

            comp.similarity_score = score
            comp.feature_scores = features
            comp.time_weight = tw
            comp.weighted_score = score * tw
            deals.append(comp)

        # Sort by weighted score
        deals.sort(key=lambda d: d.weighted_score, reverse=True)

        group = _build_group(deals, source)
        groups.append(group)

    # Size alone says little about timing: the size group is kept only
    # when the acquirer and industry groups cannot carry the estimate.
    primary = {d.deal_pk for g in groups[:2] for d in g.deals}
    if len(primary) >= MIN_PRIMARY_COMPARABLES:
        groups = groups[:2]

    return groups


MIN_PRIMARY_COMPARABLES = 5
# Fewest observations for a lag / review length to be reported
_MIN_OBS = 3


def _pct(values: list[float]) -> dict | None:
    if len(values) < _MIN_OBS:
        return None
    p50, p75, p90 = np.percentile(values, [50, 75, 90])
    return {"p50": round(float(p50), 1), "p75": round(float(p75), 1),
            "p90": round(float(p90), 1), "n": len(values)}


def build_comparable_summary(
    groups: list[ComparableGroup], reviews: list[dict],
) -> dict:
    """What the comparables needed and what drove their timing.

    *reviews* are ``get_comparable_reviews`` rows for the deals in
    *groups*.  Pure function.
    """
    from pipeline.step5_regulatory_map import approval_key

    deals: dict[int, ComparableDeal] = {}
    for g in groups:
        for d in g.deals:
            deals.setdefault(d.deal_pk, d)
    acquirer_pks = {
        d.deal_pk for g in groups
        if g.source == ComparableSource.ACQUIRER_HISTORY for d in g.deals
    }
    if not deals:
        return {}

    per_deal: dict[int, dict[str, dict]] = {pk: {} for pk in deals}
    for r in reviews:
        pk = r.get("deal_pk")
        if pk not in per_deal:
            continue
        key = approval_key(
            r.get("review_family"), r.get("jurisdiction_code"),
            r.get("regulator_name"), r.get("agency"),
        )
        if not key:
            continue
        entry = per_deal[pk].setdefault(
            key, {"lag": None, "review": None, "extended": False},
        )
        ann, filed, cleared = (
            r.get("date_announced"), r.get("filing_date"),
            r.get("clearance_date"),
        )
        if ann and filed and 0 <= (filed - ann).days <= 720:
            lag = (filed - ann).days
            entry["lag"] = lag if entry["lag"] is None else min(
                entry["lag"], lag)
        if filed and cleared and 0 < (cleared - filed).days <= 1100:
            days = (cleared - filed).days
            entry["review"] = max(entry["review"] or 0, days)
        if r.get("phase_2_start_date") or r.get("review_status") in (
            "phase_2", "phase_3", "blocked",
        ):
            entry["extended"] = True

    # Fall back to the flags on the comparable rows when a deal has no
    # review rows of its own in *reviews* (older callers, tests).
    for pk, d in deals.items():
        if per_deal[pk]:
            continue
        for jur in d.jurisdictions_required:
            per_deal[pk][jur] = {
                "lag": None, "review": None,
                "extended": (
                    (jur == "HSR" and d.had_second_request)
                    or (jur == "EC" and d.had_ec_phase_2)
                    or (jur == "CMA" and d.had_cma_phase_2)
                ),
            }

    total = len(deals)
    approvals: dict[str, dict] = {}
    keys = {k for entries in per_deal.values() for k in entries}
    for key in sorted(keys):
        with_key = [pk for pk, e in per_deal.items() if key in e]
        entries = [per_deal[pk][key] for pk in with_key]
        acq_n = sum(1 for pk in with_key if pk in acquirer_pks)
        approvals[key] = {
            "n": len(with_key), "of": total,
            "rate": round(len(with_key) / total, 3),
            "basis": "comparable deals",
            "acquirer_n": acq_n, "acquirer_of": len(acquirer_pks),
            "filing_lag_days": _pct(
                [e["lag"] for e in entries if e["lag"] is not None]),
            "review_days": _pct(
                [e["review"] for e in entries if e["review"]]),
            "extended_n": sum(1 for e in entries if e["extended"]),
            "extended_rate": round(
                sum(1 for e in entries if e["extended"]) / len(entries), 3),
        }

    closed = [d for d in deals.values()
              if d.timeline_days and d.timeline_days > 0]
    days = [float(d.timeline_days) for d in closed]

    def deal_line(d: ComparableDeal) -> dict:
        entries = per_deal.get(d.deal_pk, {})
        return {
            "deal_pk": d.deal_pk, "acquirer": d.acquirer,
            "target": d.target,
            "announced": d.announcement_date.isoformat(),
            "days_to_close": d.timeline_days,
            "outcome": d.deal_outcome,
            "source": d.source.value,
            "approvals": sorted(entries),
            "extended": sorted(k for k, e in entries.items()
                               if e["extended"]),
        }

    # Drivers: what separates the slow comparables from the rest
    drivers: list[str] = []
    if len(days) >= 4:
        median = float(np.median(days))
        slow = [d for d in closed if d.timeline_days > median]
        fast = [d for d in closed if d.timeline_days <= median]

        def share(group, test) -> float:
            return sum(1 for d in group if test(d)) / len(group) if group else 0.0

        def has_extended(d):
            return any(e["extended"] for e in per_deal[d.deal_pk].values())

        def n_approvals(d):
            return len(per_deal[d.deal_pk])

        ext_slow, ext_fast = share(slow, has_extended), share(fast, has_extended)
        if ext_slow - ext_fast >= 0.15:
            drivers.append(
                f"Extended reviews: {ext_slow:.0%} of the slower half had "
                f"one, {ext_fast:.0%} of the faster half")
        multi_slow = share(slow, lambda d: n_approvals(d) >= 3)
        multi_fast = share(fast, lambda d: n_approvals(d) >= 3)
        if multi_slow - multi_fast >= 0.15:
            drivers.append(
                f"Number of approvals: {multi_slow:.0%} of the slower half "
                f"needed three or more, {multi_fast:.0%} of the faster half")
        for key, stats in approvals.items():
            if key == "HSR" or stats["n"] < 2:
                continue
            s_slow = share(slow, lambda d: key in per_deal[d.deal_pk])
            s_fast = share(fast, lambda d: key in per_deal[d.deal_pk])
            if s_slow - s_fast >= 0.25:
                drivers.append(
                    f"{key}: needed in {s_slow:.0%} of the slower half, "
                    f"{s_fast:.0%} of the faster half")
    for key, stats in approvals.items():
        review = stats["review_days"]
        if review and review["p50"] >= 90 and stats["rate"] >= 0.3:
            drivers.append(
                f"{key} is slow when needed: median {review['p50']:.0f} "
                f"days from filing to clearance ({review['n']} deals)")

    ranked = sorted(
        deals.values(), key=lambda d: d.weighted_score, reverse=True)
    return {
        "deals": total,
        "acquirer_prior_deals": len(acquirer_pks),
        "by_source": {
            g.source.value: len(g.deals) for g in groups
        },
        "days_to_close": _pct(days),
        "approvals": approvals,
        "drivers": drivers[:6],
        "top_deals": [deal_line(d) for d in ranked[:8]],
        "slowest_deals": [
            deal_line(d) for d in sorted(
                closed, key=lambda d: d.timeline_days, reverse=True)[:3]
        ],
    }


def approval_lags_from_summary(summary: dict | None) -> dict:
    """{approval key: filing-lag quantiles} where the comparables have
    enough dated filings to use."""
    out = {}
    for key, stats in ((summary or {}).get("approvals") or {}).items():
        lag = stats.get("filing_lag_days")
        if lag and lag.get("n", 0) >= 5 and lag.get("p50"):
            out[key] = {k: lag[k] for k in ("p50", "p75", "p90")}
    return out


async def summarize_comparables(groups: list[ComparableGroup]) -> dict:
    """Load the comparables' reviews and summarise them.  Never raises:
    a failed read costs the summary, not the prediction."""
    pks = sorted({d.deal_pk for g in groups for d in g.deals if d.deal_pk})
    reviews: list[dict] = []
    try:
        from db.queries_comparables import get_comparable_reviews
        reviews = await get_comparable_reviews(pks)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Comparable reviews not read: {e}")
    try:
        return build_comparable_summary(groups, reviews)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Comparable summary failed: {e}")
        return {}


def _has_product_overlap(level: str | None) -> bool:
    """True for an assessed overlap (LIMITED / MODERATE / SIGNIFICANT).

    The column is a NONE | LIMITED | MODERATE | SIGNIFICANT vocabulary, so a
    truthiness test would count an explicit "NONE" as overlap.
    """
    return (level or "").strip().upper() not in ("", "NONE")


def _row_to_comparable(row: dict, source: ComparableSource) -> ComparableDeal:
    """Convert a MARS database row to a ComparableDeal model."""
    # Build jurisdictions list
    jurisdictions = []
    if row.get("is_hsr_applicable"):
        jurisdictions.append("HSR")
    if row.get("is_ec_approval_required"):
        jurisdictions.append("EC")
    if row.get("is_cma_approval_required"):
        jurisdictions.append("CMA")
    if row.get("is_samr_approval_required"):
        jurisdictions.append("SAMR")
    if row.get("is_cfius_review_required"):
        jurisdictions.append("CFIUS")

    return ComparableDeal(
        deal_pk=row.get("deal_pk", 0),
        deal_id=row.get("deal_id") or "",
        acquirer=row.get("acquirer_name") or "",
        target=row.get("target_name") or "",
        acquirer_country=row.get("acquirer_country"),
        target_country=row.get("target_country"),
        # MARS rows can carry NULL sector / industry (e.g. AUTORESEARCH-only
        # deals closed by hand); dict.get's default never applies to a NULL.
        sector=row.get("gics_sector") or "",
        industry=row.get("industry") or "",
        deal_value_usd=row.get("deal_value_usd"),
        deal_structure=row.get("type_of_consideration") or "cash",
        buyer_type=classify_buyer_type(
            row.get("acquirer_name"),
            party_type=row.get("acquirer_party_type"),
        ).value,
        announcement_date=row.get("date_announced", date.today()),
        close_date=row.get("actual_completion_date"),
        timeline_days=row.get("timeline_days"),
        deal_outcome=row.get("deal_outcome") or "",
        jurisdictions_required=jurisdictions,
        had_second_request=bool(row.get("has_second_request")),
        had_ec_phase_2=row.get("phase_2_date") is not None,
        had_cma_phase_2=row.get("cma_phase_2_outcome") is not None,
        horizontal_overlap=_has_product_overlap(row.get("product_market_overlap")),
        remedy_required=row.get("remedy_feasibility") is not None,
        remedy_type=row.get("remedy_feasibility"),
        source=source,
    )


def _build_group(deals: list[ComparableDeal], source: ComparableSource) -> ComparableGroup:
    """Build a ComparableGroup with aggregate statistics."""
    timeline_days = [d.timeline_days for d in deals if d.timeline_days and d.timeline_days > 0]

    median = int(np.median(timeline_days)) if timeline_days else None
    p25 = int(np.percentile(timeline_days, 25)) if timeline_days else None
    p75 = int(np.percentile(timeline_days, 75)) if timeline_days else None
    p90 = int(np.percentile(timeline_days, 90)) if timeline_days else None

    # Per-jurisdiction stats
    jurisdiction_stats = {}
    for jur in ["HSR", "EC", "CMA", "SAMR"]:
        jur_deals = [d for d in deals if jur in d.jurisdictions_required]
        if not jur_deals:
            continue
        stats = {}
        if jur == "HSR":
            sr_count = sum(1 for d in jur_deals if d.had_second_request)
            stats["second_request_rate"] = sr_count / len(jur_deals) if jur_deals else 0
        if jur == "EC":
            p2_count = sum(1 for d in jur_deals if d.had_ec_phase_2)
            stats["ec_phase_2_rate"] = p2_count / len(jur_deals) if jur_deals else 0
        if jur == "CMA":
            p2_count = sum(1 for d in jur_deals if d.had_cma_phase_2)
            stats["cma_phase_2_rate"] = p2_count / len(jur_deals) if jur_deals else 0
        jurisdiction_stats[jur] = stats

    return ComparableGroup(
        source=source,
        deals=deals,
        count=len(deals),
        median_timeline_days=median,
        p25_timeline_days=p25,
        p75_timeline_days=p75,
        p90_timeline_days=p90,
        jurisdiction_stats=jurisdiction_stats,
    )
