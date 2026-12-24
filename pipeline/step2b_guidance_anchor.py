"""
Step 1 of the engine: closing guidance is the base timing.

Reads the closing guidance MARS holds for a deal and turns it into a
``GuidanceWindow`` (earliest, latest, midpoint).  The window is the base
of the forecast: ``scoring.distribution.build_close_distribution`` centres
the close date on the midpoint plus the historical guidance error, then
floors it with the approvals schedule and extends it for review risk.

Source precedence (highest first):

1. ``deals.closing_guidance_companies``  what the parties said
2. ``deals.closing_guidance_arbjournal`` ArbJournal's reading
3. ``deals.date_expected_close``         the expected-close text

The first one that parses wins; the engine no longer takes the later of
company and ArbJournal guidance.
"""
from __future__ import annotations

import calendar
import logging
import re
from datetime import date, timedelta
from typing import Optional

from pydantic import BaseModel

from db.connection import get_pool

logger = logging.getLogger(__name__)


class GuidanceWindow(BaseModel):
    """Closing guidance parsed into a date range."""
    earliest: date
    latest: date
    midpoint: date
    source: str            # "company" | "arbjournal" | "expected_close"
    text: str              # the guidance text as stored in MARS

    def is_passed(self, as_of: date, grace_days: int = 0) -> bool:
        """True when the whole window (plus grace) is before *as_of*."""
        return self.latest + timedelta(days=grace_days) < as_of


# (deals column, source label), highest precedence first
GUIDANCE_COLUMNS = (
    ("closing_guidance_companies", "company"),
    ("closing_guidance_arbjournal", "arbjournal"),
    ("date_expected_close", "expected_close"),
)


# How precise the guidance is.  The error of guidance grows with the
# width of the window it names, so the residuals are fitted per band
# (scripts/fit_model.py) and looked up per band (step 6).
def guidance_width_band(width_days: int) -> str:
    """``date`` (under four weeks) | ``month`` | ``quarter`` |
    ``half_or_longer``."""
    if width_days < 28:
        return "date"
    if width_days <= 45:
        return "month"
    if width_days <= 120:
        return "quarter"
    return "half_or_longer"


def residuals_for_window(window, guidance_cal: dict | None) -> dict | None:
    """The residual quantiles to use for *window* from the ``guidance``
    block of calibration.json: its width band when fitted, else the
    pooled quantiles."""
    cal = guidance_cal or {}
    if window is not None:
        band = guidance_width_band((window.latest - window.earliest).days)
        banded = (cal.get("residual_by_width") or {}).get(band) or {}
        if banded.get("residual_quantiles"):
            return banded["residual_quantiles"]
    return cal.get("residual_quantiles")


