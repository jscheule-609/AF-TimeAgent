"""
Step 3 of the engine: which approvals does this deal need?

Builds one ``JurisdictionRequirement`` per approval, keyed so that the
same review reached through two sources is one entry, and carries what
MARS knows about it (status, filing date, expected or DMA file-by date,
clearance date) into the schedule.

Layers, strongest first.  A lower layer adds an approval a higher layer
did not name and fills dates a higher layer left empty; it never
overrides one.

  1. ``regulatory_reviews``   every review of the deal, all families and
     jurisdictions.  ``not_applicable`` vetoes the approval in every
     lower layer, the HSR default included.
  2. ``filing_reviews``       approvals named by the merger filing, with
     the DMA file-by wording.
  3. ``deal_conditions``      closing conditions from the journal parser.
  4. merger agreement         approvals parsed from the agreement.
  5. geographic revenue       turnover thresholds, in both directions: a
     threshold that is met adds a likely approval, one that is clearly
     missed drops a precedent suggestion.
  6. comparable precedent     a suggestion only (never "required"), and
     only while no filing has listed the deal's approvals.
  7. population rates         SAMR / CFIUS tail risk, same condition.
  8. HSR default              a US deal with nothing recorded.
"""
import logging
import re
from datetime import date, timedelta
from typing import Optional

from config.constants import (
    JURISDICTION_REVENUE_THRESHOLDS,
    MIN_ACTIVATION_RATE_THRESHOLD,
)
from db.review_status import NOT_APPLICABLE, review_applies
from models.comparables import ComparableGroup
from models.deal import DealParameters
from models.documents import ParsedMergerAgreement, ParsedTenK
from models.regulatory import JurisdictionRequirement

logger = logging.getLogger(__name__)

# ── Approval keys ────────────────────────────────────────

# Antitrust reviews with their own state machine keep their short names.
_ANTITRUST_CODE_KEY = {
    "US": "HSR", "EU": "EC", "GB": "CMA", "UK": "CMA", "CN": "SAMR",
    "AU": "ACCC",
}

# Known names (conditions, merger-agreement approvals) → key
_CONDITION_TO_JURISDICTION = {
    "hsr": "HSR", "hsr act": "HSR", "hart-scott-rodino": "HSR",
    "doj": "HSR", "ftc": "HSR", "ftc/doj": "HSR",
    "china antitrust": "SAMR", "samr": "SAMR",
    "state administration for market regulation": "SAMR",
    "uk antitrust": "CMA", "cma": "CMA",
    "competition and markets authority": "CMA",
    "ec antitrust": "EC", "eu antitrust": "EC", "ec": "EC",
    "european commission": "EC", "eu merger regulation": "EC",
    "cfius": "CFIUS",
    "investment canada": "CA_FDI",
    "australia firb": "AU_FDI", "firb": "AU_FDI",
    "accc": "ACCC", "australia antitrust": "ACCC",
    "federal reserve": "US_FEDERAL_RESERVE",
    "federal reserve board": "US_FEDERAL_RESERVE",
    "fdic": "US_FDIC",
    "occ": "US_OCC",
    "fcc": "US_FCC", "ferc": "US_FERC", "finra": "US_FINRA",
    "state insurance": "STATE_INSURANCE",
    "korea ftc": "KR_ANTITRUST", "korea antitrust": "KR_ANTITRUST",
    "japan antitrust": "JP_ANTITRUST", "japan ftc": "JP_ANTITRUST",
    "brazil antitrust": "BR_ANTITRUST", "cade": "BR_ANTITRUST",
    "india cci": "IN_ANTITRUST", "india antitrust": "IN_ANTITRUST",
    "canada antitrust": "CA_ANTITRUST",
    "competition bureau canada": "CA_ANTITRUST",
    "germany antitrust": "DE_ANTITRUST", "bundeskartellamt": "DE_ANTITRUST",
    "austria antitrust": "AT_ANTITRUST",
    "mexico antitrust": "MX_ANTITRUST", "cofece": "MX_ANTITRUST",
    "turkey antitrust": "TR_ANTITRUST",
    "south africa antitrust": "ZA_ANTITRUST",
    "israel antitrust": "IL_ANTITRUST",
    "taiwan antitrust": "TW_ANTITRUST",
    "new zealand antitrust": "NZ_ANTITRUST",
    "italy antitrust": "IT_ANTITRUST", "spain antitrust": "ES_ANTITRUST",
    "france antitrust": "FR_ANTITRUST",
}

# Buckets a condition names when it does not say which regulator
_NONSPECIFIC = {
    "other antitrust": ("antitrust", "OTHER_ANTITRUST"),
    "other foreign investment": ("foreign_investment", "OTHER_FDI"),
    "foreign investment": ("foreign_investment", "OTHER_FDI"),
    "other regulatory": ("sectoral", "OTHER_REGULATORY"),
}

