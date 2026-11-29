"""Scoring step: python -m territory.score --client kaiser-team [--as-of YYYY-MM-DD]

Reads residential parcels, live signals (superseded_by is null), the latest owners row and
sales_history; applies suppression; writes ONE scores row per scored parcel per run
(append-only history). Deterministic: no AI, no randomness. See config/scoring.yaml.

    python -m territory.score --client kaiser-team --profile-land-use
writes sources/reports/land_use_profile.csv (distinct parcels.land_use values) and exits.
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from dateutil.relativedelta import relativedelta
from psycopg.types.json import Jsonb

from territory.config import load_client
from territory.db import connect, refresh_dashboard_aggregates
from territory.reports import REPORT_DIR
from territory.scoring_engine import (
    Owner, Sig, is_non_sale_document, latest_snapshot_dates, load_non_sale_types, load_scoring_config, norm_doc_type, percentile, resolve_tenure, score_parcel,
)

BATCH = 2000
FIRE_DATA = "fire_zones"


# ---------------------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------------------
def load_residential(conn, cfg) -> list[tuple[str, str | None, str | None, float | None]]:
    """(apn, planning_area, land_use, lot_sqft) of every parcel with a residential land-use code."""
    return [(a, pa, lu, float(lot) if lot is not None else None) for a, pa, lu, lot in conn.execute(
        "select apn, planning_area, land_use, lot_sqft from parcels where land_use = any(%s) order by apn",
        (cfg["residential_codes"],))]


def load_assessor_facts(conn, apns: list[str]) -> dict[str, dict[str, Any]]:
    """Official SanGIS County Assessor structural & value fields per parcel."""
    has_col = conn.execute(
        "select count(*) from information_schema.columns where table_schema='public' "
        "and table_name='parcels' and column_name='asr_total'"
    ).fetchone()[0]
    if not has_col:
        return {}
    rows = conn.execute(
        "select apn, asr_land, asr_impr, asr_total, owner_occ, living_sqft, unit_qty, "
        "year_built, last_recorded_doc_date, par_view from parcels where apn = any(%s)",
        (apns,),
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        out[r[0]] = {
            "asr_land": float(r[1]) if r[1] is not None else None,
            "asr_impr": float(r[2]) if r[2] is not None else None,
            "asr_total": float(r[3]) if r[3] is not None else None,
            "owner_occ": r[4],
            "living_sqft": float(r[5]) if r[5] is not None else None,
            "unit_qty": int(r[6]) if r[6] is not None else None,
            "year_built": int(r[7]) if r[7] is not None else None,
            "last_recorded_doc_date": r[8],
            "par_view": r[9],
        }
    return out


def area_median_lots(parcels) -> dict[str, float]:
    """Median lot_sqft of the residential parcels (lot_sqft known) in each planning area."""
    by: dict[str, list[float]] = defaultdict(list)
    for _a, area, _lu, lot in parcels:
        if area is not None and lot:
            by[area].append(lot)
    return {a: percentile(v, 50) for a, v in sorted(by.items())}


def load_owners(conn, apns: list[str]) -> dict[str, Owner]:
    """Latest owners row per parcel (latest as_of; ATTOM beats sample on a tie)."""
    out: dict[str, Owner] = {}
    rows = conn.execute(
        "select distinct on (apn) apn, last_sale_date, owner_occupied, absentee, out_of_state, "
        "mortgage_open, est_equity, is_sample, provider, as_of from owners where apn = any(%s) "
        "order by apn, as_of desc, (provider = 'attom') desc, created_at desc", (apns,)).fetchall()
    for r in rows:
        out[r[0]] = Owner(r[1], r[2], r[3], r[4], r[5], float(r[6]) if r[6] is not None else None,
                          r[7], r[8], r[9])
    return out


def load_sales(conn, apns: list[str], non_sale_types=None) -> dict[str, list[tuple[date | None, str | None]]]:
    """apn -> [(sale_date, doc_type)] from sales_history (excluding financing/nominal non-sales)."""
    non_sales = non_sale_types if non_sale_types is not None else load_non_sale_types()
    out: dict[str, list] = defaultdict(list)
    for apn, d, t, price in conn.execute(
            "select apn, sale_date, doc_type, sale_price from sales_history where apn = any(%s)", (apns,)):
        if is_non_sale_document(t, float(price) if price is not None else None, non_sales):
            continue
        out[apn].append((d, t))
    return out


def latest_arm_length_sales(sales: Mapping[str, Sequence[tuple[date | None, str | None]]],
                            owners: Mapping[str, Owner],
                            as_of: date,
                            transfer_types: Mapping[str, Any]) -> dict[str, date]:
    """Latest arm's-length sale date (<= as_of) per parcel for retiring prior-owner dynamic signals."""
    transfers = {norm_doc_type(t) for t in transfer_types}
    out: dict[str, date] = {}
    for apn, rows in sales.items():
        dates = [d for d, t in rows if d is not None and d <= as_of and norm_doc_type(t) not in transfers]
        if dates:
            out[apn] = max(dates)
    for apn, o in owners.items():
        if o is not None and not o.is_sample and o.transfer_date is None and o.last_sale_date is not None and o.last_sale_date <= as_of:
            if apn not in out or o.last_sale_date > out[apn]:
                out[apn] = o.last_sale_date
    return out