def guidance_window_from_row(
    row, announcement_date: date,
) -> Optional[GuidanceWindow]:
    """Build the window from a ``deals`` row (any mapping holding the
    ``GUIDANCE_COLUMNS``); None when no column parses."""
    if not row:
        return None
    for column, source in GUIDANCE_COLUMNS:
        try:
            text = row[column]
        except (KeyError, IndexError):
            continue
        if text is None:
            continue
        text = str(text)
        lo, hi = parse_guidance(text, announcement_date)
        if lo is None or hi is None:
            continue
        return GuidanceWindow(
            earliest=lo, latest=hi,
            midpoint=lo + timedelta(days=(hi - lo).days // 2),
            source=source, text=text.strip(),
        )
    return None


async def load_guidance_window(
    deal_pk: int, announcement_date: date,
) -> Optional[GuidanceWindow]:
    """Load and parse a deal's closing guidance from MARS."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT closing_guidance_companies, "
            "closing_guidance_arbjournal, date_expected_close "
            "FROM deals WHERE deal_pk = $1",
            deal_pk,
        )
    window = guidance_window_from_row(row, announcement_date)
    if window:
        logger.info(
            f"Guidance window: {window.earliest}..{window.latest} "
            f"({window.source}: {window.text!r})"
        )
    return window


async def load_guidance_anchor(
    deal_pk: int, announcement_date: date,
) -> Optional[date]:
    """Midpoint of the guidance window, or None (kept for callers that
    only need the anchor date)."""
    window = await load_guidance_window(deal_pk, announcement_date)
    return window.midpoint if window else None


# ── Parser ───────────────────────────────────────────────

_SKIP_PATTERNS = (
    "no dma", "tbd", "n/a", "not applicable", "pending", "unknown",
    "none provided", "not provided", "not disclosed", "no guidance",
)

_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3,
    "mar": 3, "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6,
    "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9,
    "sep": 9, "sept": 9, "october": 10, "oct": 10, "november": 11,
    "nov": 11, "december": 12, "dec": 12,
}
_MONTH_RE = (
    r"(january|february|march|april|may|june|july|august|september|"
    r"october|november|december|jan|feb|mar|apr|jun|jul|aug|sept|sep|"
    r"oct|nov|dec)\.?"
)
_ORDINAL_Q = {"first": 1, "second": 2, "third": 3, "fourth": 4,
              "1st": 1, "2nd": 2, "3rd": 3, "4th": 4}
_SEASONS = {
    "spring": ((3, 1), (5, 31)), "summer": ((6, 1), (8, 31)),
    "fall": ((9, 1), (11, 30)), "autumn": ((9, 1), (11, 30)),
    "winter": ((1, 1), (3, 20)),
}
# Part-of-period modifiers, as fractions of the period (start, end)
_MOD_RE = (
    r"(?:(early|beginning of|start of|mid(?:dle)?(?: of)?[- ]to[- ]late|"
    r"mid[- ]late|mid(?:dle)?(?: of)?|late|end of|(?:towards )?the end of)"
    r"[- ]+)?"
)
_YEAR_RE = r"((?:19|20)\d{2})"


def _year_ok(y: int) -> bool:
    return 1990 <= y <= 2045


def _month_end(y: int, m: int) -> date:
    return date(y, m, calendar.monthrange(y, m)[1])


def _slice(lo: date, hi: date, modifier: Optional[str]) -> tuple[date, date]:
    """Narrow (lo, hi) to the part of the period a modifier names."""
    if not modifier:
        return lo, hi
    mod = modifier.lower().strip()
    span = (hi - lo).days
    if mod in ("early", "beginning of", "start of"):
        return lo, lo + timedelta(days=span // 3)
    if "to" in mod or mod.replace(" ", "-") == "mid-late":
        return lo + timedelta(days=span // 3), hi
    if mod.startswith("mid"):
        return (lo + timedelta(days=span // 3),
                lo + timedelta(days=2 * span // 3))
    return lo + timedelta(days=2 * span // 3), hi   # late / end of


def _quarter(y: int, q: int) -> tuple[date, date]:
    start_month = 3 * (q - 1) + 1
    return date(y, start_month, 1), _month_end(y, start_month + 2)


def _find_periods(
    text: str, announcement_date: date,
) -> list[tuple[date, date]]:
    """Every dated period named in *text*, most specific pattern first.

    A matched span is blanked out before the next pattern runs, so
    "Q1 2027" is not read again as the bare year 2027.
    """
    t = " " + text.lower() + " "
    found: list[tuple[date, date]] = []

    def consume(pattern: str, handler) -> None:
        nonlocal t
        while True:
            m = re.search(pattern, t)
            if not m:
                return
            try:
                rng = handler(m)
            except (ValueError, KeyError):
                rng = None
            if rng:
                found.append(rng)
            t = t[:m.start()] + " " * (m.end() - m.start()) + t[m.end():]

    # 1. Explicit dates
    def _mdy(m):
        d = date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        return (d, d)
    consume(r"\b(\d{1,2})/(\d{1,2})/((?:19|20)\d{2})\b", _mdy)

    def _iso(m):
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return (d, d)
    consume(r"\b((?:19|20)\d{2})-(\d{2})-(\d{2})\b", _iso)

    def _month_day_year(m):
        d = date(int(m.group(3)), _MONTHS[m.group(1)], int(m.group(2)))
        return (d, d)
    consume(
        rf"\b{_MONTH_RE}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+{_YEAR_RE}\b",
        _month_day_year,
    )

    # 2. Quarters: "Late Q1 2027", "1Q27", "first quarter of 2027"
    def _q(m):
        y = int(m.group(3))
        return _slice(*_quarter(y, int(m.group(2))), m.group(1))
    consume(rf"\b{_MOD_RE}q([1-4])[ ,'-]*{_YEAR_RE}\b", _q)

    def _q_rev(m):
        y = int(m.group(3))
        y = y + 2000 if y < 100 else y
        return _slice(*_quarter(y, int(m.group(2))), m.group(1))
    consume(rf"\b{_MOD_RE}([1-4])q[ ,'-]*((?:19|20)?\d{{2}})\b", _q_rev)

    def _q_words(m):
        y = int(m.group(3))
        return _slice(*_quarter(y, _ORDINAL_Q[m.group(2)]), m.group(1))
    consume(
        rf"\b{_MOD_RE}(first|second|third|fourth|1st|2nd|3rd|4th)"
        rf"[- ]+(?:calendar[- ]+)?quarter(?:[- ]+of)?"
        rf"(?:[- ]+calendar(?:[- ]+year)?)?[- ]+{_YEAR_RE}\b",
        _q_words,
    )

    # 3. Halves: "H1 2027", "1H 2027", "first half of 2027"
    def _half(y: int, h: int):
        return ((date(y, 1, 1), date(y, 6, 30)) if h == 1
                else (date(y, 7, 1), date(y, 12, 31)))
    consume(rf"\bh([12])[ ,'-]*{_YEAR_RE}\b",
            lambda m: _half(int(m.group(2)), int(m.group(1))))
    consume(rf"\b([12])h[ ,'-]*{_YEAR_RE}\b",
            lambda m: _half(int(m.group(2)), int(m.group(1))))
    consume(
        rf"\b(first|second)[- ]+half(?:[- ]+of)?"
        rf"(?:[- ]+calendar(?:[- ]+year)?)?[- ]+{_YEAR_RE}\b",
        lambda m: _half(int(m.group(2)), _ORDINAL_Q[m.group(1)]),
    )

    # 4. Months with a year: "Mid to late March 2027", "By December 2026"
    def _month(m):
        y, mo = int(m.group(3)), _MONTHS[m.group(2)]
        return _slice(date(y, mo, 1), _month_end(y, mo), m.group(1))
    consume(rf"\b{_MOD_RE}{_MONTH_RE}(?:\s+of)?,?\s+{_YEAR_RE}\b", _month)

    # 5. Seasons
    def _season(m):
        y = int(m.group(3))
        (m1, d1), (m2, d2) = _SEASONS[m.group(2)]
        return _slice(date(y, m1, d1), date(y, m2, d2), m.group(1))
    consume(
        rf"\b{_MOD_RE}(spring|summer|fall|autumn|winter)(?:\s+of)?"
        rf"\s+{_YEAR_RE}\b",
        _season,
    )

    # 6. Parts of a year: "Early 2027", "Mid-2027", "By year end 2026"
    def _year_end(m):
        y = int(m.group(1))
        return (date(y, 10, 1), date(y, 12, 31))
    consume(rf"\byear[- ]?end(?:[- ]+of)?[- ]+{_YEAR_RE}\b", _year_end)
    consume(rf"\bend(?:[- ]+of)?(?:[- ]+calendar)?(?:[- ]+year)?"
            rf"[- ]+{_YEAR_RE}\b", _year_end)

    def _year_part(m):
        y = int(m.group(2))
        mod = m.group(1).replace("-", " ").strip()
        if mod.startswith(("early", "beginning", "start")):
            return (date(y, 1, 1), date(y, 4, 30))
        if "to late" in mod or mod == "mid late":
            return (date(y, 7, 1), date(y, 12, 31))
        if mod.startswith("mid"):
            return (date(y, 4, 1), date(y, 9, 30))
        return (date(y, 9, 1), date(y, 12, 31))        # late
    consume(
        rf"\b(early|beginning of|start of|mid(?:dle)?(?: of)?[- ]to[- ]late|"
        rf"mid[- ]late|mid(?:dle)?(?: of)?|late)[- ]*"
        rf"(?:calendar[- ]+)?(?:year[- ]+)?{_YEAR_RE}\b",
        _year_part,
    )

    # 7. "X-Y months" / "X months" after signing
    def _months_range(m):
        from dateutil.relativedelta import relativedelta
        lo, hi = int(m.group(1)), int(m.group(2))
        return (announcement_date + relativedelta(months=lo),
                announcement_date + relativedelta(months=hi))
    consume(r"\b(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\s*months?\b",
            _months_range)

    def _months_single(m):
        from dateutil.relativedelta import relativedelta
        n = int(m.group(1))
        return (announcement_date + relativedelta(months=max(n - 1, 0)),
                announcement_date + relativedelta(months=n + 1))
    consume(r"\b(\d{1,2})\s*months?\b", _months_single)

    # 8. A bare year: "2026", "In 2027"
    def _year(m):
        y = int(m.group(1))
        if not 2000 <= y <= 2045:
            return None
        return (date(y, 1, 1), date(y, 12, 31))
    consume(rf"(?<![a-z0-9]){_YEAR_RE}(?![a-z0-9])", _year)

    # 9. A month with no year: "Mid-late December" → the first such month
    #    on or after the announcement.
    if not found:
        def _month_no_year(m):
            name = m.group(2)
            if not m.group(1) and (len(name) <= 4 or name == "march"):
                return None      # "may", "mar", "march" alone are words
            mo = _MONTHS[name]
            y = announcement_date.year
            if _month_end(y, mo) < announcement_date:
                y += 1
            return _slice(date(y, mo, 1), _month_end(y, mo), m.group(1))
        consume(rf"\b{_MOD_RE}{_MONTH_RE}(?![a-z])", _month_no_year)

    return [
        (lo, hi) for lo, hi in found
        if _year_ok(lo.year) and _year_ok(hi.year)
    ]


def parse_guidance(
    text: Optional[str],
    announcement_date: date,
) -> tuple[Optional[date], Optional[date]]:
    """Parse guidance text into an (earliest, latest) date range.

    Returns (None, None) when the text is empty, a non-answer ("TBD",
    "No DMA", "None Provided") or names no period.

    Examples:
      "Q1 2027"                  → 2027-01-01 .. 2027-03-31
      "Late Q1 2027"             → 2027-03-02 .. 2027-03-31
      "fourth quarter of 2026"   → 2026-10-01 .. 2026-12-31
      "H1 2026"                  → 2026-01-01 .. 2026-06-30
      "Mid-2026"                 → 2026-04-01 .. 2026-09-30
      "Early 2026"               → 2026-01-01 .. 2026-04-30
      "By Late 2026"             → 2026-09-01 .. 2026-12-31
      "By the end of 2026"       → 2026-10-01 .. 2026-12-31
      "February 2027"            → 2027-02-01 .. 2027-02-28
      "Mid to late March 2027"   → 2027-03-11 .. 2027-03-31
      "4/1/2026"                 → 2026-04-01 .. 2026-04-01
      "Q4 2026 or Q1 2027"       → 2026-10-01 .. 2027-03-31
      "2026" / "In 2026"         → 2026-01-01 .. 2026-12-31
      "12-15 months"             → announcement + 12 .. 15 months

    Text that names several periods ("Late 2026 or early 2027",
    "between August 2027 and January 2028") spans from the earliest start
    to the latest end.
    """
    if not text:
        return (None, None)
    t = str(text).strip()
    if not t:
        return (None, None)
    low = t.lower()
    if any(p in low for p in _SKIP_PATTERNS):
        return (None, None)

    periods = _find_periods(t, announcement_date)
    if not periods:
        return (None, None)
    return (min(p[0] for p in periods), max(p[1] for p in periods))


# ── DMA close gap parser ────────────────────────────────

_ORDINAL_MAP = {
    "second": 2, "2nd": 2,
    "third": 3, "3rd": 3,
    "fourth": 4, "4th": 4,
    "fifth": 5, "5th": 5,
    "sixth": 6, "6th": 6,
    "seventh": 7, "7th": 7,
    "tenth": 10, "10th": 10,
}


def parse_dma_close_gap_days(dma_text: Optional[str]) -> int:
    """Parse the business-day gap between all conditions
    satisfied and closing from DMA text.

    Examples:
      "third Business Day after..." → 3
      "fifth (5th) Business Day..." → 5
      "no later than the 3rd Business Day" → 3

    Returns 3 as default (most common in M&A).
    """
    if not dma_text:
        return 3

    pattern = "|".join(re.escape(k) for k in _ORDINAL_MAP)
    m = re.search(
        rf"({pattern})\s*(?:\([^)]*\)\s*)?business\s*day",
        dma_text,
        re.IGNORECASE,
    )
    if m:
        return _ORDINAL_MAP.get(m.group(1).lower(), 3)
    return 3
