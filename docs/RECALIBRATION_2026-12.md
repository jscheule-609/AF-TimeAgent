# Recalibration on the audited dates (2026-12-29)

`config/calibration.json` was fitted on 2026-07-13, before the date and review
audits of MARS. This refits it on a MARS snapshot of 2026-12-29 01:31 UTC and
tests the refit on deals it did not see.

## Result

Test: 336 closed deals announced 2023-01-01 to 2025-06-30 with tickers for both
sides and more than 30 days to close, predicted as of announcement day. New =
fitted only on deals announced before 2023. Old = the July file, which had
already seen the test deals, so the comparison favours it.

| | Old | New | New minus old (95% interval) |
|---|---|---|---|
| Mean error of P50, days | 55.6 | 55.2 | -0.4 (-1.1 to +0.2) |
| Median error of P50, days | 32 | 33 | |
| Closed by P50 (target 50%) | 50.6% | 50.3% | -0.3 pts |
| Closed by P75 (target 75%) | 81.8% | 82.1% | +0.3 pts |
| Closed by P90 (target 90%) | 94.0% | 93.2% | -0.9 pts |
| Pinball loss over P50/P75/P90 | 21.35 | 21.14 | -0.22 (-0.38 to -0.06) |

The refit does not make the point estimate measurably better. Its percentiles
score about 1% better. Guidance alone misses by 74.6 days on the 335 of these
deals that have it; the model misses by 53.3.

The committed file is the same fit on all 6,510 closed deals. It was not itself
tested on unseen deals, because it has seen them all. Against the July file it
moves P50 later by a median of 3 days on the 336 deals, and by 14 days or more
on 20 of them.

## What changed in the calibration

| | July | Now |
|---|---|---|
| HSR initial review, days (P50/P75/P90) | 30 / 31 / 53 | 21 / 31 / 33 |
| EC Phase 1 | 44 / 80 / 164 | 35 / 39 / 50 |
| EC Phase 2 | none | 166 / 200 / 235 |
| CMA Phase 1 | 92 / 92 / 92 | 55 / 77 / 115 |
| HSR second request rate | 9.7% | 8.4% |
| EC / CMA Phase 2 rate | 0 / 0 | 4.6% / 5.6% |
| SAMR / CFIUS rate | 0.7% / 3.2% | 5.0% / 4.8% |
| Effect of deal size on duration (`log_value`) | 0.09 | 0.28 |

The SAMR rate is now above `MIN_ACTIVATION_RATE_THRESHOLD` (3%), so SAMR joins
the simulation as a 5% possibility on deals where nothing rules it out.
Guidance errors and track weights are practically unchanged.

## Code

- The calibration report counts only the review family each state machine
  models. By jurisdiction code alone, US bank and utility approvals counted as
  HSR reviews, and UK and EU foreign-investment and subsidy reviews as merger
  reviews.
- HSR and CMA durations leave out reviews that went to a second phase. The state
  machines use them for the first phase and add the second one themselves.
- The CMA Phase 2 rate read `phase_2_outcome`, which is empty on every review.
  It now reads `phase_2_start_date`.
- `fit_model --cutoff` now limits the regulatory numbers too, not only the
  duration and guidance fits.
- The backtest uses only comparables finished before the test deal was
  announced. Before, a 2023 deal was compared with deals from 2025.
- `backtest --calibration FILE` and `scripts/compare_backtests.py` are new.

## Limits

- MARS keeps the latest guidance of a deal, not the guidance on announcement
  day. Both arms therefore look better than a live prediction would.
- Only announcement-day predictions were tested, with the document-reading steps
  off. Deals re-predicted midway were not.
- The rarely used global interval baseline and the enforcement climate still
  read all of MARS, equally in both arms.
- The country effect stays at 0: `domicile_country` is filled on 9 companies.
- PR 24 (engine 0.3.0) changes the guidance rule and the track weights and needs
  its own `fit_model` run and backtest.

## Repeat

    python -m scripts.fit_model --cutoff 2023-01-01 -o /tmp/new.json
    python -m scripts.backtest --start 2023-01-01 --end 2025-07-01 --max-deals 1000 --no-persist --tag old
    python -m scripts.backtest --start 2023-01-01 --end 2025-07-01 --max-deals 1000 --no-persist --tag new --calibration /tmp/new.json
    python -m scripts.compare_backtests backtest_results/..._old.json backtest_results/..._new.json

`--tag old` uses whatever `config/calibration.json` holds; pass the July file
with `--calibration` to repeat this comparison. The two result files and the
pre-2023 fit are in `backtest_results/`.