def load_portfolios(conn, apns: list[str]) -> dict[str, tuple[str, str, int, bool]]:
    """apn -> (portfolio_key, entity_type, territory_parcel_count, is_sample) from the latest portfolio recompute.
    An older database without the Phase 5L table simply has no portfolio modifier."""
    if conn.execute("select to_regclass('public.parcel_portfolios')").fetchone()[0] is None:
        return {}
    rows = conn.execute(
        "select distinct on (apn) apn, portfolio_key, entity_type, territory_parcel_count, is_sample "
        "from parcel_portfolios where apn = any(%s) "
        "order by apn, computed_at desc, created_at desc", (apns,)).fetchall()
    return {r[0]: (r[1], r[2], int(r[3]), bool(r[4])) for r in rows}


NORM_DOC_TYPE_SQL = "lower(regexp_replace(btrim(coalesce(doc_type, '')), '\\s+', ' ', 'g'))"


def load_suppressed(conn, apns: list[str], as_of: date, months: int,
                    transfer_types=(), non_sale_types=None) -> dict[str, str]:
    """apn -> reason. Recent arm's-length sale (sales_history) or an active suppressions row.
    Transfers by death/trust/inheritance and non-sale financing/nominal deeds never suppress."""
    non_sales = non_sale_types if non_sale_types is not None else load_non_sale_types()
    transfers = {norm_doc_type(t) for t in transfer_types}
    cutoff = as_of - relativedelta(months=months)
    out: dict[str, str] = {}
    for apn, doc_type, price in conn.execute(
            "select apn, doc_type, sale_price from sales_history where apn = any(%s) and sale_date >= %s "
            "and sale_date <= %s",
            (apns, cutoff, as_of)):
        if norm_doc_type(doc_type) in transfers:
            continue
        if is_non_sale_document(doc_type, float(price) if price is not None else None, non_sales):
            continue
        out[apn] = f"sale within {months} months"
    for apn, reason in conn.execute(
            "select apn, reason from suppressions where apn = any(%s) "
            "and (until_date is null or until_date >= %s)", (apns, as_of)):
        out[apn] = f"suppression: {reason}"
    return out


