"""TA-01: what regulatory_reviews.review_status means to the engine.

Writers' contract since 2026-10-20: 'not_applicable' = explicitly not
required; 'not_filed' = required, no filing seen yet.  Evidence-free
'not_filed' placeholder rows from before that date are still in MARS.

* the deal being predicted: 'not_applicable' never applies; 'not_filed'
  applies only with evidence (db.review_status.review_applies);
* historical cohorts: neither status counts as a review that ran;
* an unfiled required review flows through the regulatory map, the state
  machines and the sampler with a real (non-zero) duration.

No database: the pool is a fake that returns canned rows.
"""
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from db import queries_climate, queries_comparables, read_autoresearch
from db.review_status import LIVE_REVIEWS_SQL, is_unfiled_required, review_applies
from models.antitrust import OverlapAssessment
from models.climate import RegulatoryClimate
from pipeline import step5_regulatory_map
from pipeline.step5_5_state_machine import simulate_regulatory_paths
from pipeline.step6_timeline import _build_milestones, modeled_jurisdictions
from scoring.distribution import build_close_distribution, sample_jurisdiction

_REPO = Path(__file__).resolve().parent.parent
ANNOUNCEMENT = date(2026, 9, 1)


def _review(code, status, **evidence) -> dict:
    row = {
        "jurisdiction_code": code, "review_family": "antitrust",
        "review_status": status, "source": None, "filing_date": None,
        "clearance_date": None, "expected_filing_date": None,
        "has_events": False, "has_condition": False,
    }
    row.update(evidence)
    return row


# The deal of the audit's failure scenario: HSR filed; the proxy says EC
# and SAMR approval are required and not yet filed; GB is an old
# evidence-free placeholder; CFIUS is explicitly not required.
DEAL_ROWS = [
    _review("US", "phase_1", filing_date=date(2026, 9, 20)),
    _review("EU", "not_filed", source="filing"),
    _review("CN", "not_filed", has_condition=True),
    _review("GB", "not_filed"),
    _review("CFIUS", "not_applicable", review_family="foreign_investment"),
]


# -- the row test -----------------------------------------------------------

@pytest.mark.parametrize("status", ["pending", "phase_1", "phase_2", "cleared"])
def test_filed_statuses_apply(status):
    assert review_applies(_review("EU", status))


def test_not_applicable_never_applies():
    assert not review_applies(_review("EU", "not_applicable"))
    # evidence does not turn an explicit "not required" into a requirement
    assert not review_applies(
        _review("EU", "not_applicable", source="filing", has_condition=True)
    )


def test_evidence_free_not_filed_is_a_placeholder():
    row = _review("GB", "not_filed")
    assert not is_unfiled_required(row)
    assert not review_applies(row)


@pytest.mark.parametrize("evidence", [
    {"source": "filing"},
    {"expected_filing_date": date(2026, 12, 15)},
    {"has_events": True},
    {"has_condition": True},
    {"filing_date": date(2026, 10, 1)},
    {"clearance_date": date(2026, 11, 1)},
])
def test_not_filed_with_evidence_is_a_required_review(evidence):
    row = _review("EU", "not_filed", **evidence)
    assert is_unfiled_required(row)
    assert review_applies(row)


@pytest.mark.parametrize("source", [None, "journal", "agent", "manual"])
def test_not_filed_from_other_sources_needs_evidence(source):
    assert not review_applies(_review("EU", "not_filed", source=source))


# -- the two MARS loaders ---------------------------------------------------

class _Conn:
    def __init__(self, rows, sink):
        self.rows, self.sink = rows, sink

    async def fetch(self, sql, *args):
        self.sink.append(sql)
        return self.rows

    async def fetchrow(self, sql, *args):
        self.sink.append(sql)
        return {
            "date_announced": ANNOUNCEMENT, "date_expected_close": None,
            "date_expected_close_parsed": None, "outside_date": None,
        }


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


