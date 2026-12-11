"""
AF-TimeAgent API Server.

Endpoints:
  POST /predict/{deal_pk}    — run timing prediction for a deal
                               (?trigger=mcp when called by AF-MARS-MCP);
                               200 only when the timing_predictions row
                               was written, else 500 with
                               detail.error = "prediction_not_stored"
  POST /predict/batch        — predict N most recent active deals
  GET  /results/{deal_pk}    — latest prediction (v_latest_timing_prediction)
  GET  /results/active       — latest prediction of every active deal that has one
  GET  /health               — service health check
  GET  /health/db            — database connectivity

Runs a NOTIFY listener that auto-predicts new deals as they're
inserted into the MARS deals table.

timing_predictions is append-only (AF-AJ migration 048b): every
prediction is a new row under a run_id; readers go through
v_latest_timing_prediction.  Every connection carries application_name
(MARS_APPLICATION_NAME, default "timeagent") and every write path sets
mars.writer = 'timeagent:<api|mcp|notify>' / mars.run_id
(db.connection.set_run_context).
"""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta

import asyncpg
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from db.connection import current_run_id, server_settings, set_run_context

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
logger = logging.getLogger("timeagent-api")

pool: asyncpg.Pool | None = None


# ── Lifespan ──────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    dsn = _build_dsn()
    logger.info(f"Connecting to {dsn.split('@')[1]}")
    pool = await asyncpg.create_pool(
        dsn, min_size=2, max_size=10, timeout=10,
        server_settings=server_settings(),
    )
    logger.info("Connection pool created")

    # Inject pool into db.connection module so pipeline uses it
    import db.connection as db_conn
    db_conn._pool = pool

    # Set up environment for settings module
    _configure_env()

    # Logged once so the mode is visible in `docker logs` after a deploy.
    from parsers.llm_extraction import llm_available, llm_mode
    logger.info(
        "TIMEAGENT_LLM_MODE=%s (llm_enabled=%s)", llm_mode(), llm_available()
    )

    # Start NOTIFY listener. AGENT_LISTEN_ENABLED=0 keeps the HTTP API and
    # /health up but never subscribes — a clean pause. (TimeAgent installs no
    # trigger; trg_new_deal is owned by AF-AJ migration 036.)
    listener_task = None
    if _listen_enabled():
        listener_task = asyncio.create_task(_notify_listener(dsn))
    else:
        logger.warning(
            "NOTIFY listener disabled by AGENT_LISTEN_ENABLED=0 — HTTP API only"
        )

    logger.info("TimeAgent API ready")
    yield

    if listener_task is not None:
        listener_task.cancel()
    await pool.close()
    logger.info("Shutdown complete")


app = FastAPI(
    title="AF-TimeAgent",
    description="Deal timing prediction engine",
    version="1.0.0",
    lifespan=lifespan,
)


# ── Response Models ───────────────────────────────────────

class PredictionResult(BaseModel):
    deal_pk: int
    target: str
    acquirer: str
    p50_date: str | None
    p75_date: str | None
    p90_date: str | None
    critical_path: str | None
    # engine version written to timing_predictions.model_version, and the
    # row's prediction_id — what a caller (the MCP trigger tool) cites.
    model_version: str | None = None
    prediction_id: str | None = None
    # timing_predictions.run_id of that row (one per batch / API call /
    # NOTIFY); also the session's mars.run_id for the change log.
    run_id: str | None = None
    guidance_flag: str | None = None
    scenarios: list[dict] | None = None
    # DealTimingReport.risk_flags are RiskFlag objects
    # (flag/severity/jurisdiction/detail); serialised as dicts. list[str]
    # here made every report with >=1 flag fail validation -> HTTP 500
    # after the row was already written.
    risk_flags: list[dict] | None = None
    elapsed_seconds: float | None = None


class HealthResponse(BaseModel):
    status: str
    predictions_total: int
    listener_active: bool
    # False = paused on purpose (AGENT_LISTEN_ENABLED=0), distinct from broken.
    listener_enabled: bool = True
    # TIMEAGENT_LLM_MODE ("openrouter" | "off"); llm_enabled is False when
    # the mode is off or no OpenRouter key is set: the LLM-backed steps are
    # skipped and predictions run on MARS data + comparables.
    llm_mode: str = "openrouter"
    llm_enabled: bool = True
    # new_deal notifications not auto-predicted because the deal is not
    # Active or was announced more than TIMEAGENT_AUTOPREDICT_MAX_AGE_DAYS
    # ago (backfilled history); counted since process start.
    autopredict_skipped_total: int = 0