# Condition families that are approvals by a regulator
_REGULATORY_CONDITION_FAMILIES = {
    "antitrust", "foreign_investment", "cfius", "sectoral_regulatory",
}

_REGULATOR_ALIASES = (
    (r"federal communications", "FCC"),
    (r"\bfcc\b", "FCC"),
    (r"federal energy regulatory|\bferc\b", "FERC"),
    (r"federal reserve|\bfrb\b", "FEDERAL_RESERVE"),
    (r"comptroller of the currency|\bocc\b", "OCC"),
    (r"\bfdic\b|federal deposit insurance", "FDIC"),
    (r"\bfinra\b", "FINRA"),
    (r"nuclear regulatory|\bnrc\b", "NRC"),
)

# US states with PUC regulatory authority over utilities
_PUC_STATES = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de",
    "fl", "ga", "hi", "id", "il", "in", "ia", "ks",
    "ky", "la", "me", "md", "ma", "mi", "mn", "ms",
    "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny",
    "nc", "nd", "oh", "ok", "or", "pa", "ri", "sc",
    "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv",
    "wi", "wy",
}

# Review sources, strongest first (MARS write precedence)
_SOURCE_RANK = {
    "manual": 0, "reviewed": 0, "filing": 1, "llm_correction": 2,
    "computed": 2, None: 3, "": 3, "text": 3,
}


# The SEC and the exchanges are the proxy track, not an approval to time
_NOT_A_REGULATOR = re.compile(
    r"\bsec\b|securities and exchange|stock exchange|\bnyse\b|\bnasdaq\b"
    r"|registration statement|shareholder|stockholder",
    re.IGNORECASE,
)


def _slug(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", (text or "").upper()).strip("_")


def approval_key(
    family: Optional[str],
    code: Optional[str],
    regulator: Optional[str] = None,
    agency: Optional[str] = None,
) -> Optional[str]:
    """The key of an approval from its MARS coordinates.

    Antitrust: ``HSR`` / ``EC`` / ``CMA`` / ``SAMR`` / ``ACCC``, else
    ``<CODE>_ANTITRUST``.  Foreign investment: ``CFIUS``, else
    ``<CODE>_FDI``.  US state utility commissions: ``STATE_PUC_<ST>``.
    Everything else: ``<CODE>_<REGULATOR>``.
    """
    family = (family or "").lower().strip()
    code = (code or "").upper().strip()
    name = " ".join(
        x for x in ((agency or "").strip(), (regulator or "").strip()) if x
    )
    name_l = name.lower()

    if family in ("cfius",) or code == "CFIUS":
        return "CFIUS"
    if family == "antitrust":
        if not code:
            return None
        return _ANTITRUST_CODE_KEY.get(code, f"{code}_ANTITRUST")
    if family == "foreign_investment":
        if code == "US":
            return "CFIUS"
        if code in ("GB", "UK"):
            return "GB_FDI"
        return f"{code}_FDI" if code else None
    if family == "foreign_subsidy":
        return f"{code or 'EU'}_FSR"

    # State-level US regulators
    if code.startswith("US-") and len(code) == 5:
        state = code[3:]
        if re.search(
            r"public (utilit|service)|utilities comm|utility comm|"
            r"corporation commission|\bpuc\b|\bpsc\b|board of public "
            r"utilit", name_l,
        ):
            return f"STATE_PUC_{state}"
        if "insurance" in name_l:
            return f"STATE_INSURANCE_{state}"
        if "bank" in name_l or family == "banking":
            return f"STATE_BANKING_{state}"
        return f"STATE_{_slug(name)[:30] or _slug(family)}_{state}"

    for pattern, alias in _REGULATOR_ALIASES:
        if re.search(pattern, name_l):
            return f"{code or 'US'}_{alias}"
    label = _slug(name)[:40] or _slug(family)
    if not label:
        return None
    return f"{code}_{label}" if code else label


def key_from_name(
    name: str,
    family: Optional[str] = None,
    code: Optional[str] = None,
    regulator: Optional[str] = None,
) -> Optional[str]:
    """The key of an approval named in a condition or an agreement.

    A known name maps through ``_CONDITION_TO_JURISDICTION``; a name with
    a jurisdiction code goes through ``approval_key``; anything else
    becomes one slug (``MEXICO_ANTITRUST``), never two spellings.
    """
    raw = (name or "").strip()
    low = raw.lower()
    family = (family or "").lower().strip()
    if not low:
        return approval_key(family, code, regulator)

    known = _CONDITION_TO_JURISDICTION.get(low)
    if known:
        return known
    if raw.upper() in ("HSR", "EC", "CMA", "SAMR", "CFIUS", "ACCC"):
        return raw.upper()

    # "{ST} PUC ..." / "State PUCs"
    if "puc" in low.split() or " puc" in low or low.startswith("puc"):
        first = raw.split()[0]
        if first.lower() in _PUC_STATES:
            return f"STATE_PUC_{first.upper()}"
        return "STATE_PUC_MULTI"

    if code:
        fam = "foreign_investment" if family == "cfius" else family
        keyed = approval_key(fam, code, regulator or raw)
        if keyed:
            return keyed

    if family == "antitrust":
        if "china" in low:
            return "SAMR"
        for country, iso in (
            ("korea", "KR"), ("japan", "JP"), ("brazil", "BR"),
            ("india", "IN"), ("canada", "CA"), ("germany", "DE"),
            ("mexico", "MX"), ("austria", "AT"), ("turkey", "TR"),
            ("australia", "AU"), ("united kingdom", "GB"), ("uk ", "GB"),
        ):
            if country in low + " ":
                return _ANTITRUST_CODE_KEY.get(iso, f"{iso}_ANTITRUST")
    return _slug(raw) or None


# ── Dates ────────────────────────────────────────────────

def add_business_days(start: date, n: int) -> date:
    """*n* business days after *start* (weekends skipped, no holidays)."""
    d = start
    step = 1 if n >= 0 else -1
    remaining = abs(int(n))
    while remaining:
        d += timedelta(days=step)
        if d.weekday() < 5:
            remaining -= 1
    return d


_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "fifteen": 15, "twenty": 20, "twenty-five": 25,
    "twenty five": 25, "thirty": 30, "forty": 40, "forty-five": 45,
    "forty five": 45, "sixty": 60, "ninety": 90,
}


