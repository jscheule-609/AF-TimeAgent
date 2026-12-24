"""Enforcement climate and trend queries against the MARS v2 database."""
from db.connection import get_pool
from db.queries_comparables import D2_COHORT_FILTER

# Deals an authority sued to block, one row each.  Not deal_litigation: its
# "antitrust" rows are mostly ordinary clearances ("DOJ cleared").
SUITS_SQL = """
    SELECT DISTINCT r.deal_pk
    FROM regulatory_review_events e
    JOIN regulatory_reviews r ON r.review_id = e.review_id
    WHERE e.event_type = 'lawsuit_to_block'
"""


async def get_enforcement_stats(months: int = 24) -> dict:
    """Get aggregate enforcement statistics for the last N months.

    v2: uses regulatory_reviews with jurisdiction_code filters
    instead of deal_antitrust / deal_ec_antitrust / deal_cma_antitrust.
    Only reviews seen to run are counted (db.review_status): neither
    'not_filed' nor 'not_applicable'.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            SELECT
                COUNT(*) AS total_deals,
                COUNT(*) FILTER (
                    WHERE rr_us.phase_2_start_date IS NOT NULL
                ) AS second_requests,
                COUNT(*) FILTER (
                    WHERE rr_us.review_id IS NOT NULL
                    AND rr_us.phase_1_outcome = 'cleared'
                    AND rr_us.phase_2_start_date IS NULL
                ) AS early_terminations,
                AVG(d.timeline_days) AS avg_timeline,
                COUNT(*) FILTER (
                    WHERE rr_eu.phase_2_start_date IS NOT NULL
                ) AS ec_phase_2_count,
                COUNT(*) FILTER (
                    WHERE rr_eu.review_id IS NOT NULL
                ) AS ec_total,
                COUNT(*) FILTER (
                    WHERE rr_gb.phase_2_start_date IS NOT NULL
                ) AS cma_phase_2_count,
                COUNT(*) FILTER (
                    WHERE rr_gb.review_id IS NOT NULL
                ) AS cma_total,
                COUNT(DISTINCT d.deal_pk) FILTER (
                    WHERE suit.deal_pk IS NOT NULL
                ) AS litigation_count
            FROM deals d
            LEFT JOIN regulatory_reviews rr_us
                ON d.deal_pk = rr_us.deal_pk
                AND rr_us.jurisdiction_code = 'US'
                AND rr_us.review_status NOT IN ('not_filed', 'not_applicable')
            LEFT JOIN regulatory_reviews rr_eu
                ON d.deal_pk = rr_eu.deal_pk
                AND rr_eu.jurisdiction_code = 'EU'
                AND rr_eu.review_status NOT IN ('not_filed', 'not_applicable')
            LEFT JOIN regulatory_reviews rr_gb
                ON d.deal_pk = rr_gb.deal_pk
                AND rr_gb.jurisdiction_code = 'GB'
                AND rr_gb.review_status NOT IN ('not_filed', 'not_applicable')
            LEFT JOIN ({SUITS_SQL}) suit
                ON d.deal_pk = suit.deal_pk
            WHERE d.date_announced >= NOW()
                - ($1 || ' months')::interval
              AND d.deal_outcome IN ('Closed', 'Terminated')
              -- D2 / migration 046: historical cohort filter
              {D2_COHORT_FILTER}
            """,
            str(months),
        )
        return dict(row) if row else {}


async def get_sector_enforcement_intensity() -> list[dict]:
    """Get sector-level enforcement intensity over last 36 months."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT
                d.industry, d.gics_sector,
                COUNT(DISTINCT d.deal_pk) FILTER (
                    WHERE suit.deal_pk IS NOT NULL
                ) AS litigation_count,
                COUNT(*) FILTER (
                    WHERE d.deal_outcome = 'Terminated'
                    AND d.termination_reason
                        ILIKE '%regulat%'
                ) AS regulatory_breaks
            FROM deals d
            LEFT JOIN ({SUITS_SQL}) suit
                ON d.deal_pk = suit.deal_pk
            WHERE d.date_announced
                >= NOW() - INTERVAL '36 months'
            GROUP BY d.industry, d.gics_sector
            """
        )
        return [dict(r) for r in rows]
