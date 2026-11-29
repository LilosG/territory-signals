"""Deterministic historical backtest: were past sales visible from public signals beforehand?

    python -m territory.backtest --client kaiser-team [--months 24] [--as-of YYYY-MM-DD] [--cloud]

For every arm's-length recorded sale in ``sales_history`` inside the trailing window (default 24 months)
the runner evaluates *effective* public signals on the same parcel dated 14 to 365 days BEFORE the sale,
using the exact point-in-time lifecycle rules as live scoring (``effective_signals`` as of ``sale_date - min_days``).
Transfers by death/trust/inheritance and non-sale financing/nominal deeds are excluded.
"""
from __future__ import annotations

import argparse
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence

from dateutil.relativedelta import relativedelta
from psycopg.types.json import Jsonb

from territory.config import load_client
from territory.db import connect
from territory.scoring_engine import (
    Sig, effective_signals, is_non_sale_document, latest_snapshot_dates,
    load_non_sale_types, load_scoring_config, norm_doc_type,
)

PUBLIC_SIGNALS: dict[str, set[str]] = {
    "dev_permits": {"permit_approved", "permit_stalled"},
    "stro_licenses": {"stro_license_removed", "stro_license_active"},
    "tax_default": {"tax_default"},
    "code_enforcement": {"code_violation_open", "code_violation_closed"},
    "upzoning_estimate": {"sb9_lot_split_estimate", "sb79_transit_estimate"},
}
SIGNAL_TYPE_TO_GROUP = {t: key for key, types in PUBLIC_SIGNALS.items() for t in types}

DEFAULT_MONTHS = 24
DEFAULT_MIN_DAYS = 14
DEFAULT_MAX_DAYS = 365
SOURCE_KEY = "backtest"


@dataclass(frozen=True)
class BacktestSale:
    apn: str
    sale_date: date
    doc_type: str
    is_sample: bool
    sale_price: Optional[float] = None


@dataclass(frozen=True)
class BacktestSignal:
    apn: str
    signal_date: date
    source_key: str
    signal_type: str
    signal_group: str
    is_sample: bool
    details: Optional[Mapping[str, Any]] = None


def public_group(source_key: str, signal_type: str) -> Optional[str]:
    """The public source group for a signal, or None when it is not a backtest-eligible public signal."""
    if source_key in PUBLIC_SIGNALS and signal_type in PUBLIC_SIGNALS[source_key]:
        return source_key
    return SIGNAL_TYPE_TO_GROUP.get(signal_type)


def _unique_sales(sales: Iterable[BacktestSale], transfer_types: Mapping[str, Mapping[str, str]],
                  window_start: date, window_end: date,
                  non_sale_types: Optional[Mapping[str, Mapping[str, Any]]] = None) -> list[BacktestSale]:
    seen: set[tuple[str, date, str]] = set()
    out: list[BacktestSale] = []
    transfers = {norm_doc_type(t) for t in transfer_types}
    non_sales = non_sale_types if non_sale_types is not None else load_non_sale_types()
    for sale in sales:
        if not (window_start <= sale.sale_date <= window_end):
            continue
        nd = norm_doc_type(sale.doc_type)
        if nd in transfers:
            continue
        if is_non_sale_document(nd, sale.sale_price, non_sales):
            continue
        key = (sale.apn, sale.sale_date, nd)
        if key in seen:
            continue
        seen.add(key)
        out.append(sale)
    return sorted(out, key=lambda s: (s.sale_date, s.apn, norm_doc_type(s.doc_type)))


