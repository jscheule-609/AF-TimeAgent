"""TA-02: a timing_predictions row that was not written is a failure.

Before: log_prediction logged the INSERT error and returned, the
orchestrator caught it again as "non-fatal", POST /predict/{deal_pk}
answered 200 with prediction_id null and batch_run printed N/N ok.

Now the failure reaches every entry point: the API answers 500 with
detail.error = "prediction_not_stored", batch_run lists the deal as
FAIL NOT-STORED and exits 1, and a deal that is skipped on purpose (the
auto-predict gate, backtest --no-persist) or fails in the pipeline stays
distinguishable.  No database.
"""
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

import api.server as server
from models.documents import PressReleaseData
from models.timeline import DealTimingReport
from pipeline import backtest_runner, orchestrator
from pipeline import step7_prediction_log as s7
from pipeline.step7_prediction_log import PredictionNotStoredError
from scripts import batch_run

ANNOUNCEMENT = date(2026, 9, 1)


def _report(**overrides) -> DealTimingReport:
    fields = dict(
        acquirer="A", target="T", deal_value_usd=1.0,
        announcement_date=ANNOUNCEMENT, milestones=[], scenarios=[],
        risk_flags=[], p50_close_date=date(2027, 1, 1),
        p75_close_date=date(2027, 2, 1), p90_close_date=date(2027, 3, 1),
        critical_path_jurisdiction="HSR",
    )
    fields.update(overrides)
    return DealTimingReport(**fields)


def _pool(**methods):
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = SimpleNamespace(
        **{k: AsyncMock(return_value=v) for k, v in methods.items()})
    return pool


async def _insert_fails(record: dict):
    raise RuntimeError('null value in column "x" violates not-null constraint')


# -- orchestrator / backtest runner ----------------------------------------

def _stub_stages(monkeypatch, module, report):
    params = SimpleNamespace(
        mars_deal_pk=7, mars_deal_id="7", acquirer_name="A", target_name="T",
        announcement_date=ANNOUNCEMENT, mars_deal_updated_at=None,
    )
    stages = {
        "validate_deal": SimpleNamespace(
            is_valid=True, deal_params=params, warnings=[], errors=[]),
        "parse_deal_press_release": PressReleaseData(
            announcement_date=ANNOUNCEMENT),
        "ingest_documents": (None, None, None),
        "assess_antitrust_overlap": SimpleNamespace(
            overlap_type="none", overlap_severity="none"),
        "find_comparables": [], "map_jurisdictions": [],
        "simulate_regulatory_paths": SimpleNamespace(
            critical_path_jurisdiction="HSR", jurisdictions=[]),
        "assemble_timeline": report,
    }
    for name, value in stages.items():
        monkeypatch.setattr(module, name, AsyncMock(return_value=value))
    monkeypatch.setattr(
        "db.queries_comparables.get_target_prior_deals", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "pipeline.step3b_timeline_calibration.calibrate_deal_timeline",
        AsyncMock(return_value=None))
    monkeypatch.setattr(
        "pipeline.step2b_guidance_anchor.load_guidance_anchor",
        AsyncMock(return_value=None))
    monkeypatch.setattr(
        "db.queries_timeline_stats.get_deal_observed_milestones",
        AsyncMock(return_value={}))
    monkeypatch.setattr(
        "db.connection.get_pool", AsyncMock(return_value=_pool(fetchrow=None)))


@pytest.mark.asyncio
async def test_orchestrator_raises_when_the_insert_fails(monkeypatch):
    from models.deal import DealInput
    report = _report()
    _stub_stages(monkeypatch, orchestrator, report)
    monkeypatch.setattr(s7, "store_prediction", _insert_fails)

    with pytest.raises(PredictionNotStoredError, match="not-null") as exc:
        await orchestrator.run_timing_estimation(DealInput(deal_pk=7))
    assert exc.value.report is report
    assert report.prediction_id is None


