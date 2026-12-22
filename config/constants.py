"""
Statutory timelines, jurisdiction parameters, and regulatory constants.
These are LEGAL FACTS, not estimates — they define the state machine clocks.
"""
from datetime import date

# ═══════════════════════════════════════════════════════════
# HSR (Hart-Scott-Rodino) — US Antitrust
# ═══════════════════════════════════════════════════════════
HSR_INITIAL_WAITING_PERIOD_DAYS = 30
HSR_CASH_TENDER_WAITING_PERIOD_DAYS = 15
HSR_SECOND_REQUEST_CLOCK_DAYS = None
HSR_TYPICAL_SECOND_REQUEST_COMPLIANCE_DAYS_RANGE = (90, 180)
HSR_EARLY_TERMINATION_TYPICAL_DAYS = (12, 20)

# ═══════════════════════════════════════════════════════════
# European Commission
# ═══════════════════════════════════════════════════════════
EC_PRE_NOTIFICATION_TYPICAL_DAYS_RANGE = (20, 90)
EC_PHASE_1_WORKING_DAYS = 25
EC_PHASE_1_EXTENSION_WORKING_DAYS = 10
EC_PHASE_2_WORKING_DAYS = 90
EC_PHASE_2_EXTENSION_WORKING_DAYS = 20
EC_PHASE_2_MAX_TOTAL_WORKING_DAYS = 125
EC_STOP_CLOCK_MAX_DAYS = None

# ═══════════════════════════════════════════════════════════
# CMA (Competition and Markets Authority) — UK
# ═══════════════════════════════════════════════════════════
CMA_PRE_NOTIFICATION_TYPICAL_DAYS_RANGE = (15, 60)
CMA_PHASE_1_STATUTORY_DAYS = 40
CMA_PHASE_2_STATUTORY_WEEKS = 24
CMA_PHASE_2_EXTENSION_WEEKS = 8

# ═══════════════════════════════════════════════════════════
# SAMR (State Administration for Market Regulation) — China
# ═══════════════════════════════════════════════════════════
SAMR_PHASE_1_DAYS = 30
SAMR_PHASE_2_DAYS = 90
SAMR_PHASE_3_DAYS = 60
SAMR_SIMPLIFIED_REVIEW_DAYS = 30
SAMR_PRE_ACCEPTANCE_TYPICAL_DAYS_RANGE = (15, 45)

# ═══════════════════════════════════════════════════════════
# CFIUS
# ═══════════════════════════════════════════════════════════
CFIUS_INITIAL_REVIEW_DAYS = 45
CFIUS_INVESTIGATION_DAYS = 45
CFIUS_PRESIDENTIAL_REVIEW_DAYS = 15

# ═══════════════════════════════════════════════════════════
# ACCC (Australia) — simplified
# ═══════════════════════════════════════════════════════════
ACCC_INFORMAL_REVIEW_TYPICAL_WEEKS = (6, 12)
ACCC_FORMAL_REVIEW_WEEKS = 12

# ═══════════════════════════════════════════════════════════
# SEC / Shareholder Approval
# ═══════════════════════════════════════════════════════════
SEC_S4_REVIEW_TYPICAL_DAYS_RANGE = (30, 60)
SEC_S4_COMMENT_RESPONSE_DAYS = (10, 30)
SEC_DEFM14A_REVIEW_TYPICAL_DAYS = (10, 20)
SHAREHOLDER_MEETING_AFTER_MAIL_DAYS = (20, 30)

# ═══════════════════════════════════════════════════════════
# Regulatory Climate Regime Labels
# ═══════════════════════════════════════════════════════════
ENFORCEMENT_REGIMES = {
    "aggressive": {
        "label": "Aggressive Antitrust Environment",
        "second_request_multiplier": 1.4,
        "phase_2_multiplier": 1.3,
        "pre_notification_multiplier": 1.5,
    },
    "normal": {
        "label": "Normal Enforcement",
        "second_request_multiplier": 1.0,
        "phase_2_multiplier": 1.0,
        "pre_notification_multiplier": 1.0,
    },
    "lenient": {
        "label": "Lenient Enforcement",
        "second_request_multiplier": 0.7,
        "phase_2_multiplier": 0.8,
        "pre_notification_multiplier": 0.8,
    },
}

