"""Filing lag and review length by kind of approval.

Days from announcement to filing (``lag``) and from filing to clearance
(``review``), p50 / p75 / p90, measured on MARS ``regulatory_reviews``
rows of deals that closed and were announced since 2012 (read
2026-12-22; ``n`` is the number of reviews with both dates).  They time
approvals that have no state machine of their own (a state utility
commission, a foreign-investment screen, an antitrust filing outside the
US / EU / UK / China / Australia) and give every approval a filing lag
when neither MARS, the DMA nor the deal's comparables supply one.

``config/calibration.json`` may override any profile under the key
``review_profiles``.  Profiles with a small ``n`` are priors, not
measurements; refresh them with the query in ``docs/TIMING_ENGINE_V3.md``.
"""
from typing import Optional

DEFAULT_REVIEW_PROFILES: dict[str, dict] = {
    "antitrust_US": {
        "lag": (14, 21, 32), "review": (30, 32, 95), "n": 1587},
    "antitrust_EU": {
        "lag": (52, 100, 174), "review": (35, 44, 63), "n": 442},
    "antitrust_GB": {
        "lag": (39, 83, 140), "review": (55, 93, 190), "n": 21},
    "antitrust_CN": {
        "lag": (56, 82, 125), "review": (38, 116, 218), "n": 122},
    "antitrust_AU": {
        "lag": (61, 118, 165), "review": (56, 107, 206), "n": 68},
    "antitrust_other": {
        "lag": (29, 54, 99), "review": (29, 44, 91), "n": 1297},
    "cfius": {
        "lag": (30, 48, 75), "review": (80, 113, 150), "n": 86},
    "fdi_other": {
        "lag": (27, 43, 63), "review": (52, 71, 114), "n": 65},
    "fsr": {
        "lag": (90, 97, 153), "review": (38, 60, 110), "n": 2},
    "banking_federal": {
        "lag": (42, 60, 91), "review": (77, 159, 214), "n": 220},
    "state_puc": {
        "lag": (36, 47, 71), "review": (126, 196, 275), "n": 20},
    "state_insurance": {
        "lag": (28, 39, 43), "review": (106, 140, 208), "n": 17},
    "state_other": {
        "lag": (42, 66, 79), "review": (89, 154, 222), "n": 33},
    "fcc": {
        "lag": (23, 36, 48), "review": (132, 212, 391), "n": 28},
    "ferc": {
        "lag": (34, 49, 62), "review": (112, 158, 176), "n": 16},
    "sectoral_other": {
        "lag": (25, 33, 44), "review": (60, 90, 150), "n": 10},
}


def profile_name(key: str, family: Optional[str] = None) -> str:
    """Which profile times the approval with this key."""
    k = (key or "").upper()
    fam = (family or "").lower()
    direct = {
        "HSR": "antitrust_US", "EC": "antitrust_EU",
        "CMA": "antitrust_GB", "SAMR": "antitrust_CN",
        "ACCC": "antitrust_AU", "CFIUS": "cfius",
    }
    if k in direct:
        return direct[k]
    if k.endswith("_ANTITRUST") or fam == "antitrust":
        return "antitrust_other"
    if k.endswith("_FDI") or fam == "foreign_investment":
        return "fdi_other"
    if k.endswith("_FSR") or fam == "foreign_subsidy":
        return "fsr"
    if k.startswith("STATE_PUC"):
        return "state_puc"
    if k.startswith("STATE_INSURANCE"):
        return "state_insurance"
    if k.startswith("STATE_"):
        return "state_other"
    if k.endswith("_FCC"):
        return "fcc"
    if k.endswith("_FERC"):
        return "ferc"
    if fam == "banking" or k.endswith(
        ("_FEDERAL_RESERVE", "_OCC", "_FDIC")
    ):
        return "banking_federal"
    return "sectoral_other"


def get_review_profile(key: str, family: Optional[str] = None) -> dict:
    """``{"name", "lag": {p50,p75,p90}, "review": {p50,p75,p90}, "n"}``."""
    from config.calibration import load_calibration

    name = profile_name(key, family)
    raw = dict(DEFAULT_REVIEW_PROFILES[name])
    override = (load_calibration().get("review_profiles") or {}).get(name)
    if isinstance(override, dict):
        raw.update(override)

    def _pct(values) -> dict:
        if isinstance(values, dict):
            return {p: float(values[p]) for p in ("p50", "p75", "p90")}
        p50, p75, p90 = values
        return {"p50": float(p50), "p75": float(p75), "p90": float(p90)}

    return {
        "name": name,
        "lag": _pct(raw["lag"]),
        "review": _pct(raw["review"]),
        "n": int(raw.get("n") or 0),
    }