def _patch_pool(monkeypatch, rows) -> list[str]:
    sink: list[str] = []
    pool = SimpleNamespace(acquire=lambda: _Acquire(_Conn(rows, sink)))

    async def _get_pool():
        return pool

    monkeypatch.setattr(read_autoresearch, "get_pool", _get_pool)
    return sink


@pytest.mark.asyncio
async def test_regulatory_flags_keep_unfiled_required_drop_the_rest(monkeypatch):
    sink = _patch_pool(monkeypatch, DEAL_ROWS)
    flags = await read_autoresearch.load_regulatory_flags_from_mars(1)
    assert flags == {"HSR": True, "EC": True, "SAMR": True}
    assert sink == [LIVE_REVIEWS_SQL]


@pytest.mark.asyncio
async def test_press_release_jurisdictions_use_the_same_test(monkeypatch):
    _patch_pool(monkeypatch, DEAL_ROWS)
    data = await read_autoresearch.load_press_release_data_from_mars(1)
    assert data.mentioned_jurisdictions == ["HSR", "EC", "SAMR"]


@pytest.mark.asyncio
async def test_unfiled_review_of_another_family_starts_no_antitrust_machine(monkeypatch):
    """A filing says UK foreign-investment (NSIA) approval is required:
    that is not a CMA merger review.  CFIUS is the foreign-investment
    family; rows of codes with no state machine stay unmapped."""
    rows = [
        _review("GB", "not_filed", source="filing", review_family="foreign_investment"),
        _review("EU", "not_filed", source="filing", review_family="foreign_subsidy"),
        _review("US", "not_filed", has_condition=True, review_family="sectoral"),
        _review("CFIUS", "not_filed", has_condition=True, review_family="foreign_investment"),
        _review("FR", "not_filed", source="filing"),
    ]
    _patch_pool(monkeypatch, rows)
    assert await read_autoresearch.load_regulatory_flags_from_mars(1) == {"CFIUS": True}


@pytest.mark.asyncio
async def test_placeholder_only_deal_has_no_flags(monkeypatch):
    """The common Active deal today: five evidence-free placeholders."""
    rows = [_review(c, "not_filed") for c in ("US", "EU", "CN", "GB", "CFIUS")]
    _patch_pool(monkeypatch, rows)
    assert await read_autoresearch.load_regulatory_flags_from_mars(1) == {}


def test_live_query_reads_the_evidence_and_filters_nothing_in_sql():
    sql = " ".join(LIVE_REVIEWS_SQL.split())
    for column in ("rr.review_status", "rr.source", "rr.expected_filing_date",
                   "rr.filing_date", "rr.clearance_date"):
        assert column in sql
    assert "FROM regulatory_review_events e WHERE e.review_id = rr.review_id" in sql
    assert "c.jurisdiction_code = rr.jurisdiction_code" in sql
    assert "c.condition_family IN ('antitrust', 'foreign_investment')" in sql
    assert sql.count("not_filed") == 0  # the status test lives in review_applies


# -- historical cohorts -----------------------------------------------------

_OBSERVED = "review_status NOT IN ('not_filed', 'not_applicable')"


def test_comparable_joins_count_only_reviews_that_ran():
    joins = queries_comparables._REGULATORY_JOINS
    for alias in ("rr_us", "rr_eu", "rr_cn", "rr_gb", "rr_cfius"):
        assert f"{alias}.{_OBSERVED}" in joins


def test_no_query_uses_the_old_applicability_test():
    """`review_status != 'not_filed'` (and its <> spelling) is gone from
    every module that reads regulatory_reviews."""
    offenders = []
    for folder in ("db", "pipeline", "scripts", "scoring", "api", "state_machines"):
        for path in sorted((_REPO / folder).glob("*.py")):
            text = " ".join(path.read_text(encoding="utf-8").split())
            if ("review_status != 'not_filed'" in text
                    or "review_status <> 'not_filed'" in text):
                offenders.append(path.name)
    assert offenders == []


