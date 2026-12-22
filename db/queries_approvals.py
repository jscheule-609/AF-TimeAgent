"""Everything MARS knows about one deal's approvals, in one read.

``load_approval_facts`` returns plain dicts and lists so that the layers
that use them (``pipeline.step5_regulatory_map``, ``pipeline.schedule``)
are pure functions and can be tested without a database.

Tables read:

* ``regulatory_reviews`` (+ ``regulatory_review_events``)  every review
  of the deal, all families and jurisdictions, with its dates, status,
  ``source`` and ``expected_filing_date``
* ``deal_conditions``     closing conditions from the journal parser
* ``filing_reviews``      the regulatory section of the latest reviewed
  merger filing (approvals named, DMA file-by wording)
* ``shareholder_votes``   meeting dates and results
* ``deal_milestones``     proxy / S-4 / tender / vote dates
* ``deals``               agreement date, structure, DMA closing clause

TimeAgent only reads these tables.
"""
import json
import logging
from typing import Optional

from db.connection import get_pool
from db.review_status import LIVE_REVIEWS_SQL

logger = logging.getLogger(__name__)

_CONDITIONS_SQL = """
    SELECT condition_family, condition_name, jurisdiction_code,
           regulator_name, required_flag, current_status,
           filing_date, deadline_date, clearance_date
    FROM deal_conditions
    WHERE deal_pk = $1
    ORDER BY condition_id
"""

_VOTES_SQL = """
    SELECT voting_party_role, meeting_type, meeting_date, record_date,
           mailing_date, vote_status, result, result_date
    FROM shareholder_votes
    WHERE deal_pk = $1
    ORDER BY vote_id
"""

# Milestone types the schedule reads (proxy track and tender track, plus
# the journal's antitrust dates as a fallback for HSR).
MILESTONE_TYPES = (
    "proxy_filed", "proxy_filing", "sec_filing_proxy",
    "s4_filing", "sec_filing_prelim_s4", "s4_effective",
    "sec_filing_definitive", "proxy_mailed",
    "shareholder_vote", "sh_vote",
    "tender_launched", "tender_expired", "tender_offer_expiration",
    "antitrust_filing", "antitrust_clearance",
)

_MILESTONES_SQL = """
    SELECT milestone_type, milestone_status, expected_date, actual_date
    FROM deal_milestones
    WHERE deal_pk = $1
      AND milestone_type = ANY($2::text[])
    ORDER BY milestone_id
"""

# Newest reviewed merger filing first; the regulatory section lists the
# approvals the filing names and any file-by wording.
_FILING_REVIEWS_SQL = """
    SELECT fr.filed_date, fr.form_type,
           fr.review_jsonb -> 'regulatory' AS regulatory
    FROM filing_reviews fr
    WHERE fr.deal_pk = $1
      AND fr.status = 'reviewed'
      AND fr.review_jsonb ? 'regulatory'
    ORDER BY fr.filed_date DESC NULLS LAST, fr.review_id DESC
    LIMIT 5
"""

_DEAL_SQL = """
    SELECT date_announced, definitive_agreement_date,
           deal_structure_type, type_of_consideration,
           closing_guidance_dma, acquirer_country, target_country
    FROM deals
    WHERE deal_pk = $1
"""


def _as_dict(value) -> dict:
    """asyncpg returns jsonb as text unless a codec is set."""
    if value is None:
        return {}
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


async def _fetch(conn, sql: str, *args, what: str) -> list[dict]:
    """One optional read: a table that is missing or unreadable costs
    that layer, not the prediction."""
    try:
        rows = await conn.fetch(sql, *args)
        return [dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"approval facts: {what} not read: {e}")
        return []


