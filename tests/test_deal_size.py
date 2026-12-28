"""Deal size in the HSR second-request rate, and the "NONE" overlap fix."""
from datetime import date
from types import SimpleNamespace

import numpy as np
import pytest

from models.regulatory import JurisdictionRequirement

from config.calibration import load_calibration
from models.antitrust import OverlapAssessment
from models.climate import RegulatoryClimate
from models.comparables import ComparableSource
from pipeline import step5_5_state_machine as step55
from pipeline.step3_comparables import _row_to_comparable
from scoring.deal_size import (
    blend_size_rate, fit_size_model, size_second_request_rate,
)

MODEL = {"intercept": -5.0, "log10_value_usd_m": 0.9}


@pytest.mark.parametrize("level,expected", [
    ("NONE", False), ("none", False), (" None ", False), ("", False), (None, False),
    ("LIMITED", True), ("MODERATE", True), ("SIGNIFICANT", True),
])
def test_comparable_overlap_flag(level, expected):
    row = {"deal_pk": 1, "date_announced": date(2024, 1, 2), "product_market_overlap": level}
    assert _row_to_comparable(row, ComparableSource.SIZE_MATCH).horizontal_overlap is expected


def test_rate_rises_with_size_and_floors_tiny_values():
    rates = [size_second_request_rate(v, MODEL) for v in (2e8, 2e9, 2e10)]
    assert rates == sorted(rates) and 0 < rates[0] < rates[-1] < 1
    assert size_second_request_rate(500, MODEL) == size_second_request_rate(1e7, MODEL)


@pytest.mark.parametrize("value,model,weight", [
    (2e10, MODEL, 0.0), (None, MODEL, 0.5), (0, MODEL, 0.5), (2e10, None, 0.5),
])
def test_blend_is_a_no_op_when_off_or_unknown(value, model, weight):
    assert blend_size_rate(0.07, value, model, weight) == 0.07


def test_blend_is_a_weighted_average():
    size = size_second_request_rate(2e10, MODEL)
    assert blend_size_rate(0.07, 2e10, MODEL, 0.5) == pytest.approx((0.07 + size) / 2)


def test_fit_recovers_known_coefficients():
    rng = np.random.default_rng(1)
    values = 10 ** rng.uniform(7.5, 11, 40_000)
    deals = [
        {"deal_value_usd": v, "has_second_request": rng.random() < size_second_request_rate(v, MODEL)}
        for v in values
    ]
    fitted = fit_size_model(deals)
    assert fitted["intercept"] == pytest.approx(-5.0, abs=0.3)
    assert fitted["log10_value_usd_m"] == pytest.approx(0.9, abs=0.1)
    assert fit_size_model(deals[:100]) is None


def test_committed_model_is_present():
    assert load_calibration()["hsr"]["size_model"]["n"] > 2000


async def _second_request_prob(monkeypatch, weight, value):
    monkeypatch.setattr(step55, "Settings", lambda: SimpleNamespace(hsr_size_weight=weight))
    seen = {}

    class _Machine(step55.HSRStateMachine):
        def define_transitions(self, overlap, climate, comparable_stats):
            seen["rate"] = comparable_stats["second_request_rate"]
            return super().define_transitions(overlap, climate, comparable_stats)

    monkeypatch.setitem(step55.MACHINE_MAP, "HSR", _Machine)
    req = JurisdictionRequirement(
        jurisdiction="HSR", is_required=True, confidence=1.0, source="test",
    )
    deal = SimpleNamespace(
        announcement_date=date(2024, 1, 2), acquirer_ticker="A", target_ticker="T",
        deal_value_usd=value,
    )
    await step55.simulate_regulatory_paths(
        [req], OverlapAssessment(), [], deal, None, climate=RegulatoryClimate(),
    )
    return seen["rate"]


@pytest.mark.asyncio
async def test_setting_controls_the_simulated_rate(monkeypatch):
    off = await _second_request_prob(monkeypatch, 0.0, 5e10)
    assert off == await _second_request_prob(monkeypatch, 0.0, 2e8)
    assert await _second_request_prob(monkeypatch, 0.5, 5e10) > off
    assert await _second_request_prob(monkeypatch, 0.5, 2e8) < off
