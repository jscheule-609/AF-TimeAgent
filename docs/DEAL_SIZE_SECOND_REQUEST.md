# Deal size in the US second-request rate

Tested 2026-12-22 on MARS. The setting is `HSR_SIZE_WEIGHT`; it is **off (0) by default**.

## What it does

The HSR step starts from the second-request rate among three groups of comparable deals
(acquirer history, sector, size). Size therefore entered only through the size-matched
group. With `HSR_SIZE_WEIGHT=0.5` the starting rate becomes the average of that rate and
a rate fitted on deal size alone (`hsr.size_model` in `config/calibration.json`, fitted
by `scripts/fit_model.py`). Deals with no value keep the comparables' rate.

| Deal value | Fitted rate |
|---|---|
| $250 million | 5% |
| $1 billion | 8% |
| $5 billion | 14% |
| $20 billion | 21% |
| $50 billion | 28% |

## Test

Deals with a recorded US antitrust review and a deal value. The size model was fitted
only on deals finished before each test window; comparables were rebuilt from deals
finished before each announcement. Equal weighting
was one of several ways of combining the two rates that were compared, on both periods, so
its gain may be slightly flattered; other weights were not tried.

| | 2010-2017 (1,028 deals, 106 second requests) | 2018-2026 (1,090 deals, 90 second requests) |
|---|---|---|
| Ranking score (AUC), today | 0.704 | 0.718 |
| Ranking score, with size | 0.732 | 0.738 |
| 95% range of the gain | +0.004 to +0.052 | -0.021 to +0.061 |
| Deals of $10 billion or more: actual rate | 36.5% | 21.6% |
| predicted today / with size, normal climate | 21.1% / 24.2% | 10.1% / 17.5% |
| predicted today / with size, aggressive climate (x1.4) | 28.5% / 33.6% | 14.0% / 24.5% |
| All deals: actual rate | 10.3% | 8.3% |
| predicted today / with size, normal climate | 7.9% / 9.5% | 5.6% / 9.2% |
| predicted today / with size, aggressive climate (x1.4) | 10.8% / 13.3% | 7.6% / 12.9% |

Reading: the direction is the same in both periods, but the ranking gain in 2018-2026
could be zero. Predictions for the largest deals get closer to what happened. The cost is
the average: under the aggressive climate (x1.4) the blended rate is too high overall.
Second requests above 3% x 1.5 = 4.5% of recent deals trigger that climate
(`scoring/climate.py`), so check the climate baseline before turning the setting on.

## Limits

- The comparables were rebuilt outside the agent, without its duplicate rows (TA-03).
- Overlap labels are today's MARS labels, the same in both arms.
- Only second-request probability was scored, not close dates. Run `scripts/backtest.py
  --no-persist` with the setting off and on before enabling it.