def parse_filing_deadline(
    text: Optional[str], agreement_date: Optional[date],
) -> Optional[date]:
    """A DMA file-by clause as a date.

    "within ten business days after the date of the Merger Agreement"
    → agreement date + 10 business days.  "within 30 days" → + 30
    calendar days.  Returns None when the clause names no number of days
    ("as promptly as practicable") or the agreement date is unknown.
    """
    if not text or not agreement_date:
        return None
    low = text.lower()
    words = "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True))
    m = re.search(
        rf"\b(\d{{1,3}}|{words})\s*(?:\(\s*\d{{1,3}}\s*\)\s*)?"
        rf"(business|calendar|working)?\s*days?\b",
        low,
    )
    if not m:
        return None
    raw = m.group(1)
    n = int(raw) if raw.isdigit() else _NUMBER_WORDS.get(raw)
    if not n or n > 365:
        return None
    if m.group(2) in ("business", "working"):
        return add_business_days(agreement_date, n)
    return agreement_date + timedelta(days=n)


# ── Layer 1: regulatory_reviews ─────────────────────────

def _review_status(row: dict) -> str:
    status = (row.get("review_status") or "").lower()
    if status == "cleared" or (
        row.get("clearance_date") and status not in ("blocked", "withdrawn")
    ):
        return "cleared"
    if (status in ("phase_2", "phase_3", "blocked")
            or row.get("phase_2_start_date")
            or row.get("phase_3_start_date")):
        return "extended"
    if status in ("phase_1", "pending", "withdrawn") or row.get(
        "filing_date"
    ):
        return "filed"
    return "not_filed"


def _review_rank(row: dict) -> tuple:
    return (
        _SOURCE_RANK.get(row.get("source"), 3),
        0 if (row.get("filing_date") or row.get("clearance_date")) else 1,
        0 if row.get("expected_filing_date") else 1,
    )