# ── Endpoints ─────────────────────────────────────────────

# Who called /predict: the API default, or AF-MARS-MCP (?trigger=mcp).
_API_TRIGGERS = ("api", "mcp")


def _api_trigger(trigger: str) -> str:
    if trigger not in _API_TRIGGERS:
        raise HTTPException(
            422, f"trigger must be one of {list(_API_TRIGGERS)}",
        )
    return trigger


@app.post("/predict/batch")
async def predict_batch(count: int = 20, trigger: str = "api"):
    """Predict N most recent active deals (one run_id for the batch)."""
    if not pool:
        raise HTTPException(503, "Not initialized")
    run_id = set_run_context(_api_trigger(trigger))

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT deal_pk, target, acquirer
            FROM deals
            WHERE deal_status = 'Active'
            ORDER BY date_announced DESC
            LIMIT $1
            """,
            count,
        )

    results = []
    failures = []
    for row in rows:
        try:
            report, elapsed = await _run_pipeline(
                row["deal_pk"]
            )
            _require_stored(report, row["deal_pk"])
            results.append(
                _report_to_result(report, elapsed, row["deal_pk"])
            )
        except Exception as e:
            logger.error(
                f"Batch failed on {row['deal_pk']}: {e}"
            )
            failures.append({
                "deal_pk": row["deal_pk"],
                "error": _failure_kind(e),
                "message": str(e)[:300],
            })

    # "evaluated" counts deals whose row was written; a forecast that was
    # computed but not stored is in "failures" (error = prediction_not_stored).
    return {
        "evaluated": len(results),
        "failed": len(failures),
        "not_stored": sum(
            1 for f in failures if f["error"] == _NOT_STORED
        ),
        "run_id": run_id,
        "results": [r.model_dump() for r in results],
        "failures": failures,
    }


@app.post("/predict/{deal_pk}", response_model=PredictionResult)
async def predict_deal(deal_pk: int, trigger: str = "api"):
    """Run timing prediction for a single deal (a new run_id per call)."""
    if not pool:
        raise HTTPException(503, "Not initialized")
    set_run_context(_api_trigger(trigger))

    try:
        report, elapsed = await _run_pipeline(deal_pk)
        _require_stored(report, deal_pk)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.error(f"Prediction failed for {deal_pk}: {e}")
        if _failure_kind(e) == _NOT_STORED:
            # Computed but not written: never a 200 with a null
            # prediction_id.  The MCP trigger tool turns any status >= 400
            # into a tool error carrying this detail.
            raise HTTPException(500, {
                "error": _NOT_STORED,
                "deal_pk": deal_pk,
                "run_id": current_run_id(),
                "message": str(e),
            })
        raise HTTPException(500, f"Prediction failed: {e}")

    return _report_to_result(report, elapsed, deal_pk)


# Latest row per deal.  The view (AF-AJ 048b) orders by prediction_date
# DESC, non-snapshot rows first, created_at DESC, prediction_id DESC.
_LATEST_PREDICTION_SQL = """
    SELECT * FROM v_latest_timing_prediction
    WHERE deal_pk = $1
"""

_ACTIVE_LATEST_SQL = """
    SELECT
        tp.deal_pk,
        d.target,
        d.acquirer,
        tp.p50_close_date,
        tp.p75_close_date,
        tp.p90_close_date,
        tp.predicted_critical_path AS critical_path_jurisdiction,
        tp.prediction_date,
        tp.run_id,
        tp.created_at
    FROM v_latest_timing_prediction tp
    JOIN deals d ON tp.deal_pk = d.deal_pk
    WHERE d.deal_status = 'Active'
    ORDER BY tp.deal_pk
