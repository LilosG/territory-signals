"""Backup and restore ATTOM raw_records + api_usage_log to/from disk so db resets never lose trial quota."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from psycopg.types.json import Jsonb
from territory.db import connect

BACKUP_DIR = Path(__file__).resolve().parents[2] / "data" / "attom_backup"


def export_attom() -> dict[str, int]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    raw_file = BACKUP_DIR / "raw_records.jsonl"
    usage_file = BACKUP_DIR / "api_usage_log.jsonl"
    raw_count = 0
    usage_count = 0
    with connect() as conn:
        with raw_file.open("w", encoding="utf-8") as f:
            for sid, payload, fetched_at in conn.execute(
                "select distinct on (source_record_id) source_record_id, payload, fetched_at "
                "from raw_records where source_key = 'attom' order by source_record_id, fetched_at desc"
            ):
                f.write(json.dumps({
                    "source_record_id": sid,
                    "payload": payload,
                    "fetched_at": fetched_at.isoformat() if fetched_at else None,
                }) + "\n")
                raw_count += 1
        with usage_file.open("w", encoding="utf-8") as f:
            for call_date, endpoint, apn, req_count, status, http_status, created_at in conn.execute(
                "select call_date, endpoint, apn, request_count, status, http_status, created_at "
                "from api_usage_log where source_key = 'attom' order by created_at asc"
            ):
                f.write(json.dumps({
                    "call_date": call_date.isoformat(),
                    "endpoint": endpoint,
                    "apn": apn,
                    "request_count": req_count,
                    "status": status,
                    "http_status": http_status,
                    "created_at": created_at.isoformat() if created_at else None,
                }) + "\n")
                usage_count += 1
    return {"raw_records_saved": raw_count, "usage_rows_saved": usage_count, "dir": str(BACKUP_DIR)}


def restore_attom() -> dict[str, int]:
    raw_file = BACKUP_DIR / "raw_records.jsonl"
    usage_file = BACKUP_DIR / "api_usage_log.jsonl"
    raw_restored = 0
    usage_restored = 0
    if not raw_file.is_file():
        return {"raw_restored": 0, "usage_restored": 0, "note": "no backup file yet"}
    with connect() as conn:
        run_id = str(conn.execute(
            "insert into source_runs (source_key, status, finished_at) values ('attom', 'success', now()) returning id"
        ).fetchone()[0])
        existing = {r[0] for r in conn.execute(
            "select source_record_id from raw_records where source_key = 'attom'"
        )}
        for line in raw_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row["source_record_id"] in existing:
                continue
            conn.execute(
                "insert into raw_records (source_key, source_record_id, run_id, payload, fetched_at) "
                "values ('attom', %s, %s, %s, coalesce(%s::timestamptz, now()))",
                (row["source_record_id"], run_id, Jsonb(row["payload"]), row.get("fetched_at")),
            )
            existing.add(row["source_record_id"])
            raw_restored += 1
        if usage_file.is_file() and conn.execute("select count(*) from api_usage_log where source_key='attom'").fetchone()[0] == 0:
            for line in usage_file.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                u = json.loads(line)
                conn.execute(
                    "insert into api_usage_log (call_date, source_key, endpoint, apn, request_count, status, http_status) "
                    "values (%s::date, 'attom', %s, %s, %s, %s, %s)",
                    (u["call_date"], u["endpoint"], u["apn"], u["request_count"], u["status"], u["http_status"]),
                )
                usage_restored += 1
        conn.commit()
    return {"raw_restored": raw_restored, "usage_restored": usage_restored}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "export"
    print(restore_attom() if cmd == "restore" else export_attom())
