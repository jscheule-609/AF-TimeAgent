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
| `likely` | the best guess reaches it | same |
| `unlikely` | only the highest figure reaches it | SAMR 0.23; nothing for the EC |
| `not_met` | even the highest figure falls short | comparables and base rates cannot add the EC or SAMR |
| `unknown` | a party has no regional table | nothing |

Reviews in MARS, deal conditions and the merger agreement are read first and always stand.

## Test on past deals (2026-12-22)

154 deals announced 2010 to 2025 (half with a US second request), scored with this code
against reviews confirmed by a stated date, a filing or the journal:

| Verdict | EC reviewed | SAMR reviewed | CMA reviewed |
|---|---|---|---|
| `met` | 12 of 16 | 1 of 1 | 1 of 4 |
| `likely` | 12 of 14 | 13 of 18 | 2 of 21 |
| `unlikely` | 0 of 3 | 3 of 13 | 6 of 21 |
| `not_met` | 1 of 61 | 0 of 54 | 2 of 42 |
| `unknown` | 5 of 61 | 3 of 69 | 1 of 69 |

The previous check, given the same figures, flagged 6 of the 30 EC and 2 of the 20 SAMR
reviews. It compared US dollars with euro thresholds, used the pre-2024 SAMR thresholds for
every deal, ignored Asia rows, and tested the acquirer's UK sales as well as the target's.

## Limits

- The rates come from the same deals the shares were tested on. The sample is larger and
  more contested than the average deal.
- The CMA column shows revenue is a weak guide: UK filing is voluntary and often rests on
  share of supply. It adds a small probability (0.12) and never rules a review out.
- A member state can refer a deal below the EC thresholds (Article 22), and SAMR can call
  one in, so `not_met` is strong evidence, not proof.
- The EC's second route also needs figures for three member states and its two-thirds rule
  needs one; neither is in a 10-K. Both are left out.
- Exchange rates cover 2021 to 2025. Other years use the nearest one.
