"""Regulatory jurisdiction requirement models."""
from datetime import date
from typing import Optional

from pydantic import BaseModel, Field, model_validator


class JurisdictionRequirement(BaseModel):
    """A single jurisdiction's filing requirement assessment."""
    jurisdiction: str
    is_required: bool
    confidence: float = Field(ge=0.0, le=1.0)
    applicability: float = Field(default=1.0, ge=0.0, le=1.0)
    source: str  # "merger_agreement", "revenue_threshold", "comparable_precedent", "sector_assessment"
    revenue_data: dict = {}
    notes: str = ""
    # ── What MARS knows about this approval (all optional) ──
    jurisdiction_code: Optional[str] = None   # regulatory_reviews code
    review_family: Optional[str] = None       # antitrust, sectoral, ...
    regulator: Optional[str] = None
    # regulatory_reviews.source of the row the dates came from
    facts_source: Optional[str] = None
    # not_filed | filed | extended | cleared
    status: str = "not_filed"
    filing_date: Optional[date] = None             # actual
    expected_filing_date: Optional[date] = None    # MARS or DMA file-by
    # mars_expected | dma_deadline (None = no dated expectation)
    expected_filing_basis: Optional[str] = None
    filing_deadline_text: Optional[str] = None     # DMA wording, if any
    extended_start_date: Optional[date] = None     # phase 2 / 2nd request
    review_deadline: Optional[date] = None         # current phase deadline
    clearance_date: Optional[date] = None          # actual

    @model_validator(mode="after")
    def derive_applicability(self) -> "JurisdictionRequirement":
        """Required filings apply surely; optional confidence is a probability."""
        self.applicability = 1.0 if self.is_required else self.confidence
        return self