def _requirements_from_reviews(
    reviews: list[dict],
) -> tuple[dict[str, JurisdictionRequirement], set[str], bool]:
    """Layer 1.  Returns (requirements, vetoed keys, filing-sourced?)."""
    by_key: dict[str, list[dict]] = {}
    for row in reviews:
        if (row.get("review_family") or "") in ("other", "securities") and (
            _NOT_A_REGULATOR.search(
                f"{row.get('regulator_name') or ''} {row.get('agency') or ''}"
            )
        ):
            continue
        key = approval_key(
            row.get("review_family"), row.get("jurisdiction_code"),
            row.get("regulator_name"), row.get("agency"),
        )
        if key:
            by_key.setdefault(key, []).append(row)

    requirements: dict[str, JurisdictionRequirement] = {}
    vetoed: set[str] = set()
    from_filing = False
    for key, rows in by_key.items():
        applicable = [r for r in rows if review_applies(r)]
        if not applicable:
            if any(r.get("review_status") == NOT_APPLICABLE for r in rows):
                vetoed.add(key)
            continue
        applicable.sort(key=_review_rank)
        best = applicable[0]
        if any(r.get("source") in ("filing", "manual", "reviewed")
               for r in applicable):
            from_filing = True

        def first(column: str):
            for r in applicable:
                if r.get(column):
                    return r[column]
            return None

        statuses = [_review_status(r) for r in applicable]
        # Two rows of one review (FTC and DOJ, a re-filing): the approval
        # is cleared only when the strongest row says so.
        status = _review_status(best)
        if status == "not_filed" and "filed" in statuses:
            status = "filed"
        extended_start = first("phase_3_start_date") or first(
            "phase_2_start_date"
        )
        if status == "extended":
            deadline = first("phase_3_deadline") or first("phase_2_deadline")
        else:
            deadline = first("phase_1_deadline")
        expected = first("expected_filing_date")
        requirements[key] = JurisdictionRequirement(
            jurisdiction=key,
            is_required=True,
            confidence=1.0,
            source="regulatory_reviews",
            notes=(
                f"regulatory_reviews: {best.get('review_status')} "
                f"(source {best.get('source') or 'journal'})"
            ),
            jurisdiction_code=best.get("jurisdiction_code"),
            review_family=best.get("review_family"),
            regulator=best.get("regulator_name") or best.get("agency"),
            facts_source=best.get("source"),
            status=status,
            filing_date=first("filing_date"),
            expected_filing_date=expected,
            expected_filing_basis="mars_expected" if expected else None,
            extended_start_date=extended_start,
            review_deadline=deadline,
            clearance_date=(
                first("clearance_date") if status == "cleared" else None
            ),
        )
    return requirements, vetoed, from_filing


# ── Layer 2: filing_reviews ─────────────────────────────

def _to_date(value) -> Optional[date]:
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _apply_filing_approvals(
    filing_approvals: list[dict],
    requirements: dict[str, JurisdictionRequirement],
    vetoed: set[str],
    agreement_date: Optional[date],
) -> None:
    for appr in filing_approvals:
        if appr.get("is_condition_to_closing") is False:
            continue
        family = appr.get("review_family")
        code = appr.get("jurisdiction_code")
        if not code:
            continue        # "certain specified jurisdictions"
        if _NOT_A_REGULATOR.search(appr.get("regulator") or ""):
            continue
        key = approval_key(family, code, appr.get("regulator"))
        if not key or key in vetoed:
            continue
        filed = _to_date(appr.get("filing_date"))
        cleared = _to_date(appr.get("clearance_date"))
        filed_status = (appr.get("filed_status") or "").lower()
        is_cleared = bool(cleared) or filed_status in (
            "cleared", "early_termination", "expired", "approved",
        )
        deadline_text = appr.get("deadline_text")
        file_by = parse_filing_deadline(deadline_text, agreement_date)

        req = requirements.get(key)
        if req is None:
            req = JurisdictionRequirement(
                jurisdiction=key, is_required=True, confidence=1.0,
                source="filing_review",
                notes=f"Named in the merger filing: {appr.get('regulator')}",
                jurisdiction_code=code, review_family=family,
                regulator=appr.get("regulator"),
            )
            requirements[key] = req
        # A filing outranks the journal: its dates replace the dates of a
        # review row that did not come from a filing or a person.
        weaker = req.facts_source not in ("filing", "manual", "reviewed")
        if filed and (not req.filing_date or weaker):
            req.filing_date = filed
        if cleared and (not req.clearance_date or weaker):
            req.clearance_date = cleared
        if is_cleared and req.status != "cleared":
            req.status = "cleared"
        elif req.status == "not_filed" and (
            filed or filed_status in ("filed", "pending", "phase_1")
        ):
            req.status = "filed"
        if deadline_text and not req.filing_deadline_text:
            req.filing_deadline_text = deadline_text
        if not req.expected_filing_date and file_by:
            req.expected_filing_date = file_by
            req.expected_filing_basis = "dma_deadline"


# ── Layer 3: deal_conditions ────────────────────────────

_CONDITION_CLEARED = {"completed", "waived", "satisfied"}


