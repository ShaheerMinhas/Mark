"""Versioned schema steps.

``create_all`` builds missing tables. It does not add columns to tables that
already exist, and it does not remember what ran. These steps do. A name-and-email row with no public identity is not copied
into the shared cache. A lead with a LinkedIn profile, or a name and a company, is.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from backend.database import Base, engine


def _versions(bind) -> set[int]:
    insp = inspect(bind)
    if "schema_migrations" not in set(insp.get_table_names()):
        return set()
    with bind.connect() as conn:
        rows = conn.execute(text("SELECT version FROM schema_migrations")).all()
    return {int(row[0]) for row in rows}


def _record(bind, version: int, name: str) -> None:
    with bind.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (:version, :name, :applied_at)"
            ),
            {"version": version, "name": name, "applied_at": datetime.utcnow()},
        )


def _step_cache_tables(bind) -> None:
    """Ensure the shared cache tables exist. Does not read or copy lead_records."""
    Base.metadata.create_all(
        bind=bind,
        tables=[
            Base.metadata.tables[name]
            for name in (
                "schema_migrations",
                "global_companies",
                "global_people",
                "global_person_technologies",
                "global_evidence",
                "global_identity_keys",
                "cache_policies",
            )
            if name in Base.metadata.tables
        ],
    )
    from backend.services.global_cache.policy import ensure_default_policy

    session = Session(bind=bind)
    try:
        ensure_default_policy(session)
        session.commit()
    finally:
        session.close()


def _step_scheduler(bind) -> None:
    """Scheduler tables. Does not enable discovery and does not copy private leads."""
    names = (
        "suppression_entries",
        "discovery_settings",
        "discovery_targets",
        "discovery_runs",
        "discovery_stage_attempts",
        "scheduler_locks",
    )
    Base.metadata.create_all(
        bind=bind,
        tables=[Base.metadata.tables[name] for name in names if name in Base.metadata.tables],
    )
    from backend.services.discovery_engine.settings import ensure_settings

    session = Session(bind=bind)
    try:
        ensure_settings(session)
        session.commit()
    finally:
        session.close()


def _step_targeting(bind) -> None:
    """Catalogue, field rules, and one paused preset. No people are created."""
    Base.metadata.create_all(
        bind=bind,
        tables=[
            Base.metadata.tables[name]
            for name in ("discovery_categories", "discovery_field_rules")
            if name in Base.metadata.tables
        ],
    )
    from backend.services.discovery_engine.targeting import seed_defaults

    session = Session(bind=bind)
    try:
        seed_defaults(session)
        session.commit()
    finally:
        session.close()


def _step_budgets(bind) -> None:
    """Provider, price, budget, and freshness tables. Nothing is enabled and nobody is created."""
    names = (
        "discovery_providers",
        "discovery_provider_secrets",
        "discovery_provider_prices",
        "discovery_budgets",
        "discovery_budget_periods",
        "discovery_reservations",
        "global_field_freshness",
    )
    Base.metadata.create_all(
        bind=bind,
        tables=[Base.metadata.tables[name] for name in names if name in Base.metadata.tables],
    )
    from backend.services.discovery_engine.spend import seed_providers

    session = Session(bind=bind)
    try:
        seed_providers(session)
        session.commit()
    finally:
        session.close()


def _step_search_backends(bind) -> None:
    """Search-engine rows for LinkedIn discovery. No keys are written and nobody is created."""
    from backend import models  # noqa: F401
    from backend.services.discovery_engine.search_backends import ensure_search_backends

    Base.metadata.create_all(
        bind=bind,
        tables=[Base.metadata.tables["discovery_search_backends"]],
    )
    session = Session(bind=bind)
    try:
        ensure_search_backends(session)
        session.commit()
    finally:
        session.close()


def _step_public_backfill(bind) -> None:
    """Publish leads that already have a public identity. Name-only rows stay private."""
    session = Session(bind=bind)
    try:
        from backend.services.global_cache.publish import backfill_public_cache

        backfill_public_cache(session)
        session.commit()
    finally:
        session.close()


def _step_public_api(bind) -> None:
    """API keys and stored public searches. Does not copy leads or issue keys."""
    from backend import models  # noqa: F401

    names = ("api_keys", "api_searches", "api_search_hits")
    Base.metadata.create_all(
        bind=bind,
        tables=[Base.metadata.tables[name] for name in names if name in Base.metadata.tables],
    )


def _step_distribution(bind) -> None:
    """Allocation tables. Existing workspace leads are not deleted or copied into new people."""
    from backend.services.discovery_engine.distribution import backfill_from_existing_leads, ensure_policy

    session = Session(bind=bind)
    try:
        ensure_policy(session)
        backfill_from_existing_leads(session)
    finally:
        session.close()


STEPS: tuple[tuple[int, str, object], ...] = (
    (1, "global_discovery_cache", _step_cache_tables),
    (2, "discovery_scheduler", _step_scheduler),
    (3, "targeting_rules", _step_targeting),
    (4, "enrichment_budgets", _step_budgets),
    (5, "lead_distribution", _step_distribution),
    (6, "linkedin_search_backends", _step_search_backends),
    (7, "interactive_public_backfill", _step_public_backfill),
    (8, "public_leads_api", _step_public_api),
)


def apply_migrations(bind=None) -> list[int]:
    bind = bind or engine
    Base.metadata.create_all(bind=bind, tables=[Base.metadata.tables["schema_migrations"]])
    applied = _versions(bind)
    ran: list[int] = []
    for version, name, step in STEPS:
        if version in applied:
            continue
        step(bind)
        if version not in _versions(bind):
            _record(bind, version, name)
        ran.append(version)
    return ran
