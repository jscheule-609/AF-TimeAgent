"""Timing statistics read audited dates, never the mined deal_milestones rows."""
import inspect
import re
from datetime import date

import pytest

from db import queries_climate, queries_timeline_stats
from tests.test_d2_cohort_filter import _Acquire, _patch_pool


@pytest.mark.asyncio
async def test_no_timing_query_reads_deal_milestones(monkeypatch):
    pool = _patch_pool(monkeypatch, queries_timeline_stats)
    await queries_timeline_stats.get_milestone_intervals([1, 2])
    await queries_timeline_stats.get_deal_observed_milestones(1)
    await queries_timeline_stats.get_global_baseline_intervals()
    assert len(pool.sql) == 3 + len(queries_timeline_stats._INTERVAL_PAIRS)
    for sql in pool.sql:
        assert "deal_milestones" not in sql
        assert "KEY_DATES_SQL" not in sql  # f-string rendered


def test_every_interval_end_has_a_key_date():
    """The interval pairs are used as column names of KEY_DATES_SQL."""
    columns = set(re.findall(r"\b(?:AS |hsr\.|votes\.|filings\.)([a-z0-9_]+)",
                             queries_timeline_stats.KEY_DATES_SQL))
    for from_ms, to_ms, _name in queries_timeline_stats._INTERVAL_PAIRS:
        assert {from_ms, to_ms} <= columns


@pytest.mark.asyncio
async def test_enforcement_counts_suits_not_clearances(monkeypatch):
    pool = _patch_pool(monkeypatch, queries_climate)
    await queries_climate.get_enforcement_stats(months=24)
    await queries_climate.get_sector_enforcement_intensity()
    for sql in pool.sql:
        assert "lawsuit_to_block" in sql
        assert "deal_litigation" not in sql
        assert "COUNT(DISTINCT d.deal_pk) FILTER" in sql
    assert "SUITS_SQL}" in inspect.getsource(queries_climate)


def _review(code, status, cleared=None):
    return {"jurisdiction_code": code, "review_status": status, "source": None,
            "filing_date": date(2026, 1, 5), "clearance_date": cleared,
            "expected_filing_date": None, "has_events": False, "has_condition": False}


class _DealConn:
    def __init__(self, reviews):
        self.reviews = reviews

    async def fetchrow(self, sql, *args):
        return {"antitrust_filing": date(2026, 1, 5), "shareholder_vote": None}

    async def fetch(self, sql, *args):
        return self.reviews


@pytest.mark.asyncio
@pytest.mark.parametrize("reviews,clearance", [
    ([_review("US", "cleared", date(2026, 2, 4)), _review("EU", "phase_1")], None),
    ([_review("US", "cleared", date(2026, 2, 4)), _review("EU", "cleared", date(2026, 3, 9))],
     date(2026, 3, 9)),
    ([_review("US", "cleared", date(2026, 2, 4)), _review("CN", "not_applicable")],
     date(2026, 2, 4)),
    ([], None),
])
async def test_clearance_is_observed_only_when_every_review_cleared(monkeypatch, reviews, clearance):
    class _P:
        def acquire(self):
            return _Acquire(_DealConn(reviews))

    async def _get_pool():
        return _P()

    monkeypatch.setattr(queries_timeline_stats, "get_pool", _get_pool)
    observed = await queries_timeline_stats.get_deal_observed_milestones(1)
    assert observed["antitrust_filing"] == date(2026, 1, 5)
    assert "shareholder_vote" not in observed
    assert observed.get("antitrust_clearance") == clearance
