# AF-TimeAgent

## What it is

AF-TimeAgent predicts when an announced M&A deal will close. For one deal in the MARS
database it produces P50, P75 and P90 close dates, a critical-path jurisdiction, milestone
and scenario tables, risk flags and a comparison against company and ArbJournal closing
guidance, and appends the result to `timing_predictions`. It is one of four model agents
that read MARS; it writes nothing except its own prediction rows.

## How it runs

**Service.** `api/server.py` is a FastAPI app served by uvicorn on port 8004 (container
`timeagent`, published on `127.0.0.1:8004` and reachable as `timeagent:8004` on the
`mars-net` Docker network). It has no authentication.

| Route | What it does |
|---|---|
| `POST /predict/{deal_pk}?trigger=api\|mcp` | Runs the pipeline for one deal and appends one row. AF-MARS-MCP calls it with `trigger=mcp`. There is no deal-status check. |
| `POST /predict/batch?count=N` | Predicts the N most recently announced Active deals under one run id. |
| `GET /results/{deal_pk}` | The deal's row in `v_latest_timing_prediction`. |
| `GET /results/active` | The latest row of every Active deal that has a prediction. |
| `GET /health`, `GET /health/db` | Prediction count, listener state, LLM mode; database connectivity. |

**Listener.** The service runs `LISTEN new_deal`. On a notification it waits 30 seconds,
then predicts the deal if it is Active and was announced within
`TIMEAGENT_AUTOPREDICT_MAX_AGE_DAYS`. A skipped deal is not retried.
`AGENT_LISTEN_ENABLED=0` turns the listener off and keeps the API.

**Scripts** (run inside the container, `docker exec timeagent python -m scripts.<name>`):

| Script | What it does |
|---|---|
| `batch_run [--quiet]` | Re-predicts every deal with `deal_status = 'Active'`, one run id. |
| `batch_run --dry-run [--limit N] [--deal-pk N ...] [--out FILE]` | Runs this checkout's engine on Active deals, stores nothing, and prints each forecast beside the deal's latest stored row: shift in P50 / P75 / P90, approvals added and dropped, timing base, guidance flag. Detail in `batch_dry_run_<date>.json`. |
| `score_predictions [--apply] [--rescore] [--report] [--unscore-posthoc]` | Writes actual close dates and error columns onto prediction rows; dry run unless `--apply`. |
| `run_deal --deal-pk N` | One prediction from the command line, printed as a report. |
| `backtest`, `fit_model`, `calibrate`, `calibration_report` | Manual calibration tools. `backtest` writes to the live table unless `--no-persist` is passed. |

**Schedule.** No schedule is defined in this repo. On the VPS two crontab entries are
expected: `scripts.batch_run --quiet` nightly at 03:25 UTC (before the 03:45 EV run in
AF-ARB_AUTORESEARCH) and `scripts.score_predictions --apply --rescore` on Sundays at
06:30 UTC. Check the VPS crontab to confirm they exist.

**Deploy.** A poller on the VPS pulls `main` every 5 minutes and runs
`scripts/deploy_local.sh`, which rebuilds the image and replaces the container. A merge to
`main` is a deploy. `deploy.sh` does the same from a development machine over ssh.

**Pipeline** (`pipeline/orchestrator.py`, engine 0.3.0, see `docs/TIMING_ENGINE_V3.md`):

1. **Base timing: guidance.** Load the deal and its parties, then its closing guidance:
   `closing_guidance_companies`, else `closing_guidance_arbjournal`, else
   `date_expected_close`. The text is parsed to a window (earliest, latest, midpoint).
   Values such as "TBD (No DMA)" are skipped.
2. **Comparables.** The acquirer's prior deals (matched on party id or CIK, not on the
   name) and recent deals in the same industry; size-matched deals only when those two
   hold fewer than five deals. Every review those deals went through is read and
   summarised: which approvals they needed, filing lag and review length per approval,
   how often a review was extended, and what separated the slow deals from the fast ones.
