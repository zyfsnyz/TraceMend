import hashlib
import math
import re
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request, Response
from sqlalchemy import Float, String, cast, func, or_, select
from sqlalchemy.orm import defer

from .async_db import run_db
from .audit import ensure_trace_not_running_replay, ingest, load_detail
from .llm_check import LLMCheckError, run_llm_check
from .models import Comment, Finding, GatewayRoute, Span, Trace
from .reports import render_markdown, render_pdf
from .rules import run_rules
from .schemas import (
    CommentCreate,
    CommentPatch,
    FeedbackPatch,
    IngestIn,
    TraceCommentIn,
)
from .serializers import comment_dict, finding_dict, span_dict, trace_dict, trace_summary_dict
from .usage import daily_token_usage

router = APIRouter(prefix="/api")


def report_content_disposition(trace_id: str, extension: str) -> str:
    """Build an ASCII-only attachment name from an untrusted trace id."""
    digest = hashlib.sha256(trace_id.encode("utf-8")).hexdigest()[:8]
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", trace_id).strip("-")[:48]
    stem = f"{slug}-{digest}" if slug else digest
    return f'attachment; filename="tracemend-{stem}.{extension}"'


@router.post("/traces/ingest")
def ingest_trace(payload: IngestIn, request: Request):
    with request.app.state.session_factory() as session:
        trace, finding_count = ingest(session, payload)
        return {
            "trace_id": trace.id,
            "span_count": len(payload.spans),
            "finding_count": finding_count,
        }