# ═══════════════════════════════════════════════════════════
# Deal Size Buckets (match MARS schema)
# ═══════════════════════════════════════════════════════════
DEAL_SIZE_BUCKETS = {
    "mega": 10_000_000_000,
    "large": 1_000_000_000,
    "mid": 100_000_000,
    "small": 0,
}

# ═══════════════════════════════════════════════════════════
# Calibration Thresholds
# ═══════════════════════════════════════════════════════════
# Minimum calibrated activation rate to instantiate a state machine.
# Below this, the jurisdiction is too rare to model.
MIN_ACTIVATION_RATE_THRESHOLD = 0.03

# ═══════════════════════════════════════════════════════════
# Merger Filing Thresholds (scoring/filing_thresholds.py)
# ═══════════════════════════════════════════════════════════
# Newest first; the entry in force at announcement applies.
#   EC    https://competition-policy.ec.europa.eu/mergers/procedures_en
#   SAMR  https://www.skadden.com/insights/publications/2024/01/china-increases-merger-filing-thresholds
#   CMA   https://www.aoshearman.com/en/insights/uk-finalizes-new-consumer-antitrust-and-digital-markets-regime/merger-control-reforms
FILING_THRESHOLDS = {
    "EC": [
        {"from": date.min, "routes": [
            {"worldwide_eur": 5_000_000_000, "each_eu_eur": 250_000_000},
            {"worldwide_eur": 2_500_000_000, "each_eu_eur": 100_000_000},
        ]},
    ],
    "SAMR": [
        {"from": date(2024, 1, 26), "worldwide_cny": 12_000_000_000,
         "combined_china_cny": 4_000_000_000, "each_china_cny": 800_000_000},
        {"from": date.min, "worldwide_cny": 10_000_000_000,
         "combined_china_cny": 2_000_000_000, "each_china_cny": 400_000_000},
    ],
    # The share-of-supply test is not modelled: annual reports do not give shares.
    "CMA": [
        {"from": date(2025, 1, 1), "target_uk_gbp": 100_000_000},
        {"from": date.min, "target_uk_gbp": 70_000_000},
    ],
}

# How often the review happened when the threshold check gave this verdict, in
# the 154-deal test (docs/FILING_THRESHOLDS.md). Used as the probability that
# the review applies. EC "unlikely" had 0 of 3: too few for a rate.
FILING_THRESHOLD_RATES = {
    ("EC", "met"): 0.80, ("EC", "likely"): 0.80,
    ("SAMR", "met"): 0.74, ("SAMR", "likely"): 0.74, ("SAMR", "unlikely"): 0.23,
    ("CMA", "met"): 0.12, ("CMA", "likely"): 0.12,
}

# Units of currency per US dollar, yearly averages:
# https://www.irs.gov/individuals/international-taxpayers/yearly-average-currency-exchange-rates
# A year outside the table uses the nearest one. Add a year each January.
_FX_YEARS = (2021, 2022, 2023, 2024, 2025)
FX_PER_USD = {
    currency: dict(zip(_FX_YEARS, rates))
    for currency, rates in {
        "EUR": (0.846, 0.951, 0.924, 0.924, 0.886),
        "GBP": (0.727, 0.811, 0.804, 0.783, 0.759),
        "CNY": (6.452, 6.730, 7.075, 7.189, 7.129),
        "JPY": (109.817, 131.454, 140.511, 151.353, 149.632),
        "CAD": (1.254, 1.301, 1.350, 1.370, 1.398),
        "CHF": (0.914, 0.955, 0.899, 0.881, 0.831),
        "AUD": (1.332, 1.442, 1.506, 1.516, 1.551),
        "SEK": (8.584, 10.122, 10.613, 10.577, 9.813),
        "DKK": (6.290, 7.077, 6.890, 6.896, 6.617),
        "NOK": (8.598, 9.619, 10.564, 10.756, 10.392),
        "ILS": (3.232, 3.361, 3.687, 3.701, 3.451),
        "BRL": (5.395, 5.165, 4.994, 5.392, 5.593),
        "INR": (73.936, 78.598, 82.572, 83.677, 87.133),
        "KRW": (1144.883, 1291.729, 1306.686, 1364.153, 1421.779),
        "MXN": (20.284, 20.110, 17.733, 18.330, 19.212),
        "TWD": (27.932, 29.813, 31.160, 32.117, 31.167),
        "HKD": (7.773, 7.831, 7.829, 7.803, 7.796),
    }.items()
}
