"""Deterministic scoring engine: pure functions, no database, no AI, no clock.

Everything here is computed from the inputs passed in (signals, the owner row, the
as-of date and config/scoring.yaml), so the same inputs always give the same output.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import yaml
from dateutil.relativedelta import relativedelta

SCORING_PATH = Path(__file__).resolve().parents[2] / "config" / "scoring.yaml"
LABELS_PATH = Path(__file__).resolve().parents[2] / "config" / "permit_labels.yaml"
TRANSFER_TYPES_PATH = Path(__file__).resolve().parents[2] / "config" / "transfer_types.yaml"
RECORDER_SIGNALS_PATH = TRANSFER_TYPES_PATH
SAMPLE_LABEL = "(sample data)"
ESTIMATE_LABEL = "(estimated)"
SAMPLE_ESTIMATE_LABEL = "(sample data, estimated)"


# ---------------------------------------------------------------------------------------
# inputs
# ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Sig:
    id: str
    type: str
    group: str
    date: Optional[date]
    source_key: str
    source_record_id: str
    confidence: float
    match_method: str
    is_estimate: bool = False
    is_sample: bool = False
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Owner:
    last_sale_date: Optional[date] = None
    owner_occupied: Optional[bool] = None
    absentee: Optional[bool] = None
    out_of_state: Optional[bool] = None
    mortgage_open: Optional[bool] = None
    est_equity: Optional[float] = None
    is_sample: bool = False
    provider: str = "sample"
    as_of: Optional[date] = None
    # Set by resolve_tenure() when the latest record is a transfer by death, trust or inheritance.
    # last_sale_date is then the transfer date: the CURRENT owner's tenure starts there.
    transfer_date: Optional[date] = None
    transfer_kind: Optional[str] = None
    prior_owner_years: Optional[int] = None
    # Set by the scorer from the parcel_portfolios table (deterministic entity/portfolio clustering).
    portfolio_parcel_count: Optional[int] = None
    portfolio_entity_type: Optional[str] = None
    portfolio_key: Optional[str] = None
    portfolio_is_sample: bool = False


def load_scoring_config(path: str | Path | None = None) -> dict[str, Any]:
    cfg = yaml.safe_load(Path(path or SCORING_PATH).read_text(encoding="utf-8"))
    for key in ("model_version", "residential_land_use", "signals", "owner_modifiers",
                "stacking", "recipes", "suppression", "reason_text"):
        if key not in cfg:
            raise ValueError(f"scoring config is missing '{key}'")
    cfg["residential_codes"] = [str(c) for c in cfg["residential_land_use"]]
    cfg["permit_labels"] = load_permit_labels()
    cfg["transfer_types"] = load_transfer_types()
    cfg["recorder_signals"] = load_recorder_signals()
    return cfg


class MissingPermitLabel(KeyError):
    """A permit type used in a signal has no plain-English label in config/permit_labels.yaml."""


def load_permit_labels(path: str | Path | None = None) -> dict[str, str]:
    return yaml.safe_load(Path(path or LABELS_PATH).read_text(encoding="utf-8"))["labels"]


def norm_doc_type(v: Any) -> str:
    return " ".join(str(v or "").lower().split())


def load_transfer_types(path: str | Path | None = None) -> dict[str, dict[str, str]]:
    """doc_type (normalized) -> {kind, label} for transfers by death, trust or inheritance."""
    raw = yaml.safe_load(Path(path or TRANSFER_TYPES_PATH).read_text(encoding="utf-8"))["transfer_types"]
    return {norm_doc_type(k): dict(v) for k, v in raw.items()}


def load_recorder_signals(path: str | Path | None = None) -> dict[str, dict[str, str]]:
    """doc_type or ATTOM documentTypeCode (normalized) -> {signal, kind, label} for distress recordings."""
    raw = yaml.safe_load(Path(path or RECORDER_SIGNALS_PATH).read_text(encoding="utf-8"))
    return {norm_doc_type(k): dict(v) for k, v in (raw.get("recorder_signals") or {}).items()}


def load_non_sale_types(path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """doc_type (normalized) -> {kind, label, max_price} for financing, corrections and nominal deeds."""
    raw = yaml.safe_load(Path(path or TRANSFER_TYPES_PATH).read_text(encoding="utf-8"))
    max_price = float(raw.get("nominal_max_price", 1000))
    return {
        norm_doc_type(k): {**v, "max_price": max_price if v.get("kind") == "nominal" else None}
        for k, v in (raw.get("non_sale_types") or {}).items()
    }


def is_non_sale_document(doc_type: Any, amount: Optional[float] = None,
                         non_sale_types: Optional[Mapping[str, Mapping[str, Any]]] = None) -> bool:
    """True when a recorder entry is a loan/correction, or a nominal quitclaim without market consideration."""
    table = non_sale_types if non_sale_types is not None else load_non_sale_types()
    spec = table.get(norm_doc_type(doc_type))
    if spec is None:
        return False
    if spec.get("kind") == "nominal":
        limit = float(spec.get("max_price") if spec.get("max_price") is not None else 1000.0)
        return amount is None or float(amount) <= limit
    return True


def resolve_tenure(owner: Optional[Owner], sales: Sequence[tuple[Optional[date], Optional[str]]],
                   transfer_types: Mapping[str, Mapping[str, str]]) -> Optional[Owner]:
    """Ownership rule. `sales` is the parcel's sales_history as (sale_date, doc_type).

    If the latest dated record is a transfer by death, trust or inheritance (doc_type in
    transfer_types.yaml) and no later arm's-length sale is on the owners row, the current owner's
    tenure starts at that transfer date. The tenure before it is kept as prior_owner_years (whole
    years between the previous recorded sale and the transfer), never as the current owner's tenure."""
    if owner is None:
        return None
    dated = [(d, t) for d, t in sales if d is not None]
    if not dated:
        return owner
    last_date, last_type = max(dated, key=lambda x: (x[0], norm_doc_type(x[1]) in transfer_types))
    kind = transfer_types.get(norm_doc_type(last_type), {}).get("kind")
    if kind is None or (owner.last_sale_date is not None and owner.last_sale_date > last_date):
        return owner
    earlier = [d for d, _t in dated if d < last_date]
    if owner.last_sale_date is not None and owner.last_sale_date < last_date:
        earlier.append(owner.last_sale_date)
    prior = relativedelta(last_date, max(earlier)).years if earlier else None
    return replace(owner, last_sale_date=last_date, transfer_date=last_date, transfer_kind=kind,
                   prior_owner_years=prior)


