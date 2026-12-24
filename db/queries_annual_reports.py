"""Annual report revenue of the deal parties (MARS, AF-AJ migration 070)."""
from __future__ import annotations

import logging

import asyncpg

from db.connection import get_pool
from scoring.filing_thresholds import AnnualReport

logger = logging.getLogger(__name__)

_SQL = """
SELECT l.role_type, r.annual_report_id, r.currency, r.total_revenue, r.fiscal_year_end,
       b.region_code, b.revenue
FROM deal_annual_reports l
JOIN company_annual_reports r ON r.annual_report_id = l.annual_report_id
LEFT JOIN company_revenue_breakdown b
       ON b.annual_report_id = r.annual_report_id AND b.breakdown_type = 'geography'
WHERE l.deal_pk = $1
  AND r.total_revenue IS NOT NULL AND r.fiscal_year_end IS NOT NULL
ORDER BY l.role_type, b.line_no
"""


async def load_annual_reports(deal_pk: int) -> dict[str, AnnualReport]:
    """role ('acquirer' / 'target') -> the report on file at announcement.

    Empty before migration 070 is applied or the report is loaded."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            rows = await conn.fetch(_SQL, deal_pk)
        except asyncpg.UndefinedTableError:
            logger.info("Annual report tables are not in MARS yet (AF-AJ migration 070)")
            return {}
    grouped: dict[str, list] = {}
    for row in rows:
        grouped.setdefault(row["role_type"], []).append(row)
    return {
        role: AnnualReport(
            fiscal_year=rs[0]["fiscal_year_end"].year,
            currency=rs[0]["currency"],
            total_revenue=float(rs[0]["total_revenue"]),
            regions=tuple((r["region_code"], float(r["revenue"]))
                          for r in rs if r["region_code"]),
        )
        for role, rs in grouped.items()
    }
