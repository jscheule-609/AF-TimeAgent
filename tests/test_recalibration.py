"""Held-out calibration: cutoff, review family, as-of comparables, compare."""
import json
from datetime import date

import pytest

import config.calibration as calibration
import scripts.calibration_report as report
from db import queries_comparables
from scripts.compare_backtests import compare


class _Pool:
    def __init__(self):
        self.calls = []

    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        return None


_STATS = [
    (report.compute_hsr_stats, "antitrust"),
    (report.compute_ec_stats, "antitrust"),
    (report.compute_cma_stats, "antitrust"),
    (report.compute_samr_stats, "antitrust"),
    (report.compute_cfius_stats, "foreign_investment"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("fn,family", _STATS)
async def test_report_queries_honour_cutoff_and_family(fn, family):
    pool = _Pool()
    await fn(pool, date(2023, 1, 1))
    assert pool.calls
    for sql, _ in pool.calls:
        assert f"rr.review_family = '{family}'" in sql
        # every population in the query, the denominators included
        assert (
            sql.count("d.date_announced < DATE '2023-01-01'")
            == max(sql.count("d.deal_outcome = 'Closed'"), 1)
        )
        assert "{" not in sql


@pytest.mark.asyncio
async def test_report_without_cutoff_reads_every_deal():
    pool = _Pool()
    await report.compute_hsr_stats(pool)
    assert all("date_announced" not in sql for sql, _ in pool.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("fn", [
    report.compute_hsr_stats, report.compute_cma_stats,
])
async def test_first_phase_durations_leave_out_second_phases(fn):
    """The state machines use them for the initial waiting period / Phase 1
    and add the second phase themselves."""
    pool = _Pool()
    await fn(pool)
    durations = [sql for sql, _ in pool.calls if "percentile_cont" in sql]
    assert len(durations) == 1
    assert "rr.phase_2_start_date IS NULL" in durations[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args", [
    ("get_acquirer_prior_deals", ("Acme",)),
    ("get_target_prior_deals", ("Acme",)),
    ("get_sector_comparable_deals", ("Software",)),
    ("get_size_matched_deals", (1e9,)),
])
async def test_comparables_as_of(monkeypatch, name, args):
    pool = _Pool()

    async def _get_pool():
        return pool

    monkeypatch.setattr(queries_comparables, "get_pool", _get_pool)
    fn = getattr(queries_comparables, name)
    await fn(*args)
    await fn(*args, as_of=date(2024, 5, 1))
    (sql, live), (_, held_out) = pool.calls
    n = len(live)
    assert live[-1] is None and held_out[-1] == date(2024, 5, 1)
    assert f"d.actual_completion_date < ${n}::date" in sql
    assert f"${n}::date IS NULL" in sql


def test_use_calibration(tmp_path, monkeypatch):
    for attr in ("_CALIBRATION_PATH", "_cache", "_fingerprint"):
        monkeypatch.setattr(calibration, attr, getattr(calibration, attr))
    before = calibration.calibration_fingerprint()
    path = tmp_path / "cal.json"
    path.write_text(json.dumps({"samr": {"rates": {"observed": 0.5}}}))
    calibration.use_calibration(path)
    assert calibration.get_rate("samr") == 0.5
    assert calibration.calibration_fingerprint() != before
    with pytest.raises(FileNotFoundError):
        calibration.use_calibration(tmp_path / "missing.json")


def _row(pk, p50, p75, p90):
    return {"deal_pk": pk, "p50_error_days": p50,
            "p75_error_days": p75, "p90_error_days": p90}


def test_compare_uses_common_deals_only():
    old = [_row(1, 40, 10, -10), _row(2, -20, -50, -90), {"error": "x"}]
    new = [_row(1, 20, 0, -20), _row(2, -20, -50, -90), _row(3, 500, 1, 1)]
    res = compare(old, new, draws=200)
    assert res["deals"] == 2
    assert res["metrics"]["abs_error"]["old"] == 30
    assert res["metrics"]["abs_error"]["new"] == 20
    assert res["metrics"]["within_p75"]["new"] == 1.0
    assert res["closer"] == {"old": 0, "new": 1}
    with pytest.raises(ValueError):
        compare(old, [_row(9, 1, 1, 1)])