3. **Approvals map.** One entry per approval, strongest source first:
   `regulatory_reviews` (all families and jurisdictions), approvals named in the latest
   reviewed merger filing (`filing_reviews`, with DMA file-by wording), `deal_conditions`,
   regional sales against the EC, SAMR and CMA filing thresholds, comparable precedent (a suggestion
   with a probability, never a requirement), population rates, and the HSR default for a
   deal with a US party. A `not_applicable` review vetoes the approval in every lower
   layer. Precedent and population rates are skipped once a filing has listed the
   approvals. Each entry carries its status and dates.
4. **Vote track.** `shareholder_votes`, the proxy and S-4 filings in
   `deal_source_filings`, and tender dates: a held vote, a scheduled meeting, or an estimate from the proxy
   filing date.
5. **Base timeline, then review risk.** Each approval gets a filing day (actual, else
   MARS expected filing date, else DMA file-by date, else the comparables' filing lag,
   else the typical lag for that review) and a clearance day (actual, else the stated
   waiting-period expiry, else a review drawn from its state machine: HSR, EC, CMA, SAMR,
   CFIUS, ACCC, or a generic machine timed by `config/review_profiles.py`). Extended
   reviews (second request, phase 2) are drawn with their probability. The close is
   sampled as `max(guidance midpoint + historical guidance error, floor)`, where the
   floor is the latest of the dated approvals, any approval that runs extended in that
   draw, and a dated vote, plus the DMA closing gap. With no usable guidance the base is
   a mix of the modelled schedule (0.6) and the fitted duration model (0.4). When every
   approval is in and the vote has a date, the schedule itself is the estimate. Open
   reviews and the close are conditioned on happening after today.
6. **Check and store.** Guidance is compared with the approvals schedule on its own
   (`aligned`, `schedule_ahead`, `schedule_past_guidance`, `guidance_passed`,
   `no_guidance`); the share of the distribution that closes by the outside date is
   reported and a P50 or P75 past it is flagged. The row is inserted with the guidance
   used, each approval's source and dates, and the comparables summary in
   `input_snapshot_ref`.

The outside date is a flag, not a cap: it does not move the percentiles.

**Revenue by geography** comes from the annual reports in MARS (`deal_annual_reports`,
`company_annual_reports`, `company_revenue_breakdown`), compared with the EC, SAMR and
CMA filing thresholds in force at announcement (`docs/FILING_THRESHOLDS.md`). A threshold
that is met adds the review at its tested rate; one the parties cannot reach keeps
comparables and population rates from adding it. Reviews recorded in MARS, including
`not_applicable`, always outrank it. The backtest does not use it.

## What it reads from MARS and what it writes

**Reads.**

| Table | Used for |
|---|---|
| `deals` | status, announcement date, agreement date, value, consideration, sector, attitude, `closing_guidance_companies` / `_arbjournal` / `_dma`, `date_expected_close`, `actual_completion_date` (scoring) |
| `deal_parties`, `party_entities` | names, tickers, CIK, party id, party type, domicile |
| `regulatory_reviews` | every review of the deal: family, jurisdiction, regulator, status, `source`, filing / expected filing / clearance dates, phase deadlines; every review of the comparable deals |
| `filing_reviews` | approvals named in the latest reviewed merger filing, their filing and clearance dates, DMA file-by wording |
| `deal_conditions` | further required approvals; dates only when nothing else names the approval |
| `deal_annual_reports`, `company_annual_reports`, `company_revenue_breakdown` | regional sales of both parties, for the EC, SAMR and CMA filing thresholds (`docs/FILING_THRESHOLDS.md`; AF-AJ migration 070, step skipped while absent) |
| `shareholder_votes` | meeting date, status and result |
| `deal_source_filings` | preliminary and definitive proxy and S-4 / F-4 filing dates, for the vote estimate; milestone intervals of comparables (`KEY_DATES_SQL` in `db/queries_timeline_stats.py`) |
| `deal_milestones` | tender dates only. Its proxy, vote and antitrust dates were mined from journal text and are mostly wrong, so they are not read |
| `deal_outside_date_mechanics`, `deal_protections`, `deal_break_fees` | outside date, efforts standard, ticking fee, fees |
| `deal_competitive_analysis` | overlap level and risk rating |
| `regulatory_review_events` | enforcement climate (`lawsuit_to_block`) |
| `timing_predictions`, `v_latest_timing_prediction` | its own output |