def load_ai_permit_intents(conn) -> dict[str, dict[str, Any]]:
    """Latest validated non-sample OpenRouter permit_intent extraction per approval_id."""
    if conn.execute("select to_regclass('public.ai_outputs')").fetchone()[0] is None:
        return {}
    rows = conn.execute(
        "select distinct on (subject_id) subject_id, output "
        "from ai_outputs "
        "where task = 'permit_intent' and uses_sample = false and output ->> 'intent' is not null "
        "order by subject_id, created_at desc"
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for sid, payload in rows:
        if isinstance(payload, dict) and payload.get("intent"):
            out[str(sid)] = payload
    return out


def apply_ai_permit_intent(sig: Sig, ai_map: Mapping[str, Mapping[str, Any]]) -> Sig:
    """Refine a permit_approved signal group using validated OpenRouter AI text extraction."""
    if sig.type != "permit_approved":
        return sig
    aid = str((sig.details or {}).get("approval_id") or sig.source_record_id or "")
    ai = ai_map.get(aid)
    if not ai:
        return sig
    intent = str(ai.get("intent") or "")
    try:
        conf = float(ai.get("confidence") or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    new_group = sig.group
    if intent == "prep_to_sell" and conf >= 0.75 and sig.group in ("remodel_addition", "maintenance", "other"):
        new_group = "pre_sale_prep"
    elif intent == "investment_or_redevelopment" and conf >= 0.75 and sig.group in ("maintenance", "other"):
        new_group = "remodel_addition"
    elif intent == "maintenance" and conf >= 0.85 and sig.group == "pre_sale_prep":
        new_group = "maintenance"
    new_details = dict(sig.details or {})
    new_details["ai_intent"] = intent
    new_details["ai_confidence"] = round(conf, 3)
    if ai.get("quote"):
        new_details["ai_quote"] = str(ai["quote"])
    if new_group != sig.group:
        new_details["ai_reclassified_from"] = sig.group
    return replace(sig, group=new_group, details=new_details)


def load_signals(conn, apns: list[str], types: list[str]) -> dict[str, list[Sig]]:
    by_apn: dict[str, list[Sig]] = defaultdict(list)
    for r in conn.execute(
            "select id, apn, signal_type, signal_group, signal_date, source_key, source_record_id, "
            "confidence, match_method, is_estimate, is_sample, details from signals "
            "where superseded_by is null and signal_type = any(%s) and apn = any(%s)", (types, apns)):
        by_apn[r[1]].append(Sig(str(r[0]), r[2], r[3], r[4], r[5], r[6], float(r[7]), r[8],
                                r[9], r[10], r[11] or {}))
    return by_apn


def load_snapshot_dates(conn, cfg, as_of: date | None = None) -> dict[str, date]:
    snaps = [t for t, c in cfg["signals"].items() if c.get("snapshot")]
    if as_of is not None:
        return {t: d for t, d in conn.execute(
            "select signal_type, max(signal_date) from signals where superseded_by is null "
            "and signal_date <= %s and signal_type = any(%s) group by 1", (as_of, snaps)) if d is not None}
    return {t: d for t, d in conn.execute(
        "select signal_type, max(signal_date) from signals where superseded_by is null "
        "and signal_type = any(%s) group by 1", (snaps,)) if d is not None}


def loaded_data(conn) -> list[str]:
    n = conn.execute("select count(*) from signals where signal_type='fire_hazard_zone' "
                     "and superseded_by is null").fetchone()[0]
    return [FIRE_DATA] if n else []


# ---------------------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------------------
def run_score(conn, cfg: Mapping[str, Any], as_of: date, scored_at: datetime | None = None,
              report_dir: Path | None = None) -> dict[str, Any]:
    scored_at = scored_at or datetime.now(timezone.utc)
    parcels = load_residential(conn, cfg)
    apns = [p[0] for p in parcels]
    owners = load_owners(conn, apns)
    # Ownership rule: a transfer by death, trust or inheritance restarts the current owner's tenure.
    non_sales = cfg.get("non_sale_types") or load_non_sale_types()
    sales = load_sales(conn, apns, non_sales)
    owners = {a: resolve_tenure(o, sales.get(a, []), cfg["transfer_types"]) for a, o in owners.items()}
    arm_sales = latest_arm_length_sales(sales, owners, as_of, cfg["transfer_types"])
    portfolios = load_portfolios(conn, apns)
    owners = {a: (replace(o, portfolio_key=p[0], portfolio_entity_type=p[1],
                          portfolio_parcel_count=p[2], portfolio_is_sample=p[3])
                  if (p := portfolios.get(a)) else o)
              for a, o in owners.items()}
    suppressed = load_suppressed(conn, apns, as_of, cfg["suppression"]["recent_sale_months"],
                                 cfg["transfer_types"], non_sales)
    ai_intents = load_ai_permit_intents(conn)
    sigs = load_signals(conn, apns, list(cfg["signals"]))
    if ai_intents:
        sigs = {apn: [apply_ai_permit_intent(s, ai_intents) for s in slist] for apn, slist in sigs.items()}
    snap = load_snapshot_dates(conn, cfg, as_of=as_of)
    data = loaded_data(conn)
    cutoff = percentile([o.est_equity for o in owners.values() if o.est_equity is not None],
                        cfg["owner_modifiers"]["est_equity_top_quartile"]["percentile"])
    medians = area_median_lots(parcels)
    assessor = load_assessor_facts(conn, apns)
    asr_by_area: dict[str, list[float]] = defaultdict(list)
    for _a, area, _lu, _lot in parcels:
        v = (assessor.get(_a) or {}).get("asr_total")
        if area is not None and v and v > 0:
            asr_by_area[area].append(v)
    area_asr_medians = {a: percentile(vs, 50) for a, vs in asr_by_area.items()}
    rows, area_of = [], {}
    summary: dict[str, Any] = {
        "model_version": cfg["model_version"], "as_of": str(as_of), "residential_parcels": len(parcels),
        "suppressed": Counter(), "scored": 0, "equity_cutoff": cutoff, "loaded_data": data, "area_median_lot_sqft": medians,
        "portfolio_multi_parcels": sum(1 for p in portfolios.values() if p[2] >= 2),
        "non_residential_parcels": conn.execute("select count(*) from parcels").fetchone()[0] - len(parcels)}
    for apn, area, _land_use, lot in parcels:
        if apn in suppressed:
            summary["suppressed"][suppressed[apn].split(":")[0]] += 1
            continue
        r = score_parcel(sigs.get(apn, []), owners.get(apn), cfg, as_of, snap, cutoff, data,
                        {**(assessor.get(apn) or {}), "lot_sqft": lot, "area_median_lot_sqft": medians.get(area), "area_median_asr_total": area_asr_medians.get(area)},
                        last_arm_length_sale=arm_sales.get(apn))
        area_of[apn] = area
        rows.append((apn, r["score"], Jsonb(r["components"]), r["reason_text"], r["recipe_matches"],
                     r["model_version"], scored_at, r["uses_sample_data"], r["primary_recipe"],
                     Jsonb(r["persona_scores"])))
    with conn.cursor() as cur:
        for i in range(0, len(rows), BATCH):
            cur.executemany(
                "insert into scores (apn, score, components, reason_text, recipe_matches, model_version, "
                "scored_at, uses_sample_data, primary_recipe, persona_scores) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", rows[i:i + BATCH])
    conn.commit()
    summary["scored"] = len(rows)
    summary["scored_at"] = scored_at
    if report_dir is not None:
        write_scoring_report(summary, cfg, report_dir)
    return summary


def write_scoring_report(summary: Mapping[str, Any], cfg: Mapping[str, Any], report_dir: Path) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    ratio = next((c["gte"] for c in _walk(cfg["recipes"]["builder_bait"]["when"]) if c.get("parcel")), None)
    lines = [f"# Scoring report", "", f"Model {summary['model_version']}, as of {summary['as_of']}.", "",
             f"- residential parcels: {summary['residential_parcels']}; scored: {summary['scored']}; "
             f"non-residential (not scored): {summary['non_residential_parcels']}",
             f"- suppressed: {dict(summary['suppressed'])}",
             f"- fire-zone data loaded: {bool(summary['loaded_data'])}",
             f"- est_equity top-quartile cutoff (territory 75th percentile): {summary['equity_cutoff']}", "",
             "## builder_bait lot-size medians",
             "", f"Median lot_sqft of residential parcels with a known lot size, per planning area. builder_bait requires "
             f"lot_sqft >= {ratio} x the median of the parcel's planning area.", "",
             "| Planning area | Median lot_sqft | Threshold (lot_sqft >=) |", "|---|---|---|"]
    for a, m in summary["area_median_lot_sqft"].items():
        lines.append(f"| {a} | {m:.1f} | {m * ratio:.1f} |")
    path = report_dir / "scoring_report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _walk(cond):
    yield cond
    for k in ("all", "any"):
        for c in cond.get(k, ()):
            yield from _walk(c)


# ---------------------------------------------------------------------------------------
# land-use profile
# ---------------------------------------------------------------------------------------
def _unit_evidence(parcels_csv: Path | None, apns: set[str]) -> dict[str, dict]:
    """Per land-use code: unit-count evidence (UNITQTY) from the assessor file, if it is on disk,
    limited to parcels in the territory."""
    if parcels_csv is None or not Path(parcels_csv).exists():
        return {}
    import pandas as pd

    df = pd.read_csv(parcels_csv, dtype=str, usecols=["APN", "ASR_LANDUSE", "UNITQTY"])
    df = df[df.APN.isin(apns)].copy()
    df["u"] = pd.to_numeric(df.UNITQTY, errors="coerce")
    out = {}
    for code, g in df.groupby("ASR_LANDUSE"):
        u = g["u"].dropna()
        out[str(code)] = {"med": u.median() if len(u) else "", "min": u.min() if len(u) else "",
                          "max": u.max() if len(u) else ""}
    return out


def latest_parcels_csv() -> Path | None:
    from territory.net import DATA_DIR

    files = sorted((DATA_DIR / "raw" / "parcels").glob("*/Parcels.csv"))
    return files[-1] if files else None


def write_land_use_profile(conn, cfg, report_dir: Path | None = None, parcels_csv: Path | None = None) -> Path:
    """sources/reports/land_use_profile.csv: every distinct parcels.land_use in the territory."""
    codes = set(cfg["residential_codes"])
    areas = sorted(r[0] for r in conn.execute(
        "select distinct planning_area from parcels where planning_area is not null"))
    rows = conn.execute(
        "select coalesce(land_use,'(blank)'), count(*), "
        "count(*) filter (where zoning like 'RS%%'), count(*) filter (where zoning like 'RM%%'), "
        "count(*) filter (where zoning like 'C%%'), count(*) filter (where zoning is null), "
        "percentile_cont(0.5) within group (order by lot_sqft) from parcels group by 1 "
        "order by 2 desc, 1").fetchall()
    per_area = defaultdict(dict)
    for lu, area, n in conn.execute(
            "select coalesce(land_use,'(blank)'), planning_area, count(*) from parcels group by 1,2"):
        per_area[lu][area] = n
    all_apns = {r[0] for r in conn.execute("select apn from parcels")}
    units = _unit_evidence(parcels_csv if parcels_csv is not None else latest_parcels_csv(), all_apns)
    d = report_dir or REPORT_DIR
    d.mkdir(parents=True, exist_ok=True)
    path = d / "land_use_profile.csv"
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["land_use", "parcels", *[f"parcels_{a.lower().replace(' ', '_')}" for a in areas],
                    "zoned_rs", "zoned_rm", "zoned_commercial", "no_zoning", "median_lot_sqft",
                    "units_median", "units_min", "units_max", "scored_as_residential", "note"])
        for lu, n, rs, rm, com, nz, med_lot in rows:
            u = units.get(lu, {})
            note = cfg["residential_land_use"].get(lu, "") if lu in codes else ""
            w.writerow([lu, n, *[per_area[lu].get(a, 0) for a in areas], rs, rm, com, nz,
                        round(float(med_lot), 0) if med_lot is not None else "",
                        u.get("med", ""), u.get("min", ""), u.get("max", ""),
                        "yes" if lu in codes else "no", note])
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="territory.score")
    ap.add_argument("--client", required=True)
    ap.add_argument("--as-of", type=date.fromisoformat, default=None, help="default: today")
    ap.add_argument("--profile-land-use", action="store_true")
    args = ap.parse_args(argv)
    load_client(args.client)
    cfg = load_scoring_config()
    with connect() as conn:
        if args.profile_land_use:
            print(write_land_use_profile(conn, cfg))
            return 0
        s = run_score(conn, cfg, args.as_of or date.today(), report_dir=REPORT_DIR)
    refresh_dashboard_aggregates()
    print(f"model {s['model_version']} as of {s['as_of']}: scored {s['scored']} of "
          f"{s['residential_parcels']} residential parcels ({s['non_residential_parcels']} non-residential "
          f"not scored); suppressed {dict(s['suppressed'])}; fire data loaded: {bool(s['loaded_data'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