def _apply_conditions(
    conditions: list[dict],
    requirements: dict[str, JurisdictionRequirement],
    vetoed: set[str],
) -> None:
    pending_buckets: list[tuple[str, str, dict]] = []
    for row in conditions:
        name = (row.get("condition_name") or "").strip()
        family = (row.get("condition_family") or "").lower()
        low = name.lower()
        if row.get("required_flag") is False:
            continue
        if family in ("sec_effectiveness", "shareholder_approval"):
            continue          # the proxy track, not a regulator
        if "sh approval" in low:
            continue

        if low in _NONSPECIFIC:
            pending_buckets.append((*_NONSPECIFIC[low], row))
            continue

        if family in _REGULATORY_CONDITION_FAMILIES:
            key = key_from_name(
                name, family, row.get("jurisdiction_code"),
                row.get("regulator_name"),
            )
        else:
            # Other families: only names we recognise (PUCs, banking)
            key = _CONDITION_TO_JURISDICTION.get(low)
            if key is None and "puc" in low:
                key = key_from_name(name, family)
        if not key:
            continue

        status = (row.get("current_status") or "").lower()
        if key in vetoed:
            # A not_applicable review outranks a bare journal condition,
            # not one the journal has seen filed or cleared.
            if not (row.get("filing_date") or row.get("clearance_date")):
                continue
            vetoed.discard(key)

        req = requirements.get(key)
        if req is None:
            fam = {"cfius": "foreign_investment",
                   "sectoral_regulatory": "sectoral"}.get(family, family)
            req = JurisdictionRequirement(
                jurisdiction=key, is_required=True, confidence=0.95,
                source="deal_conditions",
                notes=f"Condition: {name} ({family})",
                jurisdiction_code=row.get("jurisdiction_code"),
                review_family=fam,
                regulator=row.get("regulator_name"),
            )
            requirements[key] = req
        # The journal stamps one date on every condition of a deal (the
        # HSR date on "Other Antitrust", a filing after the clearance),
        # so a condition's dates are read only when nothing better names
        # the approval.
        if req.source == "deal_conditions":
            if not req.filing_date and row.get("filing_date"):
                req.filing_date = row["filing_date"]
            # The journal is the only source for this approval: read its
            # progress.  A review row above it keeps its own status.
            if status in _CONDITION_CLEARED or row.get("clearance_date"):
                req.status = "cleared"
                req.clearance_date = (
                    row.get("clearance_date") or req.clearance_date
                )
            elif row.get("filing_date") and req.status == "not_filed":
                req.status = "filed"

    # "Other Antitrust" only counts when no specific approval of that
    # family is known: otherwise it is the same reviews again.
    for family, key, row in pending_buckets:
        if key in vetoed or key in requirements:
            continue
        if any((r.review_family or "") == family
               and r.jurisdiction not in ("HSR", "CFIUS")
               for r in requirements.values()):
            continue
        status = (row.get("current_status") or "").lower()
        requirements[key] = JurisdictionRequirement(
            jurisdiction=key, is_required=True, confidence=0.8,
            source="deal_conditions",
            notes=f"Condition: {row.get('condition_name')} (unspecified)",
            review_family=family,
            status="cleared" if status in _CONDITION_CLEARED else (
                "filed" if row.get("filing_date") else "not_filed"
            ),
            filing_date=row.get("filing_date"),
            clearance_date=row.get("clearance_date"),
        )


# ── Layer 5: geographic revenue ─────────────────────────

# Region label fragments → the jurisdiction bucket they report on.
# 10-K segments are coarse ("EMEA", "Asia Pacific"): a bucket is only
# matched when the label names it.
_REGION_BUCKETS = {
    "EU": ("europe", "emea", "european union", " eu ", "eurozone"),
    "GB": ("united kingdom", " uk ", "great britain", "u.k."),
    "CN": ("china", "prc", "greater china"),
    "DE": ("germany",),
    "JP": ("japan",),
    "BR": ("brazil",),
    "KR": ("korea",),
}

# (key, family, bucket, rule) — rule(acquirer_rev, target_rev, th) → bool
_REVENUE_TESTS = (
    ("EC", "antitrust", "EU", "EC",
     lambda a, t, th: a > th["eu_turnover_each_party_eur"]
     and t > th["eu_turnover_each_party_eur"]),
    ("CMA", "antitrust", "GB", "CMA",
     lambda a, t, th: t > th["uk_turnover_gbp"]),
    ("SAMR", "antitrust", "CN", "SAMR",
     lambda a, t, th: a > th["china_turnover_each_party_cny"] / 7.2
     and t > th["china_turnover_each_party_cny"] / 7.2),
    ("DE_ANTITRUST", "antitrust", "DE", "DE",
     lambda a, t, th: max(a, t) > th["domestic_turnover_first_party_eur"]
     and min(a, t) > th["domestic_turnover_second_party_eur"]),
    ("JP_ANTITRUST", "antitrust", "JP", "JP",
     lambda a, t, th: a > th["acquirer_domestic_turnover_jpy"] / 150
     and t > th["target_domestic_turnover_jpy"] / 150),
    ("BR_ANTITRUST", "antitrust", "BR", "BR",
     lambda a, t, th: max(a, t) > th["brazil_turnover_first_party_brl"] / 5.5
     and min(a, t) > th["brazil_turnover_second_party_brl"] / 5.5),
    ("KR_ANTITRUST", "antitrust", "KR", "KR",
     lambda a, t, th: min(a, t) > th["korea_turnover_each_party_krw"] / 1400),
)