def compute_backtest(sales: Sequence[BacktestSale], signals: Sequence[BacktestSignal],
                     window_start: date, window_end: date,
                     transfer_types: Optional[Mapping[str, Mapping[str, str]]] = None,
                     min_days: int = DEFAULT_MIN_DAYS, max_days: int = DEFAULT_MAX_DAYS,
                     cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Pure, deterministic backtest applying point-in-time signal lifecycle rules."""
    cfg = cfg or load_scoring_config()
    transfers = transfer_types if transfer_types is not None else cfg["transfer_types"]
    non_sales = cfg.get("non_sale_types") or load_non_sale_types()
    unique = _unique_sales(sales, transfers, window_start, window_end, non_sales)

    # Track all arm's-length sale dates per parcel so signals from an earlier sale epoch do not bleed forward.
    all_sale_dates: dict[str, list[date]] = defaultdict(list)
    t_set = {norm_doc_type(t) for t in transfers}
    for s in sales:
        if norm_doc_type(s.doc_type) not in t_set and not is_non_sale_document(s.doc_type, s.sale_price, non_sales):
            all_sale_dates[s.apn].append(s.sale_date)
    for apn in all_sale_dates:
        all_sale_dates[apn].sort()

    permit_groups = cfg["signals"]["permit_approved"]["by_group"]
    zero_weight_permit_groups = {g for g, spec in permit_groups.items() if float(spec.get("weight", 0)) <= 0}

    by_apn: dict[str, list[Sig]] = defaultdict(list)
    all_sigs: list[Sig] = []
    for idx, sig in enumerate(signals):
        if not public_group(sig.source_key, sig.signal_type):
            continue
        s_obj = Sig(
            id=f"bt-{idx}", type=sig.signal_type, group=sig.signal_group, date=sig.signal_date,
            source_key=sig.source_key, source_record_id=f"bt-{idx}", confidence=1.0,
            match_method="apn", is_estimate=False, is_sample=sig.is_sample,
            details=dict(sig.details or {}),
        )
        by_apn[sig.apn].append(s_obj)
        all_sigs.append(s_obj)

    flagged = 0
    days_early: list[int] = []
    breakdown: Counter[str] = Counter()
    sample_used = any(s.is_sample for s in unique)
    for sale in unique:
        cutoff = sale.sale_date - timedelta(days=min_days)
        prior_sales = [d for d in all_sale_dates.get(sale.apn, ()) if d < sale.sale_date]
        prev_sale = prior_sales[-1] if prior_sales else None
        parcel_sigs = by_apn.get(sale.apn, ())
        if not parcel_sigs:
            sample_used = sample_used or sale.is_sample
            continue
        snap = latest_snapshot_dates(all_sigs, cfg, as_of=cutoff)
        eff = effective_signals(parcel_sigs, cfg, snap, as_of=cutoff, last_sale_date=prev_sale)
        qualifying = [
            s for s in eff
            if s.date is not None
            and min_days <= (sale.sale_date - s.date).days <= max_days
            and not (s.type == "permit_approved" and s.group in zero_weight_permit_groups)
        ]
        if not qualifying:
            sample_used = sample_used or sale.is_sample
            continue
        flagged += 1
        days_early.append(min((sale.sale_date - s.date).days for s in qualifying if s.date is not None))
        groups = sorted({public_group(s.source_key, s.type) for s in qualifying} - {None})
        for group in groups:
            breakdown[str(group)] += 1
        sample_used = sample_used or sale.is_sample or any(s.is_sample for s in qualifying)

    total = len(unique)
    return {
        "window_start": window_start,
        "window_end": window_end,
        "min_days": min_days,
        "max_days": max_days,
        "total_sales_evaluated": total,
        "flagged_before_sale_count": flagged,
        "capture_rate_pct": round(flagged * 100.0 / total, 1) if total else 0.0,
        "median_days_early": float(statistics.median(days_early)) if days_early else None,
        "avg_days_early": round(sum(days_early) / len(days_early), 1) if days_early else None,
        "breakdown_by_signal_group": dict(sorted(breakdown.items())),
        "is_sample": bool(sample_used),
    }


def load_sales(conn, window_start: date, window_end: date) -> list[BacktestSale]:
    return [BacktestSale(r[0], r[1], r[2] or "", bool(r[3]), float(r[4]) if r[4] is not None else None)
            for r in conn.execute(
                "select apn, sale_date, doc_type, is_sample, sale_price from sales_history "
                "where sale_date is not null and sale_date >= %s and sale_date <= %s",
                (window_start, window_end))]


def load_public_signals(conn, window_start: date, window_end: date,
                        min_days: int, max_days: int) -> list[BacktestSignal]:
    """Live public signals that could precede or supersede a signal before a sale in the window."""
    return [BacktestSignal(r[0], r[1], r[2], r[3], r[4], bool(r[5]), r[6] or {}) for r in conn.execute(
        "select apn, signal_date, source_key, signal_type, signal_group, is_sample, details from signals "
        "where superseded_by is null and signal_date is not null "
        "and signal_date >= %s and signal_date <= %s and source_key = any(%s)",
        (window_start - relativedelta(days=max_days), window_end,
         list(PUBLIC_SIGNALS)))]


def run_backtest(conn, client, as_of: Optional[date] = None, months: int = DEFAULT_MONTHS,
                 min_days: int = DEFAULT_MIN_DAYS, max_days: int = DEFAULT_MAX_DAYS,
                 write: bool = True) -> dict[str, Any]:
    as_of = as_of or date.today()
    window_start = as_of - relativedelta(months=months)
    cfg = load_scoring_config()
    sales = load_sales(conn, window_start, as_of)
    signals = load_public_signals(conn, window_start, as_of, min_days, max_days)
    result = compute_backtest(sales, signals, window_start, as_of, cfg["transfer_types"],
                              min_days, max_days, cfg=cfg)
    result.update({"client_id": client.client_id, "months": months,
                   "computed_at": datetime.now(timezone.utc)})
    if write:
        conn.execute(
            "insert into backtest_runs (client_id, window_start, window_end, months, min_days, max_days, "
            "total_sales_evaluated, flagged_before_sale_count, capture_rate_pct, median_days_early, "
            "avg_days_early, breakdown_by_signal_group, is_sample, computed_at) "
            "values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (result["client_id"], result["window_start"], result["window_end"], months, min_days, max_days,
             result["total_sales_evaluated"], result["flagged_before_sale_count"], result["capture_rate_pct"],
             result["median_days_early"], result["avg_days_early"], Jsonb(result["breakdown_by_signal_group"]),
             result["is_sample"], result["computed_at"]))
        conn.commit()
    return result


def _summary(r: Mapping[str, Any]) -> str:
    med = r["median_days_early"]
    return (f"backtest {r['window_start']} to {r['window_end']}: {r['flagged_before_sale_count']} of "
            f"{r['total_sales_evaluated']} sales flagged before sale "
            f"({r['capture_rate_pct']}% capture, median {med if med is not None else '-'} days early); "
            f"sample={r['is_sample']}; by source {r['breakdown_by_signal_group']}")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="territory.backtest")
    ap.add_argument("--client", required=True)
    ap.add_argument("--cloud", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--as-of", type=date.fromisoformat, default=None, help="default: today")
    ap.add_argument("--months", type=int, default=DEFAULT_MONTHS, help="trailing window (default 24)")
    ap.add_argument("--min-days", type=int, default=DEFAULT_MIN_DAYS)
    ap.add_argument("--max-days", type=int, default=DEFAULT_MAX_DAYS)
    args = ap.parse_args(argv)
    client = load_client(args.client)
    with connect() as conn:
        result = run_backtest(conn, client, args.as_of, args.months, args.min_days, args.max_days)
    print(_summary(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