def test_climate_and_calibration_cohorts_exclude_both_statuses():
    import inspect
    import scripts.calibration_report as calibration_report

    climate = inspect.getsource(queries_climate.get_enforcement_stats)
    assert climate.count(_OBSERVED) == 3
    report = inspect.getsource(calibration_report)
    assert report.count(f"rr.{_OBSERVED}") == 10


# -- downstream: map -> state machines -> sampler ---------------------------

async def _requirements(monkeypatch, rows):
    async def _flags(deal_pk):
        return {
            read_autoresearch._JURISDICTION_CODE_MAP[r["jurisdiction_code"]]: True
            for r in rows if review_applies(r)
        }

    async def _no_conditions(deal_pk, requirements):
        return None

    monkeypatch.setattr(read_autoresearch, "load_regulatory_flags_from_mars", _flags)
    monkeypatch.setattr(step5_regulatory_map, "_check_deal_conditions", _no_conditions)
    monkeypatch.setattr("config.calibration.get_rate", lambda key: None)
    return await step5_regulatory_map.map_jurisdictions(
        None, None, None, [], mars_deal_pk=1,
    )


async def _simulate(requirements):
    return await simulate_regulatory_paths(
        requirements,
        OverlapAssessment(overlap_type="none", overlap_severity="none"),
        [], SimpleNamespace(
            announcement_date=ANNOUNCEMENT, acquirer_ticker="A", target_ticker="T",
        ), None, climate=RegulatoryClimate(),
    )


@pytest.mark.asyncio
async def test_unfiled_required_review_is_mapped_as_required(monkeypatch):
    reqs = {r.jurisdiction: r for r in await _requirements(monkeypatch, DEAL_ROWS)}
    assert set(reqs) == {"HSR", "EC", "SAMR"}
    for name in ("EC", "SAMR"):
        assert reqs[name].is_required and reqs[name].applicability == 1.0
        assert reqs[name].source == "mars_autoresearch"


@pytest.mark.asyncio
async def test_unfiled_required_review_has_a_real_duration(monkeypatch):
    """No crash and no zero-length review: the state machine starts the
    review in its own not_filed state at the announcement and runs the
    filing lag and the review after it."""
    result = await _simulate(await _requirements(monkeypatch, DEAL_ROWS))
    assert modeled_jurisdictions(result) == ["HSR", "EC", "SAMR"]

    rng = np.random.default_rng(7)
    for sim in result.jurisdictions:
        assert sim.applicability == 1.0
        assert sim.expected_duration_days_p50 > 0
        assert sim.possible_paths
        for path in sim.possible_paths:
            assert path.states[0] == "not_filed"
            assert path.total_duration_days_p50 > 0
        samples = sample_jurisdiction(sim, 2000, rng)
        assert np.isfinite(samples).all() and (samples > 0).all()

    names = {m.milestone for m in _build_milestones(result, None, ANNOUNCEMENT)}
    assert {"EC Filing", "EC Clearance", "SAMR Filing", "SAMR Clearance"} <= names


@pytest.mark.asyncio
async def test_unfiled_required_reviews_move_the_estimate_later(monkeypatch):
    """Before the fix the EU and CN rows were dropped (HSR only)."""
    after = await _simulate(await _requirements(monkeypatch, DEAL_ROWS))
    before = after.model_copy(update={"jurisdictions": [
        s for s in after.jurisdictions if s.jurisdiction.value == "HSR"
    ]})
    options = dict(is_tender=True, dma_close_gap=0, n=50_000, seed=7)
    d_before = build_close_distribution(simulation=before, **options)
    d_after = build_close_distribution(simulation=after, **options)
    assert d_after["p50"] > d_before["p50"]
    assert d_after["p90"] > d_before["p90"]
    assert d_after["p50"] <= d_after["p75"] <= d_after["p90"]