def _bucket_revenue(segments: list[dict], bucket: str) -> Optional[float]:
    """Revenue the segments report for a bucket; None when no segment
    names the bucket (unknown, not zero)."""
    fragments = _REGION_BUCKETS[bucket]
    total, matched = 0.0, False
    for seg in segments or []:
        label = f" {(seg.get('region') or '').lower()} "
        if any(f in label for f in fragments):
            if seg.get("revenue_usd") is not None:
                total += float(seg["revenue_usd"])
                matched = True
    return total if matched else None


def _segments_from_tenk(tenk: Optional[ParsedTenK]) -> list[dict]:
    if not tenk:
        return []
    return [
        {"region": s.region, "revenue_usd": s.revenue_usd,
         "revenue_pct": s.revenue_pct}
        for s in tenk.geographic_segments
    ]


def _apply_revenue_thresholds(
    geo: Optional[dict],
    requirements: dict[str, JurisdictionRequirement],
    vetoed: set[str],
    geo_source: str,
) -> set[str]:
    """Layer 5.  Adds likely approvals where both parties' reported
    revenue meets a turnover test and returns the keys whose test is
    clearly missed (both parties report the region, the test fails)."""
    below: set[str] = set()
    if not geo:
        return below
    acq, tgt = geo.get("acquirer") or [], geo.get("target") or []
    for key, family, bucket, th_key, rule in _REVENUE_TESTS:
        a = _bucket_revenue(acq, bucket)
        t = _bucket_revenue(tgt, bucket)
        thresholds = JURISDICTION_REVENUE_THRESHOLDS[th_key]
        if a is None or t is None:
            # One side does not break the region out.  A target-only
            # test (UK) can still be decided.
            if key == "CMA" and t is not None:
                a = a or 0.0
            else:
                continue
        try:
            met = bool(rule(a, t, thresholds))
        except KeyError:
            continue
        if not met:
            below.add(key)
            continue
        if key in requirements or key in vetoed:
            continue
        requirements[key] = JurisdictionRequirement(
            jurisdiction=key, is_required=False, confidence=0.7,
            source="revenue_threshold",
            revenue_data={
                "acquirer_revenue_usd": a, "target_revenue_usd": t,
                "region": bucket, "source": geo_source,
            },
            notes=(
                f"{bucket} revenue meets the {key} turnover test "
                f"(acquirer ${a / 1e6:,.0f}M, target ${t / 1e6:,.0f}M; "
                f"{geo_source})"
            ),
            jurisdiction_code={"EC": "EU", "CMA": "GB", "SAMR": "CN"}.get(
                key, bucket
            ),
            review_family=family,
        )
    return below


def _apply_state_puc_revenue(
    geo: Optional[dict],
    requirements: dict[str, JurisdictionRequirement],
    vetoed: set[str],
    sector: str,
) -> None:
    """Utilities: a state where the target reports >$100M of revenue
    likely needs that state's commission."""
    if not geo or sector != "utilities":
        return
    for seg in geo.get("target") or []:
        rev = seg.get("revenue_usd") or 0
        if rev < 100_000_000:
            continue
        label = (seg.get("region") or "").strip()
        tokens = {t.lower().strip(",.") for t in label.split()}
        for state in _PUC_STATES & tokens:
            key = f"STATE_PUC_{state.upper()}"
            if key in requirements or key in vetoed:
                continue
            requirements[key] = JurisdictionRequirement(
                jurisdiction=key, is_required=False, confidence=0.7,
                source="revenue_threshold_state",
                revenue_data={"target_state_revenue": rev},
                notes=(f"Target has ${rev / 1e6:.0f}M revenue in "
                       f"{state.upper()}"),
                jurisdiction_code=f"US-{state.upper()}",
                review_family="sectoral",
            )


# ── Layer 6: comparable precedent ───────────────────────