It does not read `deals.audit_locked_at`.

**Writes.** Only `timing_predictions`.

| Columns | Written by | Mode |
|---|---|---|
| The forecast: percentiles, critical path, scenarios, milestones, risk flags, overlap, `jurisdictions_modeled`, `guidance_reconciliation`, `model_version`, `run_id`, `as_of_date`, `input_snapshot_ref` | `db/queries_prediction.py: store_prediction` | Append. Every run inserts a new row with a new `prediction_id`; no earlier forecast is changed. Readers use `v_latest_timing_prediction`. |
| The outcome: `actual_*`, `p50/p75/p90_error_days`, `close_within_*` | `scripts/score_predictions.py`; `update_prediction_actuals` (backtest only) | Update in place on the prediction row, once per row. |

**Writer identity.** Every connection sets `application_name` to `timeagent`. Every write
session sets `mars.writer = 'timeagent:<trigger>'` and `mars.run_id`; the trigger is one of
`api`, `mcp`, `notify`, `batch`, `run_deal`, `score`, `backtest`. The run id
(`<trigger>-<UTC stamp>-<6 hex>`) is also stored in the row.

**Audit-locked deals.** `timing_predictions` carries no audit-lock trigger (AF-AJ
migration 055 leaves the agent tables out), and this code does not read
`deals.audit_locked_at`. A locked deal can therefore still be predicted and scored. The
nightly batch only selects Active deals, so a closed, locked deal gets a new row only when
someone calls `/predict/{deal_pk}` for it; that row is dated today and becomes the deal's
latest row.

**Scoring rules.** A row is scored when the deal has `deal_status = 'Completed'` and an
`actual_completion_date`. A Terminated deal gets `actual_outcome = 'Terminated'` and no
timing score. A row predicted after the close gets actuals but no error columns. The scorer
never derives a completion date from milestones and never writes `deals`.

## What it depends on in other repos

- **AF-AJ** owns the MARS schema, including `timing_predictions`,
  `v_latest_timing_prediction` (migration 048b), the change log that reads `mars.writer`
  (048), the `new_deal` NOTIFY trigger (036) and the audit lock (055). AF-AJ's journal
  parser is the only writer of `deal_conditions`, of the `closing_guidance_*` columns and
  of the `antitrust_filing` / `antitrust_clearance` milestones this engine reads.
- **AF-ARB_AUTORESEARCH** creates deal rows from EDGAR, writes `regulatory_reviews` and
  `shareholder_votes` from filings (`filing_review/`), fills
  `deal_competitive_analysis` (`scripts/enrich_competitive_overlap.py`), calls
  `POST /predict/{deal_pk}` when it builds a deal brief, and reads the latest timing row
  in its EV engine.
- **AF-MARS-MCP** calls `POST http://timeagent:8004/predict/{deal_pk}?trigger=mcp` from
  its `trigger_timing_prediction` tool and returns the response body.
- **AF-SECAPI** (`sec_api_tools`) is installed from GitHub when the image is built, from
  its default branch, unpinned. The build needs `GITHUB_PAT`.
- The `regulatory_reviews.review_status` vocabulary is a contract between AF-AJ and
  AF-ARB_AUTORESEARCH. This repo does not follow it (see TA-01 below).
- Deals are identified by `deal_pk` everywhere.

## Configuration

Read from the environment (`config/settings.py`, `api/server.py`, `db/connection.py`).
On the VPS the values come from `/root/af-deploy/secrets.env` through
`scripts/deploy_local.sh`.