"""


# /results/active is declared before /results/{deal_pk}: FastAPI matches
# routes in declaration order, and declared after it, "active" was parsed
# as deal_pk and the call returned 422.
@app.get("/results/active")
async def get_active_results():
    """All active deals with their latest timing prediction."""
    if not pool:
        raise HTTPException(503, "Not initialized")

    async with pool.acquire() as conn:
        # The view arrives with AF-AJ migration 048b; before it, nothing.
        exists = await conn.fetchval(
            """
            SELECT EXISTS(
                SELECT 1 FROM information_schema.tables
                WHERE table_name = 'v_latest_timing_prediction'
            )
            """
        )
        if not exists:
            return []

        rows = await conn.fetch(_ACTIVE_LATEST_SQL)

    return [
        {k: (str(v) if hasattr(v, 'isoformat') else v)
         for k, v in dict(r).items()}
        for r in rows
    ]


@app.get("/results/{deal_pk}")
async def get_results(deal_pk: int):
    """Latest timing prediction for a deal (v_latest_timing_prediction)."""
    if not pool:
        raise HTTPException(503, "Not initialized")

    async with pool.acquire() as conn:
        row = await conn.fetchrow(_LATEST_PREDICTION_SQL, deal_pk)

    if not row:
        raise HTTPException(
            404, f"No prediction for deal_pk={deal_pk}"
        )

    return {
        k: (str(v) if hasattr(v, 'isoformat') else v)
        for k, v in dict(row).items()
    }


@app.get("/health", response_model=HealthResponse)
async def health():
    if not pool:
        return HealthResponse(
            status="unhealthy",
            predictions_total=0,
            listener_active=False,
        )

    try:
        async with pool.acquire() as conn:
            exists = await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1 FROM information_schema.tables
                    WHERE table_name = 'timing_predictions'
                )
                """
            )
            total = 0
            if exists:
                total = await conn.fetchval(
                    "SELECT COUNT(*) FROM timing_predictions"
                ) or 0
    except Exception:
        total = 0

    from parsers.llm_extraction import llm_available, llm_mode

    return HealthResponse(
        status="healthy",
        predictions_total=total,
        listener_active=_listener_active,
        listener_enabled=_listen_enabled(),
        llm_mode=llm_mode(),
        llm_enabled=llm_available(),
        autopredict_skipped_total=_autopredict_skipped,
    )


@app.get("/health/db")
async def health_db():
    """Database connectivity check."""
    if not pool:
        return {"status": "unhealthy", "error": "No pool"}

    try:
        async with pool.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM deals"
            )
        return {"status": "healthy", "deal_count": count}
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


# ── Pipeline Runner ───────────────────────────────────────

_NOT_STORED = "prediction_not_stored"


def _require_stored(report, deal_pk: int) -> None:
    """A report with no prediction_id has no timing_predictions row."""
    if not getattr(report, "prediction_id", None):
        from pipeline.step7_prediction_log import PredictionNotStoredError
        raise PredictionNotStoredError(
            f"deal_pk={deal_pk}: the pipeline returned no prediction_id",
            report=report,
        )


def _failure_kind(exc: Exception) -> str:
    """prediction_not_stored (the write failed) or pipeline_error."""
    from pipeline.step7_prediction_log import PredictionNotStoredError
    if isinstance(exc, PredictionNotStoredError):
        return _NOT_STORED
    return "pipeline_error"

async def _run_pipeline(deal_pk: int):
    """Run the timing pipeline and return (report, elapsed)."""
    from models.deal import DealInput
    from pipeline.orchestrator import run_timing_estimation

    start = datetime.utcnow()
    deal_input = DealInput(deal_pk=deal_pk)
    report = await run_timing_estimation(deal_input)
    elapsed = (datetime.utcnow() - start).total_seconds()
    return report, elapsed


def _report_to_result(report, elapsed, deal_pk: int) -> PredictionResult:
    """Convert DealTimingReport to API response."""
    from models.prediction import PredictionRecord

    def _iso(d):
        return str(d) if d else None

    gr = getattr(report, "guidance_reconciliation", None)
    flags = []
    for f in getattr(report, "risk_flags", None) or []:
        if hasattr(f, "model_dump"):
            flags.append(f.model_dump())
        else:
            flags.append({"flag": str(f)})

    return PredictionResult(
        deal_pk=deal_pk,
        target=getattr(report, "target", "") or "",
        acquirer=getattr(report, "acquirer", "") or "",
        p50_date=_iso(getattr(report, "p50_close_date", None)),
        p75_date=_iso(getattr(report, "p75_close_date", None)),
        p90_date=_iso(getattr(report, "p90_close_date", None)),
        critical_path=getattr(report, "critical_path_jurisdiction", None),
        model_version=PredictionRecord.model_fields["model_version"].default,
        prediction_id=getattr(report, "prediction_id", None),
        run_id=getattr(report, "run_id", None) or current_run_id(),
        guidance_flag=getattr(gr, "flag", None) if gr else None,
        risk_flags=flags,
        elapsed_seconds=round(elapsed, 1),
    )


