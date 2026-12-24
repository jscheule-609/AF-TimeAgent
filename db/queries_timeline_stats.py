"""Milestone interval queries for empirical timeline calibration.

Given a set of comparable deal PKs, returns raw milestone-to-milestone
intervals.  The caller (step3b) handles similarity-weighted
percentile computation.

The dates come from the audited tables, not from ``deal_milestones``:
its dated rows were mined from journal text by keyword and mostly carry
some other date of the same entry (9% of "closing" rows match the
completion date; the median announcement-to-close came out at 76 days
instead of 107).
"""
from datetime import date

from db.connection import get_pool
from db.queries_comparables import D2_COHORT_FILTER
from db.review_status import LIVE_REVIEWS_SQL, review_applies


# Each pair is (from_milestone, to_milestone, interval_name)
_INTERVAL_PAIRS = [
    ("announcement", "antitrust_filing", "announcement_to_filing"),
    ("antitrust_filing", "antitrust_clearance", "filing_to_clearance"),
    ("announcement", "shareholder_vote", "announcement_to_vote"),
    ("shareholder_vote", "closing", "vote_to_close"),
    ("antitrust_clearance", "closing", "clearance_to_close"),
    ("announcement", "closing", "announcement_to_close"),
    ("announcement", "proxy_filed", "announcement_to_proxy"),
    ("announcement", "s4_filing", "announcement_to_s4"),
]


# One row per deal, one column per milestone in _INTERVAL_PAIRS.
# The first filing starts a clock and the last clearance / vote ends it,
# hence MIN / MAX.  Only filings with an SEC accession number count: the
# others were guessed from journal wording.  proxy_filed is the
# PRELIMINARY proxy, which is what step 6 uses the interval for.
KEY_DATES_SQL = """
    SELECT kd.deal_pk,
           kd.date_announced         AS announcement,
           kd.actual_completion_date AS closing,
           hsr.antitrust_filing,
           hsr.antitrust_clearance,
           votes.shareholder_vote,
           filings.proxy_filed,
           filings.s4_filing
    FROM deals kd
    LEFT JOIN (
        SELECT deal_pk,
               MIN(filing_date) FILTER (
                   WHERE filing_date <= CURRENT_DATE
               ) AS antitrust_filing,
               MAX(clearance_date) FILTER (
                   WHERE review_status = 'cleared'
                     AND clearance_date <= CURRENT_DATE
               ) AS antitrust_clearance
        FROM regulatory_reviews
        WHERE jurisdiction_code = 'US' AND review_family = 'antitrust'
          AND review_status NOT IN ('not_filed', 'not_applicable')
        GROUP BY deal_pk
    ) hsr ON hsr.deal_pk = kd.deal_pk
    LEFT JOIN (
        SELECT deal_pk,
               MAX(COALESCE(meeting_date, result_date)) AS shareholder_vote
        FROM shareholder_votes
        WHERE vote_status = 'completed'
          AND result IS DISTINCT FROM 'rejected'
          AND COALESCE(meeting_date, result_date) <= CURRENT_DATE
        GROUP BY deal_pk
    ) votes ON votes.deal_pk = kd.deal_pk
    LEFT JOIN (
        SELECT f.deal_pk,
               MIN(f.filing_date) FILTER (
                   WHERE f.document_type = 'proxy_preliminary'
               ) AS proxy_filed,
               MIN(f.filing_date) FILTER (
                   WHERE f.document_type <> 'proxy_preliminary'
               ) AS s4_filing
        FROM deal_source_filings f
        JOIN deals fd ON fd.deal_pk = f.deal_pk
        WHERE f.document_type IN (
                  'proxy_preliminary', 'registration_s4', 'registration_f4')
          AND f.accession_no <> ''
          AND f.filing_date >= fd.date_announced
        GROUP BY f.deal_pk
    ) filings ON filings.deal_pk = kd.deal_pk
"""