def _apply_comparable_precedent(
    comparable_summary: Optional[dict],
    comparable_groups: list[ComparableGroup],
    requirements: dict[str, JurisdictionRequirement],
    vetoed: set[str],
    below_threshold: set[str],
) -> None:
    """A suggestion, never a requirement: the approval is modelled with
    the share of comparables that needed it as its probability."""
    rates: dict[str, tuple[float, int, int, str]] = {}
    freq = (comparable_summary or {}).get("approvals") or {}
    for key, stats in freq.items():
        n, total = stats.get("n", 0), stats.get("of", 0)
        if total >= 3:
            rates[key] = (n / total, n, total, stats.get("basis", "comps"))

    if not rates:
        # No summary (older callers): the five flags on the comp rows.
        deals = [d for g in comparable_groups for d in g.deals[:10]]
        counts: dict[str, int] = {}
        for d in deals:
            for jur in d.jurisdictions_required:
                counts[jur] = counts.get(jur, 0) + 1
        for key, n in counts.items():
            if len(deals) >= 3:
                rates[key] = (n / len(deals), n, len(deals), "comps")

    for key, (rate, n, total, basis) in rates.items():
        if rate <= 0.5 or key in requirements or key in vetoed:
            continue
        if key in below_threshold:
            continue
        requirements[key] = JurisdictionRequirement(
            jurisdiction=key, is_required=False,
            confidence=round(min(rate, 0.9), 3),
            source="comparable_precedent",
            notes=(f"{n}/{total} {basis} needed {key} ({rate:.0%}); "
                   f"not confirmed for this deal"),
        )


def _apply_calibrated_activation(
    requirements: dict[str, JurisdictionRequirement],
) -> None:
    """Add probabilistic SAMR/CFIUS applicability from population rates.

    Only fires when no stronger layer already added them and the
    calibrated rate exceeds MIN_ACTIVATION_RATE_THRESHOLD.
    """
    from config.calibration import get_rate

    cal_map = {
        "SAMR": "samr",
        "CFIUS": "cfius",
    }
    for jur, cal_key in cal_map.items():
        if jur in requirements:
            continue
        cal_rate = get_rate(cal_key)
        if cal_rate is None:
            continue
        if cal_rate < MIN_ACTIVATION_RATE_THRESHOLD:
            continue
        requirements[jur] = JurisdictionRequirement(
            jurisdiction=jur,
            is_required=False,
            confidence=cal_rate,
            source="calibrated_activation_rate",
            notes=(
                f"Calibrated {jur} activation rate: "
                f"{cal_rate:.1%}"
            ),
        )


def _check_cfius(
    tenk_acquirer: ParsedTenK | None,
    tenk_target: ParsedTenK | None,
    requirements: dict[str, JurisdictionRequirement],
    deal_params: DealParameters | None = None,
) -> None:
    """Assess CFIUS from cross-border and sector signals.  A US acquirer
    does not file with CFIUS."""
    if "CFIUS" in requirements:
        return

    if not tenk_target:
        return
    acquirer_country = (
        (deal_params.acquirer_country or "") if deal_params else ""
    ).upper()
    if acquirer_country in ("US", "USA", "UNITED STATES"):
        return

    # Check for critical technology/infrastructure keywords in target's business
    critical_keywords = [
        "defense", "national security", "critical infrastructure",
        "personal data", "semiconductor", "telecom", "aerospace",
        "encryption", "cyber", "military",
    ]

    target_text = (tenk_target.business_description + " " + tenk_target.products_and_services).lower()
    hits = [kw for kw in critical_keywords if kw in target_text]

    if hits:
        requirements["CFIUS"] = JurisdictionRequirement(
            jurisdiction="CFIUS",
            is_required=False,  # Voluntary but recommended
            confidence=0.4,
            source="sector_assessment",
            notes=f"Target business mentions: {', '.join(hits)}. CFIUS voluntary filing may be advisable.",
        )


# ── The map ─────────────────────────────────────────────

