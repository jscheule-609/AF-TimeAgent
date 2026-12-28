"""What ``regulatory_reviews.review_status`` means to TimeAgent (TA-01).

The writers' contract since 2026-10-20 (AF-AJ ``loader_v2_methods``,
AUTORESEARCH ``db_writer``, the filing review):

* ``not_applicable``  the review is explicitly NOT required
* ``not_filed``       the review IS required, no filing seen yet
* ``pending`` / ``phase_1`` / ``phase_2`` / ``cleared``  filed and beyond

Before 2026-10-20 the loaders also wrote ``not_filed`` as a placeholder
for "nothing known": one row per deal in US / EU / CN / GB / CFIUS.  Those
rows are still in MARS (the AF-AJ migration 041 that is to delete them
has not run): on 2026-12-11 about 30,900 of the 31,000 ``not_filed`` rows, and 350
of the 401 on Active deals, carry no evidence at all.  A required review
written on top of a placeholder leaves the row byte-identical, so the
status alone cannot tell the two apart.

Two readings follow, one per use:

``review_applies`` / ``LIVE_REVIEWS_SQL``  the deal being predicted.
    ``not_applicable`` never applies.  ``not_filed`` applies when the row
    carries evidence that the review is required: it came from a filing
    (``source = 'filing'``), has an expected filing date, a filing or
    clearance date, a review event, or a ``deal_conditions`` row of the
    same jurisdiction (antitrust / foreign investment).  This is the
    placeholder test of the AF-MARS-MCP ``regulatory_reviews`` tool and
    of migration 041, plus the filing source.  An evidence-free
    ``not_filed`` row says nothing and is skipped, as before.

``review_status NOT IN ('not_filed', 'not_applicable')``  historical
    cohorts (``queries_comparables``, ``queries_climate``,
    ``scripts.calibration_report``).  Keeps only reviews that were seen
    to run.  A closed deal's ``not_filed``
    row is almost always a placeholder, and even an evidenced one has no
    filing date, phase or outcome; counting it would put an unobserved
    review into the second-request / phase-2 denominators as a "no".
"""
from typing import Mapping

NOT_FILED = "not_filed"
NOT_APPLICABLE = "not_applicable"


# One row per review of a deal, with the evidence review_applies() reads.
LIVE_REVIEWS_SQL = """
    SELECT
        rr.review_id,
        rr.jurisdiction_code,
        rr.review_family,
        rr.regulator_name,
        rr.agency,
        rr.review_status,
        rr.source,
        rr.is_mandatory,
        rr.filing_date,
        rr.clearance_date,
        rr.expected_filing_date,
        rr.phase_1_deadline,
        rr.phase_1_outcome,
        rr.phase_2_start_date,
        rr.phase_2_deadline,
        rr.phase_3_start_date,
        rr.phase_3_deadline,
        EXISTS (
            SELECT 1 FROM regulatory_review_events e
            WHERE e.review_id = rr.review_id
        ) AS has_events,
        EXISTS (
            SELECT 1 FROM deal_conditions c
            WHERE c.deal_pk = rr.deal_pk
              AND c.condition_family IN ('antitrust', 'foreign_investment')
              AND c.jurisdiction_code = rr.jurisdiction_code
        ) AS has_condition
    FROM regulatory_reviews rr
    WHERE rr.deal_pk = $1
    ORDER BY rr.review_id
"""


def is_unfiled_required(row: Mapping) -> bool:
    """A ``not_filed`` row with evidence that the review is required."""
    if row.get("review_status") != NOT_FILED:
        return False
    return bool(
        row.get("source") == "filing"
        or row.get("expected_filing_date")
        or row.get("filing_date")
        or row.get("clearance_date")
        or row.get("has_events")
        or row.get("has_condition")
    )


def review_applies(row: Mapping) -> bool:
    """Does this review row make its jurisdiction a requirement of the
    deal being predicted?  See the module docstring."""
    status = row.get("review_status")
    if status == NOT_APPLICABLE:
        return False
    if status == NOT_FILED:
        return is_unfiled_required(row)
    return True