@router.get("/traces")
def list_traces(
    request: Request,
    q: str | None = None,
    status: str | None = None,
    risk: str | None = None,
    tag: str | None = None,
    from_time: datetime | None = Query(default=None, alias="from"),
    to_time: datetime | None = Query(default=None, alias="to"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
):
    filters = []
    if q:
        pattern = f"%{q}%"
        filters.append(
            or_(
                Trace.id.like(pattern),
                Trace.name.like(pattern),
                Trace.source.like(pattern),
                Trace.model.like(pattern),
                cast(Trace.input, String).like(pattern),
                cast(Trace.output, String).like(pattern),
            )
        )
    if status:
        if status in {"error", "failed"}:
            filters.append(Trace.status.in_(("error", "failed")))
        else:
            filters.append(Trace.status == status)
    active_finding = or_(Finding.feedback.is_(None), Finding.feedback != "false_positive")
    if risk:
        finding_query = select(Finding.id).where(Finding.trace_id == Trace.id, active_finding)
        if risk == "none":
            filters.append(~finding_query.exists())
        elif risk == "any":
            filters.append(finding_query.exists())
        else:
            filters.append(finding_query.where(Finding.severity == risk).exists())
    if tag:
        filters.append(cast(Trace.tags, String).like(f'%"{tag}"%'))
    if from_time:
        filters.append(Trace.started_at >= from_time)
    if to_time:
        filters.append(Trace.started_at <= to_time)

    with request.app.state.session_factory() as session:
        total = session.scalar(select(func.count(Trace.id)).where(*filters)) or 0
        traces = session.scalars(
            select(Trace)
            .where(*filters)
            .options(defer(Trace.input), defer(Trace.output))
            .order_by(Trace.created_at.desc(), Trace.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        trace_ids = [trace.id for trace in traces]
        span_counts = (
            dict(
                session.execute(
                    select(Span.trace_id, func.count(Span.id))
                    .where(Span.trace_id.in_(trace_ids))
                    .group_by(Span.trace_id)
                ).all()
            )
            if trace_ids
            else {}
        )
        severity_rows = (
            session.execute(
                select(Finding.trace_id, Finding.severity)
                .where(Finding.trace_id.in_(trace_ids), active_finding)
                .distinct()
            ).all()
            if trace_ids
            else []
        )
        severities_by_trace: dict[str, list[str]] = {}
        for trace_id, severity in severity_rows:
            severities_by_trace.setdefault(trace_id, []).append(severity)
        risk_counts = dict(
            session.execute(
                select(Finding.trace_id, func.count(Finding.id))
                .where(Finding.trace_id.in_(trace_ids), active_finding)
                .group_by(Finding.trace_id)
            ).all()
            if trace_ids
            else []
        )
        return {
            "items": [
                trace_summary_dict(
                    trace,
                    span_counts.get(trace.id, 0),
                    risk_counts.get(trace.id, 0),
                    severities_by_trace.get(trace.id, []),
                )
                for trace in traces
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": math.ceil(total / page_size) if total else 0,
        }


@router.get("/traces/{trace_id}")
def get_trace(trace_id: str, request: Request):
    with request.app.state.session_factory() as session:
        trace = load_detail(session, trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="审计链路不存在")
        return {
            "trace": trace_dict(trace),
            "spans": [
                span_dict(span) for span in sorted(trace.spans, key=lambda item: item.sequence)
            ],
            "findings": [finding_dict(finding) for finding in trace.findings],
            "comments": [comment_dict(comment) for comment in trace.comments],
        }


@router.patch("/findings/{finding_id}/feedback")
def update_finding_feedback(finding_id: str, payload: FeedbackPatch, request: Request):
    with request.app.state.session_factory() as session:
        finding = session.get(Finding, finding_id)
        if finding is None:
            raise HTTPException(status_code=404, detail="风险发现不存在")
        finding.feedback = payload.feedback
        finding.feedback_note = payload.note if payload.feedback else None
        session.commit()
        return finding_dict(finding)


@router.post("/traces/{trace_id}/reanalyze")
def reanalyze_trace(trace_id: str, request: Request):
    with request.app.state.session_factory() as session:
        ensure_trace_not_running_replay(session, trace_id)
        trace = load_detail(session, trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="审计链路不存在")
        finding_count = run_rules(session, trace)
        session.commit()
        return {"trace_id": trace_id, "finding_count": finding_count}


@router.post("/traces/{trace_id}/comments", status_code=201)
def create_trace_comment(trace_id: str, payload: TraceCommentIn, request: Request):
    with request.app.state.session_factory() as session:
        trace = load_detail(session, trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="审计链路不存在")
        if payload.span_id is not None and not any(
            span.id == payload.span_id for span in trace.spans
        ):
            raise HTTPException(status_code=404, detail="该 Span 不属于当前链路")
        comment = Comment(
            id=str(uuid4()),
            trace_id=trace_id,
            span_id=payload.span_id,
            author=payload.author,
            body=payload.body,
            status=payload.status,
        )
        session.add(comment)
        session.commit()
        session.refresh(comment)
        return comment_dict(comment)


@router.post("/traces/{trace_id}/spans/{span_id}/comments", status_code=201)
def create_span_comment(trace_id: str, span_id: str, payload: CommentCreate, request: Request):
    with request.app.state.session_factory() as session:
        trace = session.get(Trace, trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="审计链路不存在")
        span = session.get(Span, span_id)
        if span is None or span.trace_id != trace_id:
            raise HTTPException(status_code=404, detail="该 Span 不属于当前链路")
        comment = Comment(
            id=str(uuid4()),
            trace_id=trace_id,
            span_id=span_id,
            author=payload.author,
            body=payload.body,
            status=payload.status,
        )
        session.add(comment)
        session.commit()
        session.refresh(comment)
        return comment_dict(comment)


@router.patch("/comments/{comment_id}")
def update_comment(comment_id: str, payload: CommentPatch, request: Request):
    with request.app.state.session_factory() as session:
        comment = session.get(Comment, comment_id)
        if comment is None:
            raise HTTPException(status_code=404, detail="审计评论不存在")
        for field in ("author", "body", "status"):
            value = getattr(payload, field)
            if value is not None:
                setattr(comment, field, value)
        session.commit()
        session.refresh(comment)
        return comment_dict(comment)


@router.get("/traces/{trace_id}/report.md")
def export_markdown_report(trace_id: str, request: Request):
    with request.app.state.session_factory() as session:
        trace = load_detail(session, trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="审计链路不存在")
        content = render_markdown(trace)
    return Response(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": report_content_disposition(trace_id, "md")},
    )


@router.get("/traces/{trace_id}/report.pdf")
def export_pdf_report(trace_id: str, request: Request):
    with request.app.state.session_factory() as session:
        trace = load_detail(session, trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="审计链路不存在")
        content = render_pdf(trace)
    return Response(
        content=content,
        media_type="application/pdf",
        headers={"Content-Disposition": report_content_disposition(trace_id, "pdf")},
    )


def load_llm_check_input(session_factory, trace_id: str):
    with session_factory() as session:
        ensure_trace_not_running_replay(session, trace_id)
        trace = load_detail(session, trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="审计链路不存在")
        # Release SQLite's writer lock before the external model call. The
        # detached evidence is fully loaded; write-back checks again.
        session.commit()
        session.expunge_all()
        return trace


def record_llm_check_failure(session_factory, trace_id: str, model_name: str, error: str) -> None:
    with session_factory() as session:
        ensure_trace_not_running_replay(session, trace_id)
        trace = session.get(Trace, trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="审计链路不存在")
        trace.metadata_json = {
            **(trace.metadata_json or {}),
            "llm_check": {
                "status": "failed",
                "model": model_name,
                "checked_at": datetime.now(UTC).isoformat(),
                "error": error,
            },
        }
        session.commit()


def store_llm_check_results(
    session_factory, trace_id: str, model_name: str, findings: list[dict]
) -> dict:
    with session_factory() as session:
        ensure_trace_not_running_replay(session, trace_id)
        trace = load_detail(session, trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="审计链路不存在")
        prior_feedback: dict[tuple, list[tuple]] = {}
        for finding in list(trace.findings):
            if finding.source == "llm":
                if finding.feedback:
                    prior_feedback.setdefault(
                        (finding.rule_code, finding.span_id, finding.title), []
                    ).append((finding.feedback, finding.feedback_note))
                session.delete(finding)
        session.flush()
        valid_span_ids = {span.id for span in trace.spans}
        for item in findings:
            values = dict(item)
            if values.get("span_id") not in valid_span_ids:
                values["span_id"] = None
            key = (values.get("rule_code"), values.get("span_id"), values.get("title"))
            saved = prior_feedback.get(key)
            if saved:
                values["feedback"], values["feedback_note"] = saved.pop()
            trace.findings.append(
                Finding(id=str(uuid4()), trace_id=trace.id, source="llm", **values)
            )
        trace.metadata_json = {
            **(trace.metadata_json or {}),
            "llm_check": {
                "status": "completed",
                "model": model_name,
                "checked_at": datetime.now(UTC).isoformat(),
                "findings": len(findings),
            },
        }
        session.commit()
        return {
            "trace_id": trace.id,
            "finding_count": len(trace.findings),
            "llm_finding_count": len(findings),
        }


@router.post("/traces/{trace_id}/llm-check")
async def llm_check_trace(trace_id: str, request: Request):
    settings = request.app.state.settings
    if not settings.enable_llm_check:
        raise HTTPException(status_code=409, detail="二阶 LLM 检测未启用")
    if not settings.check_model_key:
        raise HTTPException(status_code=409, detail="二阶 LLM 检测未配置模型密钥")
    session_factory = request.app.state.session_factory
    trace = await run_db(load_llm_check_input, session_factory, trace_id)
    try:
        findings = await run_llm_check(trace, settings)
    except LLMCheckError as exc:
        await run_db(
            record_llm_check_failure,
            session_factory,
            trace_id,
            settings.check_model_name,
            str(exc),
        )
        raise HTTPException(
            status_code=502, detail="检测模型调用失败，请检查模型地址、密钥和网络"
        ) from exc
    return await run_db(
        store_llm_check_results,
        session_factory,
        trace_id,
        settings.check_model_name,
        findings,
    )


@router.get("/stats")
def get_stats(request: Request, days: int = Query(default=30, ge=1, le=3650)):
    cutoff = datetime.now(UTC) - timedelta(days=days)
    occurred = func.coalesce(Trace.started_at, Trace.created_at)
    window = occurred >= cutoff
    with request.app.state.session_factory() as session:
        total_traces, completed, errored, total_tokens, avg_duration = session.execute(
            select(
                func.count(Trace.id),
                func.coalesce(func.sum(Trace.status == "completed"), 0),
                func.coalesce(func.sum(Trace.status.in_(("error", "failed"))), 0),
                func.coalesce(func.sum(Trace.total_tokens), 0),
                func.coalesce(func.avg(Trace.duration_ms), 0),
            ).where(window)
        ).one()
        active_finding = or_(Finding.feedback.is_(None), Finding.feedback != "false_positive")
        risk_traces = (
            session.scalar(
                select(func.count(func.distinct(Finding.trace_id)))
                .join(Trace, Trace.id == Finding.trace_id)
                .where(window, active_finding)
            )
            or 0
        )
        total_findings = (
            session.scalar(
                select(func.count(Finding.id))
                .join(Trace, Trace.id == Finding.trace_id)
                .where(window, active_finding)
            )
            or 0
        )
        tool_calls = (
            session.scalar(
                select(func.count(Span.id))
                .join(Trace, Trace.id == Span.trace_id)
                .where(window, Span.kind == "tool")
            )
            or 0
        )
        daily_rows = session.execute(
            select(func.date(occurred), func.count(Trace.id))
            .where(window)
            .group_by(func.date(occurred))
            .order_by(func.date(occurred))
        ).all()
        model_rows = session.execute(
            select(func.coalesce(Trace.model, "未知模型"), func.count(Trace.id))
            .where(window)
            .group_by(func.coalesce(Trace.model, "未知模型"))
        ).all()
        today_tokens = daily_token_usage(request.app.state.session_factory)
        total_cost = session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        cast(func.json_extract(Trace.metadata_json, "$.gateway.cost_usd"), Float)
                    ),
                    0.0,
                )
            ).where(window)
        )
        routes = session.scalars(select(GatewayRoute)).all()
        open_circuits = sum(request.app.state.circuits.is_open(route.id) for route in routes)
        return {
            "total_traces": total_traces,
            "completed_traces": completed,
            "error_traces": errored,
            "risk_traces": risk_traces,
            "total_findings": total_findings,
            "total_tokens": total_tokens,
            "total_cost_usd": round(total_cost or 0.0, 10),
            "today_tokens": today_tokens,
            "daily_token_budget": request.app.state.settings.gateway_daily_token_budget,
            "active_routes": sum(route.enabled for route in routes),
            "open_circuits": open_circuits,
            "avg_duration_ms": avg_duration if total_traces else 0,
            "tool_calls": tool_calls,
            "models": dict(model_rows),
            "daily": [{"date": date, "count": count} for date, count in daily_rows if date],
        }


@router.delete("/traces/{trace_id}", status_code=204)
def delete_trace(trace_id: str, request: Request):
    with request.app.state.session_factory() as session:
        ensure_trace_not_running_replay(session, trace_id)
        trace = session.get(Trace, trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="审计链路不存在")
        session.delete(trace)
        session.commit()
    return Response(status_code=204)


# Catch-all path routes are intentionally registered after every fixed
# /traces/{trace_id}/... sub-route so IDs containing '/' remain addressable.
@router.get("/traces/{trace_id:path}")
def get_trace_by_path(trace_id: str, request: Request):
    return get_trace(trace_id, request)


@router.delete("/traces/{trace_id:path}", status_code=204)
def delete_trace_by_path(trace_id: str, request: Request):
    return delete_trace(trace_id, request)
