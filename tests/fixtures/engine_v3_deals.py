"""Three Active deals as MARS held them on 2026-12-22, reduced to the
rows the engine reads (no party names).  Used by test_engine_v3."""
from datetime import date as D


def _rv(code, status, family="antitrust", regulator="", source=None,
        fd=None, cd=None, efd=None, p1=None, has_condition=False):
    return {
        "jurisdiction_code": code, "review_family": family,
        "regulator_name": regulator, "agency": "", "review_status": status,
        "source": source, "filing_date": fd, "clearance_date": cd,
        "expected_filing_date": efd, "phase_1_deadline": p1,
        "phase_2_start_date": None, "phase_2_deadline": None,
        "phase_3_start_date": None, "phase_3_deadline": None,
        "has_events": False, "has_condition": has_condition,
    }


def _cond(name, code, status, fd=None, cd=None, family="antitrust"):
    return {
        "condition_family": family, "condition_name": name,
        "jurisdiction_code": code, "regulator_name": None,
        "required_flag": True, "current_status": status,
        "filing_date": fd, "deadline_date": None, "clearance_date": cd,
    }


def _ms(kind, actual=None, expected=None):
    return {"milestone_type": kind, "actual_date": actual,
            "expected_date": expected,
            "milestone_status": "passed" if actual else "expected"}


def _appr(code, regulator, status="not_filed", fd=None, cd=None,
          deadline_text=None, family="antitrust"):
    return {
        "jurisdiction_code": code, "regulator": regulator,
        "review_family": family, "filed_status": status,
        "filing_date": fd, "clearance_date": cd,
        "deadline_text": deadline_text, "is_condition_to_closing": True,
    }


# Large cash merger, eight antitrust reviews, HSR + AT + DE filed.
MULTI_JURISDICTION = {
    "announcement": D(2026, 11, 24),
    "guidance": {"closing_guidance_companies": "H1 2027"},
    "value": 41e9, "sector": "Health Care", "close_gap": 4,
    "outside": D(2027, 8, 23),
    "facts": {
        "deal": {"date_announced": D(2026, 11, 24),
                 "definitive_agreement_date": D(2026, 11, 23)},
        "reviews": [
            _rv("US", "phase_1", regulator="FTC/DOJ", fd=D(2026, 12, 11),
                efd=D(2026, 12, 15), p1=D(2027, 1, 11), has_condition=True),
            _rv("AU", "not_filed", regulator="ACCC", source="filing"),
            _rv("FR", "not_filed", regulator="Autorité de la concurrence",
                source="filing"),
            _rv("IT", "not_filed", regulator="AGCM", source="filing"),
            _rv("JP", "not_filed", regulator="JFTC", source="filing"),
            _rv("GB", "not_filed", regulator="UK CMA", source="filing"),
            _rv("AT", "phase_1", regulator="BWB", source="filing",
                fd=D(2026, 12, 15)),
            _rv("DE", "phase_1", regulator="Bundeskartellamt",
                source="filing", fd=D(2026, 12, 15)),
        ],
        "conditions": [
            _cond("Austria Antitrust", "AT", "pending", D(2026, 12, 15)),
            _cond("Germany Antitrust", "DE", "pending", D(2026, 12, 15)),
            _cond("HSR", "US", "pending", D(2026, 12, 11)),
            _cond("Other Antitrust", None, "pending", D(2026, 12, 11)),
        ],
        "filing_approvals": [
            _appr("US", "FTC and the DOJ", "filed", fd="2026-12-11"),
            _appr(None, "Austria"), _appr("AU", "Australia"),
            _appr("DE", "Germany"), _appr("JP", "Japan"),
            _appr("GB", "UK CMA"),
        ],
        "votes": [{"voting_party_role": "target", "meeting_date": None,
                   "vote_status": "not_scheduled", "result": None,
                   "result_date": None}],
        "milestones": [
            _ms("antitrust_filing", D(2026, 11, 23)),
            _ms("proxy_filed", D(2026, 9, 30)),      # stray, pre-deal
            _ms("proxy_filed", D(2026, 12, 14)),
            _ms("antitrust_filing", D(2026, 12, 11)),
        ],
    },
}