@pytest.mark.asyncio
async def test_orchestrator_returns_the_stored_id_on_success(monkeypatch):
    from models.deal import DealInput
    report = _report()
    _stub_stages(monkeypatch, orchestrator, report)
    monkeypatch.setattr(s7, "store_prediction", AsyncMock(return_value="row-1"))

    out = await orchestrator.run_timing_estimation(DealInput(deal_pk=7))
    assert out.prediction_id == "row-1"


@pytest.mark.asyncio
async def test_backtest_runner_raises_when_persisting_fails(monkeypatch):
    from models.deal import DealInput
    _stub_stages(monkeypatch, backtest_runner, _report())
    monkeypatch.setattr(s7, "store_prediction", _insert_fails)
    deal = DealInput(deal_pk=7, acquirer_ticker="A", target_ticker="T",
                     announcement_date=ANNOUNCEMENT)

    with pytest.raises(PredictionNotStoredError):
        await backtest_runner.run_backtest_deal(deal, exclude_deal_pk=7)
    # the intentional skip: --no-persist never writes and never fails
    out = await backtest_runner.run_backtest_deal(
        deal, exclude_deal_pk=7, no_persist=True)
    assert out.prediction_id is None


# -- API --------------------------------------------------------------------

def _wire_api(monkeypatch, run):
    monkeypatch.setattr(server, "_run_pipeline", run)
    monkeypatch.setattr(server, "pool", _pool(fetchrow=None, fetch=[]))


@pytest.mark.asyncio
async def test_predict_deal_500_when_the_row_was_not_written(monkeypatch):
    async def _run(deal_pk):
        raise PredictionNotStoredError("deal_pk=7 run_id=r: db down", report=_report())
    _wire_api(monkeypatch, _run)

    with pytest.raises(HTTPException) as exc:
        await server.predict_deal(7, trigger="mcp")

    assert exc.value.status_code == 500
    detail = exc.value.detail
    assert detail["error"] == "prediction_not_stored"
    assert detail["deal_pk"] == 7
    assert detail["run_id"].startswith("mcp-")
    assert "db down" in detail["message"]


@pytest.mark.asyncio
async def test_predict_deal_never_answers_200_with_a_null_prediction_id(monkeypatch):
    """Belt and braces: a report that comes back without an id."""
    async def _run(deal_pk):
        return _report(), 1.0           # prediction_id is None
    _wire_api(monkeypatch, _run)

    with pytest.raises(HTTPException) as exc:
        await server.predict_deal(7)
    assert exc.value.status_code == 500
    assert exc.value.detail["error"] == "prediction_not_stored"


@pytest.mark.asyncio
async def test_predict_deal_pipeline_error_stays_a_plain_500(monkeypatch):
    """A pipeline failure is not reported as a failed write."""
    async def _run(deal_pk):
        raise orchestrator.PipelineError("step0_validation", "no such deal")
    _wire_api(monkeypatch, _run)

    with pytest.raises(HTTPException) as exc:
        await server.predict_deal(7)
    assert exc.value.status_code == 500
    assert isinstance(exc.value.detail, str)
    assert exc.value.detail.startswith("Prediction failed:")


@pytest.mark.asyncio
async def test_predict_batch_reports_unstored_deals_as_failures(monkeypatch):
    async def _run(deal_pk):
        if deal_pk == 2:
            raise PredictionNotStoredError("deal_pk=2: db down")
        if deal_pk == 3:
            raise orchestrator.PipelineError("stage2_analysis", "boom")
        return _report(prediction_id="pid-1"), 1.0
    monkeypatch.setattr(server, "_run_pipeline", _run)
    rows = [{"deal_pk": pk, "target": "T", "acquirer": "A"} for pk in (1, 2, 3)]
    monkeypatch.setattr(server, "pool", _pool(fetch=rows))

    out = await server.predict_batch(count=3)

    assert out["evaluated"] == 1 and out["failed"] == 2 and out["not_stored"] == 1
    assert [r["prediction_id"] for r in out["results"]] == ["pid-1"]
    kinds = {f["deal_pk"]: f["error"] for f in out["failures"]}
    assert kinds == {2: "prediction_not_stored", 3: "pipeline_error"}


