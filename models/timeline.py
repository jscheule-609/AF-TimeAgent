"""Final output models — the table and scenario paths."""
from pydantic import BaseModel
from typing import Optional
from datetime import date


class MilestoneRow(BaseModel):
    """One row in the output table."""
    milestone: str
    jurisdiction: str
    contractual_deadline: Optional[date] = None
    base_case_date: Optional[date] = None
    comparable_median_date: Optional[date] = None
    extended_case_date: Optional[date] = None
    stress_case_date: Optional[date] = None
    risk_flags: list[str] = []
    notes: str = ""
    # The date already happened (base_case_date holds it)
    actual_date: Optional[date] = None
    # passed | scheduled | expected | estimated
    status: str = "estimated"
    # Where the base date comes from: "filed", "mars_expected",
    # "dma_deadline", "comparable_lag", "machine_lag", "meeting date"...
    date_basis: str = ""
    # Chance the review runs to its extended phase (clearance rows)
    extended_probability: Optional[float] = None


class ScenarioPath(BaseModel):
    """A scenario path with joint probability across all jurisdictions."""
    scenario_name: str
    probability_pct: float
    expected_close_date: Optional[date] = None
    duration_days: int
    description: str
    key_assumptions: list[str] = []
    jurisdiction_paths: dict[str, str] = {}


class RiskFlag(BaseModel):
    """A risk flag for the output."""
    flag: str
    severity: str  # "high", "medium", "low"
    jurisdiction: Optional[str] = None
    detail: str


class GuidanceAdjustment(BaseModel):
    """A single adjustment made during guidance reconciliation."""
    component: str       # e.g. "state_puc_timeline", "hsr_second_request"
    original_days: int   # what the model originally estimated
    adjusted_days: int   # what it was adjusted to
    reason: str          # human-readable explanation


class GuidanceReconciliation(BaseModel):
    """Guidance checked against the deal's own approvals schedule.

    ``flag`` is one of
      no_guidance             nothing usable was guided
      aligned                 the schedule fits inside the guided window
      schedule_ahead          every approval lands well before guidance
      schedule_past_guidance  the approvals cannot finish by the end of
                              the guided window
      guidance_passed         the guided window has gone by, deal open
    """
    guidance_source: str = ""          # company | arbjournal | expected_close
    guidance_text: str = ""
    guidance_date: Optional[date] = None        # midpoint of the window
    guidance_earliest: Optional[date] = None
    guidance_latest: Optional[date] = None
    model_p50_date: Optional[date] = None
    # The approvals schedule on its own (no guidance in it), P50
    schedule_p50_date: Optional[date] = None
    # Positive = guidance later than the schedule
    gap_days: int = 0
    adjustments: list[GuidanceAdjustment] = []
    explained_days: int = 0
    unexplained_days: int = 0
    flag: str = "no_guidance"
    # The approval that sets the schedule, and its P50 clearance
    binding_approval: str = ""
    # Outside date checks
    outside_date: Optional[date] = None
    probability_by_outside_date: Optional[float] = None   # percent
    outside_date_flag: str = ""        # "" | p75_past_outside | p50_past_outside | guidance_past_outside
    notes: list[str] = []


class DealTimingReport(BaseModel):
    """The complete output of the tool."""
    acquirer: str
    target: str
    deal_value_usd: float
    announcement_date: date
    milestones: list[MilestoneRow]
    scenarios: list[ScenarioPath]
    risk_flags: list[RiskFlag]
    p50_close_date: Optional[date] = None
    p75_close_date: Optional[date] = None
    p90_close_date: Optional[date] = None
    probability_close_by_outside_date: Optional[float] = None
    outside_date: Optional[date] = None
    critical_path_jurisdiction: str = ""
    enforcement_regime: str = "normal"
    enforcement_regime_detail: str = ""
    overlap_type: str = ""
    overlap_severity: str = ""
    comparable_deals_used: int = 0
    # Jurisdictions actually simulated in step 5.5 (labels such as
    # "HSR", "EC", "STATE_PUC_CA"); persisted to
    # timing_predictions.jurisdictions_modeled by step 7.
    jurisdictions_modeled: list[str] = []
    guidance_reconciliation: Optional[GuidanceReconciliation] = None
    # How the close distribution was built: base ("guidance",
    # "schedule", ...), the guidance window, the approvals floor and how
    # often it binds, per-approval filing / clearance quantiles.
    timing_basis: dict = {}
    # What the comparables say: approvals needed, lags, drivers.
    comparable_summary: dict = {}
    prediction_id: Optional[str] = None
    # timing_predictions.run_id of the stored row (set by step 7).
    run_id: Optional[str] = None
    generated_at: Optional[str] = None
