"""Run the email pattern fallback against real leads that have no email.

Reads lead JSON (the shape ``GET /api/searches/{id}`` returns, or the files
``prod_run.py`` saves), seeds the format learner with the leads that *do* have a
found email (as ``global_people`` would in production), then runs the fallback
on leads without one using the real free search engines, company pages and
DNS/SMTP. Nothing is written to any database you care about: a throwaway SQLite
file is used and the store is in memory.

    .venv/bin/python -u scripts/pattern_fallback_trial.py leads.json --limit 150 --out trial.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MARK_DATABASE_URL", f"sqlite:///{tempfile.mkdtemp(prefix='mark-trial-')}/trial.db")
os.environ.setdefault("MARK_INLINE_WORKER", "0")


def _leads(paths: list[str]) -> list[dict]:
    out: list[dict] = []
    for path in paths:
        data = json.load(open(path))
        if isinstance(data, dict) and "leads" in data:
            out += data["leads"]
        elif isinstance(data, dict):
            for value in data.values():
                if isinstance(value, dict) and "leads" in value:
                    out += value["leads"]
        elif isinstance(data, list):
            out += data
    seen, unique = set(), []
    for lead in out:
        key = (lead.get("linkedin_url") or "", lead.get("name") or "")
        if key in seen:
            continue
        seen.add(key)
        unique.append(lead)
    return unique


_robots: dict[str, object] = {}


def _direct_fetch(url: str) -> str:
    """robots.txt must exist and allow the page (same fail-closed rule as production)."""
    from urllib.parse import urlparse
    from urllib.robotparser import RobotFileParser

    import httpx

    host = urlparse(url).hostname or ""
    headers = {"User-Agent": "MarkBot/1.0"}
    if host not in _robots:
        parser = None
        try:
            r = httpx.get(f"https://{host}/robots.txt", headers=headers, timeout=8, follow_redirects=True)
            if r.status_code == 200 and r.text.strip():
                parser = RobotFileParser()
                parser.parse(r.text.splitlines())
        except Exception:
            parser = None
        _robots[host] = parser
    parser = _robots[host]
    if parser is None or not parser.can_fetch("MarkBot/1.0", url):
        return ""
    try:
        r = httpx.get(url, headers=headers, timeout=8, follow_redirects=True)
    except Exception:
        return ""
    if r.status_code != 200 or "html" not in r.headers.get("content-type", "html"):
        return ""
    return r.text[:250_000]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--limit", type=int, default=150)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--out", default="pattern_fallback_trial.json")
    ap.add_argument(
        "--direct-fetch",
        action="store_true",
        help="Fetch pages with plain httpx (same robots.txt rule) instead of the pinned "
        "SSRF-guarded fetcher. Only for sandboxes whose DNS returns private/fake IPs.",
    )
    args = ap.parse_args()

    from backend.database import init_db

    init_db()
    from backend.services.EmailModule import smtp_check
    from backend.services.EmailModule.pattern_fallback import (
        MemoryFallbackStore,
        PatternFallback,
        is_free_domain,
        usable_employer,
    )
    from backend.services.EmailModule.types import PersonInput

    leads = _leads(args.files)
    known = [
        (l.get("name") or "", l.get("company_name") or "", l["email"])
        for l in leads
        if l.get("email") and (l.get("email_status") or "found") not in {"inferred", "invalid"}
    ]
    missing = [l for l in leads if not l.get("email")]
    with_employer = [l for l in missing if usable_employer(l.get("company_name") or "")]
    with_employer.sort(key=lambda l: -(l.get("relevance_score") or 0))
    sample = with_employer[: args.limit]
    print(
        f"leads {len(leads)} · with email {len(known)} (company-domain emails "
        f"{sum(1 for _n, _c, e in known if not is_free_domain(e.split('@')[-1]))}) · "
        f"no email {len(missing)} · no email + usable employer {len(with_employer)} · running {len(sample)}",
        flush=True,
    )
    t0 = time.monotonic()
    port25 = smtp_check.port25_available(force=True)
    print(f"port 25 usable here: {port25} (checked in {time.monotonic() - t0:.1f}s)", flush=True)

    finder = PatternFallback(
        MemoryFallbackStore(people=known), fetch=_direct_fetch if args.direct_fetch else None
    )
    results = []
    started = time.monotonic()

    def run(lead):
        person = PersonInput(
            name=lead.get("name") or "",
            company_name=lead.get("company_name") or "",
            company_domain=lead.get("company_domain") or "",
            lead_id=lead.get("id"),
        )
        out = finder.find(person)
        return lead, out

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(run, lead) for lead in sample]
        for i, fut in enumerate(as_completed(futures), 1):
            lead, out = fut.result()
            row = {
                "id": lead.get("id"),
                "name": lead.get("name"),
                "company": lead.get("company_name"),
                "email": out.email,
                "label": out.label,
                "domain": out.domain,
                "domain_source": out.domain_source,
                "pattern": out.pattern,
                "pattern_source": out.pattern_source,
                "pattern_samples": out.pattern_samples,
                "smtp": out.smtp,
                "mx": out.mx_host,
                "addresses_seen": out.addresses_seen,
                "notes": out.notes,
                "elapsed": out.elapsed,
            }
            results.append(row)
            print(
                f"[{i}/{len(sample)} {time.monotonic() - started:5.0f}s] {row['name']!s:28.28} | "
                f"{row['company']!s:24.24} | {row['domain'] or '-':22.22} | {row['pattern'] or '-':16} | "
                f"{row['label'] or '-':8} | {row['email'] or ''} ({out.elapsed}s)",
                flush=True,
            )
    wall = time.monotonic() - started
    summary = {
        "port25_usable": port25,
        "leads_total": len(leads),
        "known_emails": len(known),
        "no_email": len(missing),
        "no_email_usable_employer": len(with_employer),
        "ran": len(results),
        "got_domain": sum(1 for r in results if r["domain"]),
        "domain_sources": Counter(r["domain_source"] for r in results),
        "got_mx": sum(1 for r in results if r["mx"]),
        "got_format": sum(1 for r in results if r["pattern"]),
        "format_sources": Counter(r["pattern_source"] for r in results if r["pattern"]),
        "formats": Counter(r["pattern"] for r in results if r["pattern"]),
        "format_unknown_but_addresses_seen": sum(
            1 for r in results if r["mx"] and not r["pattern"] and r["addresses_seen"]
        ),
        "found_on_page": sum(1 for r in results if r["label"] == "found"),
        "verified": sum(1 for r in results if r["label"] == "verified"),
        "guessed": sum(1 for r in results if r["label"] == "guessed"),
        "labels": Counter(r["label"] or "none" for r in results),
        "likely": sum(1 for r in results if r["label"] == "likely"),
        "smtp": Counter(r["smtp"] or "-" for r in results),
        "avg_seconds_per_person": round(sum(r["elapsed"] for r in results) / max(1, len(results)), 2),
        "median_seconds_per_person": sorted(r["elapsed"] for r in results)[len(results) // 2] if results else 0,
        "wall_seconds": round(wall, 1),
        "wall_seconds_per_person": round(wall / max(1, len(results)), 2),
        "workers": args.workers,
    }
    json.dump({"summary": summary, "results": results}, open(args.out, "w"), indent=1, default=str)
    print(json.dumps(summary, indent=1, default=str))


if __name__ == "__main__":
    main()
