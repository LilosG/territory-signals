"""Verify validated OpenRouter permit_intent extractions refine permit groups deterministically."""
from datetime import date
from territory.score import apply_ai_permit_intent
from territory.scoring_engine import Sig


def _permit(group, aid="PMT-100"):
    return Sig("s1", "permit_approved", group, date(2026, 9, 1), "dev_permits", aid, 0.95, "apn", False, False,
               {"approval_id": aid, "approval_type": "Building Permit"})


def test_ai_prep_to_sell_upgrades_remodel_to_pre_sale_prep():
    ai = {"PMT-100": {"intent": "prep_to_sell", "confidence": 0.85, "quote": "interior paint and staging prep"}}
    out = apply_ai_permit_intent(_permit("remodel_addition"), ai)
    assert out.group == "pre_sale_prep"
    assert out.details["ai_reclassified_from"] == "remodel_addition"


def test_ai_investment_upgrades_other_to_remodel_addition():
    ai = {"PMT-100": {"intent": "investment_or_redevelopment", "confidence": 0.9, "quote": "new two-story spec build"}}
    out = apply_ai_permit_intent(_permit("other"), ai)
    assert out.group == "remodel_addition"


def test_ai_high_confidence_maintenance_suppresses_false_presale_prep():
    ai = {"PMT-100": {"intent": "maintenance", "confidence": 0.92, "quote": "replace 40 gal water heater"}}
    out = apply_ai_permit_intent(_permit("pre_sale_prep"), ai)
    assert out.group == "maintenance"


def test_low_confidence_ai_never_overrides_deterministic_group():
    ai = {"PMT-100": {"intent": "prep_to_sell", "confidence": 0.55, "quote": "misc work"}}
    out = apply_ai_permit_intent(_permit("remodel_addition"), ai)
    assert out.group == "remodel_addition"