async def load_approval_facts(deal_pk: int) -> dict:
    """All approval-related rows of one deal.

    Keys: ``reviews``, ``conditions``, ``filing_approvals``,
    ``filing_regulatory`` (the newest filing review's regulatory section),
    ``votes``, ``milestones``, ``deal``, ``outside`` (outside dates).
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        reviews = await _fetch(
            conn, LIVE_REVIEWS_SQL, deal_pk, what="regulatory_reviews",
        )
        conditions = await _fetch(
            conn, _CONDITIONS_SQL, deal_pk, what="deal_conditions",
        )
        votes = await _fetch(
            conn, _VOTES_SQL, deal_pk, what="shareholder_votes",
        )
        milestones = await _fetch(
            conn, _MILESTONES_SQL, deal_pk, list(MILESTONE_TYPES),
            what="deal_milestones",
        )
        filing_rows = await _fetch(
            conn, _FILING_REVIEWS_SQL, deal_pk, what="filing_reviews",
        )
        deal_rows = await _fetch(conn, _DEAL_SQL, deal_pk, what="deals")
        outside_rows = await _fetch(
            conn,
            "SELECT outside_date, extended_outside_date "
            "FROM deal_outside_date_mechanics WHERE deal_pk = $1 LIMIT 1",
            deal_pk, what="deal_outside_date_mechanics",
        )

    # Approvals named by filings: newest filing wins per jurisdiction, an
    # older filing only adds what the newer ones do not mention.
    filing_approvals: list[dict] = []
    seen: set[tuple] = set()
    newest_regulatory: dict = {}
    for row in filing_rows:
        regulatory = _as_dict(row.get("regulatory"))
        if regulatory and not newest_regulatory:
            newest_regulatory = regulatory
        for appr in regulatory.get("approvals") or []:
            if not isinstance(appr, dict):
                continue
            ident = (
                appr.get("review_family"),
                appr.get("jurisdiction_code"),
                (appr.get("regulator") or "").lower(),
            )
            if ident in seen:
                # keep the file-by wording of an older filing if the
                # newer one dropped it
                if appr.get("deadline_text"):
                    for kept in filing_approvals:
                        if kept["_ident"] == ident and not kept.get(
                            "deadline_text"
                        ):
                            kept["deadline_text"] = appr["deadline_text"]
                continue
            seen.add(ident)
            filing_approvals.append({
                **appr, "_ident": ident,
                "_filed_date": row.get("filed_date"),
            })

    return {
        "reviews": reviews,
        "conditions": conditions,
        "filing_approvals": filing_approvals,
        "filing_regulatory": newest_regulatory,
        "votes": votes,
        "milestones": milestones,
        "deal": deal_rows[0] if deal_rows else {},
        "outside": outside_rows[0] if outside_rows else {},
    }


def empty_approval_facts() -> dict:
    """The shape of ``load_approval_facts`` with nothing in it (a deal
    that is not in MARS, or a backtest blinded to its own rows)."""
    return {
        "reviews": [], "conditions": [], "filing_approvals": [],
        "filing_regulatory": {}, "votes": [], "milestones": [],
        "deal": {}, "outside": {},
    }


# ── Geographic revenue ──────────────────────────────────
#
# MARS has no table of 10-K revenue by geography yet (checked
# 2026-12-22: no table or column holds it).  When it lands, set
# GEOGRAPHIC_REVENUE_SQL to a query that returns, for one deal_pk, rows
#     party_role ('acquirer' | 'target'), region (text),
#     revenue_usd (numeric, may be NULL), revenue_pct (numeric, may be
#     NULL), total_revenue_usd (numeric, may be NULL)
# and step 3 of the engine starts using it with no other change.  Until
# then the function returns None and the jurisdiction map falls back to
# the 10-K segments the LLM leg parsed, when that leg is on.
GEOGRAPHIC_REVENUE_SQL: Optional[str] = None


async def load_geographic_revenue(deal_pk: int) -> Optional[dict]:
    """Revenue by geography for both parties, from MARS.

    Returns ``{"acquirer": [segment, ...], "target": [...]}`` where a
    segment is ``{"region", "revenue_usd", "revenue_pct"}``, or None when
    MARS holds nothing for the deal (always, until
    ``GEOGRAPHIC_REVENUE_SQL`` is set).
    """
    if not GEOGRAPHIC_REVENUE_SQL:
        return None
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await _fetch(
            conn, GEOGRAPHIC_REVENUE_SQL, deal_pk,
            what="geographic revenue",
        )
    if not rows:
        return None
    out: dict[str, list[dict]] = {"acquirer": [], "target": []}
    for r in rows:
        role = (r.get("party_role") or "").lower()
        if role not in out or not r.get("region"):
            continue
        revenue = r.get("revenue_usd")
        pct = r.get("revenue_pct")
        total = r.get("total_revenue_usd")
        if revenue is None and pct is not None and total:
            revenue = float(total) * float(pct) / 100.0
        out[role].append({
            "region": str(r["region"]),
            "revenue_usd": float(revenue) if revenue is not None else None,
            "revenue_pct": float(pct) if pct is not None else None,
        })
    return out if (out["acquirer"] or out["target"]) else None
