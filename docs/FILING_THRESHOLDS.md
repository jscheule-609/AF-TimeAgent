# Filing thresholds from annual report revenue

Step 5 asks which reviews a deal needs. For the EC, SAMR and the CMA it compares each
party's regional sales with the filing thresholds in force at announcement
(`scoring/filing_thresholds.py`, thresholds and rates in `config/constants.py`).

The sales come from MARS: `deal_annual_reports`, `company_annual_reports` and
`company_revenue_breakdown` (AF-AJ migration 070), filled each night for Active deals by
AF-ARB_AUTORESEARCH `scripts/load_annual_reports.py`. Without rows for both parties this
step adds nothing and rules nothing out.

## Verdicts

A 10-K rarely names the EU or China exactly, so each figure is a range: 40 to 100% of a
"Europe" row is EU revenue (best guess 55%; 60 to 100%, best guess 80%, before 2021), and 0 to
100% of an "Asia Pacific" row is China (best guess 30%).

| Verdict | Meaning | Effect |
|---|---|---|
| `met` | even the lowest figure reaches the threshold | optional requirement at the tested rate |
| `likely` | the best guess reaches it | same, at its own rate |
| `unlikely` | only the highest figure reaches it | EC and SAMR 0.15; nothing for the CMA |
| `not_met` | even the highest figure falls short | comparables and base rates cannot add the EC or SAMR |
| `unknown` | a party has no regional table | nothing |

Reviews in MARS, deal conditions and the merger agreement are read first and always stand.

## Test on past deals (2026-12-23)

All 614 completed or terminated deals announced since 2018 with annual report revenue for
both parties, scored with this code against reviews in MARS that have a clearance date.
Reviews without a date, or inferred from closing, are left out:

| Verdict | EC reviewed | SAMR reviewed | CMA reviewed |
|---|---|---|---|
| `met` | 27 of 39 | 11 of 13 | 2 of 15 |
| `likely` | 14 of 28 | 20 of 40 | 7 of 36 |
| `unlikely` | 3 of 20 | 7 of 47 | 11 of 79 |
| `not_met` | 6 of 248 | 2 of 228 | 2 of 201 |
| `unknown` | 20 of 181 | 4 of 270 | 6 of 263 |

537 of these deals were not in the first test (154 deals of 2010 to 2025, half with a US
second request), which set the ranges. On those the EC was right in 20 of 30 `met`, 8 of 21
`likely` and 6 of 229 `not_met`; SAMR in 11 of 12, 16 of 31 and 2 of 207.

On the first test's deals the previous check flagged 6 of the 30 EC and 2 of the 20 SAMR
reviews. It compared US dollars with euro thresholds, used the pre-2024 SAMR thresholds for
every deal, ignored Asia rows, and tested the acquirer's UK sales as well as the target's.

## Limits

- A review MARS does not have counts as no review, so the true rates are probably higher.
  Deals inside one group (a parent buying out its subsidiary) also score `met` and need none.
- A fund's own annual report does not show its portfolio companies' sales. Most EC reviews
  under `unknown` are bids by such funds.
- The CMA column shows revenue is a weak guide: UK filing is voluntary and often rests on
  share of supply. It adds a small probability (0.18) and never rules a review out.
- A member state can refer a deal below the EC thresholds (Article 22), and SAMR can call
  one in, so `not_met` is strong evidence, not proof.
- The EC's second route also needs figures for three member states and its two-thirds rule
  needs one; neither is in a 10-K. Both are left out.
- Exchange rates cover 2021 to 2025. Other years use the nearest one.