@pytest.mark.asyncio
async def test_auto_predict_skip_is_not_a_write_failure(monkeypatch, caplog):
    """The eligibility gate skips without running or failing anything."""
    run = AsyncMock()
    monkeypatch.setattr(server, "_run_pipeline", run)
    monkeypatch.setattr(server.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(server, "_autopredict_skipped", 0)
    monkeypatch.setattr(server, "pool", _pool(fetchrow={
        "deal_status": "Completed",
        "date_announced": date.today() - timedelta(days=3)}))
    caplog.set_level("INFO", logger="timeagent-api")

    await server._auto_predict(7)

    run.assert_not_awaited()
    assert server._autopredict_skipped == 1
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
    assert any("Auto-predict skipped" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_auto_predict_logs_an_unstored_prediction_as_an_error(monkeypatch, caplog):
    async def _run(deal_pk):
        raise PredictionNotStoredError("deal_pk=7: db down")
    monkeypatch.setattr(server, "_run_pipeline", _run)
    monkeypatch.setattr(server.asyncio, "sleep", AsyncMock())
    monkeypatch.delenv("TIMEAGENT_AUTOPREDICT_MAX_AGE_DAYS", raising=False)
    monkeypatch.setattr(server, "pool", _pool(fetchrow={
        "deal_status": "Active",
        "date_announced": date.today() - timedelta(days=3)}))
    caplog.set_level("INFO", logger="timeagent-api")

    await server._auto_predict(7)

    errors = [r.message for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "prediction not stored" in errors[0]
    assert not any("Auto-prediction complete" in r.message for r in caplog.records)


# -- batch_run --------------------------------------------------------------

def _wire_batch(monkeypatch, estimate, pks=(1, 2, 3)):
    monkeypatch.setattr(batch_run, "run_timing_estimation", estimate)
    monkeypatch.setattr(batch_run, "close_pool", AsyncMock())
    deals = [{"deal_pk": pk, "tgt": f"T{pk}", "val": 1.0, "aj": None} for pk in pks]
    monkeypatch.setattr(batch_run, "get_pool",
                        AsyncMock(return_value=_pool(fetch=deals)))


@pytest.mark.asyncio
async def test_batch_run_counts_an_unstored_deal_as_failed_and_exits_1(monkeypatch, capsys):
    async def _est(deal_input):
        if deal_input.deal_pk == 2:
            raise PredictionNotStoredError("deal_pk=2 run_id=r: db down")
        return _report(prediction_id=f"pid-{deal_input.deal_pk}")
    _wire_batch(monkeypatch, _est)

    status = await batch_run.main(quiet=True)

    out = capsys.readouterr().out
    assert status == 1
    assert "2/3 ok, 1 failed, 1 not-stored" in out
    assert "FAIL NOT-STORED deal_pk=2" in out and "db down" in out


@pytest.mark.asyncio
async def test_batch_run_report_without_an_id_is_not_ok(monkeypatch, capsys):
    async def _est(deal_input):
        return _report()                # prediction_id is None
    _wire_batch(monkeypatch, _est, pks=(1,))

    assert await batch_run.main(quiet=True) == 1
    assert "0/1 ok, 1 failed, 1 not-stored" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_batch_run_pipeline_failure_is_listed_but_not_a_write_failure(monkeypatch, capsys):
    async def _est(deal_input):
        if deal_input.deal_pk == 2:
            raise orchestrator.PipelineError("stage2_analysis", "boom")
        return _report(prediction_id="pid")
    _wire_batch(monkeypatch, _est)

    status = await batch_run.main(quiet=True)

    out = capsys.readouterr().out
    assert status == 0
    assert "2/3 ok, 1 failed, 0 not-stored" in out
    assert "  FAIL deal_pk=2" in out and "NOT-STORED" not in out


def test_batch_run_cli_exits_with_the_batch_status():
    """The entry line hands main()'s status to the shell (running it
    needs a database, so the line is asserted as text)."""
    source = open(batch_run.__file__, encoding="utf-8").read()
    assert "sys.exit(asyncio.run(main(quiet=args.quiet)))" in source
    assert "sys.exit(asyncio.run(dry_run(" in source
