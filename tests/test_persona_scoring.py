"""Deterministic multi-persona scoring tests (Agent, Flipper, Developer, Investor)."""
from datetime import date
from territory.scoring_engine import Sig, latest_snapshot_dates, load_scoring_config, score_parcel

CFG = load_scoring_config()
AS_OF = date(2026, 11, 29)


def test_developer_persona_scores_high_on_underbuilt_teardown_upzoned_lot():
    sigs = [Sig("u1", "sb9_lot_split_estimate", "upzoning", AS_OF, "upzoning_estimate", "U1", 0.5, "apn", True, False, {})]
    parcel = {
        "lot_sqft": 10000, "area_median_lot_sqft": 6000,
        "living_sqft": 1400, "asr_impr": 80000, "asr_total": 500000,
        "area_median_asr_total": 1200000, "year_built": 1955, "unit_qty": 1,
    }
    res = score_parcel(sigs, None, CFG, AS_OF, latest_snapshot_dates(sigs, CFG), None, parcel=parcel)
    ps = res["persona_scores"]
    assert ps["developer"] >= 80
    assert ps["developer"] > ps["investor"]


def test_flipper_persona_scores_high_on_distressed_stalled_vintage_fixer():
    sigs = [
        Sig("c1", "code_violation_open", "distress", date(2026, 10, 1), "code_enforcement", "C1", 0.95, "apn", False, False, {"case_id": "C1"}),
        Sig("p1", "permit_stalled", "remodel_addition", date(2026, 6, 1), "dev_permits", "P1", 0.95, "apn", False, False,
            {"approval_id": "P1", "approval_type": "Building Permit", "expire_date": "2026-06-01", "days_past_expiry": 180}),
    ]
    parcel = {"asr_impr": 60000, "asr_total": 400000, "area_median_asr_total": 1000000, "year_built": 1960, "unit_qty": 1}
    res = score_parcel(sigs, None, CFG, AS_OF, latest_snapshot_dates(sigs, CFG), None, parcel=parcel)
    assert res["persona_scores"]["flipper"] >= 80


def test_investor_persona_scores_high_on_multifamily_str_friction():
    sigs = [Sig("s1", "stro_license_removed", "stro", date(2026, 11, 1), "stro_licenses", "L1", 0.95, "apn", False, False, {"license_id": "L1"})]
    parcel = {"unit_qty": 4, "owner_occ": "N"}
    res = score_parcel(sigs, None, CFG, AS_OF, latest_snapshot_dates(sigs, CFG), None, parcel=parcel)
    assert res["persona_scores"]["investor"] >= 65