# Cash and stock merger guided a year and more out; the journal and the
# filing disagree on the HSR filing date (the filing wins).
LONG_DATED = {
    "announcement": D(2026, 10, 29),
    "guidance": {"closing_guidance_companies":
                 "In the end of 2027 or the first half of 2028"},
    "value": 17e9, "sector": "Consumer Staples", "close_gap": 3,
    "outside": None,
    "facts": {
        "deal": {"date_announced": D(2026, 10, 29),
                 "definitive_agreement_date": D(2026, 10, 28)},
        "reviews": [
            _rv("US", "phase_1", regulator="FTC/DOJ", fd=D(2026, 11, 30),
                efd=D(2026, 11, 30), p1=D(2026, 12, 30), has_condition=True),
            _rv("CA", "pending", regulator="Competition Bureau Canada",
                has_condition=True),
            _rv("IL", "pending", regulator="Israel Economic Competition Law",
                has_condition=True),
            _rv("KW", "not_filed", source="filing",
                regulator="Kuwait Protection of Competition Law"),
            _rv("AE", "not_filed", source="filing",
                regulator="UAE Ministry of Economy (merger control)"),
        ],
        "conditions": [
            _cond("Competition Canada", "CA", "pending", D(2026, 11, 19)),
            _cond("HSR", "US", "pending", D(2026, 11, 19)),
            _cond("Israel Antitrust", "IL", "pending", D(2026, 11, 19)),
            _cond("Other Antitrust", None, "pending", D(2026, 11, 19)),
        ],
        "filing_approvals": [
            _appr("US", "FTC/DOJ (HSR)", "filed", fd="2026-11-19"),
            _appr("CA", "Canada Competition Act", "unknown"),
            _appr(None, "FDI laws of certain specified jurisdictions",
                  "unknown", family="foreign_investment"),
            _appr("US", "SEC", "filed", family="other"),
        ],
        "votes": [{"voting_party_role": "target", "meeting_date": None,
                   "vote_status": "not_scheduled", "result": None,
                   "result_date": None}],
        "milestones": [
            _ms("s4_filing", D(2026, 12, 14)),
            _ms("s4_filing", D(2026, 11, 19)),
        ],
    },
}

# Cash merger: both approvals in, vote scheduled inside the guided
# quarter.  The four unfiled rows are evidence-free placeholders.
APPROVALS_DONE = {
    "announcement": D(2026, 10, 19),
    "guidance": {"closing_guidance_companies": "Q1 2027"},
    "value": 2.8e9, "sector": "Health Care", "close_gap": 2,
    "outside": D(2027, 4, 30),
    "facts": {
        "deal": {"date_announced": D(2026, 10, 19),
                 "definitive_agreement_date": D(2026, 10, 16)},
        "reviews": [
            _rv("US", "cleared", regulator="FTC/DOJ", fd=D(2026, 10, 30),
                cd=D(2026, 11, 17), efd=D(2026, 10, 30), has_condition=True),
            _rv("DE", "cleared", regulator="German FCO (Bundeskartellamt)",
                fd=D(2026, 10, 29), cd=D(2026, 11, 9), has_condition=True),
            _rv("EU", "not_filed", regulator="European Commission",
                p1=D(2025, 6, 2)),
            _rv("CFIUS", "not_filed", family="foreign_investment",
                regulator="CFIUS"),
            _rv("CN", "not_filed", regulator="SAMR"),
            _rv("GB", "not_filed", regulator="CMA"),
        ],
        "conditions": [
            _cond("Germany Antitrust", "DE", "completed", D(2026, 10, 29),
                  D(2026, 11, 17)),
            _cond("HSR", "US", "completed", D(2026, 11, 24), D(2026, 11, 17)),
        ],
        "filing_approvals": [
            _appr("US", "FTC", "early_termination", cd="2026-11-17"),
            _appr("DE", "German FCO", "cleared", cd="2026-11-09"),
        ],
        "votes": [{"voting_party_role": "target",
                   "meeting_date": D(2027, 1, 19), "vote_status": "scheduled",
                   "result": None, "result_date": None}],
        "milestones": [
            _ms("antitrust_clearance", D(2026, 3, 4)),   # stray, pre-deal
            _ms("proxy_filed", D(2026, 11, 23)),
            _ms("proxy_filed", D(2026, 12, 8)),
            _ms("shareholder_vote", expected=D(2027, 1, 19)),
        ],
    },
}
