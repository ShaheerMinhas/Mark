"""Run a real coach search through the worker pipeline against a local database.

This hits the live free search engines (no API keys) and a *local* Postgres or
SQLite database. It never touches production. It creates a throwaway user,
creates the search exactly like ``POST /api/searches`` does, queues discovery,
and lets a real ``backend.worker.Worker`` claim and run the job. While it runs,
progress is printed every few seconds; at the end a JSON summary is written with
query, candidate, lead, cache and per-engine numbers.

    DATABASE_URL=postgresql+psycopg://mark@127.0.0.1:5544/mark_live \\
        .venv/bin/python -u scripts/live_coach_search.py europe --out docs/live-runs

Cases: ``europe`` (coaches across Europe, target 500), ``germany`` (career
coaches in Germany), ``france`` (executive coaches in France), or ``all``.
``--reset`` drops and recreates every table first, so cached query results and
the shared people cache from earlier runs do not inflate the numbers.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CASES: dict[str, dict] = {
    "europe": {
        "name": "Coaches across Europe",
        "prompt": "Coaches in Europe, including career, executive, life and business coaches",
        "filters": {"job_titles": ["Coach"], "location": "Europe", "max_results": 500},
    },
    "germany": {
        "name": "Career coaches in Germany",
        "prompt": "career coaches in Germany",
        "filters": {"job_titles": ["Career Coach"], "location": "Germany", "max_results": 500},
    },
    "france": {
        "name": "Executive coaches in France",
        "prompt": "executive coaches in France",
        "filters": {"job_titles": ["Executive Coach"], "location": "France", "max_results": 500},
    },
}


class EngineTally(logging.Handler):
    """Counts per-engine outcomes from the structured ``query.done`` / ``engine.failed`` events."""

    _field = re.compile(r"(\w+)=(\"[^\"]*\"|\S+)")

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.ok: Counter[str] = Counter()
        self.empty: Counter[str] = Counter()
        self.answers: dict[str, Counter[str]] = defaultdict(Counter)
        self.failed: dict[str, Counter[str]] = defaultdict(Counter)
        self.events: Counter[str] = Counter()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            return
        if not msg.startswith("event="):
            return
        fields = {k: v.strip('"') for k, v in self._field.findall(msg)}
        event = fields.get("event", "")
        if event == "engine.answer":
            backend = re.sub(r"#\d+$", "", fields.get("engine", "") or "")
            self.answers[backend][fields.get("outcome", "?")] += 1
            return
        self.events[event] += 1
        engine = re.sub(r"#\d+$", "", fields.get("engine", "") or "")
        if event == "query.done" and engine and fields.get("from_cache") != "true":
            if int(fields.get("hits", "0") or 0) > 0:
                self.ok[engine] += 1
            else:
                self.empty[engine] += 1
        elif event == "engine.failed" and engine:
            self.failed[engine][fields.get("outcome", "error")] += 1


def _slug(url: str | None) -> str:
    match = re.search(r"linkedin\.com/in/([^/?#]+)", url or "", re.I)
    return match.group(1).lower() if match else ""


def _reset_schema() -> None:
    from backend.database import Base, engine

    from backend import models  # noqa: F401

    Base.metadata.drop_all(bind=engine)
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            from sqlalchemy import text

            conn.execute(text("DROP TABLE IF EXISTS schema_migrations CASCADE"))


def _make_user(db, label: str):
    from backend.auth_utils import hash_password
    from backend.models import User

    email = f"live-{label}-{int(time.time())}@example.invalid"
    user = User(email=email, full_name=f"Live {label}", hashed_password=hash_password("x" * 16))
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def run_case(key: str, out_dir: Path, timeout: float) -> dict:
    from sqlalchemy import func

    from backend.database import SessionLocal
    from backend.models import (
        GlobalPerson,
        JobType,
        LeadRecord,
        SearchCandidate,
        SearchJob,
        SearchQueryRun,
    )
    from backend.schemas import SearchFilters
    from backend.services.search_engines import health
    from backend.services.search_jobs import enqueue_discovery
    from backend.services.search_service import create_search_job
    from backend.worker import Worker

    case = CASES[key]
    tally = EngineTally()
    logging.getLogger().addHandler(tally)
    health.reset()

    db = SessionLocal()
    people_before = db.query(func.count(GlobalPerson.id)).scalar() or 0
    user = _make_user(db, key)
    filters = SearchFilters(**case["filters"]).model_dump()
    job = create_search_job(
        db, user=user, name=case["name"], prompt=case["prompt"], filters=filters, organization_id=None
    )
    enqueue_discovery(db, job)
    job_id = job.id
    db.close()
    print(f"\n=== {case['name']} (job {job_id}) prompt={case['prompt']!r} filters={case['filters']}", flush=True)

    started = time.monotonic()
    done = threading.Event()

    def _work() -> None:
        try:
            Worker(job_types=[JobType.SEARCH_DISCOVERY.value]).poll_once()
        finally:
            done.set()

    worker = threading.Thread(target=_work, name="live-worker", daemon=True)
    worker.start()

    last = ""
    while not done.wait(10):
        if time.monotonic() - started > timeout:
            print("!! timeout, requesting cancel", flush=True)
            s = SessionLocal()
            j = s.get(SearchJob, job_id)
            j.cancel_requested = True
            s.commit()
            s.close()
            done.wait(120)
            break
        s = SessionLocal()
        j = s.get(SearchJob, job_id)
        line = (
            f"[{time.monotonic() - started:6.0f}s] {j.status.value:<20} "
            f"q={j.completed_queries or 0}+{j.failed_queries or 0}fail/{j.total_queries or 0} "
            f"cand={j.candidates_found or 0} leads={j.qualified_leads or 0} "
            f"blocked={','.join(health.blocked_engines()) or '-'}"
        )
        s.close()
        if line[9:] != last:
            print(line, flush=True)
            last = line[9:]
    worker.join(timeout=5)
    elapsed = time.monotonic() - started

    s = SessionLocal()
    j = s.get(SearchJob, job_id)
    runs = s.query(SearchQueryRun).filter(SearchQueryRun.search_job_id == job_id).all()
    status_counts = Counter(r.status for r in runs)
    error_counts = Counter(r.error_kind for r in runs if r.error_kind)
    rejections = Counter(
        r for (r,) in s.query(SearchCandidate.rejection_reason)
        .filter(SearchCandidate.search_job_id == job_id, SearchCandidate.rejection_reason.isnot(None))
    )
    leads = (
        s.query(LeadRecord)
        .filter(LeadRecord.search_job_id == job_id, LeadRecord.replaced_at.is_(None))
        .order_by(LeadRecord.id)
        .all()
    )
    urls = {_slug(l.linkedin_url) for l in leads if l.linkedin_url} - {""}
    in_cache = 0
    if urls:
        cached_urls = {
            _slug(u) for (u,) in s.query(GlobalPerson.profile_url).filter(GlobalPerson.profile_url.isnot(None))
        }
        in_cache = len(urls & cached_urls)
    people_after = s.query(func.count(GlobalPerson.id)).scalar() or 0
    samples = [
        {
            "name": l.name,
            "headline": l.work_designation,
            "company": l.company_name,
            "location": l.personal_location,
            "linkedin_url": l.linkedin_url,
            "snippet": (l.raw_snippet or "")[:200],
        }
        for l in leads[:: max(1, len(leads) // 25)][:25]
    ]
    summary = {
        "case": key,
        "name": case["name"],
        "prompt": case["prompt"],
        "filters": case["filters"],
        "job_id": job_id,
        "status": j.status.value,
        "message": j.message,
        "elapsed_seconds": round(elapsed, 1),
        "queries_planned": j.total_queries,
        "queries_succeeded": j.completed_queries,
        "queries_failed": j.failed_queries,
        "query_run_status": dict(status_counts),
        "query_errors": dict(error_counts),
        "candidates": j.candidates_found,
        "qualified_leads": j.qualified_leads,
        "lead_rows": len(leads),
        "cache_served": int(getattr(j, "cache_served", 0) or 0),
        "leads_in_global_people": in_cache,
        "global_people_before": people_before,
        "global_people_after": people_after,
        "rejections": dict(rejections),
        "engine_ok": dict(tally.ok),
        "engine_empty": dict(tally.empty),
        "engine_failed": {k: dict(v) for k, v in tally.failed.items()},
        "engine_answers": {k: dict(v) for k, v in tally.answers.items()},
        "engine_health": health.snapshot(),
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "samples": samples,
    }
    s.close()
    logging.getLogger().removeHandler(tally)

    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    path = out_dir / f"{stamp}-{key}.json"
    path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print(
        f"=== {key}: {summary['status']} in {elapsed:.0f}s · queries {j.completed_queries} ok / "
        f"{j.failed_queries} failed of {j.total_queries} · candidates {j.candidates_found} · "
        f"qualified {j.qualified_leads} · in global_people {in_cache} · "
        f"engine answers {summary['engine_answers']}",
        flush=True,
    )
    print(f"    rejections {dict(rejections)}  summary -> {path}", flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", nargs="+", choices=[*CASES, "all"])
    parser.add_argument("--out", default=str(ROOT / "docs" / "live-runs"))
    parser.add_argument("--reset", action="store_true", help="drop all tables before the first case")
    parser.add_argument("--timeout", type=float, default=3600.0, help="seconds per case")
    args = parser.parse_args()

    url = os.getenv("DATABASE_URL") or os.getenv("MARK_DATABASE_URL") or ""
    if "railway" in url or "rlwy" in url:
        print("Refusing to run against what looks like the production database.")
        return 2
    os.environ.setdefault("MARK_INLINE_WORKER", "0")

    from backend.observability import configure_logging

    configure_logging(os.getenv("MARK_LOG_LEVEL", "INFO"))
    # Per-engine answers are logged at DEBUG; the HTTP client's own lines are noise.
    logging.getLogger("backend.services.search_engines.dispatcher").setLevel(logging.DEBUG)
    logging.getLogger("primp").setLevel(logging.WARNING)
    if args.reset:
        _reset_schema()
    from backend.database import init_db

    init_db()

    keys = list(CASES) if "all" in args.cases else args.cases
    results = [run_case(key, Path(args.out), args.timeout) for key in keys]
    print("\nSUMMARY")
    for r in results:
        print(
            f"  {r['case']:<8} {r['status']:<20} {r['elapsed_seconds']:>7}s "
            f"queries={r['queries_succeeded']}/{r['queries_planned']} failed={r['queries_failed']} "
            f"candidates={r['candidates']} qualified={r['qualified_leads']} "
            f"global_people={r['leads_in_global_people']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
