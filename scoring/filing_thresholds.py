"""Do the parties' regional sales reach the EC, SAMR and CMA filing thresholds?

Input is each party's latest annual report at announcement: total revenue and
revenue by region, in the reporting currency (MARS ``company_annual_reports``,
AF-AJ migration 070). Reports rarely name "EU" or "China" exactly, so each
figure is a range: the lowest, best-guess and highest sales the printed regions
allow. The verdict says which ends of the range reach the threshold.

Tested on 154 past deals, see ``docs/FILING_THRESHOLDS.md``.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Callable, Literal, NamedTuple, Optional

from config.constants import FX_PER_USD, FILING_THRESHOLDS

Verdict = Literal["met", "likely", "unlikely", "not_met", "unknown"]

UK_LEFT_EU_REVIEW = date(2021, 1, 1)     # end of the Brexit transition period


class Range(NamedTuple):
    low: float
    mid: float
    high: float

    def scaled(self, factor: float) -> "Range":
        return Range(self.low * factor, self.mid * factor, self.high * factor)


@dataclass(frozen=True)
class AnnualReport:
    """Revenue figures of one annual report, whole units of ``currency``."""
    fiscal_year: int
    currency: str
    total_revenue: float
    regions: tuple[tuple[str, float], ...] = ()     # (region_code, revenue)


@dataclass(frozen=True)
class RegionalSales:
    """USD sales of one party. Without a regional table only the ceilings are
    known: a company cannot sell more in the EU than it sells in total."""
    total: float
    eu: Range
    china: Range
    uk: Range
    has_regions: bool


@dataclass(frozen=True)
class ThresholdCheck:
    jurisdiction: str                    # EC | SAMR | CMA
    verdict: Verdict
    acquirer_usd: Range
    target_usd: Range


def _fx(currency: str, year: int) -> Optional[float]:
    """Units of ``currency`` per US dollar; the nearest year in the table."""
    if currency == "USD":
        return 1.0
    rates = FX_PER_USD.get(currency)
    if not rates:
        return None
    return rates[min(max(year, min(rates)), max(rates))]


# Shares of a wider region, from the test. A "Europe" figure also covers
# Switzerland, Norway and, since 2021, the UK.
_EU_OF_EUROPE = Range(0.6, 0.8, 1.0)
_EU_OF_EUROPE_WITHOUT_UK = Range(0.4, 0.55, 1.0)
_EMEA_DISCOUNT = 0.1                     # Middle East and Africa inside EMEA
_CHINA_OF_GREATER_CHINA = Range(0.6, 0.8, 1.0)
_CHINA_OF_APAC = Range(0.0, 0.3, 1.0)
_UK_OF_GB_IE = Range(0.6, 0.8, 1.0)
_UK_OF_EUROPE = 0.2
# Sales the report places only "abroad" or in "other": could be anywhere
_EU_OF_UNPLACED = Range(0.0, 0.3, 1.0)
_CHINA_OF_UNPLACED = Range(0.0, 0.1, 1.0)
_UK_OF_UNPLACED = Range(0.0, 0.1, 1.0)

_PLACED = ("EUROPE", "EMEA", "EU_COUNTRY", "GB", "GB_IE", "APAC", "CN", "GREATER_CN")


def regional_sales(report: AnnualReport, announced: date) -> Optional[RegionalSales]:
    """The report's sales in the EU, China and the UK, or None when it has no
    revenue or a currency without a rate."""
    rate = _fx(report.currency, report.fiscal_year)
    if rate is None or not report.total_revenue or report.total_revenue <= 0:
        return None
    total = report.total_revenue / rate
    by: dict[str, float] = defaultdict(float)
    for code, revenue in report.regions:
        by[code] += revenue / rate
    home = by["US"] or by["US_CA"] or by["AMERICAS"]
    placed = any(by[c] > 0 for c in _PLACED)
    if not any(v > 0 for c, v in by.items() if c not in ("OTHER", "FOREIGN")):
        ceiling = Range(0.0, 0.0, total)
        return RegionalSales(total, ceiling, ceiling, ceiling, has_regions=False)

    residual = 0.0 if (by["FOREIGN"] and home) else max(total - sum(by.values()), 0.0)
    if residual < 0.01 * total:
        residual = 0.0
    abroad = by["FOREIGN"]
    if placed and abroad:
        # "Non-US" is either all sales abroad (the named regions are inside it)
        # or only the rest of them (Cummins: US, China, India, non-US).
        wide = sum(by[c] for c in ("EUROPE", "EMEA", "GB_IE", "APAC", "GREATER_CN",
                                   "OTHER_AMERICAS"))
        countries = sum(by[c] for c in ("EU_COUNTRY", "GB", "CN", "OTHER_COUNTRY"))
        rest = total - home - max(wide, countries) - max(by["OTHER"], 0.0)
        abroad = min(abroad, max(rest, 0.0))
    unplaced = min(max(by["OTHER"], 0.0) + abroad + residual, total)

    if by["CN"]:
        china = Range(by["CN"], by["CN"], by["CN"])
    elif by["GREATER_CN"]:
        china = _CHINA_OF_GREATER_CHINA.scaled(by["GREATER_CN"])
    elif by["APAC"]:
        china = _CHINA_OF_APAC.scaled(by["APAC"])
    else:
        china = _CHINA_OF_UNPLACED.scaled(unplaced)

    uk_in_eu = announced < UK_LEFT_EU_REVIEW
    named_eu = by["EU_COUNTRY"] + (by["GB"] if uk_in_eu else 0.0)
    europe = by["EUROPE"] + by["EMEA"] + by["GB_IE"]
    if europe:
        share = _EU_OF_EUROPE if uk_in_eu else _EU_OF_EUROPE_WITHOUT_UK
        if by["EMEA"] and not by["EUROPE"]:
            share = Range(share.low - _EMEA_DISCOUNT, share.mid - _EMEA_DISCOUNT, 1.0)
        eu = Range(*(max(s * europe, named_eu) for s in share))
    else:
        eu = Range(*(named_eu + s * unplaced for s in _EU_OF_UNPLACED))

    if by["GB"]:
        uk = Range(by["GB"], by["GB"], by["GB"])
    elif europe:
        uk = Range(_UK_OF_GB_IE.low * by["GB_IE"],
                   _UK_OF_GB_IE.mid * by["GB_IE"] + _UK_OF_EUROPE * (europe - by["GB_IE"]),
                   europe)
    else:
        uk = _UK_OF_UNPLACED.scaled(unplaced)
    return RegionalSales(total, eu, china, uk, has_regions=True)


def _threshold_in_force(jurisdiction: str, announced: date) -> dict:
    return next(t for t in FILING_THRESHOLDS[jurisdiction] if announced >= t["from"])


def _verdict(reached: Callable[[int], bool], known: bool) -> Verdict:
    """``reached(i)`` tests the low, mid and high end of the ranges."""
    if not reached(2):
        return "not_met"
    if not known:
        return "unknown"
    if reached(0):
        return "met"
    return "likely" if reached(1) else "unlikely"


def check_thresholds(
    acquirer: Optional[AnnualReport], target: Optional[AnnualReport], announced: date,
) -> list[ThresholdCheck]:
    """EC, SAMR and CMA verdicts; empty when a party has no usable report."""
    acq = regional_sales(acquirer, announced) if acquirer else None
    tgt = regional_sales(target, announced) if target else None
    if acq is None or tgt is None:
        return []
    year = max(acquirer.fiscal_year, target.fiscal_year)
    eur, cny, gbp = (_fx(c, year) for c in ("EUR", "CNY", "GBP"))
    both = acq.has_regions and tgt.has_regions
    worldwide = acq.total + tgt.total

    ec = _threshold_in_force("EC", announced)

    def ec_reached(i: int) -> bool:
        # The second route also needs figures for three member states, which
        # annual reports do not give; it is taken as reached.
        smaller = min(acq.eu[i], tgt.eu[i]) * eur
        return any(worldwide * eur > route["worldwide_eur"] and smaller > route["each_eu_eur"]
                   for route in ec["routes"])

    samr = _threshold_in_force("SAMR", announced)

    def samr_reached(i: int) -> bool:
        a, t = acq.china[i] * cny, tgt.china[i] * cny
        return min(a, t) > samr["each_china_cny"] and (
            worldwide * cny > samr["worldwide_cny"] or a + t > samr["combined_china_cny"])

    cma = _threshold_in_force("CMA", announced)

    def cma_reached(i: int) -> bool:
        return tgt.uk[i] * gbp > cma["target_uk_gbp"]        # the target's sales only

    return [
        ThresholdCheck("EC", _verdict(ec_reached, both), acq.eu, tgt.eu),
        ThresholdCheck("SAMR", _verdict(samr_reached, both), acq.china, tgt.china),
        ThresholdCheck("CMA", _verdict(cma_reached, tgt.has_regions), acq.uk, tgt.uk),
    ]
