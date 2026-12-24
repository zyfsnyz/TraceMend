from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.orm import Session, selectinload

from .models import ReplayReservation, Span, Trace
from .rules import run_rules
from .schemas import IngestIn, SpanIn, TraceIn

TRACE_FIELDS = {
    "parent_id",
    "name",
    "source",
    "status",
    "model",
    "input",
    "output",
    "started_at",
    "ended_at",
    "duration_ms",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "tags",
    "error",
}
SPAN_FIELDS = {
    "parent_span_id",
    "sequence",
    "kind",
    "name",
    "status",
    "started_at",
    "ended_at",
    "duration_ms",
    "input",
    "output",
    "content",
    "reasoning",
    "tool_name",
    "tool_arguments",
    "tool_result",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "error",
}


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def duration_ms(started_at, ended_at, explicit: float | None) -> float | None:
    if explicit is not None:
        return explicit
    started_at = as_utc(started_at)
    ended_at = as_utc(ended_at)
    if started_at is not None and ended_at is not None:
        return (ended_at - started_at).total_seconds() * 1000
    return None


def apply_trace(trace: Trace, data: TraceIn) -> None:
    for field in TRACE_FIELDS:
        value = getattr(data, field)
        if field in {"started_at", "ended_at"}:
            value = as_utc(value)
        setattr(trace, field, value)
    trace.metadata_json = data.metadata
    started_at, ended_at = as_utc(data.started_at), as_utc(data.ended_at)
    trace.duration_ms = duration_ms(started_at, ended_at, data.duration_ms)


def apply_span(span: Span, data: SpanIn) -> None:
    for field in SPAN_FIELDS:
        value = getattr(data, field)
        if field in {"started_at", "ended_at"}:
            value = as_utc(value)
        setattr(span, field, value)
    span.metadata_json = data.metadata
    started_at, ended_at = as_utc(data.started_at), as_utc(data.ended_at)
    span.duration_ms = duration_ms(started_at, ended_at, data.duration_ms)


def make_span(data: SpanIn, trace_id: str, storage_id: str | None = None) -> Span:
    span = Span(id=storage_id or data.id, trace_id=trace_id)
    apply_span(span, data)
    return span


def begin_write_transaction(session: Session) -> None:
    """Serialize SQLite writers before any reservation check or evidence write."""
    if session.get_bind().dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))


def ensure_trace_not_running_replay(session: Session, trace_id: str) -> None:
    """Protect the server-owned evidence window with an atomic write lock."""
    begin_write_transaction(session)
    reservation = session.get(ReplayReservation, trace_id)
    if reservation is not None and reservation.status == "running":
        raise HTTPException(status_code=409, detail="重放执行期间禁止修改或删除其审计链路")


def ensure_trace_id_not_running_replay(session_factory, trace_id: str) -> None:
    with session_factory() as session:
        ensure_trace_not_running_replay(session, trace_id)


def scoped_span_id(trace_id: str, external_id: str) -> str:
    return f"{trace_id}::span::{external_id}"


def ingest(session: Session, payload: IngestIn) -> tuple[Trace, int]:
    ensure_trace_not_running_replay(session, payload.trace.id)
    trace = session.get(Trace, payload.trace.id)
    if trace is None:
        trace = Trace(id=payload.trace.id)
        session.add(trace)
    apply_trace(trace, payload.trace)
    ordered = sorted(payload.spans, key=lambda item: item.sequence)
    existing_list = list(trace.spans)
    claimed_ids: set[int] = set()
    matches: dict[int, Span] = {}

    for index, data in enumerate(ordered):
        prefix = scoped_span_id(trace.id, data.id)
        for span in existing_list:
            if id(span) in claimed_ids:
                continue
            if span.id == data.id or span.id == prefix or span.id.startswith(prefix + "::"):
                matches[index] = span
                claimed_ids.add(id(span))
                break

    # Remove spans omitted by the update by their *stored* identity, so aliased
    # collision IDs are not mistaken for absent client IDs.
    for span in existing_list:
        if id(span) not in claimed_ids:
            trace.spans.remove(span)

    used_storage_ids = {span.id for span in existing_list}
    id_map: dict[str, str] = {}
    resolved: list[tuple[Span, SpanIn]] = []
    for index, data in enumerate(ordered):
        span = matches.get(index)
        storage_id = span.id if span is not None else None
        if storage_id is None:
            candidate = data.id
            other = session.get(Span, candidate) if candidate not in used_storage_ids else None
            if candidate in used_storage_ids or (other is not None and other.trace_id != trace.id):
                prefix = scoped_span_id(trace.id, data.id)
                candidate = prefix
                suffix = 2
                while (
                    candidate in used_storage_ids
                    or (found := session.get(Span, candidate)) is not None
                    and found.trace_id != trace.id
                ):
                    candidate = f"{prefix}::{suffix}"
                    suffix += 1
            storage_id = candidate
            span = make_span(data, trace.id, storage_id)
            trace.spans.append(span)
        else:
            apply_span(span, data)
        used_storage_ids.add(storage_id)
        id_map.setdefault(data.id, storage_id)
        resolved.append((span, data))

    trace_owned_ids = {span.id for span in trace.spans}
    for span, data in resolved:
        original_parent = data.parent_span_id
        if original_parent in id_map:
            span.parent_span_id = id_map[original_parent]
        elif span.parent_span_id not in trace_owned_ids:
            span.parent_span_id = None

    session.flush()
    finding_count = run_rules(session, trace)
    session.commit()
    return trace, finding_count


def load_detail(session: Session, trace_id: str) -> Trace | None:
    return session.scalar(
        select(Trace)
        .where(Trace.id == trace_id)
        .options(
            selectinload(Trace.spans), selectinload(Trace.findings), selectinload(Trace.comments)
        )
    )
