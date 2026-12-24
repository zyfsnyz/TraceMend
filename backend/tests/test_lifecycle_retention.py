from datetime import UTC, datetime, timedelta

import pytest


@pytest.mark.asyncio
async def test_lifespan_migrates_recovers_running_and_prunes_old_traces(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'lifecycle.db'}"
    monkeypatch.setenv("DB_URL", db_url)
    monkeypatch.setenv("RETENTION_DAYS", "30")
    monkeypatch.setenv("AGENTTRACE_ENV_FILE", str(tmp_path / ".env"))
    from app.main import create_app
    from app.models import ReplayReservation, Trace

    app = create_app()
    with app.state.session_factory() as session:
        now = datetime.now(UTC)
        session.add_all(
            [
                Trace(
                    id="old-trace",
                    name="过期链路",
                    status="completed",
                    created_at=now - timedelta(days=45),
                    started_at=now - timedelta(days=45),
                ),
                Trace(
                    id="fresh-trace",
                    name="近期链路",
                    status="completed",
                    created_at=now,
                    started_at=now,
                ),
            ]
        )
        session.add(
            ReplayReservation(
                idempotency_key="stale-startup-key",
                request_fingerprint="fp",
                source_trace_id="fresh-trace",
                source_span_id="span-x",
                status="running",
            )
        )
        session.commit()

    async with app.router.lifespan_context(app):
        pass

    with app.state.session_factory() as session:
        assert session.get(Trace, "old-trace") is None
        assert session.get(Trace, "fresh-trace") is not None
        reservation = session.get(ReplayReservation, "stale-startup-key")
        assert reservation.status == "failed"