# ── NOTIFY Listener ───────────────────────────────────────

_listener_active = False
_autopredict_skipped = 0


async def _notify_listener(dsn: str):
    """Listen for new deal insertions."""
    global _listener_active

    while True:
        try:
            conn = await asyncpg.connect(
                dsn, server_settings=server_settings(),
            )
            logger.info("NOTIFY listener connected")
            _listener_active = True

            await conn.add_listener(
                "new_deal", _on_new_deal
            )

            while True:
                await asyncio.sleep(60)
                await conn.fetchval("SELECT 1")

        except asyncio.CancelledError:
            _listener_active = False
            return
        except Exception as e:
            _listener_active = False
            logger.error(
                f"Listener error: {e}. Reconnecting in 30s"
            )
            await asyncio.sleep(30)


def _on_new_deal(conn, pid, channel, payload):
    """Auto-predict timing for new deals."""
    logger.info(f"NOTIFY new_deal: {payload}")
    try:
        data = json.loads(payload)
        deal_pk = data.get("deal_pk")
        if deal_pk:
            asyncio.create_task(
                _auto_predict(deal_pk)
            )
    except Exception as e:
        logger.error(f"Failed to handle NOTIFY: {e}")


def _autopredict_skip_reason(
    row, today: date, max_age_days: int
) -> str | None:
    """Why a new_deal row should not be auto-predicted, or None to predict.

    Backfilled historical deals (e.g. the 2019 rows of 09-30) still fire
    new_deal; predicting them writes a post-hoc row the scorer then has to
    ignore. The nightly batch_run covers Active deals this gate skips.
    """
    if row is None:
        return "not found"
    if row["deal_status"] != "Active":
        return f"deal_status={row['deal_status']}"
    ann = row["date_announced"]
    if ann is None:
        return "no date_announced"
    if ann < today - timedelta(days=max_age_days):
        return f"announced {ann} (> {max_age_days} d ago)"
    return None


async def _auto_predict(deal_pk: int):
    """Background prediction for new deal."""
    global _autopredict_skipped
    # Wait 30s for the deal to be fully populated in MARS
    await asyncio.sleep(30)
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT deal_status, date_announced FROM deals "
                "WHERE deal_pk = $1",
                deal_pk,
            )
    except Exception as e:
        logger.error(f"Auto-predict lookup failed for {deal_pk}: {e}")
        return
    reason = _autopredict_skip_reason(
        row, date.today(), _autopredict_max_age_days()
    )
    if reason:
        _autopredict_skipped += 1
        logger.info(f"Auto-predict skipped deal_pk={deal_pk}: {reason}")
        return
    run_id = set_run_context("notify")
    logger.info(f"Auto-predicting deal_pk={deal_pk} run_id={run_id}")
    try:
        report, elapsed = await _run_pipeline(deal_pk)
        _require_stored(report, deal_pk)
        logger.info(
            f"Auto-prediction complete: deal_pk={deal_pk} "
            f"elapsed={elapsed:.1f}s run_id={run_id}"
        )
    except Exception as e:
        logger.error(
            f"Auto-prediction failed for {deal_pk}: {e}"
        )


# ── Config ────────────────────────────────────────────────

def _listen_enabled() -> bool:
    """AGENT_LISTEN_ENABLED=0 = pause the NOTIFY consumer, keep the API."""
    return os.environ.get("AGENT_LISTEN_ENABLED", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _autopredict_max_age_days() -> int:
    """TIMEAGENT_AUTOPREDICT_MAX_AGE_DAYS (default 120): listener age gate."""
    try:
        return int(os.environ.get("TIMEAGENT_AUTOPREDICT_MAX_AGE_DAYS", "120"))
    except ValueError:
        return 120


def _build_dsn() -> str:
    host = os.environ.get("MARS_DB_HOST", "mars-db")
    port = os.environ.get("MARS_DB_PORT", "5432")
    db = os.environ.get("MARS_DB_NAME", "MARS")
    user = os.environ.get("MARS_DB_USER", "postgres")
    pw = os.environ.get("MARS_DB_PASSWORD", "postgres")
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


def _configure_env():
    """Set env vars for Settings() to pick up with correct VPS defaults."""
    defaults = {
        "MARS_DB_HOST": "mars-db",
        "MARS_DB_PORT": "5432",
        "MARS_DB_NAME": "MARS",
    }
    for k, v in defaults.items():
        if k not in os.environ:
            os.environ[k] = v
