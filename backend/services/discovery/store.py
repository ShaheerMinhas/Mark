"""Candidate persistence and deduplication.

Candidates are written as each query returns, so a search that dies partway
through still leaves its discovered pool behind. Deduplication is enforced by the
``(search_job_id, identity_key)`` unique index rather than by in-memory
bookkeeping alone, so a retried job cannot double-insert.

A later hit for the same profile is merged into the stored candidate. Keeping
only the first hit dropped people whose first title had no job role, and a
blind replace could lose the current employer or location.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.models import CandidateStatus, SearchCandidate
from backend.observability import log_event
from backend.services.discovery.extract import ExtractedCandidate
from backend.services.discovery.merge import apply_merge_to_row, merge_extracted

logger = logging.getLogger(__name__)


def _row(search_job_id: int, candidate: ExtractedCandidate, query_text: str) -> SearchCandidate:
    return SearchCandidate(
        search_job_id=search_job_id,
        identity_key=candidate.identity_key,
        name=(candidate.name or "")[:255] or None,
        title=(candidate.title or "")[:255] or None,
        company=(candidate.company or "")[:255] or None,
        location=(candidate.location or "")[:255] or None,
        location_source=(getattr(candidate, "location_source", None) or "")[:32] or None,
        linkedin_url=candidate.linkedin_url or None,
        linkedin_url_normalized=(candidate.linkedin_url or "")[:255] or None,
        source_url=candidate.source_url or None,
        query_text=query_text,
        raw_snippet=candidate.raw_snippet or None,
        serp_title=(getattr(candidate, "serp_title", None) or "")[:2000] or None,
        status=CandidateStatus.DISCOVERED.value,
        discovered_at=datetime.utcnow(),
    )


def _reopen(row: SearchCandidate) -> None:
    """A merged hit has to be scored again, even if the first hit was rejected."""
    row.status = CandidateStatus.DISCOVERED.value
    row.rejection_reason = None
    row.filter_match = None
    row.relevance_score = 0.0


class CandidateWriter:
    """Buffers known identity keys for one search to avoid a query per candidate."""

    def __init__(self, db: Session, search_job_id: int) -> None:
        self.db = db
        self.search_job_id = search_job_id
        self._rows: dict[str, SearchCandidate] = {
            row.identity_key: row
            for row in db.query(SearchCandidate)
            .filter(SearchCandidate.search_job_id == search_job_id)
            .all()
        }

    @property
    def known_count(self) -> int:
        return len(self._rows)

    def add_many(
        self, candidates: list[ExtractedCandidate], *, query_text: str
    ) -> tuple[int, int]:
        """Persist new candidates and merge later hits for the same person.

        Returns ``(inserted, duplicates)``.
        """
        fresh: dict[str, ExtractedCandidate] = {}
        duplicates = 0
        dirty = False
        for candidate in candidates:
            existing = self._rows.get(candidate.identity_key)
            if existing is not None:
                if apply_merge_to_row(existing, candidate):
                    _reopen(existing)
                    dirty = True
                duplicates += 1
                continue
            pending = fresh.get(candidate.identity_key)
            if pending is not None:
                fresh[candidate.identity_key] = merge_extracted(pending, candidate)
                duplicates += 1
                continue
            fresh[candidate.identity_key] = candidate

        if not fresh and not dirty:
            return 0, duplicates

        for candidate in fresh.values():
            row = _row(self.search_job_id, candidate, query_text)
            self.db.add(row)
            self._rows[candidate.identity_key] = row
        try:
            self.db.commit()
            return len(fresh), duplicates
        except IntegrityError:
            self.db.rollback()
            self._rows = {
                row.identity_key: row
                for row in self.db.query(SearchCandidate)
                .filter(SearchCandidate.search_job_id == self.search_job_id)
                .all()
            }

        inserted = 0
        for candidate in fresh.values():
            existing = self._rows.get(candidate.identity_key)
            if existing is not None:
                if apply_merge_to_row(existing, candidate):
                    _reopen(existing)
                duplicates += 1
                self.db.commit()
                continue
            try:
                row = _row(self.search_job_id, candidate, query_text)
                self.db.add(row)
                self.db.commit()
                self._rows[candidate.identity_key] = row
                inserted += 1
            except IntegrityError:
                self.db.rollback()
                duplicates += 1
            except Exception:
                self.db.rollback()
                log_event(
                    logger,
                    "candidate.write_failed",
                    level=logging.WARNING,
                    search_id=self.search_job_id,
                )
        return inserted, duplicates


def candidate_counts(db: Session, search_job_id: int) -> dict[str, int]:
    """Discovered / qualified / rejected totals for one search."""
    counts = {status.value: 0 for status in CandidateStatus}
    rows = (
        db.query(SearchCandidate.status, func.count(SearchCandidate.id))
        .filter(SearchCandidate.search_job_id == search_job_id)
        .group_by(SearchCandidate.status)
        .all()
    )
    for status, count in rows:
        counts[status] = int(count)
    counts["total"] = sum(int(count) for _, count in rows)
    return counts