| Variable | Default in code | Notes |
|---|---|---|
| `MARS_DB_HOST` / `MARS_DB_PORT` / `MARS_DB_NAME` | `localhost` / `5434` / `mars` in `Settings`; the API uses `mars-db` / `5432` / `MARS` | The deploy script sets `mars-db`, `5432`, `MARS`. |
| `MARS_DB_USER` / `MARS_DB_PASSWORD` | empty in `Settings`; `postgres` / `postgres` in the API | The deploy script sets `postgres` / `postgres`. |
| `MARS_APPLICATION_NAME` | `timeagent` | `application_name` on every connection. |
| `TIMEAGENT_LLM_MODE` | `openrouter` | `off` skips every LLM-backed step. Any other value is treated as `off`. The deploy script passes `openrouter` unless `secrets.env` says otherwise. |
| `OPENROUTER_API_KEY` | empty | With no key the LLM steps are skipped. OpenRouter is the only provider in the code. |
| `EXTRACTION_MODEL` / `REASONING_MODEL` | `google/gemini-2.5-flash` | OpenRouter model ids. |
| `AGENT_LISTEN_ENABLED` | `1` | `0` pauses the `new_deal` listener. The deploy script fills it from `TIMEAGENT_LISTEN_ENABLED`. |
| `TIMEAGENT_AUTOPREDICT_MAX_AGE_DAYS` | `120` | Listener age gate. The deploy script does not pass it, so the container uses 120. |
| `SEC_USER_AGENT` | empty | Required by the deploy script; used by AF-SECAPI. |
| `MAX_COMPARABLES_PER_GROUP` / `COMPARABLE_LOOKBACK_YEARS` / `TIME_WEIGHT_HALF_LIFE_MONTHS` | `15` / `5` / `24` | Comparable selection. |
| `HSR_SIZE_WEIGHT` | `0` | Weight of deal size in the US second-request rate; `0` is off, `0.5` is the tested value (`docs/DEAL_SIZE_SECOND_REQUEST.md`). The deploy script does not pass it. |
| `GITHUB_PAT` | none | Build time only, to install AF-SECAPI. |

`config/calibration.json` holds the fitted duration model, guidance residuals, track
weights and base rates. It is a committed file produced by `scripts/fit_model.py` and
`scripts/calibration_report.py`.

## Layout

| Path | Contents |
|---|---|
| `api/` | The FastAPI service and listener |
| `pipeline/` | Orchestrator and the numbered steps |
| `db/` | Connection pool, writer attribution, queries |
| `state_machines/` | Per-jurisdiction review models |
| `scoring/` | Approval schedule sampling, close distribution, EC / SAMR / CMA filing thresholds, duration model, similarity, climate |
| `parsers/` | LLM extraction of press releases, 10-Ks and merger agreements |
| `models/`, `output/`, `config/` | Data models, report rendering, settings and calibration |
| `scripts/` | Batch, scoring, backtest, fitting and deploy scripts |
| `docs/` | Engine notes (`TIMING_ENGINE_V3.md`, `PREDICTION_ENGINE_V2.md`, `REGULATORY_APPLICABILITY.md`, `FILING_THRESHOLDS.md`) |
| `tests/` | Unit tests; none needs a database |

## Tests

```
pip install -e ".[dev]"
python -m pytest -m "not integration and not requires_network"
```

Result on 2026-12-24 (engine 0.3.0): 307 passed, 2 skipped, 1 deselected. The tests need
no database and no network. `tests/test_engine_v3.py` runs the engine on three Active
deals as MARS held them that day (`tests/fixtures/engine_v3_deals.py`).

**Not yet verified for engine 0.3.0:** the backtest and a full `fit_model` run. Both need
a database connection. The guidance residuals in `config/calibration.json` were refitted
on a one-in-three sample of closed deals; see the caveat under Known defects.

## Known defects (2026-12-11 audit)