async def get_milestone_intervals(
    deal_pks: list[int],
) -> list[dict]:
    """Return raw milestone intervals for the given deals.

    Each row: {"deal_pk": int, "interval": str, "days": int}

    Only returns intervals where both milestones have actual
    dates and the gap is 0-365 days (filters outliers).
    """
    if not deal_pks:
        return []

    pool = await get_pool()

    # Build UNION ALL query for all interval pairs
    parts = []
    for from_ms, to_ms, name in _INTERVAL_PAIRS:
        parts.append(f"""
            SELECT k.deal_pk,
                   '{name}' AS interval,
                   (k.{to_ms} - k.{from_ms}) AS days
            FROM key_dates k
            WHERE (k.{to_ms} - k.{from_ms}) BETWEEN 0 AND 365
        """)

    sql = (
        f"WITH key_dates AS MATERIALIZED ({KEY_DATES_SQL}"
        "    WHERE kd.deal_pk = ANY($1::bigint[]))"
        + "\nUNION ALL\n".join(parts)
    )

    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, deal_pks)

    return [
        {
            "deal_pk": r["deal_pk"],
            "interval": r["interval"],
            "days": int(r["days"]),
        }
        for r in rows
    ]


async def get_deal_observed_milestones(
    deal_pk: int,
) -> dict:
    """Realized milestone dates for ONE deal (mid-deal updates).

    Returns {milestone_type: date} for the milestone types the
    close-distribution conditions on.  An observed clearance replaces
    the whole regulatory constraint there, so it is returned only when
    every review that applies to the deal has cleared, and then it is
    the last clearance.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"{KEY_DATES_SQL}    WHERE kd.deal_pk = $1", deal_pk,
        )
        reviews = await conn.fetch(LIVE_REVIEWS_SQL, deal_pk)

    observed = {
        ms: row[ms]
        for ms in ("antitrust_filing", "shareholder_vote")
        if row and row[ms] is not None
    }
    applicable = [r for r in reviews if review_applies(r)]
    today = date.today()
    if applicable and all(
        r["review_status"] == "cleared"
        and r["clearance_date"] is not None
        and r["clearance_date"] <= today
        for r in applicable
    ):
        observed["antitrust_clearance"] = max(
            r["clearance_date"] for r in applicable
        )
    return observed


async def get_global_baseline_intervals() -> list[dict]:
    """Return milestone intervals across ALL closed deals.

    Used as fallback when comparable sample is too small.
    Returns pre-aggregated percentiles (not raw rows) for
    efficiency.
    """
    pool = await get_pool()
    results = []

    async with pool.acquire() as conn:
        for from_ms, to_ms, name in _INTERVAL_PAIRS:
            row = await conn.fetchrow(
                f"""
                WITH key_dates AS ({KEY_DATES_SQL})
                SELECT
                    percentile_cont(0.50) WITHIN GROUP (
                        ORDER BY (k.{to_ms} - k.{from_ms})
                    ) AS p50,
                    percentile_cont(0.75) WITHIN GROUP (
                        ORDER BY (k.{to_ms} - k.{from_ms})
                    ) AS p75,
                    percentile_cont(0.90) WITHIN GROUP (
                        ORDER BY (k.{to_ms} - k.{from_ms})
                    ) AS p90,
                    COUNT(*) AS n
                FROM key_dates k
                JOIN deals d ON k.deal_pk = d.deal_pk
                WHERE d.deal_outcome = 'Closed'
                  -- D2 / migration 046: historical cohort filter
                  {D2_COHORT_FILTER}
                  AND (k.{to_ms} - k.{from_ms})
                      BETWEEN 0 AND 365
                """,
            )
            if row and row["n"] and row["n"] > 0:
                results.append({
                    "interval": name,
                    "p50": float(row["p50"]) if row["p50"] else None,
                    "p75": float(row["p75"]) if row["p75"] else None,
                    "p90": float(row["p90"]) if row["p90"] else None,
                    "n": int(row["n"]),
                })

    return results
