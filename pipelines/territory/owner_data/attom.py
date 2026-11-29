"""ATTOM Property API owner/recorder provider with a permanent response cache and a trial quota governor.

    from territory.owner_data.attom import AttomOwnerProvider

The provider is deliberately split in two parts:

- pure parsers (``parse_owner``, ``parse_recorder_documents``, ``parse_sale_records``) that turn an ATTOM
  expanded profile / expanded sales history payload into the database shapes; and
- a thin client that caches every raw JSON response permanently in ``raw_records`` and records every API
  call attempt in ``api_usage_log`` before allowing the next one.

A parcel is therefore never fetched twice unless ``refresh_days`` is set and the cache entry is older than
that. The daily budget (``max_calls``, default 450) is read from ``api_usage_log``; the provider refuses
the call that would cross it. Tests inject a ``fetcher`` so the suite makes zero live HTTP calls.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Optional

from territory.scoring_engine import is_non_sale_document, load_non_sale_types, load_recorder_signals, load_transfer_types, norm_doc_type

from .base import NotConfiguredError, OwnerDataProvider, OwnerRecord, SaleRecord

BASE_URL = "https://api.gateway.attomdata.com/propertyapi/v1.0.0"
PROFILE_ENDPOINT = "expandedprofile"
HISTORY_ENDPOINT = "expandedhistory"
FIPS_SAN_DIEGO = "06073"
DEFAULT_MAX_CALLS = 450
SOURCE_KEY = "attom"

Fetcher = Callable[[str, str, Optional[str]], Mapping[str, Any]]

# Personal identifiers that must never reach the permanent cache (CLAUDE.md privacy rules).
_SENSITIVE_KEY = re.compile(r"(phone|ssn|social.?security|email|cell|fax)", re.I)


def redact_payload(obj: Any) -> Any:
    """Recursively replace phone / SSN / email fields before a raw response is stored."""
    if isinstance(obj, Mapping):
        return {k: ("[redacted]" if _SENSITIVE_KEY.search(str(k)) else redact_payload(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_payload(v) for v in obj]
    return obj


class QuotaExceededError(RuntimeError):
    """Raised when the next ATTOM call would exceed the daily --max-calls budget."""


def _first(payload: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return None
    props = payload.get("property")
    if isinstance(props, list) and props and isinstance(props[0], Mapping):
        return dict(props[0])
    return None


def _as_dict(v: Any) -> dict[str, Any]:
    return dict(v) if isinstance(v, Mapping) else {}


def _num(*values: Any) -> Optional[float]:
    for v in values:
        if v is None or v == "":
            continue
        try:
            f = float(str(v).replace(",", "").replace("$", "").strip())
            if f == f and f not in (float("inf"), float("-inf")):
                return f
        except (TypeError, ValueError):
            continue
    return None


def _dig(obj: Any, *path: str) -> Any:
    cur = obj
    for key in path:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(key)
    return cur


def _parse_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%Y%m%d", "%m-%d-%Y"):
        try:
            return datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text, fmt).date()
        except ValueError:
            pass
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def _address_line(profile: Mapping[str, Any]) -> str:
    addr = _as_dict(profile.get("address"))
    parts = [addr.get("line1"), addr.get("line2"), addr.get("locality"),
             addr.get("countrySubd"), addr.get("postal1")]
    return ", ".join(str(p).strip() for p in parts if p and str(p).strip())


def _mailing(owner: Mapping[str, Any]) -> tuple[str, Optional[str], Optional[str]]:
    """(one-line mailing address, state, zip) from either ATTOM mailing shape."""
    raw = owner.get("mailingAddressOneLine") or owner.get("mailingaddressunparsed") or owner.get("mailingAddressUnparsed")
    mail = _as_dict(owner.get("mailingaddress") or owner.get("mailingAddress"))
    if mail:
        parts = [mail.get("line1"), mail.get("line2"), mail.get("locality"),
                 mail.get("countrySubd"), mail.get("postal1")]
        text = ", ".join(str(p).strip() for p in parts if p and str(p).strip())
        return text or str(raw or ""), _s(mail.get("countrySubd")), _s(mail.get("postal1"))
    text = str(raw or "").strip()
    m = re.search(r",\s*([A-Za-z]{2})\s+(\d{5})(?:-\d{4})?\s*$", text)
    return text, (m.group(1).upper() if m else None), (m.group(2) if m else None)


def _s(v: Any) -> Optional[str]:
    s = str(v).strip() if v is not None else ""
    return s or None


def _norm_addr(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9 ]", " ", (text or "").lower()).strip()


def _owner_name(owner: Mapping[str, Any]) -> Optional[str]:
    for key in ("owner1", "owner2", "owner3", "owner4"):
        name = _s(_dig(owner, key, "fullname"))
        if name:
            return name
    return _s(owner.get("fullname") or owner.get("name"))


def _format_sd_apn(apn: str) -> str:
    """Format 10-digit SanGIS APN ('3506320100') as ATTOM San Diego APN ('350-632-01-00')."""
    digits = re.sub(r"[^0-9]", "", apn or "")
    if len(digits) == 10 and "-" not in (apn or ""):
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:8]}-{digits[8:10]}"
    return (apn or "").strip()


def _split_address_params(address: str) -> dict[str, str]:
    """Split '1402 WILBUR AVE, San Diego, CA 92109' into ATTOM address1 + address2 params."""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    if len(parts) >= 2:
        return {"address1": parts[0], "address2": ", ".join(parts[1:])}
    return {"address1": address.strip(), "address2": "San Diego, CA"}


def parse_owner(apn: str, profile_payload: Optional[Mapping[str, Any]],
                history_payload: Optional[Mapping[str, Any]] = None,
                as_of: Optional[date] = None) -> Optional[OwnerRecord]:
    """Turn one expanded profile (plus optional recorder history) into an OwnerRecord."""
    profile = _first(profile_payload)
    if profile is None:
        return None
    assessment = _as_dict(profile.get("assessment"))
    owner = _as_dict(assessment.get("owner")) or _as_dict(profile.get("owner"))
    if not owner and history_payload:
        hist_prop = _first(history_payload)
        if hist_prop:
            owner = _as_dict(hist_prop.get("owner"))
    property_addr = _address_line(profile)
    mail_text, mail_state, _mail_zip = _mailing(owner)
    prop_state = _s(_dig(profile, "address", "countrySubd"))
    out_of_state = bool(mail_state and prop_state and mail_state.upper() != prop_state.upper())
    abs_status = str(owner.get("absenteeOwnerStatus") or "").strip().upper()
    if abs_status == "O":
        absentee = False
        owner_occupied = True
    elif abs_status == "A":
        absentee = True
        owner_occupied = False
    else:
        absentee = bool(mail_text) and (out_of_state or _norm_addr(mail_text) != _norm_addr(property_addr))
        owner_occupied = bool(mail_text) and not absentee

    mortgage = _as_dict(profile.get("mortgage"))
    mortgage_amount = _num(mortgage.get("amount"), mortgage.get("mortgageAmount"),
                           _dig(profile, "sale", "mortgageAmount"))
    mortgage_open = mortgage.get("open")
    if mortgage_open is None:
        mortgage_open = bool(mortgage_amount and mortgage_amount > 0)
    mortgage_open = bool(mortgage_open)

    est_value = _num(_dig(profile, "avm", "amount", "value"), _dig(profile, "avm", "amount"),
                     _dig(assessment, "assessed", "assdTtlValue"),
                     _dig(assessment, "market", "marketTotalValue")) or 0.0

    non_sales = load_non_sale_types()
    docs = parse_recorder_documents(apn, history_payload, non_sale_types=non_sales)
    conveyances = [d for d in docs if not d.is_distress and not d.is_non_sale]
    last_date: Optional[date] = None
    last_price: Optional[float] = None
    if conveyances:
        last = max(conveyances, key=lambda d: (d.document_date, d.doc_type))
        last_date = last.document_date
        last_price = last.amount if not last.is_transfer and last.amount and last.amount > 0 else None
    if last_date is None:
        sale = _as_dict(profile.get("sale"))
        cand_amt = _num(sale.get("saleamt") or sale.get("amount"))
        cand_type = sale.get("documentType") or sale.get("saleTransType") or sale.get("deedType") or ""
        if not is_non_sale_document(cand_type, cand_amt, non_sales):
            last_date = _parse_date(sale.get("salesearchdate") or sale.get("saleTransDate"))
            last_price = cand_amt if cand_amt and cand_amt > 0 else None

    equity = round(est_value - (mortgage_amount or 0.0 if mortgage_open else 0.0), 2)
    return OwnerRecord(
        apn=apn,
        owner_name=_owner_name(owner) or f"Owner of record {apn}",
        mailing_address=mail_text or "",
        owner_occupied=owner_occupied,
        absentee=absentee,
        out_of_state=out_of_state,
        last_sale_date=last_date,
        last_sale_price=last_price,
        mortgage_open=mortgage_open,
        est_value=float(est_value),
        est_equity=equity,
        provider=SOURCE_KEY,
        is_sample=False,
        as_of=as_of or date.today(),
    )


@dataclass(frozen=True)
class RecorderDocument:
    apn: str
    document_date: date
    doc_type: str
    code: str
    amount: Optional[float]
    kind: str
    label: str
    is_transfer: bool
    is_distress: bool
    signal: Optional[str] = None
    is_non_sale: bool = False

    @property
    def normal_type(self) -> str:
        return norm_doc_type(self.doc_type)


def _history_items(history_payload: Optional[Mapping[str, Any]]) -> list[dict[str, Any]]:
    prop = _first(history_payload)
    if prop is None:
        return []
    items = prop.get("saleHistory") or prop.get("salehistory")
    if isinstance(items, list):
        return [dict(x) for x in items if isinstance(x, Mapping)]
    return []


def load_non_conveyances(path=None) -> set[str]:
    from pathlib import Path as _Path
    import yaml
    from territory.scoring_engine import TRANSFER_TYPES_PATH
    raw = yaml.safe_load(_Path(path or TRANSFER_TYPES_PATH).read_text(encoding="utf-8"))
    return {norm_doc_type(x) for x in (raw.get("non_conveyance_types") or ())}


def parse_recorder_documents(apn: str, history_payload: Optional[Mapping[str, Any]],
                             transfer_types: Optional[Mapping[str, Mapping[str, str]]] = None,
                             recorder_signals: Optional[Mapping[str, Mapping[str, str]]] = None,
                             non_sale_types: Optional[Any] = None,
                             ) -> list[RecorderDocument]:
    """Every dated recorder document in an expanded history, classified as conveyance or distress."""
    transfers = transfer_types if transfer_types is not None else load_transfer_types()
    distress = recorder_signals if recorder_signals is not None else load_recorder_signals()
    non_conv = load_non_conveyances() | ({norm_doc_type(x) for x in non_sale_types} if non_sale_types else set())
    out: list[RecorderDocument] = []
    for item in _history_items(history_payload):
        amt_obj = _as_dict(item.get("amount"))
        when = _parse_date(
            item.get("saleTransDate") or item.get("saleSearchDate")
            or amt_obj.get("saleRecDate") or item.get("documentDate")
        )
        if when is None:
            continue
        doc_type = str(
            item.get("documentType") or amt_obj.get("saleTransType")
            or amt_obj.get("saleDocType") or item.get("documentTypeCode")
            or amt_obj.get("deedType") or ""
        ).strip()
        code = str(item.get("documentTypeCode") or amt_obj.get("deedType") or "").strip()
        trans_type = norm_doc_type(str(amt_obj.get("saleTransType") or ""))
        doc_cat = norm_doc_type(str(amt_obj.get("saleDocType") or ""))
        norm_code = norm_doc_type(code)
        keys = [norm_doc_type(doc_type), norm_code, doc_cat, trans_type]
        raw_amt = item.get("amount")
        amount = _num(
            item.get("saleAmt"), item.get("saleAmount"),
            amt_obj.get("saleAmt"), amt_obj.get("saleamt"),
            None if isinstance(raw_amt, Mapping) else raw_amt,
        )
        record = next((distress[k] for k in keys if k and k in distress), None)
        if record is None and (any(k in non_conv for k in keys if k) or doc_cat == "mortgage"):
            continue
        transfer = next((transfers[k] for k in keys if k and k in transfers), None)
        if record is None and transfer is None and (amount is None or amount <= 0):
            buyer = str(item.get("buyerName") or "").upper()
            if norm_code == "it":
                transfer = {"kind": "trust", "label": "Interspousal transfer deed"}
                doc_type = "Interspousal Transfer"
            elif norm_code == "qc" or trans_type == "nominal/quit claim":
                if any(tok in buyer for tok in ("TRUST", "TR,", "TR ", "ESTATE", "HEIR")):
                    transfer = {"kind": "trust", "label": "Trust transfer deed"}
                    doc_type = "Trust Transfer Deed"
                else:
                    continue
            elif trans_type == "resale" and norm_code in ("", "deed"):
                continue
        out.append(RecorderDocument(
            apn=apn, document_date=when, doc_type=doc_type or (transfer or record or {}).get("label", ""),
            code=code, amount=amount,
            kind=(transfer or record or {}).get("kind", "sale"),
            label=(transfer or record or {}).get("label", doc_type or "Recorded document"),
            is_transfer=transfer is not None,
            is_distress=record is not None,
            signal=(record or {}).get("signal"),
        ))
    return sorted(out, key=lambda d: (d.document_date, d.doc_type, d.code), reverse=True)


def parse_sale_records(apn: str, history_payload: Optional[Mapping[str, Any]],
                       transfer_types: Optional[Mapping[str, Mapping[str, str]]] = None,
                       non_sale_types: Optional[Mapping[str, Mapping[str, Any]]] = None,
                       ) -> list[SaleRecord]:
    """Actual conveyances for ``sales_history``. Distress and non-sale loan/nominal recordings never enter."""
    out: list[SaleRecord] = []
    for doc in parse_recorder_documents(apn, history_payload, transfer_types=transfer_types, non_sale_types=non_sale_types):
        if doc.is_distress or doc.is_non_sale:
            continue
        out.append(SaleRecord(
            apn=apn, sale_date=doc.document_date,
            sale_price=doc.amount if not doc.is_transfer and doc.amount and doc.amount > 0 else None,
            doc_type=doc.doc_type, provider=SOURCE_KEY, is_sample=False, confidence=1.0,
        ))
    return out


def recorder_signal_candidates(apn: str, docs: Iterable[RecorderDocument]) -> list[dict[str, Any]]:
    """Signals to write for recorder documents: inheritance transfers and distress filings only."""
    out: list[dict[str, Any]] = []
    for doc in docs:
        if doc.is_transfer:
            out.append({"signal_type": "ownership_transfer_inheritance", "signal_group": "life_event",
                        "signal_date": doc.document_date, "doc_type": doc.doc_type,
                        "transfer_kind": doc.kind, "label": doc.label})
        elif doc.is_distress and doc.signal:
            out.append({"signal_type": doc.signal, "signal_group": "distress",
                        "signal_date": doc.document_date, "doc_type": doc.doc_type,
                        "notice_kind": doc.kind, "label": doc.label})
    return out


class AttomOwnerProvider(OwnerDataProvider):
    """ATTOM Property API provider with permanent cache and daily call quota governor."""

    provider = SOURCE_KEY

    def __init__(self, *, conn: Any = None, run_id: Optional[str] = None, api_key: Optional[str] = None,
                 fetcher: Optional[Fetcher] = None, max_calls: int = DEFAULT_MAX_CALLS,
                 refresh_days: Optional[int] = None, as_of: Optional[date] = None,
                 timeout: float = 30.0) -> None:
        self._api_key = api_key or os.environ.get("ATTOM_API_KEY")
        if not self._api_key and fetcher is None:
            raise NotConfiguredError(
                "ATTOM_API_KEY is not set. Add it to the environment to use the ATTOM provider; "
                "until then use SampleOwnerProvider (owner_data_provider: sample) or hybrid mode."
            )
        self._conn = conn
        self._run_id = run_id
        self._fetcher = fetcher
        self._max_calls = int(max_calls)
        self._refresh_days = refresh_days
        self._as_of = as_of
        self._timeout = timeout
        self.calls_made = 0
        self.cache_hits = 0
        self._apn_variant: dict[str, Optional[str]] = {}

    def _ensure_run(self) -> Optional[str]:
        if self._run_id is not None:
            return self._run_id
        if self._conn is None:
            return None
        self._run_id = str(self._conn.execute(
            "insert into source_runs (source_key, status) values (%s, 'running') returning id",
            (SOURCE_KEY,)).fetchone()[0])
        return self._run_id

    def close_run(self, status: str = "success", rows_fetched: int = 0, rows_matched: int = 0,
                  rows_unmatched: int = 0) -> None:
        if self._conn is None or self._run_id is None:
            return
        self._conn.execute(
            "update source_runs set status=%s, finished_at=now(), rows_fetched=%s, rows_matched=%s, "
            "rows_unmatched=%s where id=%s",
            (status, rows_fetched, rows_matched, rows_unmatched, self._run_id))

    def _today(self) -> date:
        return self._as_of or date.today()

    def daily_calls(self) -> int:
        if self._conn is None:
            return self.calls_made
        return int(self._conn.execute(
            "select coalesce(sum(request_count), 0) from api_usage_log "
            "where source_key=%s and call_date=%s", (SOURCE_KEY, self._today())).fetchone()[0])

    def _record_usage(self, endpoint: str, apn: str, status: str, http_status: Optional[int]) -> None:
        self.calls_made += 1
        if self._conn is not None:
            self._conn.execute(
                "insert into api_usage_log (call_date, source_key, endpoint, apn, request_count, status, http_status) "
                "values (%s,%s,%s,%s,1,%s,%s)",
                (self._today(), SOURCE_KEY, endpoint, apn, status, http_status))

    def _enforce_quota(self) -> None:
        if self._max_calls is not None and self.daily_calls() >= self._max_calls:
            raise QuotaExceededError(
                f"ATTOM daily call budget reached ({self._max_calls} calls on {self._today()}); "
                "no further API calls will be made today.")

    @staticmethod
    def _source_record_id(apn: str, endpoint: str, variant: str = "apn") -> str:
        return f"apn:{apn}:{endpoint}:{variant}"

    def _read_cache(self, source_record_id: str) -> Optional[dict[str, Any]]:
        if self._conn is None:
            return None
        row = self._conn.execute(
            "select payload, fetched_at from raw_records where source_key=%s and source_record_id=%s "
            "order by fetched_at desc limit 1", (SOURCE_KEY, source_record_id)).fetchone()
        if row is None:
            return None
        fetched_at = row[1]
        if self._refresh_days is not None:
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - fetched_at > timedelta(days=self._refresh_days):
                return None
        self.cache_hits += 1
        return dict(row[0])

    def _write_cache(self, source_record_id: str, payload: Mapping[str, Any]) -> None:
        if self._conn is None:
            return
        run_id = self._ensure_run()
        if run_id is None:
            return
        from psycopg.types.json import Jsonb

        self._conn.execute(
            "insert into raw_records (source_key, source_record_id, run_id, payload, fetched_at) "
            "values (%s,%s,%s,%s,%s)",
            (SOURCE_KEY, source_record_id, run_id, Jsonb(redact_payload(dict(payload))),
             datetime.now(timezone.utc)))

    def _http(self, endpoint: str, apn: str, address: Optional[str],
              use_address: bool = False) -> tuple[dict[str, Any], int]:
        import requests

        root = BASE_URL.rstrip("/")
        path = "property/expandedprofile" if endpoint == PROFILE_ENDPOINT else "saleshistory/expandedhistory"
        if use_address and address:
            params: dict[str, str] = _split_address_params(address)
        elif apn:
            params = {"apn": _format_sd_apn(apn), "fips": FIPS_SAN_DIEGO}
        elif address:
            params = _split_address_params(address)
        else:
            params = {}
        headers = {"apikey": self._api_key or "", "Accept": "application/json"}
        r = requests.get(f"{root}/{path}", params=params, headers=headers, timeout=self._timeout)
        try:
            payload = r.json()
        except ValueError:
            payload = {"status": {"code": r.status_code, "msg": "invalid JSON"}, "property": []}
        return (dict(payload) if isinstance(payload, Mapping) else {"property": []}), r.status_code

    def _request(self, endpoint: str, apn: str, address: Optional[str] = None,
                 variant: str = "apn") -> dict[str, Any]:
        sid = self._source_record_id(apn, endpoint, variant)
        cached = self._read_cache(sid)
        if cached is not None:
            return cached
        self._enforce_quota()
        http_status: Optional[int] = None
        try:
            if self._fetcher is not None:
                payload, http_status = dict(self._fetcher(endpoint, apn, address)), 200
            else:
                payload, http_status = self._http(endpoint, apn, address, use_address=(variant == "address"))
        except Exception:
            self._record_usage(endpoint, apn, "error", http_status)
            raise
        self._record_usage(endpoint, apn, "success", http_status)
        self._write_cache(sid, payload)
        return payload

    def _profile(self, apn: str, address: Optional[str]) -> dict[str, Any]:
        payload = self._request(PROFILE_ENDPOINT, apn, address)
        if _first(payload) is not None:
            self._apn_variant[apn] = "apn"
            return payload
        if address:
            payload = self._request(PROFILE_ENDPOINT, apn, address, variant="address")
            self._apn_variant[apn] = "address" if _first(payload) is not None else "none"
            return payload
        self._apn_variant[apn] = "none"
        return payload

    def _history(self, apn: str, address: Optional[str]) -> dict[str, Any]:
        known = self._apn_variant.get(apn)
        if known == "none":
            return {"property": []}
        if known == "address" and address:
            return self._request(HISTORY_ENDPOINT, apn, address, variant="address")
        payload = self._request(HISTORY_ENDPOINT, apn, address)
        if _first(payload) is None and address:
            payload = self._request(HISTORY_ENDPOINT, apn, address, variant="address")
        return payload

    def get_owner(self, apn: str, address: Optional[str] = None) -> Optional[OwnerRecord]:
        profile = self._profile(apn, address)
        if _first(profile) is None:
            return None
        history = self._history(apn, address)
        return parse_owner(apn, profile, history, as_of=self._as_of)

    def get_sales_history(self, apn: str, address: Optional[str] = None) -> list[SaleRecord]:
        return parse_sale_records(apn, self._history(apn, address))

    def get_recorder_documents(self, apn: str, address: Optional[str] = None) -> list[RecorderDocument]:
        return parse_recorder_documents(apn, self._history(apn, address))

    def bulk_owners(self, apns: Iterable[str]) -> list[OwnerRecord]:
        out: list[OwnerRecord] = []
        for apn in apns:
            owner = self.get_owner(apn)
            if owner is not None:
                out.append(owner)
        return out
