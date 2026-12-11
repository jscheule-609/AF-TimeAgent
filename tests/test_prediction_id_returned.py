"""step 7 must report the prediction_id store_prediction RETURNed (no DB)."""
from datetime import date

import pytest

from models.timeline import DealTimingReport
from pipeline import step7_prediction_log as s7


def _report() -> DealTimingReport:
    return DealTimingReport(
        acquirer="A", target="T", deal_value_usd=1.0,
        announcement_date=date(2026, 1, 1),
        milestones=[], scenarios=[], risk_flags=[],
    )


@pytest.mark.asyncio
async def test_log_prediction_uses_prediction_id_returned_by_store(monkeypatch):
    # store_prediction RETURNs the prediction_id it wrote; log_prediction
    # must report that id, not its own uuid (the pre-048b upsert kept the
    # existing id: the 2026-09-13 LLM-off backtest re-predicted 120
    # already-stored deals and update_prediction_actuals(<fresh uuid>)
    # matched zero rows).  Append-only writes return the fresh id, so the
    # two agree; the contract is still "report what was stored".
    async def _fake_store(record: dict) -> str:
        return "existing-row-id"
    monkeypatch.setattr(s7, "store_prediction", _fake_store)

    report = _report()
    pid = await s7.log_prediction(report, deal_pk=7)
    assert pid == "existing-row-id"
    assert report.prediction_id == "existing-row-id"


@pytest.mark.asyncio
async def test_log_prediction_no_row_back_is_a_failed_write(monkeypatch):
    """INSERT ... RETURNING gave no row: nothing was written, so no id is
    reported (TA-02; this used to fall back to the generated id)."""
    async def _fake_store(record: dict):
        return None
    monkeypatch.setattr(s7, "store_prediction", _fake_store)

    report = _report()
    with pytest.raises(s7.PredictionNotStoredError, match="returned no row"):
        await s7.log_prediction(report, deal_pk=8)
    assert report.prediction_id is None


@pytest.mark.asyncio
async def test_log_prediction_store_failure_raises(monkeypatch):
    """A failed INSERT is a failure, not a log line (TA-02; this test used
    to assert the failure was non-fatal)."""
    async def _boom(record: dict):
        raise RuntimeError("db down")
    monkeypatch.setattr(s7, "store_prediction", _boom)

    report = _report()
    with pytest.raises(s7.PredictionNotStoredError, match="db down") as exc:
        await s7.log_prediction(report, deal_pk=9)
    assert report.prediction_id is None
    assert exc.value.report is report
    assert isinstance(exc.value.__cause__, RuntimeError)
