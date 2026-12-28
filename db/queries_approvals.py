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
* ``deal_source_filings`` proxy and registration filing dates
* ``deal_milestones``     tender dates only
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

# Tender dates are the only deal_milestones rows still read: the
# table's proxy, vote and antitrust dates were mined from journal text
# and are mostly wrong.  Proxy and registration dates come from the SEC
# filings on the deal (deal_source_filings), votes from shareholder_votes,
# antitrust dates from regulatory_reviews.
MILESTONE_TYPES = (
    "tender_launched", "tender_expired", "tender_offer_expiration",
)

_MILESTONES_SQL = """
    SELECT milestone_type, milestone_status, expected_date, actual_date
    FROM deal_milestones
    WHERE deal_pk = $1
      AND milestone_type = ANY($2::text[])
    ORDER BY milestone_id
"""

# SEC filing of the deal -> the milestone the vote track knows it as
FILING_MILESTONES = {
    "proxy_preliminary": "proxy_filed",
    "registration_s4": "s4_filing",
    "registration_f4": "s4_filing",
    "proxy_definitive": "sec_filing_definitive",
    "prospectus_424b3": "sec_filing_definitive",
}

_SOURCE_FILINGS_SQL = """
    SELECT f.document_type, f.filing_date
    FROM deal_source_filings f
    JOIN deals d ON d.deal_pk = f.deal_pk
    WHERE f.deal_pk = $1
      AND f.document_type = ANY($2::text[])
      AND f.accession_no <> ''
      AND f.filing_date >= d.date_announced
    ORDER BY f.filing_date
"""


def filings_as_milestones(rows: list[dict]) -> list[dict]:
    """Proxy / registration filings in the shape of milestone rows."""
    return [
        {
            "milestone_type": FILING_MILESTONES[r["document_type"]],
            "milestone_status": "completed",
            "expected_date": None,
            "actual_date": r["filing_date"],
        }
        for r in rows
        if r.get("document_type") in FILING_MILESTONES
        and r.get("filing_date")
    ]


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
        milestones += filings_as_milestones(await _fetch(
            conn, _SOURCE_FILINGS_SQL, deal_pk, list(FILING_MILESTONES),
            what="deal_source_filings",
        ))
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
