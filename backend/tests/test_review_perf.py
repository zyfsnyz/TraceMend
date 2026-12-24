import sqlite3

import pytest

pytest_plugins = ["upstream_fixtures"]


def test_sqlite_json_wal_busy_timeout_and_budget_index(tmp_path):
    from app.db import Base, make_engine, make_session_factory
    from app.models import Trace

    db_path = tmp_path / "perf.db"
    engine = make_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with factory() as session:
        session.add(
            Trace(
                id="cn-json",
                name="中文链路",
                source="pytest",
                input={"文本": "香格里拉"},
            )
        )
        session.commit()

    raw = sqlite3.connect(db_path)
    try:
        stored = raw.execute("SELECT input FROM traces WHERE id='cn-json'").fetchone()[0]
        assert "香格里拉" in stored
        assert "\\u9999" not in stored
        assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert raw.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        indexes = raw.execute("PRAGMA index_list('spans')").fetchall()
        budget_index = next((row for row in indexes if row[1] == "ix_spans_budget_usage"), None)
        assert budget_index is not None
        cols = [row[2] for row in raw.execute(f"PRAGMA index_info('{budget_index[1]}')").fetchall()]
        assert cols[:3] == ["kind", "started_at", "total_tokens"]
    finally:
        raw.close()
    engine.dispose()


@pytest.mark.asyncio
async def test_long_shared_session_appends_spans_for_new_messages_only(client, openai_upstream):
    trace_id = "long-session-linear"
    turns = [
        [{"role": "user", "content": "第 1 轮"}],
        [
            {"role": "user", "content": "第 1 轮"},
            {"role": "assistant", "content": "答复 1"},
            {"role": "user", "content": "第 2 轮"},
        ],
        [
            {"role": "user", "content": "第 1 轮"},
            {"role": "assistant", "content": "答复 1"},
            {"role": "user", "content": "第 2 轮"},
            {"role": "assistant", "content": "答复 2"},
            {"role": "user", "content": "第 3 轮"},
        ],
    ]
    for messages in turns:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "demo-model", "messages": messages},
            headers={"X-Upstream-Base": openai_upstream.base_url, "X-AgentTrace-Id": trace_id},
        )
        assert response.status_code == 200

    detail = (await client.get(f"/api/traces/{trace_id}")).json()
    user_spans = [span for span in detail["spans"] if span["name"] == "user 消息"]
    llm_spans = [span for span in detail["spans"] if span["kind"] == "llm"]
    assert len(user_spans) == 3, [s["content"] for s in user_spans]
    assert len(llm_spans) == 3
    assert detail["trace"]["span_count"] <= 12


@pytest.mark.asyncio
async def test_ingest_enforces_trace_span_count_cap(client):
    spans = [
        {"id": f"cap-{index}", "sequence": index, "kind": "user", "name": "消息"}
        for index in range(5001)
    ]
    response = await client.post(
        "/api/traces/ingest",
        json={"trace": {"id": "too-many-spans", "name": "超限"}, "spans": spans},
    )
    assert response.status_code == 422
