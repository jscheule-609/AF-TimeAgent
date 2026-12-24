# Timing engine 0.3.0

Reworked 2026-12-22. The order of the engine is the order an analyst works in.

| Step | Question | Code |
|---|---|---|
| 1 | What did the companies guide? | `pipeline/step2b_guidance_anchor.py` |
| 2 | What did comparable deals need, and what drove their timing? | `pipeline/step3_comparables.py` |
| 3 | Which approvals does this deal need? | `pipeline/step5_regulatory_map.py`, `db/queries_approvals.py` |
| 4 | When is the vote? | `scoring/schedule.py: vote_schedule` |
| 5 | When is each approval filed and cleared, and which may run long? | `scoring/schedule.py: sample_approval`, `pipeline/step5_5_state_machine.py` |
| 6 | When does the deal close? | `scoring/distribution.py`, `pipeline/step6_timeline.py` |
| 7 | Does guidance fit the schedule and the outside date? | `pipeline/step8_guidance_reconciliation.py` |

## The close distribution

For each of 4,000 draws:

```
base  = guidance midpoint + a draw of the historical guidance error
floor = latest of (dated approvals, approvals that run extended in this draw,
                   a dated vote) + DMA closing gap
close = max(base, floor)
```

An approval is *dated* when it has been filed, has an expected filing date in MARS, has a
DMA file-by date, or has cleared. An approval with no date of its own does not enter the
floor on its clean path: guidance already assumes it. It enters when it draws an extended
review.

Other bases:

| `timing_basis.base` | When |
|---|---|
| `guidance` | usable guidance, and enough of its distribution lies after today |
| `conditions_met` | every approval has cleared and the vote has a date; the schedule is the estimate unless guidance starts more than 30 days after it |
| `schedule` | no guidance: modelled schedule (0.6) mixed with the duration model (0.4) |
| `schedule_after_guidance_passed` | guidance has gone by |
| `overdue` | the deal has outlived guidance and the schedule: today + 21 / 45 / 90 days |

## Guidance error

`config/calibration.json`, key `guidance`: quantiles of actual close minus guided
midpoint, pooled and per width of the guided window (`date`, `month`, `quarter`,
`half_or_longer`). Fitted by `scripts/fit_model.py`. Guidance that names a date is fitted
on windows of one to six weeks, because on a closed deal an exact date is usually the
final expected date. The residuals are those of final guidance (README, TA-11).

## Review profiles

`config/review_profiles.py` holds filing lag and review length for approvals without a
state machine of their own. Refresh with:

```sql
SELECT rr.review_family, rr.jurisdiction_code, rr.regulator_name,
       rr.filing_date - d.date_announced AS lag_days,
       rr.clearance_date - rr.filing_date AS review_days,
       rr.phase_2_start_date IS NOT NULL AS extended
FROM regulatory_reviews rr JOIN deals d USING (deal_pk)
WHERE rr.review_status NOT IN ('not_filed', 'not_applicable')
  AND d.deal_outcome = 'Closed' AND d.date_announced >= '2012-01-01';
```

Group the rows with `config.review_profiles.profile_name` and take p50 / p75 / p90 of
lags between 0 and 500 days and reviews between 1 and 900 days.

## What a row records

`predicted_milestones`: per approval a filing row and a clearance row with `status`
(`passed`, `scheduled`, `expected`, `estimated`), `date_basis`, `actual_date` and, on
clearance rows, `extended_probability`. Base case is the clean review, extended case the
extended review, stress case its long end. The close row is P50 / P75 / P90.

`guidance_reconciliation`: the guidance text, source and window, the schedule's P50, the
flag, the approval that clears last, and the outside-date check.

`input_snapshot_ref`: `timing_basis` (base, floor, how often the floor binds, chance of
any extended review), each approval with its source, status and dates,
`filing_thresholds` (the verdict behind each review added from regional sales), and the comparables summary.
