"""Signal lifecycle supersession & ATTOM non-conveyance tests."""
from datetime import date
from territory.owner_data.attom import parse_owner, parse_recorder_documents, parse_sale_records
from territory.scoring_engine import Owner, Sig, effective_signals, latest_snapshot_dates, load_scoring_config, score_parcel

CFG = load_scoring_config()
AS_OF = date(2026, 11, 28)


def _sig(sid, stype, sdate, group="remodel_addition", details=None):
    d = dict(details or {})
    if stype.startswith("permit"):
        d.setdefault("approval_type", "Building Permit")
    return Sig(sid, stype, group, sdate, "dev_permits", sid, 1.0, "apn", False, False, d)


def test_newer_or_active_permit_supersedes_stalled_permit_on_ocean_front_walk():
    """Exact 3671 Ocean Front Walk scenario: PMT-3330325 expired Jan 14 2026, while PMT-3376116 was approved May 27 2026."""
    sigs = [
        _sig("PMT-3330325-app", "permit_approved", date(2025, 1, 14), "remodel_addition",
             {"approval_id": "PMT-3330325", "expire_date": "2026-01-14"}),
        _sig("PMT-3330325-stl", "permit_stalled", date(2026, 1, 14), "remodel_addition",
             {"approval_id": "PMT-3330325", "expire_date": "2026-01-14", "days_past_expiry": 318}),
        _sig("PMT-3376116-app", "permit_approved", date(2026, 5, 27), "remodel_addition",
             {"approval_id": "PMT-3376116", "expire_date": "2027-04-06"}),
    ]
    snap = latest_snapshot_dates(sigs, CFG)
    res = score_parcel(sigs, None, CFG, AS_OF, snap, None)
    keys = {c["key"] for c in res["components"]}
    assert "permit_stalled" not in keys
    assert "permit_approved:remodel_addition" in keys
    assert "stalled_project" not in res["recipe_matches"]


def test_single_stalled_permit_never_double_scores_its_own_approval():
    sigs = [
        _sig("P1-app", "permit_approved", date(2025, 1, 10), "adu", {"approval_id": "P1", "expire_date": "2026-01-10"}),
        _sig("P1-stl", "permit_stalled", date(2026, 1, 10), "adu", {"approval_id": "P1", "expire_date": "2026-01-10", "days_past_expiry": 322}),
    ]
    snap = latest_snapshot_dates(sigs, CFG)
    res = score_parcel(sigs, None, CFG, AS_OF, snap, None)
    keys = {c["key"] for c in res["components"]}
    assert keys == {"permit_stalled"}
    assert "stalled_project" in res["recipe_matches"]


def test_active_stro_supersedes_older_stro_removal_and_closed_case_supersedes_open():
    sigs = [
        Sig("s1", "stro_license_removed", "stro", date(2026, 8, 1), "stro_licenses", "L1", 1.0, "apn", False, False, {"license_id": "L1"}),
        Sig("s2", "stro_license_active", "stro", date(2026, 11, 21), "stro_licenses", "L2", 1.0, "apn", False, False, {"license_id": "L2", "tier": "2"}),
        Sig("c1", "code_violation_open", "distress", date(2026, 5, 1), "code_enforcement", "C99", 1.0, "apn", False, False, {"case_id": "C99"}),
        Sig("c2", "code_violation_closed", "pre_sale_prep", date(2026, 10, 1), "code_enforcement", "C99", 1.0, "apn", False, False, {"case_id": "C99"}),
    ]
    snap = latest_snapshot_dates(sigs, CFG)
    eff = effective_signals(sigs, CFG, snap, as_of=AS_OF)
    assert {s.type for s in eff} == {"stro_license_active", "code_violation_closed"}


def test_prior_owner_signals_before_arms_length_sale_are_retired():
    sigs = [
        _sig("OLD-STL", "permit_stalled", date(2020, 6, 1), "remodel_addition", {"approval_id": "OLD", "expire_date": "2020-06-01", "days_past_expiry": 900}),
        Sig("SB9", "sb9_lot_split_estimate", "upzoning", date(2026, 11, 18), "upzoning_estimate", "U1", 1.0, "apn", True, False, {}),
    ]
    snap = latest_snapshot_dates(sigs, CFG)
    eff = effective_signals(sigs, CFG, snap, as_of=AS_OF, last_arm_length_sale=date(2021, 3, 22))
    assert [s.type for s in eff] == ["sb9_lot_split_estimate"]


def test_attom_refinances_excluded_and_trust_quitclaim_classified():
    prof = {"property": [{"address": {"line1": "100 COAST BLVD", "line2": "LA JOLLA, CA 92037", "countrySubd": "CA"},
                          "owner": {"owner1": {"fullname": "HAMMOND FAMILY TRUST"}, "absenteeOwnerStatus": "O"},
                          "avm": {"amount": {"value": 2500000}}}]}
    hist = {"property": [{"saleHistory": [
        {"saleTransDate": "2025-06-01", "amount": {"saleTransType": "Stand Alone Finance", "saleDocType": "MORTGAGE", "deedType": "TR"}},
        {"saleTransDate": "2020-09-17", "buyerName": "HAMMOND FAMILY TRUST,", "amount": {"saleTransType": "Nominal/Quit Claim", "saleDocType": "DEED", "deedType": "QC"}},
        {"saleTransDate": "1998-04-10", "amount": {"saleTransType": "Resale", "saleDocType": "DEED", "deedType": "GD", "saleAmt": 650000}},
    ]}]}
    docs = parse_recorder_documents("3506320100", hist)
    assert [(d.doc_type, d.is_transfer) for d in docs] == [("Trust Transfer Deed", True), ("Resale", False)]
    sales = parse_sale_records("3506320100", hist)
    assert len(sales) == 2 and all("Finance" not in s.doc_type for s in sales)
    own = parse_owner("3506320100", prof, hist, as_of=AS_OF)
    assert own.last_sale_date == date(2020, 9, 17) and own.last_sale_price is None  # refinance excluded; trust transfer wins
