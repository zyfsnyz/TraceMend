from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select

from .audit import begin_write_transaction
from .models import ReplayReservation, Trace


def prune_expired_traces(
    session_factory,
    retention_days: int,
    *,
    now: datetime | None = None,
) -> int:
    """Delete non-running traces and their reservations whose last activity is older than cutoff."""
    if retention_days <= 0:
        return 0
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=retention_days)
    last_activity = func.coalesce(Trace.ended_at, Trace.started_at, Trace.created_at)
    with session_factory() as session:
        begin_write_transaction(session)
        trace_ids = list(
            session.scalars(
                select(Trace.id).where(
                    Trace.status != "running",
                    last_activity < cutoff,
                )
            )
        )
        if trace_ids:
            session.execute(
                delete(ReplayReservation).where(ReplayReservation.idempotency_key.in_(trace_ids))
            )
            session.execute(delete(Trace).where(Trace.id.in_(trace_ids)))
        # Remove only orphaned non-running reservations whose trace is already gone.
        session.execute(
            delete(ReplayReservation).where(
                ReplayReservation.status != "running",
                ReplayReservation.updated_at < cutoff,
                ~select(Trace.id).where(Trace.id == ReplayReservation.idempotency_key).exists(),
            )
        )
        session.commit()
        return len(trace_ids)