- **TA-01 (P0), fixed 2026-12-11** Jurisdiction applicability was tested as `review_status != 'not_filed'`. Now (`db/review_status.py`): for the deal being predicted `not_applicable` never applies and `not_filed` applies only with evidence that the review is required (`source = 'filing'`, an expected filing date, a review event, or a same-jurisdiction `deal_conditions` row); historical cohorts count neither status. Evidence-free `not_filed` placeholders written before 2026-10-20 are still in MARS (350 of the 401 `not_filed` rows on Active deals on 2026-12-11) and stay ignored. A `not_applicable` row does not yet veto a jurisdiction that another layer adds (for example the HSR default).
- **TA-02 (P0), fixed 2026-12-11** A failed insert into `timing_predictions` was caught and only logged. Now it raises `PredictionNotStoredError`: `POST /predict/{deal_pk}` answers 500 with `detail.error = "prediction_not_stored"`, and `batch_run` lists the deal as `FAIL NOT-STORED` and exits 1.
- **TA-03 (P1), fixed 2026-12-22** `regulatory_reviews` is read with `review_family`, `source`, regulator and all jurisdiction codes; each review maps to one approval key (`pipeline/step5_regulatory_map.py: approval_key`). Comparable joins are limited to antitrust rows and deduplicated per deal.
- **TA-04 (P1), fixed 2026-12-22** Progress is read from `regulatory_reviews` (status, filing, expected filing and clearance dates), `filing_reviews` and `shareholder_votes`. A filing's dates replace journal dates.
- **TA-05 (P1), fixed 2026-12-22** A clearance closes only its own review; every other open review is still sampled.
- **TA-06 (P1), fixed 2026-12-22** Condition names, review rows and filing approvals share one key per approval. The catch-all "Other Antitrust" condition is dropped when a specific antitrust approval is known.
- **TA-07 (P1), fixed 2026-12-22** Guidance is compared with the approvals schedule, which does not contain it. `guidance_source` is the column the guidance came from. The flags changed: `model_faster`, `model_slower` and `opportunity` are gone; see the pipeline section for the new ones.
- **TA-08 (P1), fixed 2026-12-22** The guidance parser reads explicit dates, spelled-out quarters, months, seasons, ranges and "end of" wording.
- **TA-01 follow-up, fixed 2026-12-22** A `not_applicable` review now vetoes the approval in every lower layer, the HSR default included.
- **TA-11 (P1), new** The guidance residuals are those of final guidance. MARS keeps a deal's latest guidance, not its history, so the fitted error understates how far early guidance slips and P75/P90 are likely too tight on young deals. Needs point-in-time guidance, or a check of `score_predictions --report` once engine 0.3.0 rows have closed.
- **TA-12 (P2), new** Several review profiles in `config/review_profiles.py` rest on fewer than 30 reviews. Revenue thresholds cover the EC, SAMR and CMA only; other countries' reviews come from MARS rows, filings and precedent.
- **TA-13 (P2), new** DMA file-by dates are parsed only from clauses that name a number of days. `regulatory_reviews.expected_filing_date` covered 38 Active deals on 2026-12-22, almost all HSR.
- **TA-09 (P1)** A prediction is scored once. If the deal's status or completion date is corrected afterwards, the scored row keeps the old date, errors and `actual_outcome`.
- **TA-10 (P1)** The LLM leg is on by default in the deploy script, has no cache and no spend limit, and re-parses both companies' 10-Ks for every deal on every run.

Full detail: AF-ARB_Workspace `docs/build_guide/repo_audit_2026-12-11/timeagent.md`.

## Direction

> Since 2026-12-11 the historical book is settled by audit and locked, new deals are
> filled from EDGAR by agents, ArbJournal is the backup source and a cross-check, and
> Active deals are locked at closing. Write precedence: locked, then human
> correction, then filing, then agent or LLM, then journal parse. See
> AF-ARB_Workspace `docs/build_guide/MARS_DIRECTION_2026-12-11.md`. Data rules and
> audit conventions live in the MARS guide served by AF-MARS-MCP
> (`mars_guide(...)`); this README does not restate them.