def build_requirements(
    facts: Optional[dict],
    merger_agreement: ParsedMergerAgreement | None = None,
    tenk_acquirer: ParsedTenK | None = None,
    tenk_target: ParsedTenK | None = None,
    comparable_groups: list[ComparableGroup] | None = None,
    deal_params: DealParameters | None = None,
    geo_revenue: Optional[dict] = None,
    comparable_summary: Optional[dict] = None,
) -> list[JurisdictionRequirement]:
    """Apply the layers (module docstring) to one deal's facts."""
    facts = facts or {}
    comparable_groups = comparable_groups or []
    deal = facts.get("deal") or {}
    agreement_date = (
        deal.get("definitive_agreement_date") or deal.get("date_announced")
        or (deal_params.announcement_date if deal_params else None)
    )

    # 1. regulatory_reviews
    requirements, vetoed, listed = _requirements_from_reviews(
        facts.get("reviews") or []
    )

    # 2. filing_reviews
    filing_approvals = facts.get("filing_approvals") or []
    if filing_approvals:
        listed = True
    _apply_filing_approvals(
        filing_approvals, requirements, vetoed, agreement_date,
    )

    # 3. deal_conditions
    _apply_conditions(facts.get("conditions") or [], requirements, vetoed)

    # 4. Merger agreement
    if merger_agreement:
        for name in merger_agreement.required_regulatory_approvals:
            low = (name or "").lower().strip()
            if low in _NONSPECIFIC or _slug(name) in (
                "OTHER_ANTITRUST", "OTHER_FOREIGN_INVESTMENT",
            ):
                continue
            key = key_from_name(name)
            if not key or key in requirements or key in vetoed:
                continue
            requirements[key] = JurisdictionRequirement(
                jurisdiction=key, is_required=True, confidence=1.0,
                source="merger_agreement",
                notes=f"Explicitly required: {name}",
            )

    # DMA file-by dates the agreement parse gives in days
    if merger_agreement and agreement_date:
        day_counts = {
            "HSR": merger_agreement.hsr_filing_deadline_days,
            "EC": merger_agreement.ec_filing_deadline_days,
            **{key_from_name(k) or k: v for k, v in
               (merger_agreement.other_filing_deadlines or {}).items()},
        }
        for key, days in day_counts.items():
            req = requirements.get(key)
            if req and days and not req.expected_filing_date:
                req.expected_filing_date = (
                    agreement_date + timedelta(days=int(days))
                )
                req.expected_filing_basis = "dma_deadline"

    # 5. Geographic revenue: MARS first, the LLM-parsed 10-K otherwise
    geo, geo_source = geo_revenue, "MARS"
    if not geo and (tenk_acquirer or tenk_target):
        geo = {
            "acquirer": _segments_from_tenk(tenk_acquirer),
            "target": _segments_from_tenk(tenk_target),
        }
        geo_source = "10-K parse"
    below = _apply_revenue_thresholds(
        geo, requirements, vetoed, geo_source,
    )
    sector = ((deal_params.gics_sector or "") if deal_params else "").lower()
    _apply_state_puc_revenue(geo, requirements, vetoed, sector)

    # 6-7. Precedent and population rates: only while no filing has
    # listed the approvals.  Once one has, the list is the list.
    if not listed:
        _apply_comparable_precedent(
            comparable_summary, comparable_groups, requirements, vetoed,
            below,
        )
        _apply_calibrated_activation(requirements)
        for key in list(requirements):
            if (key in vetoed and requirements[key].source
                    == "calibrated_activation_rate"):
                del requirements[key]
        _check_cfius(tenk_acquirer, tenk_target, requirements, deal_params)
        if "CFIUS" in vetoed and requirements.get("CFIUS") and (
            requirements["CFIUS"].source == "sector_assessment"
        ):
            del requirements["CFIUS"]

    # 8. HSR default: a US deal with nothing recorded on HSR
    if "HSR" not in requirements and "HSR" not in vetoed:
        countries = {
            (c or "").upper()
            for c in (
                deal.get("acquirer_country"), deal.get("target_country"),
                deal_params.acquirer_country if deal_params else None,
                deal_params.target_country if deal_params else None,
            ) if c
        }
        us_nexus = (not countries) or bool(
            countries & {"US", "USA", "UNITED STATES"}
        )
        if us_nexus:
            requirements["HSR"] = JurisdictionRequirement(
                jurisdiction="HSR",
                is_required=True,
                confidence=0.9,
                source="default_us_public",
                notes="HSR assumed required for US public company M&A",
                jurisdiction_code="US",
                review_family="antitrust",
            )

    if vetoed:
        logger.info(f"Approvals marked not applicable in MARS: {sorted(vetoed)}")
    return list(requirements.values())


async def map_jurisdictions(
    tenk_acquirer: ParsedTenK | None,
    tenk_target: ParsedTenK | None,
    merger_agreement: ParsedMergerAgreement | None,
    comparable_groups: list[ComparableGroup],
    mars_deal_pk: int | None = None,
    deal_params: DealParameters | None = None,
    facts: Optional[dict] = None,
    geo_revenue: Optional[dict] = None,
    comparable_summary: Optional[dict] = None,
) -> list[JurisdictionRequirement]:
    """Determine which approvals are required for this deal.

    *facts* is ``db.queries_approvals.load_approval_facts``; when it is
    not given and the deal is in MARS it is loaded here.
    """
    if facts is None and mars_deal_pk:
        try:
            from db.queries_approvals import load_approval_facts
            facts = await load_approval_facts(mars_deal_pk)
        except Exception as e:
            logger.warning(f"Approval facts load failed: {e}")
            facts = None
    if geo_revenue is None and mars_deal_pk:
        try:
            from db.queries_approvals import load_geographic_revenue
            geo_revenue = await load_geographic_revenue(mars_deal_pk)
        except Exception as e:
            logger.warning(f"Geographic revenue load failed: {e}")

    return build_requirements(
        facts, merger_agreement, tenk_acquirer, tenk_target,
        comparable_groups, deal_params, geo_revenue, comparable_summary,
    )