def permit_label(approval_type: Optional[str], cfg: Mapping[str, Any]) -> str:
    labels = cfg["permit_labels"]
    if approval_type not in labels:
        raise MissingPermitLabel(f"no label in permit_labels.yaml for permit type {approval_type!r}")
    return labels[approval_type]


# ---------------------------------------------------------------------------------------
# small deterministic helpers
# ---------------------------------------------------------------------------------------
def round_half_up(x: float) -> int:
    return int(math.floor(x + 0.5))


def decay_factor(age_days: float, half_life_days: Optional[float]) -> float:
    """Exponential recency decay: 0.5 ** (age / half_life). Static signals (None) and
    future-dated signals (negative age) do not decay."""
    if half_life_days is None or age_days <= 0:
        return 1.0
    return 0.5 ** (age_days / half_life_days)


def stacking_multiplier(n_families: int, cfg: Mapping[str, Any]) -> float:
    st = cfg["stacking"]
    extra = max(0, n_families - 1)
    return 1.0 + min(float(st["cap"]), float(st["bonus_per_extra_family"]) * extra)


def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Linear-interpolation percentile (same as numpy's default)."""
    vals = sorted(values)
    if not vals:
        return None
    k = (len(vals) - 1) * pct / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def years_owned(owner: Optional[Owner], as_of: date) -> Optional[int]:
    if owner is None or owner.last_sale_date is None:
        return None
    return max(0, relativedelta(as_of, owner.last_sale_date).years)


def fmt_date(d: Optional[date | str]) -> Optional[str]:
    if d is None:
        return None
    if isinstance(d, str):
        d = date.fromisoformat(d)
    return f"{d:%b} {d.day}, {d.year}"


def norm_class(v: Any) -> str:
    return " ".join(str(v or "").lower().replace("_", " ").split())


# ---------------------------------------------------------------------------------------
# which signals count
# ---------------------------------------------------------------------------------------
def _iso_date(v: Any) -> Optional[date]:
    if isinstance(v, date):
        return v
    if isinstance(v, str) and len(v) >= 10:
        try:
            return date.fromisoformat(v[:10])
        except ValueError:
            return None
    return None


def latest_snapshot_dates(signals: Sequence[Sig], cfg: Mapping[str, Any],
                          as_of: Optional[date] = None) -> dict[str, date]:
    """Latest signal_date per snapshot signal type (<= as_of when given), over ALL live signals."""
    out: dict[str, date] = {}
    for s in signals:
        if cfg["signals"].get(s.type, {}).get("snapshot") and s.date is not None:
            if as_of is not None and s.date > as_of:
                continue
            if s.type not in out or s.date > out[s.type]:
                out[s.type] = s.date
    return out


def _parse_iso(v: Any) -> Optional[date]:
    if isinstance(v, date):
        return v
    if isinstance(v, str) and len(v) >= 10:
        try:
            return date.fromisoformat(v[:10])
        except ValueError:
            return None
    return None


def effective_signals(signals: Sequence[Sig], cfg: Mapping[str, Any],
                      snapshot_dates: Mapping[str, date],
                      as_of: Optional[date] = None,
                      last_sale_date: Optional[date] = None,
                      last_arm_length_sale: Optional[date] = None) -> list[Sig]:
    sale_epoch = last_sale_date or last_arm_length_sale
    """Signals that may score or trigger a recipe, after snapshot, epoch and lifecycle supersession."""
    candidates: list[Sig] = []
    for s in signals:
        sc = cfg["signals"].get(s.type)
        if sc is None:
            continue
        if as_of is not None and s.date is not None and not sc.get("snapshot") and s.date > as_of:
            continue
        if sc.get("snapshot") and s.date != snapshot_dates.get(s.type):
            continue
        if (sale_epoch is not None and not sc.get("snapshot")
                and s.date is not None and s.date < sale_epoch):
            continue
        if s.type == "permit_stalled" and s.group not in sc.get("groups", ()):
            continue
        candidates.append(s)

    approved_by_group: dict[str, list[tuple[Optional[date], Optional[date], str]]] = {}
    active_stro_dates: list[date] = []
    closed_cases: dict[str, Optional[date]] = {}
    for s in candidates:
        d = s.details or {}
        if s.type == "permit_approved":
            aid = str(d.get("approval_id") or s.source_record_id or "")
            exp = _parse_iso(d.get("expire_date"))
            approved_by_group.setdefault(s.group, []).append((s.date, exp, aid))
        elif s.type == "stro_license_active" and s.date is not None:
            active_stro_dates.append(s.date)
        elif s.type == "code_violation_closed":
            cid = str(d.get("case_id") or s.source_record_id or "")
            if cid:
                closed_cases[cid] = s.date

    live_stalled_ids: set[str] = set()
    kept_after_stalled: list[Sig] = []
    for s in candidates:
        if s.type == "permit_stalled":
            d = s.details or {}
            stalled_aid = str(d.get("approval_id") or s.source_record_id or "")
            stalled_dt = s.date or _parse_iso(d.get("expire_date"))
            superseded = False
            for iss_dt, exp_dt, aid in approved_by_group.get(s.group, ()):
                if aid and stalled_aid and aid == stalled_aid:
                    continue
                if stalled_dt and iss_dt and iss_dt >= stalled_dt:
                    superseded = True
                    break
                if as_of is not None and exp_dt is not None and exp_dt >= as_of and (iss_dt is None or stalled_dt is None or iss_dt <= as_of):
                    superseded = True
                    break
            if superseded:
                continue
            if stalled_aid:
                live_stalled_ids.add(stalled_aid)
        kept_after_stalled.append(s)

    out: list[Sig] = []
    for s in kept_after_stalled:
        d = s.details or {}
        if s.type == "permit_approved":
            aid = str(d.get("approval_id") or s.source_record_id or "")
            if aid and aid in live_stalled_ids:
                continue
        elif s.type == "stro_license_removed":
            if s.date is not None and any(ad >= s.date for ad in active_stro_dates):
                continue
        elif s.type == "code_violation_open":
            cid = str(d.get("case_id") or s.source_record_id or "")
            if cid and cid in closed_cases:
                c_dt = closed_cases[cid]
                if c_dt is None or s.date is None or c_dt >= s.date:
                    continue
        out.append(s)
    return out


def _weight_and_halflife(s: Sig, sc: Mapping[str, Any]) -> tuple[float, Optional[float]]:
    if "by_group" in sc:
        g = sc["by_group"].get(s.group)
        return (float(g["weight"]), g.get("half_life_days")) if g else (0.0, None)
    if "by_detail" in sc:
        raw = s.details.get(sc["by_detail"])
        table = {norm_class(k): v for k, v in sc["values"].items()}
        return float(table.get(norm_class(raw), 0)), sc.get("half_life_days")
    return float(sc["weight"]), sc.get("half_life_days")


def _signal_facts(s: Sig, cfg: Mapping[str, Any]) -> dict[str, Any]:
    d = s.details or {}
    if s.type == "tax_default":
        # signal_date is the date of the notice/list the parcel appears on; recency decays from it.
        return {"tax_defaulted_on": d.get("tax_defaulted_on"), "notice": d.get("list"),
                "notice_date": str(s.date) if s.date else None}
    if s.type in ("code_violation_open", "code_violation_closed"):
        return {"case_id": d.get("case_id"), "violation_category": d.get("violation_category"),
                "open_date": d.get("open_date"), "close_date": d.get("close_date"),
                "status": d.get("status"), "case_source": d.get("case_source")}
    if s.type == "permit_approved":
        return {"permit_label": permit_label(d.get("approval_type"), cfg),
                "approval_id": d.get("approval_id"), "group": s.group,
                "issue_date": str(s.date) if s.date else None}
    if s.type == "permit_stalled":
        return {"permit_label": permit_label(d.get("approval_type"), cfg),
                "approval_id": d.get("approval_id"), "group": s.group,
                "expire_date": d.get("expire_date"), "days_past_expiry": d.get("days_past_expiry")}
    if s.type == "stro_license_removed":
        return {"license_id": d.get("license_id"), "removed_as_of": str(s.date) if s.date else None,
                "last_seen_date": d.get("last_seen_date")}
    if s.type == "stro_license_active":
        return {"license_id": d.get("license_id"), "tier": d.get("tier"),
                "snapshot_date": str(s.date) if s.date else None}
    if s.type == "sb79_transit_estimate":
        return {"distance_band": d.get("distance_band"), "nearest_mode": d.get("nearest_mode")}
    if s.type == "sb9_lot_split_estimate":
        return {"zoning": d.get("zoning"), "lot_sqft": d.get("lot_sqft")}
    if s.type == "fire_hazard_zone":
        return {"hazard_class": d.get("hazard_class")}
    if s.type == "notice_of_default":
        return {"doc_type": d.get("doc_type"), "notice_kind": d.get("notice_kind"),
                "label": d.get("label"), "notice_date": str(s.date) if s.date else None}
    return {}


def signal_components(signals: Sequence[Sig], cfg: Mapping[str, Any], as_of: date) -> list[dict[str, Any]]:
    """One component per signal key (type, plus group for permits): the strongest instance,
    which is the most recent one. `signals` must already be effective."""
    best: dict[str, dict[str, Any]] = {}
    same_day: dict[tuple, set] = {}
    for s in signals:
        if s.type in ("permit_approved", "permit_stalled"):
            d = s.details or {}
            when = str(s.date) if s.type == "permit_approved" else d.get("expire_date")
            same_day.setdefault((s.type, s.group, when, permit_label(d.get("approval_type"), cfg)),
                                set()).add(d.get("approval_id") or s.id)
    for s in sorted(signals, key=lambda x: (x.date or date.min, x.id)):
        sc = cfg["signals"][s.type]
        weight, half_life = _weight_and_halflife(s, sc)
        if weight <= 0:
            continue
        age = (as_of - s.date).days if s.date else 0
        factor = decay_factor(age, half_life)
        conf = float(s.confidence)
        comp = {
            "key": f"{s.type}:{s.group}" if s.type == "permit_approved" else s.type,
            "kind": "signal", "family": sc["family"],
            "signal_id": s.id, "signal_type": s.type, "group": s.group,
            "source_key": s.source_key, "source_record_id": s.source_record_id,
            "signal_date": str(s.date) if s.date else None,
            "confidence": float(s.confidence), "match_method": s.match_method,
            "raw_weight": weight, "half_life_days": half_life, "age_days": age,
            "decay_factor": round(factor, 6), "confidence_multiplier": conf,
            "contribution": round(weight * factor * conf, 4),
            "is_sample": bool(s.is_sample), "is_estimate": bool(s.is_estimate),
            "facts": _signal_facts(s, cfg),
        }
        if s.type in ("permit_approved", "permit_stalled"):
            f = comp["facts"]
            when = f.get("issue_date") if s.type == "permit_approved" else f.get("expire_date")
            # Several permits of one kind approved/expired the same day read as one phrase.
            f["permit_count"] = len(same_day[(s.type, s.group, when, f["permit_label"])])
        cur = best.get(comp["key"])
        if cur is None or comp["contribution"] >= cur["contribution"]:
            best[comp["key"]] = comp
    return [best[k] for k in sorted(best)]


def owner_components(owner: Optional[Owner], cfg: Mapping[str, Any], as_of: date,
                     equity_cutoff: Optional[float]) -> list[dict[str, Any]]:
    if owner is None:
        return []
    om = cfg["owner_modifiers"]
    out: list[dict[str, Any]] = []

    def add(key: str, field_name: str, weight: float, facts: dict[str, Any], estimate: bool = False):
        out.append({
            "key": key, "kind": "owner", "family": "owner", "owner_field": field_name,
            "provider": owner.provider, "as_of": str(owner.as_of) if owner.as_of else None,
            "raw_weight": float(weight), "decay_factor": 1.0, "contribution": float(weight),
            "is_sample": bool(owner.is_sample), "is_estimate": estimate, "facts": facts})

    yrs = years_owned(owner, as_of)
    if yrs is not None:
        for tier in sorted(om["years_owned"], key=lambda t: -t["min_years"]):
            if yrs >= tier["min_years"]:
                add("owner:years_owned", "last_sale_date", tier["weight"],
                    {"years_owned": yrs, "last_sale_date": str(owner.last_sale_date)})
                out[-1]["tenure_basis"] = "transfer" if owner.transfer_date else "sale"
                break
    if owner.transfer_date is not None:
        # Context only (zero points, never in reason_text): the prior owner's tenure is stored here and
        # is never described as the current owner's tenure.
        add("owner:ownership_transfer", "last_sale_date", 0,
            {"transfer_kind": owner.transfer_kind, "transfer_date": str(owner.transfer_date)})
        out[-1]["prior_owner_years"] = owner.prior_owner_years
    # out_of_state and absentee are not additive: out_of_state when true, otherwise absentee.
    if owner.out_of_state is True:
        add("owner:out_of_state", "out_of_state", om["out_of_state"]["weight"], {"out_of_state": True})
    elif owner.absentee is True:
        add("owner:absentee", "absentee", om["absentee"]["weight"], {"absentee": True})
    if owner.mortgage_open is False:
        add("owner:mortgage_open_false", "mortgage_open", om["mortgage_open_false"]["weight"],
            {"mortgage_open": False})
    if (equity_cutoff is not None and owner.est_equity is not None
            and owner.est_equity >= equity_cutoff):
        eq = om["est_equity_top_quartile"]
        add("owner:est_equity_top_quartile", "est_equity", eq["weight"],
            {"est_equity": float(owner.est_equity), "territory_cutoff": round(float(equity_cutoff), 2),
             "percentile": eq["percentile"]}, estimate=True)
    # Portfolio modifier: an absentee or investor-held owner with 2+ parcels in the territory.
    pm = om.get("portfolio_owner_multi")
    count = owner.portfolio_parcel_count or 0
    investor_held = (owner.absentee is True or owner.out_of_state is True
                     or owner.portfolio_entity_type in ("llc_corp", "trust", "individual_multi"))
    if pm and count >= int(pm.get("min_territory_parcels", 2)) and investor_held:
        add("owner:portfolio_owner_multi", "portfolio_parcel_count", pm["weight"],
            {"territory_parcel_count": int(count), "entity_type": owner.portfolio_entity_type,
             "portfolio_key": owner.portfolio_key})
        out[-1]["is_sample"] = bool(owner.is_sample or owner.portfolio_is_sample)
    # Total owner-modifier contribution is capped; over the cap every owner component is scaled
    # by the same factor (recorded as cap_multiplier).
    total = sum(c["contribution"] for c in out)
    cap = float(om["cap"])
    scale = cap / total if total > cap else 1.0
    for c in out:
        c["cap_multiplier"] = round(scale, 6)
        c["contribution"] = round(c["raw_weight"] * scale, 4)
    return out


def compute_score(components: Sequence[Mapping[str, Any]], cfg: Mapping[str, Any]) -> dict[str, Any]:
    weighted = sum(c["contribution"] for c in components)
    families = sorted({c["family"] for c in components if c["contribution"] > 0})
    mult = stacking_multiplier(len(families), cfg)
    return {"weighted_sum": round(weighted, 4), "families": families, "multiplier": round(mult, 4),
            "score": min(100, round_half_up(weighted * mult))}


# ---------------------------------------------------------------------------------------
# recipes
# ---------------------------------------------------------------------------------------
def _owner_value(owner: Optional[Owner], name: str, as_of: date):
    if owner is None:
        return None
    return years_owned(owner, as_of) if name == "years_owned" else getattr(owner, name, None)


def eval_condition(cond: Mapping[str, Any], signals: Sequence[Sig], owner: Optional[Owner],
                   as_of: date, parcel: Optional[Mapping[str, Any]] = None) -> bool:
    if "all" in cond:
        return all(eval_condition(c, signals, owner, as_of, parcel) for c in cond["all"])
    if "any" in cond:
        return any(eval_condition(c, signals, owner, as_of, parcel) for c in cond["any"])
    if "not" in cond:
        return not eval_condition(cond["not"], signals, owner, as_of, parcel)
    if "parcel" in cond:
        # lot_vs_area_median: parcel lot_sqft divided by the median residential lot_sqft of its planning area
        lot, med = (parcel or {}).get("lot_sqft"), (parcel or {}).get("area_median_lot_sqft")
        if cond["parcel"] != "lot_vs_area_median" or not lot or not med:
            return False
        return float(lot) / float(med) >= cond["gte"]
    if "signal" in cond:
        for s in signals:
            if s.type != cond["signal"]:
                continue
            if "group" in cond and s.group != cond["group"]:
                continue
            if "within_days" in cond:
                if s.date is None or (as_of - s.date).days > cond["within_days"]:
                    continue
            if "detail" in cond and any(
                    norm_class(s.details.get(k)) not in {norm_class(v) for v in vals}
                    for k, vals in cond["detail"].items()):
                continue
            return True
        return False
    if "owner" in cond:
        val = _owner_value(owner, cond["owner"], as_of)
        if val is None:
            return False
        if "is" in cond:
            return isinstance(val, bool) and val == cond["is"]
        if "gte" in cond:
            return val >= cond["gte"]
        if "lt" in cond:
            return val < cond["lt"]
    raise ValueError(f"unknown recipe condition: {cond}")


def match_recipes(signals: Sequence[Sig], owner: Optional[Owner], cfg: Mapping[str, Any],
                  as_of: date, loaded_data: Sequence[str] = (),
                  parcel: Optional[Mapping[str, Any]] = None) -> list[str]:
    matches = []
    for name, rec in cfg["recipes"].items():
        if rec.get("active") is False:
            continue
        if any(req not in loaded_data for req in rec.get("requires_data", ())):
            continue
        if eval_condition(rec["when"], signals, owner, as_of, parcel):
            matches.append(name)
    return sorted(matches)


# Owner fields in scoring conditions -> owner_field values of the components they produce.
_OWNER_FIELDS = {"years_owned": {"last_sale_date"}, "absentee": {"absentee", "out_of_state"}}


def _refs(cond: Mapping[str, Any], sig: list, own: set) -> None:
    for k in ("all", "any"):
        for c in cond.get(k, ()):
            _refs(c, sig, own)
    if "not" in cond:
        _refs(cond["not"], sig, own)
    if "signal" in cond:
        sig.append((cond["signal"], cond.get("group")))
    if "owner" in cond:
        own.update(_OWNER_FIELDS.get(cond["owner"], {cond["owner"]}))


def recipe_contribution(recipe_cfg: Mapping[str, Any], components: Sequence[Mapping[str, Any]]) -> float:
    """Points of the components a recipe's conditions refer to (its signals and owner fields)."""
    sig: list = []
    own: set = set()
    _refs(recipe_cfg["when"], sig, own)
    total = 0.0
    for c in components:
        if c.get("kind") == "signal" and any(
                c.get("signal_type") == t and (g is None or c.get("group") == g) for t, g in sig):
            total += c["contribution"]
        elif c.get("kind") == "owner" and c.get("owner_field") in own:
            total += c["contribution"]
    return total


def primary_recipe(matches: Sequence[str], enabled: Sequence[str], cfg: Mapping[str, Any],
                   components: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """The enabled matched recipe whose referenced components contribute the most points; ties go to the
    order in scoring.yaml. Each parcel has one primary recipe (funnel counts and outreach templates use it)."""
    order = list(cfg["recipes"])
    cands = [r for r in matches if r in enabled and r in cfg["recipes"]]
    if not cands:
        return None
    return max(cands, key=lambda r: (recipe_contribution(cfg["recipes"][r], components), -order.index(r)))


# ---------------------------------------------------------------------------------------
# reason text (only facts present in the components)
# ---------------------------------------------------------------------------------------
_BAND_TEXT = {"within_200ft": "within 200 ft", "within_quarter_mile": "within 1/4 mile",
              "within_half_mile": "within 1/2 mile"}
_MODE_TEXT = {"rail_station": "a rail station", "brt_stop_proxy": "a bus rapid transit stop"}


_COUNTABLE_ENDINGS = {
    "permit", "map", "approval", "agreement", "request", "certificate", "extension", "authorization",
    "modification", "nomination", "change", "adjustment", "correction", "waiver", "assessment",
    "review", "letter", "variance",
}
_KEEP_CAPITAL_FIRST = {"City", "La"}


def _flags(c: Mapping[str, Any]) -> str:
    """Sample/estimate label: one combined parenthesis, never two."""
    if c.get("is_sample") and c.get("is_estimate"):
        return f" {SAMPLE_ESTIMATE_LABEL}"
    if c.get("is_sample"):
        return f" {SAMPLE_LABEL}"
    if c.get("is_estimate"):
        return f" {ESTIMATE_LABEL}"
    return ""


def _lower_first(text: str) -> str:
    first = text.split(" ", 1)[0]
    if first in _KEEP_CAPITAL_FIRST or first.isupper() or any(ch.isdigit() for ch in first):
        return text
    return text[0].lower() + text[1:]


_PLURAL_BLOCKERS = {"to", "of", "for", "with", "and", "or", "from", "in", "by"}


def counted_permit_label(label: str, count: int) -> str:
    """'Building permit (x)' x2 -> '2 building permits (x)'. A label that cannot be pluralized safely
    (mass nouns like 'Electrical work', or phrases like 'Change to a building permit') reads
    '2 permits for electrical work'."""
    if count <= 1:
        return label
    m = re.match(r"^(.*?)(\s*\([^()]*\))?$", label)
    head, tail = m.group(1), m.group(2) or ""
    words = head.split(" ")
    if (len(words) <= 4 and "(" not in head and words[-1].lower() in _COUNTABLE_ENDINGS
            and not _PLURAL_BLOCKERS & {w.lower() for w in words}):
        words[-1] += "s"
        return f"{count} {_lower_first(' '.join(words))}{tail}"
    return f"{count} permits for {_lower_first(label)}"


def tier_text(tier: Any) -> Optional[str]:
    """'Tier 3', 'tier 3' and '3' all print as 'Tier 3' (the word Tier appears once)."""
    t = str(tier or "").strip()
    if not t:
        return None
    m = re.match(r"(?i)^tier\s*(.+)$", t)
    return f"Tier {m.group(1).strip()}"if m else f"Tier {t}"


def _whole_years(v: Any) -> int:
    return int(float(v))


def phrase(c: Mapping[str, Any], permit_count: Optional[int] = None) -> str:
    f, key = c["facts"], c["key"]
    if key == "owner:years_owned":
        n = _whole_years(f["years_owned"])
        p = f"owned {n} year{'s' if n != 1 else ''}"
    elif key == "owner:absentee":
        p = "owner is absentee"
    elif key == "owner:out_of_state":
        p = "owner is out of state"
    elif key == "owner:mortgage_open_false":
        p = "no open mortgage"
    elif key == "owner:est_equity_top_quartile":
        p = "equity in the top quarter of the territory"
    elif key == "owner:portfolio_owner_multi":
        n = int(f.get("territory_parcel_count") or 0)
        p = f"holds {n} parcels in the territory"
    elif key.startswith("permit_approved"):
        n = permit_count or f.get("permit_count") or 1
        p = f"{counted_permit_label(f['permit_label'], n)} approved" + (
            f" {fmt_date(f['issue_date'])}" if f.get("issue_date") else "")
    elif key == "permit_stalled":
        n = permit_count or f.get("permit_count") or 1
        p = f"{counted_permit_label(f['permit_label'], n)} expired" + (
            f" {fmt_date(f['expire_date'])}" if f.get("expire_date") else "") + " with no close date"
    elif key == "tax_default":
        since = (f.get("tax_defaulted_on") or "")[:4]
        m = re.search(r"([A-Za-z]+ \d{4})\s*$", f.get("notice") or "")
        month = m.group(1) if m else (f"{date.fromisoformat(f['notice_date']):%B %Y}" if f.get("notice_date") else None)
        p = ("tax-defaulted" + (f" since {since}" if since else "")
             + f", on the {month + ' ' if month else ''}power-to-sell notice")
    elif key == "code_violation_open":
        cat = f.get("violation_category")
        p = ("open City code enforcement case" + (f" ({cat})" if cat else "")
             + (f" opened {fmt_date(f['open_date'])}" if f.get("open_date") else ""))
    elif key == "code_violation_closed":
        cat = f.get("violation_category")
        p = ("City code enforcement case closed" + (f" ({cat})" if cat else "")
             + (f" {fmt_date(f['close_date'])}" if f.get("close_date") else ""))
    elif key == "stro_license_removed":
        p = "short-term rental license removed" + (
            f" (as of {fmt_date(f['removed_as_of'])})" if f.get("removed_as_of") else "")
    elif key == "stro_license_active":
        tier = tier_text(f.get("tier"))
        p = f"holds an active {tier + ' ' if tier else ''}short-term rental license"
    elif key == "sb79_transit_estimate":
        p = (f"{_BAND_TEXT.get(f.get('distance_band'), 'near')} of "
             f"{_MODE_TEXT.get(f.get('nearest_mode'), 'a transit stop')}, "
             "which may qualify for SB 79 transit upzoning")
    elif key == "sb9_lot_split_estimate":
        p = "lot may qualify for an SB 9 split"
    elif key == "fire_hazard_zone":
        p = f"in a {norm_class(f.get('hazard_class'))} fire hazard severity zone"
    elif key == "notice_of_default":
        p = (f"a {str(f.get('label') or 'notice of default').lower()} was recorded"
             + (f" {fmt_date(f['notice_date'])}" if f.get("notice_date") else ""))
    else:  # pragma: no cover - every configured key has a phrase
        raise ValueError(f"no reason phrase for component {key}")
    return p + _flags(c)


def reason_phrases(components: Sequence[Mapping[str, Any]], cfg: Mapping[str, Any]) -> list[str]:
    """The phrases of the top components. Same-day permits of one kind merge into one counted phrase
    (the count is summed across components that print identically), and a phrase is never repeated."""
    ranked = sorted((c for c in components if c["contribution"] > 0), key=lambda c: (-c["contribution"], c["key"]))
    order: list[tuple] = []
    counts: dict[tuple, int] = {}
    comp_of: dict[tuple, Mapping[str, Any]] = {}
    for c in ranked:
        f = c["facts"]
        if c["key"].startswith("permit_"):
            ident = (c["key"].split(":")[0], f["permit_label"], f.get("issue_date") or f.get("expire_date"),
                     bool(c.get("is_sample")), bool(c.get("is_estimate")))
            counts[ident] = counts.get(ident, 0) + (f.get("permit_count") or 1)
        else:
            ident = ("phrase", phrase(c))
            counts.setdefault(ident, 1)
        if ident not in comp_of:
            comp_of[ident] = c
            order.append(ident)
    out: list[str] = []
    for ident in order:
        text = phrase(comp_of[ident], counts[ident]) if ident[0].startswith("permit_") else ident[1]
        if text not in out:
            out.append(text)
    return out[: cfg["reason_text"]["max_components"]]


def reason_text(components: Sequence[Mapping[str, Any]], cfg: Mapping[str, Any]) -> str:
    phrases = reason_phrases(components, cfg)
    if not phrases:
        return "No scoring signals on file."
    text = ", ".join(phrases)
    return text[0].upper() + text[1:] + "."


# ---------------------------------------------------------------------------------------
# one parcel
# ---------------------------------------------------------------------------------------

def compute_persona_scores(base_score: int, components: Sequence[Mapping[str, Any]],
                           matches: Sequence[str], parcel: Optional[Mapping[str, Any]],
                           owner: Optional[Owner], as_of: date) -> dict[str, int]:
    """Deterministic 0-100 sub-scores tailored to 4 real estate personas using real public + Assessor + ATTOM facts."""
    p = parcel or {}
    by_key = {str(c.get("key")): float(c.get("contribution") or 0.0) for c in components}
    match_set = set(matches)

    lot = float(p.get("lot_sqft") or 0.0)
    med_lot = float(p.get("area_median_lot_sqft") or 0.0)
    living = float(p.get("living_sqft") or 0.0)
    asr_impr = float(p.get("asr_impr") or 0.0)
    asr_total = float(p.get("asr_total") or 0.0)
    area_med_asr = float(p.get("area_median_asr_total") or 0.0)
    units = int(p.get("unit_qty") or 0)
    year_built = p.get("year_built")
    doc_date = p.get("last_recorded_doc_date")
    occ = str(p.get("owner_occ") or "").upper()

    impr_ratio = (asr_impr / asr_total) if asr_total > 0 else None
    far = (living / lot) if (lot > 0 and living > 0) else None
    lot_ratio = (lot / med_lot) if (lot > 0 and med_lot > 0) else None
    prop13_ratio = (asr_total / area_med_asr) if (asr_total > 0 and area_med_asr > 0) else None
    doc_years = ((as_of - doc_date).days / 365.25) if isinstance(doc_date, date) and doc_date <= as_of else 0.0

    # 1. Listing Agent (seller timing, prep, equity/Prop 13 tenure, life-event/exit triggers)
    agent = base_score * 0.65
    agent += by_key.get("permit_approved:pre_sale_prep", 0.0) * 0.85
    agent += by_key.get("stro_license_removed", 0.0) * 0.60
    agent += by_key.get("tax_default", 0.0) * 0.45
    agent += by_key.get("notice_of_default", 0.0) * 0.55
    agent += by_key.get("owner:years_owned", 0.0) * 0.60
    if "quiet_inheritance" in match_set:
        agent += 22.0
    if "downsizer" in match_set:
        agent += 15.0
    if prop13_ratio is not None and prop13_ratio <= 0.45:
        agent += 14.0
    elif prop13_ratio is not None and prop13_ratio <= 0.65:
        agent += 8.0
    if doc_years >= 20 and "owner:years_owned" not in by_key:
        agent += 10.0

    # 2. Flipper (distress, friction, stalled remodels, fixer/teardown improvement ratio, older stock)
    flipper = 0.0
    flipper += by_key.get("tax_default", 0.0) * 1.15
    flipper += by_key.get("notice_of_default", 0.0) * 1.15
    flipper += by_key.get("code_violation_open", 0.0) * 1.10
    flipper += by_key.get("permit_stalled", 0.0) * 1.25
    flipper += by_key.get("stro_license_removed", 0.0) * 0.55
    flipper += by_key.get("owner:absentee", 0.0) * 0.70 + by_key.get("owner:out_of_state", 0.0) * 0.85
    if impr_ratio is not None and impr_ratio < 0.25:
        flipper += 20.0
    elif impr_ratio is not None and impr_ratio < 0.35:
        flipper += 10.0
    if year_built and int(year_built) <= 1975:
        flipper += 10.0
    if prop13_ratio is not None and prop13_ratio <= 0.45:
        flipper += 12.0
    if "quiet_inheritance" in match_set:
        flipper += 18.0

    # 3. Developer (upzoning, oversized/under-built lots, teardown ratio, demo/ADU velocity)
    dev = 0.0
    dev += by_key.get("sb9_lot_split_estimate", 0.0) * 2.20
    dev += by_key.get("sb79_transit_estimate", 0.0) * 2.00
    dev += by_key.get("permit_approved:demolition_lot_split", 0.0) * 1.10
    dev += by_key.get("permit_approved:adu", 0.0) * 0.85
    dev += by_key.get("permit_stalled", 0.0) * 0.85
    if lot_ratio is not None and lot_ratio >= 1.5:
        dev += 22.0
    elif lot_ratio is not None and lot_ratio >= 1.25:
        dev += 12.0
    if far is not None and lot >= 5000 and far < 0.22:
        dev += 20.0
    elif far is not None and lot >= 4500 and far < 0.30:
        dev += 10.0
    if impr_ratio is not None and impr_ratio < 0.25:
        dev += 18.0
    if prop13_ratio is not None and prop13_ratio <= 0.50:
        dev += 8.0

    # 4. Investor (multi-unit yield, STR exit/active, ADU upside, tired/absentee/portfolio owners)
    inv = 0.0
    if units >= 5:
        inv += 30.0
    elif units >= 2:
        inv += 22.0
    inv += by_key.get("stro_license_removed", 0.0) * 1.10
    inv += by_key.get("stro_license_active", 0.0) * 2.40
    inv += by_key.get("permit_approved:adu", 0.0) * 1.00
    inv += by_key.get("code_violation_open", 0.0) * 0.80
    inv += by_key.get("tax_default", 0.0) * 0.80
    inv += by_key.get("owner:absentee", 0.0) * 1.00 + by_key.get("owner:out_of_state", 0.0) * 1.10
    inv += by_key.get("owner:portfolio_owner_multi", 0.0) * 2.20
    if occ != "Y" and "owner:absentee" not in by_key and "owner:out_of_state" not in by_key and units >= 2:
        inv += 10.0
    if "tired_landlord" in match_set:
        inv += 18.0

    return {
        "agent": min(100, round_half_up(max(0.0, agent))),
        "flipper": min(100, round_half_up(max(0.0, flipper))),
        "developer": min(100, round_half_up(max(0.0, dev))),
        "investor": min(100, round_half_up(max(0.0, inv))),
    }


def score_parcel(signals: Sequence[Sig], owner: Optional[Owner], cfg: Mapping[str, Any], as_of: date,
                 snapshot_dates: Mapping[str, date], equity_cutoff: Optional[float],
                 loaded_data: Sequence[str] = (),
                 parcel: Optional[Mapping[str, Any]] = None,
                 last_arm_length_sale: Optional[date] = None) -> dict[str, Any]:
    eff = effective_signals(signals, cfg, snapshot_dates, as_of=as_of,
                            last_arm_length_sale=last_arm_length_sale)
    comps = signal_components(eff, cfg, as_of) + owner_components(owner, cfg, as_of, equity_cutoff)
    res = compute_score(comps, cfg)
    matches = match_recipes(eff, owner, cfg, as_of, loaded_data, parcel)
    return {
        "score": res["score"], "weighted_sum": res["weighted_sum"], "multiplier": res["multiplier"],
        "families": res["families"], "components": comps,
        "recipe_matches": matches, "primary_recipe": primary_recipe(matches, matches, cfg, comps),
        "uses_sample_data": any(c["is_sample"] for c in comps),
        "reason_text": reason_text(comps, cfg), "model_version": cfg["model_version"],
        "persona_scores": compute_persona_scores(res["score"], comps, matches, parcel, owner, as_of),
    }
